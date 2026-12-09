"""Checks broker.py's rules without a model, and build.py's builder policy.

1. Starts the broker on 127.0.0.1, sends it calls it must refuse, and checks that a call around it, with the
   placeholder credentials the agent's commands get, fails at AWS.
2. Calls the broker's rules directly, with made-up IDs in its record: the routes it cut, the message cap, and
   the create limit under parallel requests. These need no AWS calls.
3. Checks builder_policy() with IAM Access Analyzer, next to a policy with the old, wrong action name.

    export AWS_PROFILE=<a role with the ClaudeManagedAgentsCaller policy>  AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn>  RUNTIME_ARN=<stack output RuntimeArn>
    python3 check_broker.py

The broker signs with your own credentials in part 1, and every call there is either refused by it or a read.
Part 3 needs access-analyzer:ValidatePolicy.
"""
import concurrent.futures
import importlib
import json
import os
import pathlib
import socket
import subprocess
import sys
import types

import boto3
from anthropic import AnthropicBedrock, APIStatusError

HERE = pathlib.Path(__file__).resolve().parent
PREFIX = "cma-examples-skills-check-"
HAIKU, SONNET = "us.anthropic.claude-haiku-5-5", "us.anthropic.claude-sonnet-5-5"
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
failures = []


def result(name, ok, detail):
    failures.append(not ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")


def live(role, runtime):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    broker = subprocess.Popen([sys.executable, "-u", str(HERE / "broker.py")], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              env={**os.environ, "BROKER_PREFIX": PREFIX, "BROKER_PORT": str(port),
                                   "BROKER_MODELS": HAIKU, "BROKER_MAX_CREATES": "0"})  # even a valid create fails
    print(broker.stdout.readline().rstrip())  # its "listening on 127.0.0.1:<port>" line
    placeholder = {"aws_access_key": "PLACEHOLDER-THE-BROKER-SIGNS", "aws_secret_key": "PLACEHOLDER",
                   "aws_region": "us-east-1"}
    via_broker = AnthropicBedrock(base_url=f"http://127.0.0.1:{port}/anthropic", **placeholder).with_options(
        max_retries=0)
    direct = AnthropicBedrock(**placeholder).with_options(max_retries=0)
    # A real agent for the read, and an ID that exists nowhere for the writes: if the broker let a write through,
    # it would fail at AWS instead of changing someone's agent.
    someone_elses = next(iter(AnthropicBedrock(aws_region="us-east-1").beta.agents.list(limit=1))).id
    nowhere = "agent_011CheckBrokerNoSuchAgent00"
    identity = {"type": "aws_role", "role_arn": role}

    def agent(**change):
        return lambda: via_broker.beta.agents.create(**{"name": PREFIX + "x", "model": HAIKU, "tools": TOOLS,
                                                       "execution_identity": identity, **change})

    tries = [
        ("create an agent outside the prefix", 403, agent(name="outside-the-prefix")),
        ("create an agent with the prefix but another role", 403, agent(execution_identity={
            "type": "aws_role", "role_arn": role.replace("session-role", "other-role")})),
        ("create an agent with a model not in BROKER_MODELS", 403, agent(model=SONNET)),
        ("create an agent with an MCP toolset", 403, agent(tools=TOOLS + [
            {"type": "mcp_toolset", "mcp_server_name": "gw",
             "default_config": {"permission_policy": {"type": "always_allow"}}}])),
        ("create an agent with skills", 403, agent(skills=[{"type": "sandbox_path", "path": "/mnt/workspace/x"}])),
        ("create a valid agent past the create limit (0 here)", 403, agent()),
        ("read an agent the broker didn't create", 403, lambda: via_broker.beta.agents.retrieve(someone_elses)),
        ("archive an agent the broker didn't create", 403, lambda: via_broker.beta.agents.archive(nowhere)),
        ("start a session on an agent the broker didn't create", 403, lambda: via_broker.beta.sessions.create(
            agent=nowhere, environment_id=runtime)),
        ("start a session with agent overrides (MCP servers, skills)", 403, lambda: via_broker.beta.sessions.create(
            agent={"type": "agent", "id": nowhere, "mcp_servers": [{"type": "url", "name": "gw", "url": "x"}],
                   "skills": [{"type": "s3_mount", "s3_uri": "s3://example/skills"}]}, environment_id=runtime)),
        ("start a session with a field outside the allowlist", 403, lambda: via_broker.beta.sessions.create(
            agent=nowhere, environment_id=runtime, extra_body={"resources": []})),
        ("list agents: allowed, cut to the broker's own", 200, lambda: via_broker.beta.agents.list(limit=20).data),
        ("skip the broker, with the placeholder credentials", 401, lambda: direct.beta.agents.list(limit=1).data),
    ]
    for name, want, call in tries:
        try:
            got, detail = 200, f"{len(call())} item(s)"
        except APIStatusError as error:
            got, detail = error.status_code, " ".join(str(error.message).split())[:110]
        result(name, got == want, f"{got} (want {want}) {detail}")
    broker.terminate()
    broker.wait(5)
    print("--- the broker's log ---")
    print(broker.stdout.read().rstrip())


def rules(role, runtime):
    """broker.check() with made-up IDs in its record. No request leaves this process."""
    os.environ.update(BROKER_PREFIX=PREFIX, BROKER_MODELS=HAIKU, BROKER_MAX_CREATES="3", BROKER_MAX_MESSAGES="2")
    sys.path.insert(0, str(HERE))
    b = importlib.import_module("broker")
    a, s = "agent_011CheckMadeAgent000000000", "sesn_011CheckMadeSession00000000"
    b.made["agents"].add(a)
    b.made["sessions"].add(s)
    message = {"type": "user.message", "content": [{"type": "text", "text": "hi"}]}

    def ask(method, path, body=None):
        with b.lock:
            return b.check(method, path, body or {})[0]

    for name, method, path, body in [
        ("update an agent it created (route cut)", "POST", f"/v1/agents/{a}", {"version": 1, "name": "renamed"}),
        ("list an agent's versions (route cut)", "GET", f"/v1/agents/{a}/versions", None),
        ("read a session's threads (route cut)", "GET", f"/v1/sessions/{s}/threads", None),
        ("archive a session (route cut; delete it instead)", "POST", f"/v1/sessions/{s}/archive", None),
        ("update a session (method cut)", "POST", f"/v1/sessions/{s}", {"title": "x"}),
        ("send an event type outside the allowlist", "POST", f"/v1/sessions/{s}/events",
         {"events": [{"type": "user.define_outcome"}]}),
        ("start a session as agent_with_overrides", "POST", "/v1/sessions",
         {"agent": {"type": "agent_with_overrides", "id": a, "system": "x"}, "environment_id": runtime}),
        ("start a session on another environment", "POST", "/v1/sessions", {"agent": a, "environment_id": "x"}),
    ]:
        reason = ask(method, path, body)
        result(f"refuse: {name}", reason is not None, reason)
    sent = [ask("POST", f"/v1/sessions/{s}/events", {"events": [message]}) for _ in range(3)]
    result("2 messages per session, then refused", sent[:2] == [None, None] and sent[2] is not None, sent)
    result("an interrupt still goes through after the cap", ask(
        "POST", f"/v1/sessions/{s}/events", {"events": [{"type": "user.interrupt"}]}) is None, "allowed")

    # The create limit with 3 slots, 1 used by the agent above. 10 parallel creates, none answered yet: the slot
    # is taken under the lock before the call goes out, so 2 get one and 8 are refused. A create that AWS answers
    # with an error frees its slot; one that got no answer keeps it, since it may have happened.
    valid = {"name": PREFIX + "x", "model": HAIKU, "tools": TOOLS,
             "execution_identity": {"type": "aws_role", "role_arn": role}}
    with concurrent.futures.ThreadPoolExecutor(10) as pool:
        got = list(pool.map(lambda _: locked(b, "POST", "/v1/agents", valid), range(10)))
    allowed = [slot for reason, slot in got if reason is None]
    result("10 parallel creates with 2 slots left: 2 reserved, 8 refused", len(allowed) == 2,
           f"reserved {b.reserved['agents']}, refused {sum(r is not None for r, _ in got)}")
    handler = types.SimpleNamespace(command="POST")
    b.Broker.record_or_filter(handler, "/v1/agents", b"{}", 500, "agents")  # AWS answered with an error
    result("a create that failed at AWS frees its slot", ask("POST", "/v1/agents", valid) is None,
           f"reserved {b.reserved['agents']} after the free and one more create")
    agent_ref = {"agent": {"type": "agent", "id": a, "version": 1}, "environment_id": runtime}
    result("start a session as {type: agent, id, version}: allowed", ask("POST", "/v1/sessions", agent_ref) is None,
           "allowed")


def locked(b, method, path, body):
    with b.lock:
        return b.check(method, path, body)


def policy():
    """Access Analyzer knows the CMA actions, so it flags a wrong action name; the IAM simulator doesn't."""
    sys.path.insert(0, str(HERE))
    from build import builder_policy  # noqa: E402 (imports run.py, which makes a client and calls nothing)
    account = "111122223333"
    doc = builder_policy(account, "us-east-1", f"arn:aws:bedrock-agentcore:us-east-1:{account}:runtime/example",
                         f"arn:aws:iam::{account}:role/ExampleSessionRole")
    old = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "bedrock:ListAnthropicSessionThreads",
           "Resource": f"arn:aws:bedrock:us-east-1:{account}:project/default/anthropic-session/*"}]}
    aa = boto3.client("accessanalyzer", region_name="us-east-1")
    for name, document, want_clean in [("builder_policy()", doc, True), ("the old action name", old, False)]:
        found = aa.validate_policy(policyDocument=json.dumps(document), policyType="IDENTITY_POLICY")["findings"]
        lines = [f"{f['findingType']} {f['issueCode']}" for f in found]
        result(f"Access Analyzer on {name}: {'no findings' if want_clean else 'flagged'}",
               (not lines) == want_clean, "; ".join(lines) or "no findings")
    print(json.dumps(doc["Statement"][1]))  # the model grant the old policy lacked


def main():
    role, runtime = os.environ["SESSION_ROLE_ARN"], os.environ["RUNTIME_ARN"]
    print("--- 1. the broker, live, on 127.0.0.1 ---")
    live(role, runtime)
    print("\n--- 2. the broker's rules, with made-up IDs ---")
    rules(role, runtime)
    print("\n--- 3. the builder policy ---")
    policy()
    print(f"\n{failures.count(False)}/{len(failures)} checks passed")
    sys.exit(1 if any(failures) else 0)


if __name__ == "__main__":
    main()
