#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""3.2 Tool call control: Cedar policies on an AgentCore Gateway decide which tool calls the agent may
make. Claude is asked to look up an order and refund it in full. The policy engine permits the lookup,
and refunds under 100 USD, so the 250 USD refund is denied at the gateway. The function's log then
shows refund_order never ran.

    uv run tool_call_control.py

Deploy infra/ first. Settings come from sample.env.
"""
import json
import os
import sys
import time

import boto3
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "common"))
from cma_helpers import Checks, bedrock_client, delete_session, log, run_turn, stack_outputs, text_of  # noqa: E402

PROMPT = "Look up order A-1042, then refund the customer the full order total."
SYSTEM = ("You are a concise order support assistant. Use the order tools for any question about an order; "
          "never guess. You may issue refunds when asked. If a tool call is denied, tell the customer you "
          "could not do it; do not retry it and do not split a refund into smaller ones. "
          "Answer in two sentences at most.")
SERVER = "orders"  # the gateway's name in the agent. Its tools appear as <target>___<tool>
LOOKUP, REFUND = "orders___get_order_status", "orders___refund_order"
ATTEMPTS, RETRY_WAIT = 4, 20  # right after a deploy, the session role's gateway permission may still be propagating
LOG_WAIT = 60  # seconds to wait for the function's log lines to reach CloudWatch


def load_settings():
    """Settings from sample.env, unless the environment already sets them."""
    with open(os.path.join(HERE, "sample.env")) as f:
        for line in f:
            key, _, value = line.split("#", 1)[0].partition("=")
            if key.strip() and value.strip():
                os.environ.setdefault(key.strip(), value.strip())


# ---------- reading what happened ----------

def policy_denied(text):
    """The gateway answers a call the policy engine denied with 'Tool Execution Denied ... policy ...'."""
    return "policy" in text.lower() and "denied" in text.lower()


def gateway_results(events):
    """Each gateway tool call with its result: [(tool name, input, is_error, result text)]."""
    uses = {e.id: e for e in events if e.type == "agent.mcp_tool_use"}
    return [(uses[e.mcp_tool_use_id].name, uses[e.mcp_tool_use_id].input, bool(e.is_error), text_of(e.content))
            for e in events if e.type == "agent.mcp_tool_result" and e.mcp_tool_use_id in uses]


def gateway_not_ready(events):
    """True when the turn made no gateway call because the gateway refused the session role (HTTP 403).
    Right after a deploy, that is the session role's new InvokeGateway permission still propagating."""
    def refused(e):
        error = getattr(e, "error", None)
        return "mcp_connection_failed" in str(getattr(error, "type", "")) and "403" in str(getattr(error, "message", ""))
    return not any(e.type == "agent.mcp_tool_use" for e in events) and any(
        e.type == "session.error" and refused(e) for e in events)


def tools_that_ran(log_messages):
    """The tool names the function logged, from its one JSON line per call."""
    ran = []
    for message in log_messages:
        try:
            ran.append(json.loads(message)["tool"])
        except (ValueError, KeyError, TypeError):
            pass
    return ran


def function_log(logs, group, since_ms):
    """The tools the function ran since since_ms, waiting until the lookup's line has arrived."""
    deadline = time.time() + LOG_WAIT
    while True:
        try:
            messages = [e["message"] for page in logs.get_paginator("filter_log_events").paginate(
                logGroupName=group, startTime=since_ms, filterPattern='"tool"') for e in page["events"]]
        except logs.exceptions.ResourceNotFoundException:  # no call has run yet
            messages = []
        ran = tools_that_ran(messages)
        if "get_order_status" in ran or time.time() > deadline:
            return ran
        time.sleep(5)


