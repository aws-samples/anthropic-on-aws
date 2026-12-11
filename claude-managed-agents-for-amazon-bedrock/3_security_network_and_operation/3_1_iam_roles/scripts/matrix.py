#!/usr/bin/env python3
"""CMA on Amazon Bedrock: test the four roles of a CMA deployment, each as a role that has ONLY its own policy.

    python3 scripts/matrix.py          # run the allow/deny matrix and print it
    python3 scripts/matrix.py cleanup  # end a session and archive an agent that an interrupted run left behind

Run scripts/setup.sh first. Settings come from sample.env. The script signs in as AWS_PROFILE, assumes each
test role in turn (the operator, the tool runner, the auditor) and calls the CMA API as that role. A fifth
test role holds only the action names from before Nov 2026, to show they no longer grant anything. The
session role is assumed by the service, never by you, so its trust and permissions are checked with
IAM's policy simulator instead. Exit code 0 only if every row of the matrix passes.
"""
import json
import os
import sys
import time
from urllib.parse import parse_qs

import anthropic
import boto3
from botocore.exceptions import ClientError

SAMPLE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SAMPLE_DIR, "..", "..", "common"))
from cma_helpers import attachment, bedrock_client  # noqa: E402  the shared Anthropic SDK helper

STATE = os.path.join(SAMPLE_DIR, ".state.json")
T0 = time.time()
TOTAL = 7


def load_env():
    env = {}
    with open(os.path.join(SAMPLE_DIR, "sample.env")) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = load_env()
REGION = ENV["AWS_REGION"]


# ---------- pure helpers (unit-tested) ----------

def verdict(expect, status, message=""):
    """allow: the call succeeded. deny: the service refused it for lack of permission (403 not authorized)."""
    if expect == "allow":
        return 200 <= status < 300
    return status == 403 and "not authorized" in message.lower()


def decision_ok(expect, decision):
    """IAM simulator decisions: allowed, implicitDeny (no statement allows it) or explicitDeny."""
    return decision == "allowed" if expect == "allow" else decision in ("implicitDeny", "explicitDeny")


def trust_problems(trust, account, region):
    """What is wrong with a session role's trust policy; an empty list means it is as tight as this sample needs."""
    problems = []
    for s in trust.get("Statement", []):
        if s.get("Effect") != "Allow":
            continue
        principal = s.get("Principal", {})
        if principal != {"Service": "bedrock.amazonaws.com"}:
            problems.append(f"principal is {principal}, not only bedrock.amazonaws.com")
        cond = s.get("Condition", {})
        if cond.get("StringEquals", {}).get("aws:SourceAccount") != account:
            problems.append("aws:SourceAccount is not this account")
        source = cond.get("ArnLike", {}).get("aws:SourceArn", "")
        if not source.startswith(f"arn:aws:bedrock:{region}:{account}:project/") or "anthropic-session" not in source:
            problems.append("aws:SourceArn is not limited to this account's sessions")
    return problems or ([] if trust.get("Statement") else ["no statements"])


def error_message(body):
    try:
        return json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return body.decode(errors="replace")[:200] if isinstance(body, bytes) else str(body)[:200]


def text_of(content):
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content or [] if isinstance(p, dict))


# ---------- AWS plumbing ----------

def log(msg):
    print(f"[+{time.time() - T0:5.1f}s] {msg}", flush=True)


BASE = boto3.Session(profile_name=ENV["AWS_PROFILE"], region_name=REGION)
ACCOUNT = BASE.client("sts").get_caller_identity()["Account"]


def role_arn(name):
    return f"arn:aws:iam::{ACCOUNT}:role/{name}"


