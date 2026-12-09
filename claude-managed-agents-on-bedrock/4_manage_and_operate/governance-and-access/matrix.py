"""Check the governance policies with the IAM policy simulator. Read-only: it changes nothing in IAM.

    export AWS_PROFILE=<a role with iam:SimulateCustomPolicy> AWS_REGION=us-east-1
    python3 matrix.py                                  # the six policies in policies/
    python3 matrix.py --stack cma-examples-account     # use the stack's runtime and session role ARNs
    python3 matrix.py --stack cma-examples-account --contrast --probes --json matrix.json
    python3 matrix.py --no-validate                    # skip Access Analyzer (no access-analyzer:ValidatePolicy)

Each row is one API call that a person or app makes. CMA authorizes a call on several resources at once: a
session create is checked on the new session's ARN, its agent, its runtime, each memory store and, for a model
override, the inference profile. So a row lists every check the Security page says the service makes, and the
call is allowed only if every check is. The policies use 111122223333 and placeholder IDs; this script puts in
the caller's account (and, with --stack, the real runtime and session role) before it simulates.

Exit code 1 if a row's simulated result differs from its expected result, if a policy or row names an action
that isn't in the documented list (the simulator accepts any name, see --probes), or if Access Analyzer reports
an error or warning for one of the six policies. Access Analyzer runs unless you pass --no-validate: it is the
check that knows which CMA action names and condition keys exist. Rows the simulator can't decide are printed as
"not run" with its answer; they don't fail the run.
"""
import argparse
import fnmatch
import json
import os
import re
import sys
import time

import boto3
from botocore.config import Config

HERE = os.path.dirname(os.path.abspath(__file__))
REGION = os.environ.get("AWS_REGION", "us-east-1")
ROLES = ["builder", "app", "observer", "approver", "auditor", "session-role"]
OVERRIDE_KEYS = ["Model", "System", "Skills", "Tools", "McpServers"]

# Every CMA action named in the Amazon Bedrock Security page ("Actions and resources"). The simulator
# evaluates any string as an action, so a misspelled or retired name (such as the earlier bedrock:AnthropicAgents*
# names) would be simulated as if it were real. matrix.py refuses names outside this list.
DOCUMENTED = set("""
CreateAnthropicAgent UpdateAnthropicAgent GetAnthropicAgent ListAnthropicAgents ListAnthropicAgentVersions
ArchiveAnthropicAgent CreateAnthropicSession UpdateAnthropicSession GetAnthropicSession ListAnthropicSessions
DeleteAnthropicSession ArchiveAnthropicSession GetAnthropicSessionEvents SendAnthropicSessionEvents
GetAnthropicSessionEventsWithResponseStream GetAnthropicSessionThreads GetAnthropicSessionThread
ArchiveAnthropicSessionThread GetAnthropicSessionThreadEvents GetAnthropicSessionThreadEventsWithResponseStream
CreateAnthropicMemoryStore ListAnthropicMemoryStores GetAnthropicMemoryStore UpdateAnthropicMemoryStore
ArchiveAnthropicMemoryStore DeleteAnthropicMemoryStore GetAnthropicMemories GetAnthropicMemory
GetAnthropicMemoryVersions GetAnthropicMemoryVersion CreateAnthropicMemory UpdateAnthropicMemory
DeleteAnthropicMemory RedactAnthropicMemoryVersion CreateAnthropicSessionAttachment
CreateAnthropicSessionConnection PutAnthropicEncryptionConfiguration GetAnthropicEncryptionConfiguration
""".split())
OTHER_ACTIONS = {"bedrock:TagResource", "bedrock:UntagResource", "bedrock:ListTagsForResource",
                 "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:ListSessions",
                 "bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:StopRuntimeSession", "iam:PassRole"}


# ---------------------------------------------------------------- placeholders and ARNs

