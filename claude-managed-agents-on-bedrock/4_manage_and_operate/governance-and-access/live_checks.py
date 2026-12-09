"""Live checks that need no IAM change: real 403s under a session policy, and what the service accepts by default.

    export AWS_PROFILE=<a role that can assume the stack's self-hosted tool runner role> AWS_REGION=us-east-1
    python3 live_checks.py --stack cma-examples-account             # 403 wording, nothing created
    python3 live_checks.py --stack cma-examples-account --overrides  # also 1 agent (reused) and 3 sessions

403 wording: it assumes the stack's SelfHostedRoleArn (its own policy allows only CreateAnthropicSessionConnection)
with a session policy, and calls ListAnthropicAgents. A session policy can only narrow a role, so each call is
refused, and the 403 shows how the service words an implicit deny and an explicit deny.

--overrides, as the current caller: reuses agent cma-examples-governance-pin-test if its live settings match, without
changing it. Otherwise it creates one and makes two versions (every built-in tool on, then bash off), and never
touches an agent with other settings. Then it starts three sessions with no events (no model calls):
one pinned to the bash-on version, one that overrides tools, one that overrides the model. It prints what each
session's copy of the agent holds and deletes the sessions in `finally`. The agent stays for the next run.
This shows what the app policy's Deny statements are for, and what they can't stop (the pinned version).
Set CMA_RESOURCE_LOG=<file> to append each created resource ID as it is created.
"""
import argparse
import json
import os
import secrets
import sys
import time

import anthropic
import boto3
from anthropic import AnthropicBedrock

REGION = os.environ.get("AWS_REGION", "us-east-1")
HERE = os.path.dirname(os.path.abspath(__file__))
TOOLSET = "agent_toolset_20260401"


def say(msg):
    print(msg, flush=True)


def record(kind, rid, note=""):
    path = os.environ.get("CMA_RESOURCE_LOG")
    if path:
        with open(path, "a") as f:
            f.write(f"| {time.strftime('%Y-%m-%d %H:%M:%S %Z')} | {kind} | {rid} | {REGION} | {note} |\n")


def request_id(response):
    return response.headers.get("x-amzn-requestid") or response.headers.get("request-id")


def as_role(role_arn, session_policy, name):
    """A client that calls CMA as role_arn, narrowed by session_policy."""
    packed = json.dumps(json.loads(session_policy), separators=(",", ":"))
    c = boto3.client("sts", region_name=REGION).assume_role(
        RoleArn=role_arn, RoleSessionName=name, Policy=packed, DurationSeconds=900)["Credentials"]
    return AnthropicBedrock(aws_region=REGION, aws_access_key=c["AccessKeyId"], aws_secret_key=c["SecretAccessKey"],
                            aws_session_token=c["SessionToken"], max_retries=0)


def try_list(client):
    try:
        client.beta.agents.list(limit=1).data
        return {"status": 200}
    except anthropic.APIStatusError as e:
        body = e.response.text
        return {"status": e.status_code, "request_id": request_id(e.response), "body": body[:600]}


def fill(text, account):
    return text.replace("111122223333", account).replace(":us-east-1:", f":{REGION}:")


def wording(stack, account):
    role = stack["SelfHostedRoleArn"]
    explicit = json.dumps({"Version": "2012-10-17", "Statement": [
        {"Sid": "AllCma", "Effect": "Allow", "Action": "bedrock:*Anthropic*", "Resource": "*"},
        {"Sid": "NoListing", "Effect": "Deny", "Action": "bedrock:ListAnthropicAgents", "Resource": "*"}]})
    cases = [
        ("L1", "session policy observer.json allows the list; the role's own policy doesn't (implicit deny)",
         fill(open(os.path.join(HERE, "policies", "observer.json")).read(), account)),
        ("L2", "session policy allows bedrock:*Anthropic* and has an explicit Deny on ListAnthropicAgents", explicit),
        ("L3", "session policy approver.json allows no list, and neither does the role (implicit deny in both)",
         fill(open(os.path.join(HERE, "policies", "approver.json")).read(), account)),
    ]
    out = []
    for label, what, policy in cases:
        r = try_list(as_role(role, policy, f"cma-examples-governance-{label.lower()}"))
        say(f"{label} live  {what}\n      ListAnthropicAgents -> {r['status']} (request {r.get('request_id')})\n"
            f"      {r.get('body', '')}")
        out.append({"label": label, "what": what, **r})
    return out


def tools_view(agent_copy):
    """Which built-in tools a session's copy of its agent has on."""
    for t in agent_copy.tools or []:
        if t.type == TOOLSET:
            off = {c.name for c in (t.configs or []) if c.enabled is False}
            return f"toolset on, bash {'off' if 'bash' in off else 'on'}"
    return "no built-in toolset" if not agent_copy.tools else f"{len(agent_copy.tools)} tools, no built-in toolset"


AGENT_NAME = "cma-examples-governance-pin-test"
MODEL = "us.anthropic.claude-sonnet-5-5"
SYSTEM = "Example agent for the governance example. Reply in English. It is never sent a message."
POLICY = {"permission_policy": {"type": "always_ask"}}
BASH_ON = [{"type": TOOLSET, "default_config": POLICY}]
BASH_OFF = [{"type": TOOLSET, "default_config": POLICY, "configs": [{"name": "bash", "enabled": False}]}]


