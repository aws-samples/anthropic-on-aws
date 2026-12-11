"""The only code that talks to the cluster's Kubernetes API. The stack deploys it as two Lambda
functions in the cluster's private subnets, each with its own role:

  handler       the pod launcher. eks.py invokes it with IAM (no function URL) to start and delete a
                session's pod. Its access entry lets it edit the sample's namespace only.
  on_bootstrap  a CloudFormation custom resource, run once at deploy time. It creates the namespace,
                the runner's service account and an arm64 node pool, which are cluster-wide objects,
                so its role has a cluster-admin access entry. Only CloudFormation invokes it.

The cluster's API endpoint is private, so your machine can't reach it. Both functions sign in to
Kubernetes with an EKS token they presign from their own role (no STS call).

The caller sends a session's activation (it holds the attachment_token) in the launcher's invoke
payload. The launcher writes it into a Kubernetes Secret for that session and never logs it: its
role has no CloudWatch Logs permission, nothing here prints the payload, and errors come back
without it.
"""
import base64
import hashlib
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

NS = os.environ["NAMESPACE"]
SERVICE_ACCOUNT = os.environ["SERVICE_ACCOUNT"]
CLUSTER = os.environ["CLUSTER_NAME"]
REGION = os.environ["AWS_REGION"]
CONTAINER = "runner"
WORKSPACE = "/mnt/workspace"  # the session's working directory
APP_LABEL = "cma-tool-runner"
NODE_POOL = "cma-runner-arm64"
POOL_LABEL = "cma.example/pool"


# ---------- Kubernetes API (EKS token presigned with this function's role) ----------

class KubeError(RuntimeError):
    def __init__(self, status, text):
        super().__init__(f"Kubernetes API {status}: {text[:300]}")
        self.status = status


def eks_token(session, cluster):
    """The token `aws eks get-token` prints: a presigned STS GetCallerIdentity URL bound to the cluster
    name. Signing happens here, in memory; nothing calls STS from this function. The API server checks
    the URL with STS."""
    sts = session.client("sts", region_name=REGION, endpoint_url=f"https://sts.{REGION}.amazonaws.com")
    sts.meta.events.register("before-sign.sts.GetCallerIdentity",
                             lambda request, **_: request.headers.__setitem__("x-k8s-aws-id", cluster))
    url = sts.generate_presigned_url("get_caller_identity", Params={}, ExpiresIn=60, HttpMethod="GET")
    return "k8s-aws-v1." + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


class Kube:
    def __init__(self):
        import boto3
        self.sess = boto3.Session()
        self.base = os.environ["CLUSTER_ENDPOINT"]
        self.ctx = ssl.create_default_context(cadata=base64.b64decode(os.environ["CLUSTER_CA"]).decode())
        self._token, self._at = None, 0

    def token(self):
        if time.time() - self._at > 600:  # tokens last 15 minutes
            self._token, self._at = eks_token(self.sess, CLUSTER), time.time()
        return self._token

    def call(self, method, path, body=None, raw=False):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"content-type": "application/json", "accept": "application/json",
                   "authorization": f"Bearer {self.token()}"}
        r = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=30, context=self.ctx) as resp:
                text = resp.read().decode()
        except urllib.error.HTTPError as e:
            raise KubeError(e.code, e.read().decode()) from None
        return text if raw else (json.loads(text) if text else {})

    def get(self, path):
        """GET, or None on 404."""
        try:
            return self.call("GET", path)
        except KubeError as e:
            if e.status == 404:
                return None
            raise


def ns_path(kind, name=""):
    return f"/api/v1/namespaces/{NS}/{kind}" + (f"/{name}" if name else "")


# ---------- the runner pod ----------

def pod_name(session_id):
    """Kubernetes names are lowercase DNS labels; session IDs are not. A short hash keeps one pod per session."""
    return "cma-runner-" + hashlib.sha256(session_id.encode()).hexdigest()[:12]


def secret_manifest(name, activation, session_id):
    return {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": name, "namespace": NS, "labels": {"app": APP_LABEL},
                     "annotations": {"cma.example/session-id": session_id}},
        "data": {"activation": base64.b64encode(json.dumps(activation).encode()).decode()},
    }


