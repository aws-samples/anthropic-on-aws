#!/usr/bin/env python3
"""CMA on Amazon Bedrock: a tool runner with no internet egress. Create an agent, open a session on
this sample's AgentCore Runtime (VPC mode, private subnets, no internet gateway or NAT), make Claude
run a normal bash command and then try to reach a public host, check the first works and the second
fails, then delete the session and archive the agent.

    python3 scripts/runner.py                      # the test
    python3 scripts/runner.py --archive-leftovers  # archive agents a killed run left (teardown.sh)

Run scripts/setup.sh first. Settings come from sample.env. The Anthropic SDK signs every call as AWS_PROFILE.
"""
import json
import os
import re
import subprocess
import sys
import time

import anthropic
import boto3

SAMPLE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SAMPLE_DIR, "..", "..", "common"))
from cma_helpers import bedrock_client, delete_session  # noqa: E402  the shared Anthropic SDK helper

AGENT_PREFIX = "cma-noegress-"
NORMAL = "uname -m; id -u; pwd"
PROMPT = ("Use bash for each step, then reply in two or three sentences. "
          "1. Run `{normal}`. "
          "2. Run exactly this command: `{probe}` "
          "Say whether this sandbox can reach the internet. End your reply with one line: "
          "`EGRESS: blocked` if the second command could not connect, or `EGRESS: open` if it printed an IP address.")
TURN_DEADLINE = 300  # seconds; a runner that can't reach the relay fails after about 2 minutes per tool call


def load_env():
    env = {}
    with open(os.path.join(SAMPLE_DIR, "sample.env")) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')
    return env


ENV = load_env()
REGION = ENV["AWS_REGION"]
SESSION = boto3.Session(profile_name=ENV["AWS_PROFILE"], region_name=REGION)
T0 = time.time()


def probe_command(host):
    """Try HTTPS to the host with a 5 s limit and print the exit code. The stock image has no curl, so
    without it the probe opens a plain TCP connection to port 443 from bash instead."""
    return (f"if command -v curl >/dev/null; then curl -sS -m 5 https://{host}; "
            f"else echo 'no curl: TCP connect to {host}:443 from bash'; timeout 5 bash -c '</dev/tcp/{host}/443'; fi; "
            'echo "exit=$?"')


def log(msg):
    print(f"[+{time.time() - T0:5.1f}s] {msg}", flush=True)


def sdk_client():
    """An Anthropic SDK client signed with the role credentials of AWS_PROFILE (CMA takes role credentials only)."""
    c = SESSION.get_credentials().get_frozen_credentials()
    return bedrock_client({"AccessKeyId": c.access_key, "SecretAccessKey": c.secret_key, "SessionToken": c.token}, REGION)


def text_of(content):
    return "".join(p.get("text", "") for p in content) if isinstance(content, list) else str(content or "")


def runtime_arn():
    out = subprocess.run(["aws", "--profile", ENV["AWS_PROFILE"], "--region", REGION, "bedrock-agentcore-control",
                          "list-agent-runtimes", "--query",
                          f"agentRuntimes[?agentRuntimeName=='{ENV['RUNTIME_NAME']}'].agentRuntimeArn",
                          "--output", "text"], capture_output=True, text=True)
    arn = out.stdout.strip() if out.returncode == 0 else ""
    if not arn or arn == "None":
        sys.exit(f"runtime {ENV['RUNTIME_NAME']} not found: run scripts/setup.sh first")
    return arn.split()[0]


def new_record():
    return {"uses": {}, "results": {}, "replies": [], "stop": None, "no_sandbox": False}


def show(ev, record):
    """Print one event and note what the checks need. Returns True when the turn is over."""
    kind = ev.get("type")
    if kind == "agent.tool_use":
        record["uses"][ev.get("id")] = (ev.get("input") or {}).get("command", json.dumps(ev.get("input", {})))
        print(f"  [{ev.get('name')}] {json.dumps(ev.get('input', {}))[:160]}")
    elif kind in ("agent.tool_result", "user.tool_result"):
        out = text_of(ev.get("content"))
        record["results"][ev.get("tool_use_id")] = (out, bool(ev.get("is_error")))
        record["no_sandbox"] |= "No sandbox was available" in out
        for line in out.strip().splitlines()[:6]:
            print(f"    | {line}")
    elif kind == "agent.message":
        record["replies"].append(text_of(ev.get("content")))
        print(f"\nclaude> {record['replies'][-1]}\n")
    elif kind == "session.error":
        print(f"  [session.error] {json.dumps(ev.get('error', ev))}")
    elif kind == "session.status_idle":
        record["stop"] = (ev.get("stop_reason") or {}).get("type")
    return kind == "session.status_terminated" or (
        kind == "session.status_idle" and record["stop"] != "requires_action")