class Arns:
    def __init__(self, account, runtime_arn=None, role_arn=None, agent_id=None):
        self.account = account
        b = f"arn:aws:bedrock:{REGION}:{account}"
        ac = f"arn:aws:bedrock-agentcore:{REGION}:{account}"
        self.agent_id = agent_id or "agent_011CZkZAtmR3yMPDzynEDxu7"
        self.P = f"{b}:project/default"
        self.P2 = f"{b}:project/p0a1b2c3d4e5"                        # another project
        self.AGENT = f"{self.P}/anthropic-agent/{self.agent_id}"
        self.AGENT2 = f"{self.P}/anthropic-agent/agent_011OtherAgentInTheProject0"
        self.AGENT_P2 = f"{self.P2}/anthropic-agent/agent_011AgentInOtherProject0000"
        self.SESSION = f"{self.P}/anthropic-session/sesn_011ExampleSession000000000"
        self.SESSION_P2 = f"{self.P2}/anthropic-session/sesn_011SessionInOtherProject000"
        self.STORE = f"{self.P}/anthropic-memory-store/memstore_011ExampleStore00000"
        self.ENC = f"{self.P}/anthropic-encryption-configuration/default"
        self.RUNTIME = runtime_arn or f"{ac}:runtime/cma_tool_runner-a1b2c3d4e5"
        self.RUNTIME2 = f"{ac}:runtime/other_tool_runner-z9y8x7w6v5"
        self.GATEWAY = f"{ac}:gateway/example-gateway-abc123"
        self.SONNET = f"{b}:inference-profile/us.anthropic.claude-sonnet-5-5"
        self.HAIKU = f"{b}:inference-profile/us.anthropic.claude-haiku-5-5"
        self.OPUS = f"{b}:inference-profile/global.anthropic.claude-opus-5-5"
        self.FM_SONNET_W2 = "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5-5"
        self.FM_OPUS = f"arn:aws:bedrock:{REGION}::foundation-model/anthropic.claude-opus-5-5"
        self.ROLE = role_arn or f"arn:aws:iam::{account}:role/ClaudeManagedAgentsSessionRole"
        self.ROLE2 = f"arn:aws:iam::{account}:role/SomeOtherRole"

    def fill(self, text):
        """Puts this account's values into a policy written with 111122223333 and placeholder IDs."""
        text = text.replace("runtime/cma_tool_runner-a1b2c3d4e5", self.RUNTIME.split(":", 5)[5])
        text = text.replace("arn:aws:iam::111122223333:role/ClaudeManagedAgentsSessionRole", self.ROLE)
        text = text.replace("agent_011CZkZAtmR3yMPDzynEDxu7", self.agent_id)
        return text.replace("111122223333", self.account).replace(":us-east-1:", f":{REGION}:")

    def short(self, arn):
        """An ARN without its partition, Region and account, for the table."""
        return re.sub(r"^arn:aws:[a-z-]+:[a-z0-9-]*:\d*:", "", arn).replace("project/default/", "")


# ---------------------------------------------------------------- calls and the checks they make

def ov(*on):
    """The five override keys, as the service sends them: true for each field the request sets."""
    return {f"bedrock:AnthropicAgentsOverride{k}": k in on for k in OVERRIDE_KEYS}


def ov_update(*on):
    # A session update sends Tools and McpServers, and Skills always false. It can't change model or system.
    return {f"bedrock:AnthropicAgentsOverride{k}": k in on for k in ["Skills", "Tools", "McpServers"]}


def passrole(associated):
    return {"iam:PassedToService": "bedrock.amazonaws.com", "iam:AssociatedResourceArn": associated}


def create_session(a, agent=None, runtime=None, project=None, overrides=(), stores=(), model=None,
                   gateways=(), role=None):
    project = project or a.P
    checks = [("bedrock:CreateAnthropicSession", f"{project}/anthropic-session/*", {}),
              ("bedrock:CreateAnthropicSession", agent or a.AGENT, ov(*overrides)),
              ("bedrock:CreateAnthropicSession", runtime or a.RUNTIME, {})]
    checks += [("bedrock:CreateAnthropicSession", s, {"bedrock:AnthropicMemoryStoreAccess": acc}) for s, acc in stores]
    if model:
        checks.append(("bedrock:CreateAnthropicSession", model, {}))
    checks += [("bedrock:CreateAnthropicSession", g, {}) for g in gateways]
    if role:
        checks.append(("iam:PassRole", role, passrole(f"{project}/anthropic-session/*")))
    return checks