def tool_settings(tools):
    """Each toolset's type, permission policy and per-tool on or off: what matters for this check."""
    out = []
    for tool in tools or []:
        tool = tool if isinstance(tool, dict) else tool.model_dump(exclude_none=True)
        policy = ((tool.get("default_config") or {}).get("permission_policy") or {}).get("type")
        configs = sorted((c["name"], c.get("enabled", True)) for c in tool.get("configs") or [])
        out.append((tool["type"], policy, configs))
    return out


def matches(agent, role_arn):
    """True if the live agent is this example's agent after a finished run: bash off, nothing else set."""
    return (agent.model.id == MODEL and agent.system == SYSTEM and tool_settings(agent.tools) == tool_settings(BASH_OFF)
            and not agent.mcp_servers and not agent.skills and agent.execution_identity.role_arn == role_arn
            and (agent.metadata or {}).get("bash_on_version", "").isdigit())


def ensure_agent(c, once, role):
    """Reuses this example's agent if its live settings match, without changing it. Otherwise creates one (with a
    random suffix if another agent has the name) and makes its two versions: bash on, then bash off. The bash-on
    version number is kept in the agent's metadata. An agent with other settings is left alone."""
    taken = []
    for item in c.beta.agents.list(limit=100):
        if item.name == AGENT_NAME or item.name.startswith(AGENT_NAME + "-"):
            agent = c.beta.agents.retrieve(item.id)   # list items carry no settings
            if matches(agent, role):
                say(f"L4 live  reusing {agent.id} {agent.name} v{agent.version}: its settings match, nothing changed")
                return agent, int(agent.metadata["bash_on_version"])
            taken.append(agent.name)
    if taken:
        say(f"L4 live  left unchanged: {', '.join(taken)}, whose settings differ")
    name = AGENT_NAME if AGENT_NAME not in taken else f"{AGENT_NAME}-{secrets.token_hex(3)}"
    raw = once.beta.agents.with_raw_response.create(
        name=name, model=MODEL, system=SYSTEM, tools=BASH_ON, execution_identity={"type": "aws_role", "role_arn": role})
    agent = raw.parse()
    record("CMA agent", agent.id, name)
    say(f"L4 live  created {agent.id} {name} v{agent.version}: {tools_view(agent)} (request {request_id(raw.http_response)})")
    pinned = agent.version
    raw = once.beta.agents.with_raw_response.update(agent.id, version=agent.version, tools=BASH_OFF,
                                                    metadata={"bash_on_version": str(pinned)})
    agent = raw.parse()
    say(f"L4 live  updated {agent.id} to v{agent.version}: {tools_view(agent)} (request {request_id(raw.http_response)})")
    return agent, pinned


def overrides(stack):
    c = AnthropicBedrock(aws_region=REGION)          # reads keep the SDK's retries
    once = c.with_options(max_retries=0)            # creates and updates are not idempotent: no retries
    role, runtime = stack["SessionRoleArn"], stack["RuntimeArn"]
    agent, pinned = ensure_agent(c, once, role)
    out = {"agent": agent.id, "pinned_version": pinned, "latest_version": agent.version, "sessions": []}
    cases = [
        (f"pinned to v{pinned}, no override field", {"type": "agent", "id": agent.id, "version": pinned}),
        ("latest, tools override (bash back on)", {"type": "agent_with_overrides", "id": agent.id, "tools": BASH_ON}),
        ("latest, model override (Haiku 5.5)", {"type": "agent_with_overrides", "id": agent.id,
                                                "model": "us.anthropic.claude-haiku-5-5"}),
    ]
    made = []
    try:
        for what, ref in cases:
            raw = once.beta.sessions.with_raw_response.create(agent=ref, environment_id=runtime,
                                                              title=f"{AGENT_NAME} {what}")
            s = raw.parse()
            made.append(s.id)
            record("CMA session", s.id, f"{AGENT_NAME} {what}")
            line = (f"session {s.id} ({what}): accepted (request {request_id(raw.http_response)}); its copy: "
                    f"version {s.agent.version}, model {s.agent.model.id}, {tools_view(s.agent)}")
            say(f"L4 live  {line}")
            out["sessions"].append({"what": what, "id": s.id, "version": s.agent.version,
                                    "model": s.agent.model.id, "tools": tools_view(s.agent)})
    finally:
        # The sessions have no events, so none is running. The agent stays, to be reused by the next run.
        for sid in made:
            c.beta.sessions.delete(sid)
            say(f"L4 live  deleted {sid}")
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--stack", required=True, help="the account stack (outputs SelfHostedRoleArn, SessionRoleArn, RuntimeArn)")
    p.add_argument("--overrides", action="store_true", help="also use 1 agent (reused by name) and 3 sessions")
    p.add_argument("--json", help="write the results to this file")
    args = p.parse_args()
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    st = boto3.client("cloudformation", region_name=REGION).describe_stacks(StackName=args.stack)["Stacks"][0]
    stack = {o["OutputKey"]: o["OutputValue"] for o in st.get("Outputs", [])}
    say(f"live_checks.py {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, Region {REGION}, "
        f"model {MODEL}, anthropic {anthropic.__version__}")
    result = {"wording": wording(stack, account)}
    if args.overrides:
        result["overrides"] = overrides(stack)
    refused = sum(r["status"] == 403 for r in result["wording"])
    say(f"summary: {refused} of {len(result['wording'])} narrowed calls refused with 403, "
        + (f"{len(result['overrides']['sessions'])} sessions accepted and deleted, " if args.overrides else "")
        + "0 model calls, 0 tokens")
    if args.json:
        with open(args.json, "w") as f:
            json.dump(result, f, indent=2)
        say(f"wrote {args.json}")
    return 0 if refused == len(result["wording"]) else 1


if __name__ == "__main__":
    sys.exit(main())