def assume(name):
    """A boto3 session signed as the named test role. A role created seconds ago can take a minute to be assumable."""
    for attempt in range(18):
        try:
            c = BASE.client("sts").assume_role(RoleArn=role_arn(name), RoleSessionName="cma-iam-sample")["Credentials"]
            session = boto3.Session(aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"],
                                    aws_session_token=c["SessionToken"], region_name=REGION)
            session.role_credentials = c  # the STS answer, for the SDK client
            return session
        except ClientError as e:
            if e.response["Error"]["Code"] != "AccessDenied" or attempt == 17:
                sys.exit(f"cannot assume {name}: {e}. Run scripts/setup.sh first.")
            time.sleep(5)


class Cma:
    """The CMA API as one role, through the Anthropic SDK. Never raises on an HTTP error: returns (status, body dict).

    call() keeps the REST shape (method, path, body) so the matrix reads like the API. Each route runs the SDK's
    own method. The matrix says `role_arn`; call() sends it as `execution_identity`."""

    def __init__(self, session):
        self.session = session
        self.client = bedrock_client(session.role_credentials, REGION)

    def call(self, method, path, body=None, timeout=60):
        route, _, query = path.partition("?")
        q = {k: v[0] for k, v in parse_qs(query).items()}
        try:
            return 200, self._route(method, route.split("/"), q, dict(body or {}))
        except anthropic.APIStatusError as e:
            err = e.body if isinstance(e.body, dict) and "error" in e.body else {"error": {"message": e.message}}
            return e.status_code, err

    def _route(self, method, p, q, body):
        beta, limit = self.client.beta, int(q.get("limit", 20))
        extra = None
        if "role_arn" in body:  # the API names the session role in `execution_identity`
            identity = {"type": "aws_role", "role_arn": body.pop("role_arn")}
            if p == ["agents"]:
                body["execution_identity"] = identity
            else:
                extra = {"execution_identity": identity}  # a session-level override; the SDK has no argument for it
        out = lambda x: x.to_dict() if hasattr(x, "to_dict") else (x or {})  # noqa: E731
        page = lambda x: {"data": [out(i) for i in x.data]}  # noqa: E731  first page only
        if p == ["agents"]:
            return out(beta.agents.create(extra_body=extra, **body)) if method == "POST" else page(beta.agents.list(limit=limit))
        if p == ["sessions"]:
            return out(beta.sessions.create(extra_body=extra, **body)) if method == "POST" else page(beta.sessions.list(limit=limit))
        if p[0] == "agents" and len(p) == 2:
            return out(beta.agents.retrieve(p[1]))
        if p[0] == "agents" and p[2:] == ["versions"]:
            return page(beta.agents.versions.list(p[1]))
        if p[0] == "agents" and p[2:] == ["archive"]:
            return out(beta.agents.archive(p[1]))
        if p[0] == "sessions" and len(p) == 2:
            return out(beta.sessions.delete(p[1]) if method == "DELETE" else beta.sessions.retrieve(p[1]))
        if p[0] == "sessions" and p[2:] == ["events"]:
            if method == "POST":
                return out(beta.sessions.events.send(p[1], **body))
            return page(beta.sessions.events.list(p[1], limit=limit))
        if p[0] == "sessions" and p[2:] == ["bedrock", "attachment"]:
            attachment(self.client, p[1], body.get("workspace_directory", "/workspace"))
            return {}
        raise ValueError(f"no SDK route for {method} {'/'.join(p)}")


def stream_status(cma, path):
    """Open a session's event stream and return the HTTP status of the open, without reading it."""
    try:
        with cma.client.beta.sessions.events.stream(path.split("/")[1]):
            return 200, {}
    except anthropic.APIStatusError as e:
        return e.status_code, e.body if isinstance(e.body, dict) else {"error": {"message": e.message}}


def msg(body):
    return (body.get("error") or {}).get("message", "") if isinstance(body, dict) else ""


# ---------- the matrix ----------

ROWS = []