def create_agent(a, model=None, role=None, project=None, tags=False):
    project = project or a.P
    new = f"{project}/anthropic-agent/*"
    checks = [("bedrock:CreateAnthropicAgent", new, {}),
              ("bedrock:CreateAnthropicAgent", model or a.SONNET, {}),
              ("iam:PassRole", role or a.ROLE, passrole(new))]
    if tags:
        checks.append(("bedrock:TagResource", new, {}))
    return checks


def on(action, arn, ctx=None):
    return [(action, arn, ctx or {})]


def tagged(value):
    return {} if value is None else {"aws:ResourceTag/needs-approval": value}


def model_turn(a, profile=None, fm=None, project=None, stream=False):
    act = "bedrock:InvokeModelWithResponseStream" if stream else "bedrock:InvokeModel"
    return [(act, profile or a.SONNET, {}), (act, fm or a.FM_SONNET_W2, {}), (act, project or a.P, {})]


def rows(a):
    """(policy, call, expected, checks). Expected comes from the policy's intent and the Security page."""
    A, D = "allow", "deny"
    s = a.SESSION
    return [
        # builder: manages agents in one project, passes one session role to agents, can't run sessions
        ("builder", "list agents in the project", A, on("bedrock:ListAnthropicAgents", a.P)),
        ("builder", "create an agent on Sonnet 5.5 with the session role", A, create_agent(a)),
        ("builder", "create an agent on Haiku 5.5", A, create_agent(a, model=a.HAIKU)),
        ("builder", "create an agent on a model not in its list", D, create_agent(a, model=a.OPUS)),
        ("builder", "create an agent that runs as another role", D, create_agent(a, role=a.ROLE2)),
        ("builder", "create an agent in another project", D, create_agent(a, project=a.P2)),
        ("builder", "create an agent with tags (needs TagResource)", D, create_agent(a, tags=True)),
        ("builder", "update an agent and move it to Haiku 5.5", A,
         on("bedrock:UpdateAnthropicAgent", a.AGENT) + on("bedrock:UpdateAnthropicAgent", a.HAIKU)),
        ("builder", "read an agent's versions", A, on("bedrock:ListAnthropicAgentVersions", a.AGENT)),
        ("builder", "archive an agent", A, on("bedrock:ArchiveAnthropicAgent", a.AGENT)),
        ("builder", "pass the session role to a session", D, on("iam:PassRole", a.ROLE, passrole(f"{a.P}/anthropic-session/*"))),
        ("builder", "start a session", D, create_session(a)),
        ("builder", "send events to a session", D, on("bedrock:SendAnthropicSessionEvents", s)),

        # app: starts sessions of one agent on one runtime, no overrides, no role of its own
        ("app", "start a session of its agent, no overrides", A, create_session(a)),
        ("app", "start a session pinned to an older version (no override field)", A, create_session(a)),
        ("app", "override model", D, create_session(a, overrides=["Model"], model=a.SONNET)),
        ("app", "override system", D, create_session(a, overrides=["System"])),
        ("app", "override tools (also tools: [] or null)", D, create_session(a, overrides=["Tools"])),
        ("app", "override skills", D, create_session(a, overrides=["Skills"])),
        ("app", "override mcp_servers", D, create_session(a, overrides=["McpServers"], gateways=[a.GATEWAY])),
        ("app", "start a session of another agent", D, create_session(a, agent=a.AGENT2)),
        ("app", "start a session on another runtime", D, create_session(a, runtime=a.RUNTIME2)),
        ("app", "start a session in another project", D, create_session(a, agent=a.AGENT_P2, project=a.P2)),
        ("app", "attach a memory store read_only", A, create_session(a, stores=[(a.STORE, "ReadOnly")])),
        ("app", "attach a memory store read_write", D, create_session(a, stores=[(a.STORE, "ReadWrite")])),
        ("app", "name its own session role (needs PassRole)", D, create_session(a, role=a.ROLE)),
        ("app", "change a session's tools", D,
         on("bedrock:UpdateAnthropicSession", s) + on("bedrock:UpdateAnthropicSession", a.AGENT, ov_update("Tools"))),
        ("app", "start a session tagged needs-approval=true", A, create_session(a) + on(
            "bedrock:TagResource", f"{a.P}/anthropic-session/*",
            {"aws:RequestTag/needs-approval": "true", "aws:TagKeys": ["needs-approval"]})),
        ("app", "send a user.message", A, on("bedrock:SendAnthropicSessionEvents", s)),
        ("app", "stream a session's events", A, on("bedrock:GetAnthropicSessionEventsWithResponseStream", s)),
        ("app", "delete a session", A, on("bedrock:DeleteAnthropicSession", s)),
        ("app", "list every session in the project", D, on("bedrock:ListAnthropicSessions", a.P)),
        ("app", "create or update an agent", D, on("bedrock:UpdateAnthropicAgent", a.AGENT)),

        # observer: reads and streams, never sends
        ("observer", "list agents", A, on("bedrock:ListAnthropicAgents", a.P)),
        ("observer", "list sessions", A, on("bedrock:ListAnthropicSessions", a.P)),
        ("observer", "read an agent", A, on("bedrock:GetAnthropicAgent", a.AGENT)),
        ("observer", "read a session (includes its system prompt and tools)", A, on("bedrock:GetAnthropicSession", s)),
        ("observer", "read events", A, on("bedrock:GetAnthropicSessionEvents", s)),
        ("observer", "stream events", A, on("bedrock:GetAnthropicSessionEventsWithResponseStream", s)),
        ("observer", "read a subagent thread's events", A, on("bedrock:GetAnthropicSessionThreadEvents", s)),
        ("observer", "send any event", D, on("bedrock:SendAnthropicSessionEvents", s)),
        ("observer", "start a session", D, create_session(a)),
        ("observer", "delete a session", D, on("bedrock:DeleteAnthropicSession", s)),
        ("observer", "read memories", D, on("bedrock:GetAnthropicMemories", a.STORE)),
        ("observer", "list sessions in another project", D, on("bedrock:ListAnthropicSessions", a.P2)),

        # approver: answers sessions tagged needs-approval=true
        ("approver", "send an event to a session tagged needs-approval=true", A,
         on("bedrock:SendAnthropicSessionEvents", s, tagged("true"))),
        ("approver", "send a user.message to that session (same action)", A,
         on("bedrock:SendAnthropicSessionEvents", s, tagged("true"))),
        ("approver", "stream that session's events", A,
         on("bedrock:GetAnthropicSessionEventsWithResponseStream", s, tagged("true"))),
        ("approver", "send to a session tagged needs-approval=false", D,
         on("bedrock:SendAnthropicSessionEvents", s, tagged("false"))),
        ("approver", "send to an untagged session", D, on("bedrock:SendAnthropicSessionEvents", s, tagged(None))),
        ("approver", "remove the tag from a session", D, on("bedrock:UntagResource", s, tagged("true"))),
        ("approver", "tag another session needs-approval=true", D, on("bedrock:TagResource", s, {**tagged("false"), "aws:RequestTag/needs-approval": "true"})),
        ("approver", "list sessions to find work", D, on("bedrock:ListAnthropicSessions", a.P)),
        ("approver", "start a session", D, create_session(a)),

        # auditor: every CMA read, by name
        ("auditor", "list agents in any project", A, on("bedrock:ListAnthropicAgents", a.P2)),
        ("auditor", "list sessions", A, on("bedrock:ListAnthropicSessions", a.P)),
        ("auditor", "list memory stores", A, on("bedrock:ListAnthropicMemoryStores", a.P)),
        ("auditor", "read an agent's versions", A, on("bedrock:ListAnthropicAgentVersions", a.AGENT)),
        ("auditor", "read a session's events", A, on("bedrock:GetAnthropicSessionEvents", s)),
        ("auditor", "read a thread's events", A, on("bedrock:GetAnthropicSessionThreadEvents", s)),
        ("auditor", "read memories and their versions", A,
         on("bedrock:GetAnthropicMemories", a.STORE) + on("bedrock:GetAnthropicMemoryVersions", a.STORE)),
        ("auditor", "read the encryption configuration", A, on("bedrock:GetAnthropicEncryptionConfiguration", a.ENC)),
        ("auditor", "read a session's tags", A, on("bedrock:ListTagsForResource", s)),
        ("auditor", "redact a memory version (a write)", D, on("bedrock:RedactAnthropicMemoryVersion", a.STORE)),
        ("auditor", "send events", D, on("bedrock:SendAnthropicSessionEvents", s)),
        ("auditor", "delete a session", D, on("bedrock:DeleteAnthropicSession", s)),
        ("auditor", "change the encryption configuration", D, on("bedrock:PutAnthropicEncryptionConfiguration", a.ENC)),

        # session-role: what a session's turns and tools can call
        ("session-role", "a turn on Sonnet 5.5, routed to us-west-2", A, model_turn(a)),
        ("session-role", "a streamed turn on Haiku 5.5", A,
         model_turn(a, profile=a.HAIKU, fm=a.FM_SONNET_W2.replace("sonnet", "haiku"), stream=True)),
        ("session-role", "a turn on a model not in its list", D, model_turn(a, profile=a.OPUS, fm=a.FM_OPUS)),
        ("session-role", "a turn in another project", D, model_turn(a, project=a.P2)),
        ("session-role", "a tool call on its runtime", A,
         on("bedrock-agentcore:InvokeAgentRuntime", a.RUNTIME)
         + on("bedrock-agentcore:InvokeAgentRuntime", a.RUNTIME + "/runtime-endpoint/DEFAULT")),
        ("session-role", "a tool call on another runtime", D, on("bedrock-agentcore:InvokeAgentRuntime", a.RUNTIME2)),
        ("session-role", "call the CMA API itself", D, create_session(a)),
    ]