def pod_manifest(name, secret, session_id):
    """One pod per session. No ports, no host network, no Kubernetes API token, a non-root user with no
    Linux capabilities, and a hard deadline as a backstop. The caller can't change any of this: the
    invoke payload only carries the session ID and the activation."""
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name, "namespace": NS, "labels": {"app": APP_LABEL},
                     "annotations": {"cma.example/session-id": session_id}},
        "spec": {
            "serviceAccountName": SERVICE_ACCOUNT,
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "restartPolicy": "Never",
            "activeDeadlineSeconds": int(os.environ["POD_MAX_SECONDS"]),
            "terminationGracePeriodSeconds": 10,
            "nodeSelector": {"kubernetes.io/arch": "arm64", POOL_LABEL: "runner"},
            "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534, "fsGroup": 65534,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": CONTAINER, "image": os.environ["IMAGE"],  # its entrypoint moves CMA_ACTIVATION to stdin
                "env": [
                    {"name": "AWS_REGION", "value": REGION},
                    {"name": "CMA_ACTIVATION", "valueFrom": {"secretKeyRef": {"name": secret, "key": "activation"}}},
                ],
                "resources": {"requests": {"cpu": os.environ["POD_CPU"], "memory": os.environ["POD_MEMORY"]},
                              "limits": {"memory": os.environ["POD_MEMORY"]}},
                "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [{"name": "workspace", "mountPath": WORKSPACE}],
            }],
            "volumes": [{"name": "workspace", "emptyDir": {}}],
        },
    }


def has_pod_identity(pod):
    """True if EKS Pod Identity injected its credential variables into the runner container."""
    c = [c for c in pod.get("spec", {}).get("containers", []) if c.get("name") == CONTAINER]
    return bool(c) and any(e.get("name") == "AWS_CONTAINER_CREDENTIALS_FULL_URI" for e in c[0].get("env", []))


def delete_pod(kube, name):
    """Delete the pod and wait until it is gone."""
    try:
        kube.call("DELETE", ns_path("pods", name))
    except KubeError as e:
        if e.status == 404:
            return
        raise
    deadline = time.time() + 120
    while time.time() < deadline and kube.get(ns_path("pods", name)) is not None:
        time.sleep(1)


def delete_secret(kube, name):
    try:
        kube.call("DELETE", ns_path("secrets", name))
    except KubeError as e:
        if e.status != 404:
            raise


def runner_log(kube, name):
    try:
        return kube.call("GET", ns_path("pods", name) + f"/log?container={CONTAINER}", raw=True).splitlines()
    except KubeError:
        return []


# ---------- the launcher's actions ----------

def start(kube, ev):
    """Put the activation in a Secret, start the pod, wait until it runs, delete the Secret, and wait
    until the tool runner says it is connected."""
    sid = ev["session_id"]
    name = pod_name(sid)
    secret = f"{name}-activation"
    kube.call("POST", ns_path("secrets"), secret_manifest(secret, ev["activation"], sid))
    try:
        for _ in range(13):
            if has_pod_identity(kube.call("POST", ns_path("pods"), pod_manifest(name, secret, sid))):
                break
            # EKS adds the Pod Identity variables when it admits the pod. Right after a deploy the
            # association can take a minute or two to apply, and a pod admitted before that never gets
            # credentials, so start it again.
            delete_pod(kube, name)
            time.sleep(10)
        else:
            return {"ok": False, "error": "Pod Identity was not applied to the pod in 2 minutes"}
        deadline = time.time() + 240  # a new Auto Mode node takes 20 to 40 s
        while time.time() < deadline:
            phase = ((kube.get(ns_path("pods", name)) or {}).get("status") or {}).get("phase")
            if phase == "Running":
                break
            if phase in ("Failed", "Succeeded"):
                return {"ok": False, "error": f"the pod ended before it ran: {phase}"}
            time.sleep(2)
        else:
            return {"ok": False, "error": "the pod did not reach Running in 4 minutes"}
    finally:
        # The kubelet has put the activation into the container; nothing needs the Secret any more.
        delete_secret(kube, secret)
    deadline = time.time() + 90
    while time.time() < deadline:
        if any("connected to the relay" in line for line in runner_log(kube, name)):
            return {"ok": True, "pod": name}
        time.sleep(2)
    return {"ok": False, "pod": name, "error": "the tool runner did not connect",
            "log": [line[:400] for line in runner_log(kube, name)[-8:]]}