def record(role, what, expect, ok, got):
    ROWS.append((role, what, expect, got, ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {role:11} {expect:5} {what}  ->  {got}", flush=True)
    return ok


def api_row(role, what, expect, result):
    status, body = result
    short = f"{status}" if 200 <= status < 300 else f"{status} {msg(body)[:70]}"
    return record(role, what, expect, verdict(expect, status, msg(body)), short)


def sim_row(iam, role, what, expect, role_name, action, resource):
    r = iam.simulate_principal_policy(PolicySourceArn=role_arn(role_name), ActionNames=[action],
                                      ResourceArns=[resource])["EvaluationResults"][0]
    return record(role, what + " (policy simulator)", expect, decision_ok(expect, r["EvalDecision"]), r["EvalDecision"])


def banner(i, text):
    print(f"\n[{i}/{TOTAL}] {text}", flush=True)


def save_state(**kv):
    d = json.load(open(STATE)) if os.path.exists(STATE) else {}
    d.update(kv)
    json.dump(d, open(STATE, "w"))


def run_turn(cma, sid, timeout=240):
    """Send one message and poll the session's events until the agent stops. Returns the tool output seen."""
    seen = {e["id"] for e in cma.call("GET", f"sessions/{sid}/events?limit=1000")[1].get("data", [])}
    status, body = cma.call("POST", f"sessions/{sid}/events", {"events": [{"type": "user.message", "content": [
        {"type": "text", "text": "Run `echo iam-sample-ok` once with bash, then say what it printed."}]}]})
    if status >= 300 and status != 504:  # the first event can time out while the container starts
        return False, f"send events -> {status} {msg(body)[:100]}"
    out, started = "", time.time()
    while time.time() - started < timeout:
        time.sleep(3)
        for ev in cma.call("GET", f"sessions/{sid}/events?limit=1000")[1].get("data", []):
            if ev["id"] in seen:
                continue
            seen.add(ev["id"])
            kind = ev.get("type")
            if kind in ("agent.tool_result", "user.tool_result"):
                out += text_of(ev.get("content"))
            elif kind == "session.error":
                return False, json.dumps(ev.get("error", ev))[:200]
            elif kind == "session.status_idle" and (ev.get("stop_reason") or {}).get("type") != "requires_action":
                return "iam-sample-ok" in out, out.strip()[:60] or "no tool output"
    return False, f"no answer in {timeout}s"


def find_runtime():
    pages = BASE.client("bedrock-agentcore-control").get_paginator("list_agent_runtimes").paginate()
    arns = [r["agentRuntimeArn"] for p in pages for r in p["agentRuntimes"] if r["agentRuntimeName"] == ENV["RUNTIME_NAME"]]
    if not arns:
        sys.exit(f"runtime {ENV['RUNTIME_NAME']} not found; run the quickstart first, or set RUNTIME_NAME in sample.env")
    return arns[0]


def run():
    iam = BASE.client("iam")
    session_role_arn = ENV.get("SESSION_ROLE_ARN") or role_arn("ClaudeManagedAgentsPreviewInferenceServiceRole")
    session_role_name = session_role_arn.rsplit("/", 1)[1]
    runtime_arn = find_runtime()
    op_name, run_name, aud_name = ENV["OPERATOR_ROLE_NAME"], ENV["RUNNER_ROLE_NAME"], ENV["AUDITOR_ROLE_NAME"]
    old_name = ENV["OLD_NAMES_ROLE_NAME"]
    operator, runner, auditor, old = (Cma(assume(n)) for n in (op_name, run_name, aud_name, old_name))
    project = f"arn:aws:bedrock:{REGION}:{ACCOUNT}:project/default"
    agent = sid = None
    try:
        banner(1, "operator: create an agent with role_arn = the session role, open a session, run one bash turn")
        status, body = operator.call("POST", "agents", {
            "name": ENV["AGENT_NAME"], "model": ENV["MODEL"],
            "system": "You are a concise assistant with a Linux workspace. Use your tools when asked.",
            "role_arn": session_role_arn, "tools": [{"type": "agent_toolset_20260401"}]})
        api_row("operator", "create an agent with role_arn = the session role", "allow", (status, body))
        agent = body.get("id")
        if not agent:
            sys.exit("no agent, nothing more to test")
        save_state(agent_id=agent)
        status, body = operator.call("POST", "sessions", {"agent": agent, "environment_id": runtime_arn,
                                                          "role_arn": session_role_arn})
        for _ in range(11):  # a role created seconds ago can take a minute to be usable
            if status < 300 or "could not be assumed" not in msg(body):
                break
            time.sleep(5)
            status, body = operator.call("POST", "sessions", {"agent": agent, "environment_id": runtime_arn,
                                                              "role_arn": session_role_arn})
        api_row("operator", "create a session with role_arn = the session role", "allow", (status, body))
        sid = body.get("id")
        if sid:
            save_state(session_id=sid)
        if sid and ENV.get("RUN_TURN", "on") == "on":
            ok, detail = run_turn(operator, sid)
            record("operator", "send a message, read the events: bash ran as the session role", "allow", ok, detail)
        if sid:
            api_row("operator", "open the session's event stream", "allow", stream_status(operator, f"sessions/{sid}/events/stream"))
        # A self-hosted session: the operator may request the activation (attachment_token) that a runner needs.
        status, body = operator.call("POST", "sessions", {
            "agent": agent, "environment_id": f"{project}/anthropic-self-hosted", "role_arn": session_role_arn})
        if status < 300:
            sid2 = body["id"]
            save_state(session2_id=sid2)
            status, body = operator.call("POST", f"sessions/{sid2}/bedrock/attachment", {"workspace_directory": "/workspace"})
            api_row("operator", "create a self-hosted session and its attachment_token (not shown)", "allow", (status, {}))
            operator.call("DELETE", f"sessions/{sid2}")
        else:
            api_row("operator", "create a self-hosted session", "allow", (status, body))
        session_arn = f"{project}/anthropic-session/{sid or 'sesn_none'}"

        banner(2, "operator: denied calls (PassRole of another role, a runner's connection, IAM writes)")
        status, body = operator.call("POST", "agents", {
            "name": ENV["AGENT_NAME"], "model": ENV["MODEL"], "role_arn": role_arn(aud_name),
            "tools": [{"type": "agent_toolset_20260401"}]})
        api_row("operator", "create an agent with role_arn = a role that is not the session role (PassRole)",
                "deny", (status, body))
        if status < 300:
            operator.call("POST", f"agents/{body['id']}/archive", {})
        status, body = operator.call("POST", "agents", {
            "name": ENV["AGENT_NAME"], "model": ENV["MODEL"], "role_arn": session_role_arn,
            "tools": [{"type": "agent_toolset_20260401"}]})
        agent2 = body.get("id")
        if agent2:
            save_state(agent2_id=agent2)
            status, body = operator.call("POST", "sessions", {"agent": agent2, "environment_id": runtime_arn,
                                                              "role_arn": role_arn(aud_name)})
            api_row("operator", "create a session with role_arn = a role that is not the session role (PassRole)",
                    "deny", (status, body))
            if status < 300:
                operator.call("DELETE", f"sessions/{body['id']}")
            operator.call("POST", f"agents/{agent2}/archive", {})
        else:
            record("operator", "create the second agent for the PassRole test", "allow", False, f"{status} {msg(body)[:70]}")
        sim_row(iam, "operator", "connect to a session (a runner's job)", "deny", op_name,
                "bedrock:CreateAnthropicSessionConnection", session_arn)
        op_iam = operator.session.client("iam")
        try:
            op_iam.create_role(RoleName="cma-iam-sample-should-not-exist", AssumeRolePolicyDocument="{}")
            record("operator", "iam:CreateRole", "deny", False, "created!")
            op_iam.delete_role(RoleName="cma-iam-sample-should-not-exist")
        except ClientError as e:
            code = e.response["Error"]["Code"]
            record("operator", "iam:CreateRole", "deny", code in ("AccessDenied", "AccessDeniedException"), code)

        banner(3, "session role: trust policy, tag and permissions (assumed by the service, so read and simulated)")
        role = iam.get_role(RoleName=session_role_name)["Role"]
        problems = trust_problems(role["AssumeRolePolicyDocument"], ACCOUNT, REGION)
        record("session", "trust: only bedrock.amazonaws.com, this account, this account's sessions", "allow",
               not problems, "; ".join(problems) or "tight")
        tags = {t["Key"]: t["Value"] for t in iam.list_role_tags(RoleName=session_role_name)["Tags"]}
        tagged = [k for k in ("CMAExecutionRole", "ManagedAgentsExecutionRole") if tags.get(k) == "enabled"]
        record("session", "tag CMAExecutionRole=enabled or ManagedAgentsExecutionRole=enabled", "allow", bool(tagged),
               ", ".join(tagged) or "untagged")
        try:
            operator.session.client("sts").assume_role(RoleArn=session_role_arn, RoleSessionName="cma-iam-sample")
            record("operator", "assume the session role itself", "deny", False, "assumed!")
        except ClientError as e:
            code = e.response["Error"]["Code"]
            record("operator", "assume the session role itself", "deny", code == "AccessDenied", code)
        profile = f"arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/us.anthropic.claude-sonnet-5-5"
        other_runtime = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/some_other_runtime-0000000000"
        for expect, what, action, resource in [
            ("allow", "InvokeModelWithResponseStream on an Anthropic model", "bedrock:InvokeModelWithResponseStream", profile),
            ("allow", "InvokeAgentRuntime on the sample's runtime", "bedrock-agentcore:InvokeAgentRuntime", runtime_arn),
            ("deny", "InvokeAgentRuntime on any other runtime", "bedrock-agentcore:InvokeAgentRuntime", other_runtime),
            ("deny", "InvokeModel on a non-Anthropic model", "bedrock:InvokeModel",
             f"arn:aws:bedrock:{REGION}::foundation-model/amazon.nova-pro-v1:0"),
            ("deny", "s3:GetObject", "s3:GetObject", "arn:aws:s3:::any-bucket/any-key"),
            ("deny", "create an agent", "bedrock:CreateAnthropicAgent", project),
            ("deny", "iam:PassRole", "iam:PassRole", session_role_arn)]:
            sim_row(iam, "session", what, expect, session_role_name, action, resource)

        banner(4, "tool runner role: connect only, nothing else")
        sim_row(iam, "tool runner", "connect to a session", "allow", run_name,
                "bedrock:CreateAnthropicSessionConnection", session_arn)
        sim_row(iam, "tool runner", "connect to a session in another project", "deny", run_name,
                "bedrock:CreateAnthropicSessionConnection",
                f"arn:aws:bedrock:{REGION}:{ACCOUNT}:project/other/anthropic-session/{sid or 'sesn_none'}")
        api_row("tool runner", "create an agent", "deny", runner.call("POST", "agents", {"name": "x", "model": ENV["MODEL"]}))
        api_row("tool runner", "list agents", "deny", runner.call("GET", "agents"))
        api_row("tool runner", "read the session's events", "deny", runner.call("GET", f"sessions/{sid}/events"))
        api_row("tool runner", "send a message to the session", "deny", runner.call(
            "POST", f"sessions/{sid}/events", {"events": []}))

        banner(5, "auditor: read agents, sessions and events; change nothing")
        api_row("auditor", "list agents", "allow", auditor.call("GET", "agents?limit=5"))
        api_row("auditor", "get the agent", "allow", auditor.call("GET", f"agents/{agent}"))
        api_row("auditor", "list the agent's versions", "allow", auditor.call("GET", f"agents/{agent}/versions"))
        api_row("auditor", "list sessions", "allow", auditor.call("GET", "sessions?limit=5"))
        api_row("auditor", "get the session", "allow", auditor.call("GET", f"sessions/{sid}"))
        api_row("auditor", "list the session's events", "allow", auditor.call("GET", f"sessions/{sid}/events?limit=5"))
        api_row("auditor", "open the session's event stream", "deny", stream_status(auditor, f"sessions/{sid}/events/stream"))
        api_row("auditor", "create an agent", "deny", auditor.call("POST", "agents", {"name": "x", "model": ENV["MODEL"]}))
        api_row("auditor", "archive the agent", "deny", auditor.call("POST", f"agents/{agent}/archive", {}))
        api_row("auditor", "send a message to the session", "deny", auditor.call(
            "POST", f"sessions/{sid}/events", {"events": []}))
        api_row("auditor", "delete the session", "deny", auditor.call("DELETE", f"sessions/{sid}"))
        api_row("auditor", "create a session attachment", "deny", auditor.call(
            "POST", f"sessions/{sid}/bedrock/attachment", {}))

        banner(6, "old action names only (bedrock:AnthropicAgents...): denied since the Nov 2026 rename")
        api_row("old names", "list agents (AnthropicAgentsListAgents)", "deny", old.call("GET", "agents?limit=5"))
        api_row("old names", "get the agent (AnthropicAgentsGetAgent)", "deny", old.call("GET", f"agents/{agent}"))
        api_row("old names", "create a session (AnthropicAgentsCreateSession)", "deny", old.call(
            "POST", "sessions", {"agent": agent, "environment_id": runtime_arn}))
        api_row("old names", "get the session (AnthropicAgentsGetSession)", "deny", old.call("GET", f"sessions/{sid}"))
        api_row("old names", "list the session's events (AnthropicAgentsListSessionEvents)", "deny", old.call(
            "GET", f"sessions/{sid}/events?limit=5"))
        sim_row(iam, "old names", "connect with only AnthropicAgentsConnectSession", "deny", old_name,
                "bedrock:CreateAnthropicSessionConnection", session_arn)
    finally:
        banner(7, "operator: delete the session, archive the agents")
        cleanup(operator, record_rows=bool(sid or agent))
    failed = [r for r in ROWS if not r[4]]
    print_matrix()
    print(f"\n{len(ROWS) - len(failed)}/{len(ROWS)} checks passed in {time.time() - T0:.0f}s")
    sys.exit(1 if failed else 0)


def cleanup(operator=None, record_rows=False):
    operator = operator or Cma(assume(ENV["OPERATOR_ROLE_NAME"]))
    st = json.load(open(STATE)) if os.path.exists(STATE) else {}
    if st.get("session2_id"):
        operator.call("DELETE", f"sessions/{st['session2_id']}")
    if st.get("session_id"):
        for _ in range(10):  # a running session can't be deleted yet
            status, body = operator.call("DELETE", f"sessions/{st['session_id']}")
            if status < 300 or status == 404:
                break
            time.sleep(3)
        if record_rows:
            api_row("operator", "delete the session", "allow", (status if status != 404 else 200, body))
        else:
            log(f"session {st['session_id']}: {status}")
    try:  # every agent with this sample's name, including ones from failed runs (the SDK fetches every page)
        leftovers = [a.id for a in operator.client.beta.agents.list(limit=100)
                     if a.name == ENV["AGENT_NAME"] and not a.archived_at]
    except anthropic.APIStatusError:
        leftovers = []
    results = [operator.call("POST", f"agents/{a}/archive", {}) for a in leftovers]
    if record_rows:
        api_row("operator", "archive the agent", "allow", results[0] if results else (200, {}))
    else:
        log(f"archived {len(results)} agent(s)")
    if os.path.exists(STATE):
        os.remove(STATE)


def print_matrix():
    print("\n| Role | Call | Expected | Result | Pass |\n|---|---|---|---|---|")
    for role, what, expect, got, ok in ROWS:
        print(f"| {role} | {what} | {expect} | {got[:60]} | {'yes' if ok else '**NO**'} |")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "cleanup":
        cleanup()
    else:
        run()