def contrast_rows(a):
    A, D = "allow", "deny"
    s = a.SESSION
    return [
        ("stock caller", "start a session that overrides tools", A, create_session(a, overrides=["Tools"])),
        ("stock caller", "start a session in another project", A, create_session(a, agent=a.AGENT_P2, project=a.P2)),
        ("stock caller", "create an agent on any Anthropic profile", A, create_agent(a, model=a.OPUS)),
        ("stock caller", "create an agent with tags (needs TagResource)", D, create_agent(a, tags=True)),
        ("stock caller", "open a self-hosted tool runner connection", D, on("bedrock:CreateAnthropicSessionConnection", s)),
        ("ReadOnlyAccess", "list agents", D, on("bedrock:ListAnthropicAgents", a.P)),
        ("ReadOnlyAccess", "read a session", D, on("bedrock:GetAnthropicSession", s)),
        ("ReadOnlyAccess", "bedrock:ListSessions (Bedrock Agents, not CMA)", A, on("bedrock:ListSessions", "*")),
    ]


# ---------------------------------------------------------------- simulator

class Simulator:
    def __init__(self):
        self.iam = boto3.client("iam", region_name=REGION, config=Config(retries={"mode": "adaptive", "max_attempts": 10}))
        self.cache = {}
        self.calls = 0

    def check(self, doc, action, resource, ctx):
        key = (doc, action, resource, json.dumps(ctx, sort_keys=True))
        if key not in self.cache:
            entries = [{"ContextKeyName": k,
                        "ContextKeyValues": v if isinstance(v, list) else [str(v).lower() if isinstance(v, bool) else v],
                        "ContextKeyType": "stringList" if isinstance(v, list) else "boolean" if isinstance(v, bool)
                        else "string"} for k, v in ctx.items()]
            r = self.iam.simulate_custom_policy(PolicyInputList=[doc], ActionNames=[action],
                                                ResourceArns=[resource], ContextEntries=entries)
            self.calls += 1
            res = r["EvaluationResults"][0]
            self.cache[key] = {"decision": res["EvalDecision"],
                               "statements": [sid_at(doc, m["StartPosition"]["Line"], m["StartPosition"]["Column"]) for m in res.get("MatchedStatements", [])],
                               "missing": res.get("MissingContextValues", [])}
        return self.cache[key]

    def can_evaluate(self, action, resource):
        """Whether the simulator decides this action on this ARN at all. It must allow it under Allow * and refuse
        it under Deny *. For actions in its catalog, such as bedrock:TagResource, it also matches the ARN against
        the action's catalogued resource types, and CMA's ARNs aren't among them: every statement then misses."""
        allow = json.dumps({"Version": "2012-10-17", "Statement": [
            {"Sid": "AllowAll", "Effect": "Allow", "Action": action, "Resource": "*"}]}, indent=2)
        deny = json.dumps({"Version": "2012-10-17", "Statement": [
            {"Sid": "DenyAll", "Effect": "Deny", "Action": action, "Resource": "*"},
            {"Sid": "AllowAll", "Effect": "Allow", "Action": action, "Resource": "*"}]}, indent=2)
        da, dd = self.check(allow, action, resource, {})["decision"], self.check(deny, action, resource, {})["decision"]
        return da == "allowed" and dd == "explicitDeny", f"Allow {action} on * gives {da}, Deny on * gives {dd}"