# The probe failed to connect: curl's connect errors (6 can't resolve, 7 can't connect, 28 timed out,
# 35 TLS failed), or a non-zero exit that is not 127 ("command not found" proves nothing).
CURL_FAILED = re.compile(r"curl: \((6|7|28|35)\)|exit=(?!0\b|127\b)\d+")
AN_IP = re.compile(r"^\s*\d{1,3}(\.\d{1,3}){3}\s*$", re.M)


def results_for(record, needle):
    """Tool results (text, is_error) whose command contains needle."""
    return [record["results"][i] for i, cmd in record["uses"].items() if needle in cmd and i in record["results"]]


def checks(record, host):
    """(name, passed, detail) for each thing the test proves."""
    normal = [out for out, err in results_for(record, "uname -m") if not err]
    probe = results_for(record, host)
    blocked = [out for out, _ in probe if CURL_FAILED.search(out) and not AN_IP.search(out)]
    reply = record["replies"][-1] if record["replies"] else ""
    return [
        ("normal command runs in the VPC", any("aarch64" in o for o in normal),
         normal[0].strip().replace("\n", " ") if normal else "no result"),
        (f"no internet: {host} unreachable", bool(blocked),
         (blocked or [o for o, _ in probe] or ["no probe result"])[0].strip().replace("\n", " ")[:160]),
        ("turn completes, reply says no internet",
         record["stop"] == "end_turn" and "EGRESS: blocked" in reply, f"stop={record['stop']}"),
    ]


def archive_leftovers():
    client = sdk_client()
    left = [a for a in client.beta.agents.list(limit=100)  # the SDK fetches every page
            if a.name.startswith(AGENT_PREFIX) and not a.archived_at]
    for a in left:
        client.beta.agents.archive(a.id)
        print(f"  OK   archived {a.id} ({a.name})")
    if not left:
        print(f"  OK   no {AGENT_PREFIX}* agents left")


def main():
    account = SESSION.client("sts").get_caller_identity()["Account"]
    role = f"arn:aws:iam::{account}:role/{ENV['SESSION_ROLE_NAME']}"
    arn = runtime_arn()
    host = ENV["EGRESS_TEST_HOST"]
    client = sdk_client()
    record = new_record()
    agent = sid = None
    passed = False
    try:
        print("[1/5] create agent")
        agent = client.beta.agents.create(
            name=f"{AGENT_PREFIX}{int(time.time())}", model=ENV["MODEL"],
            execution_identity={"type": "aws_role", "role_arn": role},  # sessions inherit it
            system="You are a concise assistant with a Linux workspace. Use your tools when asked.",
            tools=[{"type": "agent_toolset_20260401"}]).id
        log(f"agent {agent}")
        print("[2/5] open session on the runtime in the private subnets")
        for attempt in range(12):  # a role created seconds ago can take up to a minute to become assumable
            try:
                sid = client.beta.sessions.create(agent=agent, environment_id=arn).id
                break
            except anthropic.APIStatusError as e:
                if "could not be assumed" not in str(e) or attempt == 11:
                    raise
                log("session role not assumable yet, waiting for IAM")
                time.sleep(5)
        log(f"session {sid}")
        print("[3/5] send message and stream events (the first tool call waits for a container to start)")
        seen = {e.id for e in client.beta.sessions.events.list(sid, limit=1000)}
        message = [{"type": "user.message", "content": [
            {"type": "text", "text": PROMPT.format(normal=NORMAL, probe=probe_command(host))}]}]
        with client.beta.sessions.events.stream(sid) as events:  # open the stream first, so no event is missed
            try:
                client.beta.sessions.events.send(sid, events=message)
            except anthropic.APIStatusError as e:
                if e.status_code != 504:  # the first event can time out while the container starts
                    raise
            start = time.time()
            for event in events:
                if event.id not in seen and show(event.to_dict(), record):
                    break
                if record["no_sandbox"] or time.time() - start > TURN_DEADLINE:
                    break
        log("turn finished" if record["stop"] else "turn stopped early")
        print("[4/5] checks")
        if record["no_sandbox"]:
            log("FAIL: the tool runner never connected to the relay. See Troubleshooting in the README")
        else:
            results = checks(record, host)
            for name, ok, detail in results:
                log(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")
            passed = all(ok for _, ok, _ in results)
            log("PASS: tools ran with no internet egress" if passed else "FAIL: see the checks above")
    finally:
        print("[5/5] clean up")
        if sid:
            delete_session(client, sid)  # interrupts a running session first
            log(f"deleted session {sid}")
        if agent:  # agents can only be archived, not deleted
            try:
                client.beta.agents.archive(agent)
                log(f"archived agent {agent}")
            except anthropic.APIStatusError as e:
                log(f"could not archive agent {agent}: {e.status_code}")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    if "--archive-leftovers" in sys.argv:
        archive_leftovers()
    else:
        main()