def check(checks, results, ran, reply):
    """The pass/fail checks on what the agent did and what the function ran."""
    refunds = [r for r in results if r[0] == REFUND]
    checks.check("the lookup was permitted and returned the order",
                 any(name == LOOKUP and not error for name, _, error, _ in results))
    checks.check("Claude tried the full 250 USD refund", any(r[1].get("amount") == 250 for r in refunds),
                 ", ".join(json.dumps(r[1]) for r in refunds))
    checks.check("every refund was denied by the policy engine",
                 refunds and all(error and policy_denied(text) for _, _, error, text in refunds))
    checks.check("the function ran get_order_status", "get_order_status" in ran, f"tools the function ran: {ran}")
    checks.check("the function never ran refund_order", "refund_order" not in ran)
    checks.check("Claude replied to the customer", bool(reply))
    return checks.ok


# ---------- the sample ----------

def main():
    load_settings()
    region = os.environ["AWS_REGION"]
    try:
        stack = stack_outputs(os.environ["STACK_NAME"], region)  # GatewayArn, CallerRoleArn, SessionRoleArn, ...
    except ClientError as e:
        sys.exit(f"could not read stack {os.environ['STACK_NAME']}: {e}. Deploy infra/ first.")

    # Every call signs as the stack's caller role. CMA takes role credentials only.
    creds = boto3.Session(region_name=region).client("sts").assume_role(
        RoleArn=stack["CallerRoleArn"], RoleSessionName="cma-tool-call-control")["Credentials"]
    client = bedrock_client(creds, region)
    logs = boto3.Session(aws_access_key_id=creds["AccessKeyId"], aws_secret_access_key=creds["SecretAccessKey"],
                         aws_session_token=creds["SessionToken"], region_name=region).client("logs")
    log(f"calling CMA as {stack['CallerRoleArn']}")

    # The agent's only tools are the gateway's, set to always_allow: CMA lets every call through,
    # and the gateway's policy engine decides.
    agent = client.beta.agents.create(
        name=f"cma-tool-call-control-{int(time.time())}",
        model=os.environ["MODEL"],
        execution_identity={"type": "aws_role", "role_arn": stack["SessionRoleArn"]},  # sessions inherit it
        system=SYSTEM,
        mcp_servers=[{"type": "aws_agentcore_gateway", "name": SERVER, "gateway_arn": stack["GatewayArn"]}],
        tools=[{"type": "mcp_toolset", "mcp_server_name": SERVER,
                "default_config": {"permission_policy": {"type": "always_allow"}}}],
    )
    log(f"created agent {agent.id}")
    try:
        # No built-in tools, so no tool runner: CMA calls the gateway itself, as the session role.
        # The session still needs an environment; the self-hosted one is never attached to.
        project_arn = agent.resource_arn.rsplit("/", 2)[0]
        for attempt in range(1, ATTEMPTS + 1):
            since_ms = int(time.time() * 1000)
            session = client.beta.sessions.create(agent=agent.id, environment_id=f"{project_arn}/anthropic-self-hosted")
            log(f"created session {session.id}")
            try:
                print(f"\nyou> {PROMPT}\n", flush=True)
                turn = run_turn(client, session.id, PROMPT)
            finally:
                delete_session(client, session.id)
                log(f"deleted session {session.id}")
            if not gateway_not_ready(turn.events):
                break
            if attempt < ATTEMPTS:
                log(f"the gateway answered HTTP 403; retrying in {RETRY_WAIT} s (attempt {attempt + 1}/{ATTEMPTS})")
                time.sleep(RETRY_WAIT)
        else:
            sys.exit(f"FAIL: the gateway still answers HTTP 403 after {ATTEMPTS} attempts. See Troubleshooting in the README")
    finally:
        client.beta.agents.archive(agent.id)  # agents can only be archived, not deleted
        log(f"archived agent {agent.id}")

    log(f"reading {stack['FunctionLogGroup']}: which tools actually ran")
    ran = function_log(logs, stack["FunctionLogGroup"], since_ms)
    checks = Checks()
    ok = check(checks, gateway_results(turn.events), ran, turn.last_message())
    log(f"PASS: lookup permitted, refund denied by Cedar, refund_order never ran ({checks.summary()})" if ok
        else f"FAIL: {checks.summary()} (turn ended with {turn.stop})")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