def sid_at(doc, line, column):
    """The Sid of the statement the simulator points at (its start line and column in the document)."""
    lines = doc.splitlines(True)
    start = doc.index("{", sum(len(x) for x in lines[:line - 1]) + max(column - 1, 0))
    depth = 0
    for i, ch in enumerate(doc[start:], start):
        depth += {"{": 1, "}": -1}.get(ch, 0)
        if depth == 0:
            return json.loads(doc[start:i + 1]).get("Sid") or f"statement at {line}:{column}"
    return f"statement at {line}:{column}"


def relevant_missing(doc, action, resource, missing):
    """The missing context keys of the statements that apply to this action and ARN. The simulator lists every key
    the policy names that the request didn't supply, also keys of statements that can't apply to it."""
    keys = set()
    for st in json.loads(doc)["Statement"]:
        acts = st.get("Action", [])
        res = st.get("Resource", [])
        acts, res = ([acts] if isinstance(acts, str) else acts), ([res] if isinstance(res, str) else res)
        if any(fnmatch.fnmatchcase(action.lower(), x.lower()) for x in acts) and \
                any(fnmatch.fnmatchcase(resource, x) for x in res):
            keys |= {k for cond in st.get("Condition", {}).values() for k in cond}
    return [m for m in missing if m in keys]


