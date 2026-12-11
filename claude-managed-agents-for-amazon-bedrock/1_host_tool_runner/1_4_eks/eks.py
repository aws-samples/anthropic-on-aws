#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.4 EKS: Claude's tools run in a Kubernetes pod that starts for one session, on an EKS Auto Mode
cluster whose API endpoint is private. The script passes when the tool output comes from that pod.

    uv run eks.py            # agent, session and pod; one turn; clean up
    uv run eks.py cleanup    # delete pods a killed run left behind, and archive the agents

Your machine can't reach the private Kubernetes API, so it invokes the pod launcher, a Lambda
function in the cluster's VPC, with IAM. The session's activation (with its attachment_token)
travels in that invoke payload. The launcher puts it in a Kubernetes Secret, and deletes the Secret
as soon as the pod runs. It is never printed or logged.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import runner  # noqa: E402  (section 1's helper, ../runner.py; also puts common/ on the path)
from cma_helpers import ensure_agent, log, run_turn, text_of  # noqa: E402

runner.load_settings(HERE)
AGENT_PREFIX = "cma-self-hosted-eks"
PROBE = "eks-probe-ok"
COMMAND = ("uname -m; id -u; pwd; hostname; "
           f"echo {PROBE} > probe.txt; cat probe.txt; "
           "echo \"env_names=$(env | cut -d= -f1 | sort | tr '\\n' ' ')\"")

stack = runner.outputs(os.environ["STACK_NAME"])
client, aws = runner.caller(stack)
lam = aws.client("lambda")


def launcher(action, **payload):
    """Invoke the pod launcher. It answers {"ok": ...}; errors come back as data."""
    answer = json.loads(lam.invoke(FunctionName=stack["LauncherFunction"],
                                   Payload=json.dumps({"action": action, **payload}))["Payload"].read())
    if not answer.get("ok"):
        sys.exit(f"the pod launcher's {action} failed: {answer}")
    return answer


def start(session, activation):
    """The launcher starts this session's pod and waits until the tool runner connects."""
    log("starting the pod; a new Auto Mode node takes 20 to 40 s")
    pod = launcher("start", session_id=session.id, activation=activation)["pod"]
    log(f"pod {pod} running; tool runner connected (outbound only)")
    return pod


def stop(pod):
    """The tool runner doesn't exit when its session ends, so delete the pod."""
    launcher("delete", pod=pod)
    log(f"deleted pod {pod}")


if sys.argv[1:] == ["cleanup"]:
    log(f"pod launcher deleted: {launcher('cleanup')['deleted']}")
    runner.archive_agents(client, AGENT_PREFIX)
    sys.exit(0)

agent = ensure_agent(
    client, AGENT_PREFIX,
    model=os.environ["MODEL"],
    execution_identity=runner.session_role(stack),
    system="You test a tool environment. Run exactly the command you are given with bash, once, and report its output.",
    tools=[{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}],
)
with runner.session(client, agent, start=start, stop=stop) as (sid, pod):
    turn = run_turn(client, sid, f"Run this once with bash: {COMMAND}")

# The checks: the output came from this pod (its hostname is the pod's name), and bash never saw
# the activation or the Pod Identity credentials variables.
output = "\n".join(text_of(e.content) for e in turn.events if e.type.endswith("tool_result"))
env_names = output.split("env_names=", 1)[1] if "env_names=" in output else None
ok = runner.checks({
    "the turn ended normally": turn.ok,
    "ran on arm64 as uid 65534": "aarch64" in output and re.search(r"\b65534\b", output) is not None,
    "wrote and read back a file": PROBE in output,
    "the hostname is this pod's name": pod in output,
    "no activation or credentials in bash's environment": env_names is not None
        and not re.search(r"CMA_ACTIVATION|AWS_CONTAINER_", env_names),
})
log("PASS: the tool ran in this session's pod" if ok else "FAIL: see the checks above")
sys.exit(0 if ok else 1)