def delete(kube, ev):
    delete_pod(kube, ev["pod"])
    return {"ok": True}


def cleanup(kube, ev):
    """Delete every pod and Secret this sample started (the tool runner doesn't exit when its session ends)."""
    sel = urllib.parse.quote(f"app={APP_LABEL}")
    deleted = []
    for kind, remove in (("secrets", delete_secret), ("pods", delete_pod)):
        for item in (kube.get(ns_path(kind) + f"?labelSelector={sel}") or {}).get("items", []):
            remove(kube, item["metadata"]["name"])
            deleted.append(f"{kind[:-1]} {item['metadata']['name']}")
    return {"ok": True, "deleted": deleted}


ACTIONS = {"start": start, "delete": delete, "cleanup": cleanup}
_KUBE = None


def handler(event, context):
    """The pod launcher. Errors come back as data, never as a traceback that could echo the payload."""
    global _KUBE
    try:
        _KUBE = _KUBE or Kube()
        return ACTIONS[event["action"]](_KUBE, event)
    except KubeError as e:
        return {"ok": False, "error": str(e), "status": e.status}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ---------- the one-time bootstrap ----------

def node_pool():
    """Auto Mode's built-in general-purpose pool only launches amd64 nodes. This pool launches small
    on-demand Graviton nodes for runner pods only, and removes a node once it has been empty for a while."""
    return {
        "apiVersion": "karpenter.sh/v1", "kind": "NodePool",
        "metadata": {"name": NODE_POOL},
        "spec": {
            "template": {
                "metadata": {"labels": {POOL_LABEL: "runner"}},
                "spec": {
                    "nodeClassRef": {"group": "eks.amazonaws.com", "kind": "NodeClass", "name": "default"},
                    "requirements": [
                        {"key": "kubernetes.io/arch", "operator": "In", "values": ["arm64"]},
                        {"key": "karpenter.sh/capacity-type", "operator": "In", "values": ["on-demand"]},
                        {"key": "eks.amazonaws.com/instance-category", "operator": "In", "values": ["c", "m"]},
                        {"key": "eks.amazonaws.com/instance-generation", "operator": "Gt", "values": ["5"]},
                        {"key": "eks.amazonaws.com/instance-size", "operator": "In", "values": ["medium", "large"]},
                    ],
                    "expireAfter": "24h",
                },
            },
            "limits": {"cpu": "8"},
            "disruption": {"consolidationPolicy": "WhenEmpty",
                           "consolidateAfter": f"{os.environ['NODE_IDLE_SECONDS']}s"},
        },
    }


def on_bootstrap(event, context):
    """CloudFormation custom resource: create the namespace, the runner's service account (no API token
    mounted) and the arm64 node pool. A new access entry takes a few seconds to apply, so retry."""
    if event["RequestType"] == "Delete":
        return {"PhysicalResourceId": event.get("PhysicalResourceId", "cma-runner-bootstrap")}  # the cluster goes too
    kube = Kube()
    objects = [
        ("/api/v1/namespaces", {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS}}),
        (ns_path("serviceaccounts"), {"apiVersion": "v1", "kind": "ServiceAccount",
                                      "metadata": {"name": SERVICE_ACCOUNT, "namespace": NS},
                                      "automountServiceAccountToken": False}),
        ("/apis/karpenter.sh/v1/nodepools", node_pool()),
    ]
    deadline = time.time() + 240
    for path, body in objects:
        while True:
            try:
                kube.call("POST", path, body)
                print(f"created {body['kind']} {body['metadata']['name']}")
                break
            except KubeError as e:
                if e.status == 409:
                    print(f"{body['kind']} {body['metadata']['name']} exists")
                    break
                if e.status not in (401, 403) or time.time() > deadline:
                    raise
                time.sleep(5)  # the access entry isn't applied yet
    return {"PhysicalResourceId": "cma-runner-bootstrap"}