def evaluate(sim, a, doc, row):
    policy, call, expect, checks = row
    results = [(c, sim.check(doc, *c)) for c in checks]
    missing = sorted({m for c, r in results for m in relevant_missing(doc, c[0], c[1], r["missing"])})
    out = {"policy": policy, "call": call, "expected": expect, "missing_context": missing,
           "checks": [{"action": c[0], "resource": c[1], "context": c[2], **r} for c, r in results]}
    blind = [(c, why) for c in checks for ok, why in [sim.can_evaluate(c[0], c[1])] if not ok]
    if blind:
        (action, res, _), why = blind[0]
        return {**out, "simulated": "-", "ok": None, "label": "not run",
                "why": f"simulator can't decide {action.split(':')[1]} on {a.short(res)}: {why}"}
    denied = [(c, r) for c, r in results if r["decision"] != "allowed"]
    got = "deny" if denied else "allow"
    if denied:
        # Show an explicit deny first: it is the one that would hold even if another policy allowed the call.
        (action, res, _), r = sorted(denied, key=lambda x: x[1]["decision"] != "explicitDeny")[0]
        why = f"{r['decision']}: {action.split(':')[1]} on {a.short(res)}"
        why += f" ({', '.join(r['statements'])})" if r["statements"] else " (no statement allows it)"
    else:
        why = "allowed by " + ", ".join(sorted({sid for _, r in results for sid in r["statements"]}))
    return {**out, "simulated": got, "ok": got == expect, "why": why, "label": "simulated"}


# ---------------------------------------------------------------- lint, probes, Access Analyzer

def actions_in(doc):
    for st in json.loads(doc)["Statement"]:
        acts = st.get("Action", [])
        yield from ([acts] if isinstance(acts, str) else acts)


def lint(docs, all_rows):
    problems = []
    named = {(name, act) for name, doc in docs.items() for act in actions_in(doc)}
    named |= {(r[0], c[0]) for r in all_rows for c in r[3]}
    for where, act in sorted(named):
        service, _, name = act.partition(":")
        if "Anthropic" in name and name not in DOCUMENTED:
            problems.append(f"{where}: {act} is not a documented CMA action"
                            + (" (an earlier preview name)" if name.startswith("AnthropicAgents") else ""))
        elif "Anthropic" not in name and act not in OTHER_ACTIONS:
            problems.append(f"{where}: {act} is not an action this example expects")
        if "*" in name:
            problems.append(f"{where}: {act} is a wildcard; name the actions")
    return problems


def probes(sim, a, docs):
    """What the simulator answers where it can't know the service. Printed as the simulator returns it."""
    open_policy = json.dumps({"Version": "2012-10-17", "Statement": [
        {"Sid": "AllCmaActions", "Effect": "Allow", "Action": "bedrock:*Anthropic*", "Resource": "*"}]}, indent=2)
    out = []
    r = sim.check(open_policy, "bedrock:ApproveAnthropicToolUse", a.SESSION, {})
    out.append(("an action that doesn't exist (bedrock:ApproveAnthropicToolUse) under bedrock:*Anthropic*", r))
    r = sim.check(docs["app"], "bedrock:CreateAnthropicSession", a.AGENT, {})
    out.append(("app.json, session create on the agent with no override keys supplied", r))
    r = sim.check(docs["approver"], "bedrock:SendAnthropicSessionEvents", a.SESSION, {})
    out.append(("approver.json, send with no aws:ResourceTag/needs-approval supplied", r))
    keys = sim.iam.get_context_keys_for_custom_policy(PolicyInputList=[docs["app"]])["ContextKeyNames"]
    out.append(("GetContextKeysForCustomPolicy on app.json", {"ContextKeyNames": keys}))
    return out


def validate(docs, a):
    """Access Analyzer's policy check. Unlike the simulator, it knows which CMA actions and condition keys exist.
    A control policy with a made-up action and a made-up key shows that it would flag them."""
    aa = boto3.client("accessanalyzer", region_name=REGION)
    control = json.dumps({"Version": "2012-10-17", "Statement": [
        {"Sid": "Control", "Effect": "Deny", "Action": ["bedrock:ApproveAnthropicToolUse", "bedrock:CreateAnthropicSession"],
         "Resource": f"{a.P}/anthropic-session/*",
         "Condition": {"Bool": {"bedrock:AnthropicAgentsOverrideColour": "true"}}}]})
    out = {}
    for name, doc in {"control (made-up action and key)": control, **docs}.items():
        try:
            found = aa.validate_policy(policyDocument=doc, policyType="IDENTITY_POLICY")["findings"]
            out[name] = [f"{f['findingType']} {f['issueCode']}: {f['findingDetails'][:160]}" for f in found]
        except Exception as e:
            out[name] = [f"not run: {type(e).__name__}: {str(e)[:160]}"]
    return out


# ---------------------------------------------------------------- main

def stack_outputs(name):
    st = boto3.client("cloudformation", region_name=REGION).describe_stacks(StackName=name)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in st.get("Outputs", [])}


def live_policy(iam, arn):
    v = iam.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"]
    doc = iam.get_policy_version(PolicyArn=arn, VersionId=v)["PolicyVersion"]["Document"]
    # ReadOnlyAccess is over 100,000 characters; compact JSON keeps it under the simulator's input limit.
    return json.dumps(doc, indent=None if len(json.dumps(doc)) > 60000 else 2), v


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--stack", help="read RuntimeArn, SessionRoleArn and CallerPolicyArn from this stack's outputs")
    p.add_argument("--agent-id", help="the app's agent (default: the placeholder in policies/app.json)")
    p.add_argument("--contrast", action="store_true", help="also simulate the stock caller policy and ReadOnlyAccess")
    p.add_argument("--probes", action="store_true", help="print what the simulator answers where it can't know")
    p.add_argument("--no-validate", action="store_true",
                   help="skip Access Analyzer ValidatePolicy (by default it checks every action name and condition key)")
    p.add_argument("--json", help="write every row and check to this file")
    args = p.parse_args()

    print(f"matrix.py {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, Region {REGION}, boto3 {boto3.__version__}, "
          "no model calls")
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    outs = stack_outputs(args.stack) if args.stack else {}
    a = Arns(account, outs.get("RuntimeArn") or os.environ.get("RUNTIME_ARN"),
             outs.get("SessionRoleArn") or os.environ.get("SESSION_ROLE_ARN"), args.agent_id)
    docs = {r: a.fill(open(os.path.join(HERE, "policies", f"{r}.json")).read()) for r in ROLES}
    all_rows = rows(a)
    sim = Simulator()

    if args.contrast:
        caller_arn = outs.get("CallerPolicyArn") or f"arn:aws:iam::{account}:policy/ClaudeManagedAgentsCaller"
        docs["stock caller"], cv = live_policy(sim.iam, caller_arn)
        docs["ReadOnlyAccess"], rv = live_policy(sim.iam, "arn:aws:iam::aws:policy/ReadOnlyAccess")
        print(f"contrast: ClaudeManagedAgentsCaller {cv}, ReadOnlyAccess {rv} (read now from IAM)")
        all_rows += contrast_rows(a)

    problems = lint({k: v for k, v in docs.items() if k in ROLES}, all_rows)
    for msg in problems:
        print(f"LINT {msg}")

    results = [evaluate(sim, a, docs[r[0]], r) for r in all_rows]
    width = max(len(r["call"]) for r in results)
    print(f"\n{'policy':14} {'call':{width}}  expected  simulated  label      decided by")
    last = None
    for r in results:
        if r["policy"] != last and last is not None:
            print()
        last = r["policy"]
        mark = "   <-- MISMATCH" if r["ok"] is False else ""
        print(f"{r['policy']:14} {r['call']:{width}}  {r['expected']:9} {r['simulated']:10} {r['label']:10} {r['why']}{mark}")
        if r["missing_context"]:
            print(f"{'':14} {'':{width}}  {'':9} {'':10} {'':10} simulator: missing context {', '.join(r['missing_context'])}")
    bad = [r for r in results if r["ok"] is False]
    blind = [r for r in results if r["ok"] is None]
    print(f"\n{len(results)} rows: {len(results) - len(blind)} simulated, {len(blind)} not run (the simulator can't "
          f"decide them), {len(bad)} mismatches, {len(problems)} lint problems. {sim.calls} simulator calls.")

    extra = {}
    if args.probes:
        print("\nprobes: what the simulator answers where it can't know the service")
        extra["probes"] = []
        for what, r in probes(sim, a, docs):
            print(f"  {what}\n    -> {json.dumps(r)}")
            extra["probes"].append({"what": what, "result": r})
    if not args.no_validate:
        print("\nAccess Analyzer ValidatePolicy (IDENTITY_POLICY)")
        extra["validate"] = validate({k: v for k, v in docs.items() if k in ROLES}, a)
        for name, found in extra["validate"].items():
            print(f"  {name}: {len(found)} findings")
            for f in found:
                print(f"    {f}")
    if args.json:
        with open(args.json, "w") as f:
            json.dump({"rows": results, **extra}, f, indent=2)
        print(f"\nwrote {args.json}")
    errors = [f for name, found in extra.get("validate", {}).items() if not name.startswith("control")
              for f in found if not f.startswith("SUGGESTION")]
    return 1 if bad or problems or errors else 0


if __name__ == "__main__":
    sys.exit(main())
