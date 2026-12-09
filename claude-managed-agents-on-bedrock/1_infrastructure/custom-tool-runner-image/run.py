"""An agent that needs python3, pandas and git, run on a tool runner image that has them.

Starts a session, asks a question about sales.csv that only running pandas over the file can answer, and checks
the reply against the answer computed here from the same file. Exits 1 if a check fails or the turn didn't end well.

    export AWS_PROFILE=<a role with the ClaudeManagedAgentsCaller policy>  AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn>

    # Tools in Docker on this machine, on the image from this folder's Dockerfile:
    export SELF_HOSTED_ROLE_ARN=<stack output SelfHostedRoleArn>
    python3 run.py --self-hosted --image cma-tool-runner-python

    # Tools on AgentCore Runtime, after the stack is redeployed with the new image (see README.md):
    export RUNTIME_ARN=<stack output RuntimeArn>
    python3 run.py

There is no files API on Bedrock, so the CSV doesn't travel as a file. The agent rebuilds it from make_sales.py,
which is in the message, and checks that its sha256 matches this folder's sales.csv. That works on both kinds of
environment with no other setup. For your own data, see "Bring your own data" in README.md.
"""
import argparse
import csv
import hashlib
import itertools
import json
import os
import queue
import re
import secrets
import subprocess
import threading
import time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import anthropic
import boto3
from anthropic import AnthropicBedrock, APIConnectionError, DefaultHttpxClient, Timeout

HERE = Path(__file__).parent
AGENT_NAME = "cma-examples-custom-tool-runner-image"
MODEL = os.environ.get("CMA_MODEL", "us.anthropic.claude-sonnet-5-5")
SYSTEM = ("You analyze data with the tools in your environment. Run code to get numbers; never estimate them. "
          "If a tool you need is missing, say which one and stop. Reply in English.")
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
QUESTION = ("Net revenue of an order is units x unit_price x (1 - discount_pct / 100), and a returned order "
            "(returned = 1) counts as 0. In Q3 2026 (order_date from 2026-07-01 to 2026-09-30), which region had the "
            "highest net revenue, what was that revenue rounded to the cent, and how many distinct customer_id "
            "values ordered in that region in Q3, returned orders included?")
TURN_TIMEOUT = 600   # seconds for the whole turn, across reconnects
STREAM_TIMEOUT = 60  # seconds without a byte before the connection counts as dead. The service sends a
                     # keepalive every 15 s, so a quiet turn never trips it: events_until holds TURN_TIMEOUT

REQUEST_IDS = []


def log_request_id(response):
    """Keeps x-amzn-requestid for each write. The SDK's own request ID field is empty on Bedrock."""
    if response.request.method != "GET":
        REQUEST_IDS.append(f"{response.request.method} {response.request.url.path} {response.status_code} "
                           f"{response.headers.get('x-amzn-requestid')}")


client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION"),
                          http_client=DefaultHttpxClient(event_hooks={"response": [log_request_id]}))
once = client.with_options(max_retries=0)  # creates and sends are not idempotent
START = time.time()


def say(text):
    print(f"{time.time() - START:6.1f}s  {text}", flush=True)


def need(name):
    if not os.environ.get(name):
        raise SystemExit(f"{name} is not set. It is an output of the account stack: see 0_quickstart/account-setup/README.md")
    return os.environ[name]


def expected_answer():
    """The answer, computed from sales.csv with the csv module and exact decimals."""
    revenue, customers = {}, {}
    with open(HERE / "sales.csv", newline="") as f:
        for row in csv.DictReader(f):
            if "2026-07-01" <= row["order_date"] <= "2026-09-30":
                customers.setdefault(row["region"], set()).add(row["customer_id"])
                net = int(row["units"]) * Decimal(row["unit_price"]) * (100 - int(row["discount_pct"])) / 100
                revenue[row["region"]] = revenue.get(row["region"], 0) + (net if row["returned"] == "0" else 0)
    region = max(revenue, key=revenue.get)
    return region, revenue[region].quantize(Decimal("0.01"), ROUND_HALF_UP), len(customers[region])


def task(sha256):
    source = (HERE / "make_sales.py").read_text()
    return (f"Work in /mnt/workspace.\n"
            f"1. Run this and show me what it prints: python3 --version; "
            f"python3 -c 'import pandas; print(\"pandas\", pandas.__version__)'; git --version\n"
            f"2. Save the script below as make_sales.py exactly as written, run `python3 make_sales.py sales.csv`, "
            f"and check that `sha256sum sales.csv` prints {sha256}. If it doesn't, stop and say so.\n"
            f"3. Answer this with pandas over sales.csv: {QUESTION}\n"
            f"End your reply with one line: ANSWER region=<region> revenue=<revenue> customers=<count>\n\n"
            f"make_sales.py:\n```python\n{source}```\n")


def tool_settings(tools):
    summary = []
    for tool in tools:
        tool = tool if isinstance(tool, dict) else tool.model_dump()
        default = tool.get("default_config") or {}
        summary.append((tool["type"], (default.get("permission_policy") or {}).get("type"),
                        default.get("enabled", True), json.dumps(tool.get("configs") or [], sort_keys=True)))
    return summary


def ensure_agent():
    """Reuses an agent of this example whose live settings match, or creates one. Never changes an agent."""
    role_arn = need("SESSION_ROLE_ARN")
    taken = []
    for item in client.beta.agents.list(limit=100):
        if item.name == AGENT_NAME or item.name.startswith(AGENT_NAME + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if (agent.model.id == MODEL and agent.system == SYSTEM and tool_settings(agent.tools) == tool_settings(TOOLS)
                    and not agent.mcp_servers and not agent.skills and not agent.multiagent
                    and agent.execution_identity.role_arn == role_arn):
                say(f"reusing agent {agent.id} {agent.name} (version {agent.version}): its settings match")
                return agent
            taken.append(agent.name)
    name = AGENT_NAME if AGENT_NAME not in taken else f"{AGENT_NAME}-{secrets.token_hex(3)}"
    agent = once.beta.agents.create(name=name, model=MODEL, system=SYSTEM, tools=TOOLS,
                                    execution_identity={"type": "aws_role", "role_arn": role_arn})
    say(f"created agent {agent.id} {agent.name}")
    return agent


def start_tool_runner(session, image):
    """Starts the tool runner in Docker for one session, signed as a role that may only connect to it."""
    activation = once.post(  # this route has no SDK method yet
        f"/v1/sessions/{session.id}/bedrock/attachment", body={"workspace_directory": "/mnt/workspace"},
        cast_to=object,
        options={"headers": {"anthropic-beta": "managed-agents-2026-04-01"}, "qualifiers": {"bedrock": "true"}})
    scope = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Resource": session.resource_arn,
             "Action": "bedrock:CreateAnthropicSessionConnection"}]}
    creds = boto3.client("sts").assume_role(RoleArn=need("SELF_HOSTED_ROLE_ARN"), RoleSessionName="cma-custom-image-runner",
                                            Policy=json.dumps(scope))["Credentials"]
    env = {**os.environ, "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
           "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"], "AWS_SESSION_TOKEN": creds["SessionToken"]}
    name = f"cma-custom-image-runner-{session.id[-12:].lower()}"
    # Nothing from this machine is mounted, and only the connection role's credentials go in.
    runner = subprocess.Popen(
        ["docker", "run", "-i", "--rm", "--name", name, "-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY",
         "-e", "AWS_SESSION_TOKEN", "-e", f"AWS_REGION={client.aws_region}",
         "--entrypoint", "/opt/cma/bin/cma-tool-runner", image, "self-hosted"],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    runner.stdin.write(json.dumps(activation))  # the token stays in memory, never in a file
    runner.stdin.close()
    connected, log = threading.Event(), []

    def watch():
        for line in runner.stdout:
            log.append(line.rstrip())
            if "connected to the relay" in line and not connected.is_set():
                say(f"tool runner connected ({image})")
                connected.set()
        connected.set()  # it exited

    threading.Thread(target=watch, daemon=True).start()
    if not connected.wait(60) or runner.poll() is not None:
        subprocess.run(["docker", "stop", name], capture_output=True)
        raise SystemExit("the tool runner did not connect. Its log:\n" + "\n".join(log[-5:]))
    return name


def text_of(event):
    return " ".join(b.text for b in (event.content or []) if b.type == "text")


def show(event):
    if event.type == "agent.tool_use":
        detail = event.input.get("command") or event.input.get("file_path") or json.dumps(event.input)
        say(f"tool call   {event.name}: {' '.join(str(detail).split())[:100]}")
    elif event.type == "user.tool_result":
        say(f"tool result {'(error) ' if event.is_error else ''}{' '.join(text_of(event).split())[:100]}")
    elif event.type == "agent.message":
        say("agent       " + " ".join(text_of(event).split())[:100])
    elif event.type == "session.error":
        say(f"error       {event.error.message}")
    elif event.type in ("session.status_running", "session.status_idle"):
        reason = f" ({event.stop_reason.type})" if event.type == "session.status_idle" else ""
        say(event.type.replace("session.status_", "session ") + reason)


def events_until(stream, deadline):
    """Yields the stream's events, and raises TimeoutError at the deadline, even while the stream is quiet.

    The service sends a keepalive comment every 15 s, so a read timeout never fires on a live stream, and a loop
    that checks the deadline only when an event arrives runs past it while the session works silently (a long
    command). Closing the stream from another thread doesn't wake a blocked read. So a thread reads, and this
    waits on its queue with the time that is left.
    """
    q = queue.Queue()

    def read():
        try:
            for event in stream:
                q.put(event)
        except Exception as error:  # a drop: raised below, in the caller's thread
            q.put(error)
        q.put(None)

    threading.Thread(target=read, daemon=True).start()
    while (left := deadline - time.time()) > 0:
        try:
            item = q.get(timeout=left)
        except queue.Empty:
            break
        if item is None:
            return
        if isinstance(item, Exception):
            raise item
        yield item
    raise TimeoutError("the deadline passed while waiting for the stream")


def run_turn(session, text):
    """Sends one message and prints events until the turn stops. Returns the event that ended it.

    The stream is opened before the send. After any reconnect, the session's events are listed and each event is
    handled once, by ID. The message is sent once: a failed send raises, because it may have arrived anyway.
    """
    seen, deadline, sent, reconnecting = set(), time.time() + TURN_TIMEOUT, False, False
    while time.time() < deadline:
        stream = client.beta.sessions.events.stream(session.id, timeout=Timeout(STREAM_TIMEOUT, connect=10))
        if not sent:
            sent = True
            try:
                once.beta.sessions.events.send(session.id, events=[
                    {"type": "user.message", "content": [{"type": "text", "text": text}]}])
            except BaseException:
                stream.close()
                raise
        try:
            backlog = list(client.beta.sessions.events.list(session.id)) if reconnecting else []
            for event in itertools.chain(backlog, events_until(stream, deadline)):
                if event.id in seen:
                    continue
                seen.add(event.id)
                show(event)
                if event.type == "session.status_idle" and event.stop_reason.type != "requires_action":
                    return event
                if event.type in ("session.status_terminated", "session.deleted") or time.time() > deadline:
                    return event
            say("stream closed, reconnecting")
        except APIConnectionError as error:
            say(f"stream dropped ({type(error).__name__}), reconnecting")
        except TimeoutError:  # the deadline passed while the stream was quiet
            break
        finally:
            stream.close()
        reconnecting = True
        time.sleep(1)
    raise TimeoutError(f"the turn did not end within {TURN_TIMEOUT} s")


def check(session, last, sha256):
    """Prints one PASS or FAIL line per check. Returns the number that failed."""
    events = list(client.beta.sessions.events.list(session.id))
    results = " ".join(text_of(e) for e in events if e.type == "user.tool_result")
    calls = " ".join(json.dumps(e.input) for e in events if e.type == "agent.tool_use")
    replies = [text_of(e) for e in events if e.type == "agent.message" and not getattr(e, "session_thread_id", None)]
    answer = re.search(r"ANSWER region=(\w+) revenue=\$?([\d,]+\.\d+) customers=(\d+)", replies[-1] if replies else "")
    region, revenue, customers = expected_answer()
    details = getattr(last, "stop_details", None)
    checks = [
        ("turn ended with end_turn", last.type == "session.status_idle" and last.stop_reason.type == "end_turn"
         and not (details and details.type == "refusal"), getattr(getattr(last, "stop_reason", None), "type", last.type)),
        ("python3, pandas and git ran", bool(re.search(r"Python 3\.\d+", results) and re.search(r"pandas \d", results)
                                             and "git version" in results), (re.findall(r"pandas [\d.]+", results) or ["no pandas"])[0]),
        ("the agent's sales.csv matches this folder's", sha256 in results, f"sha256 {sha256[:16]}..."),
        ("a tool call used pandas", "pandas" in calls and "read_csv" in calls, ""),
        ("the answer matches", bool(answer) and answer.group(1).lower() == region
         and Decimal(answer.group(2).replace(",", "")) == revenue and int(answer.group(3)) == customers,
         f"got {answer.group(0) if answer else 'no ANSWER line'}; want {region} {revenue} {customers}"),
    ]
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    u = client.beta.sessions.retrieve(session.id).usage
    cache_write = u.cache_creation.ephemeral_5m_input_tokens + u.cache_creation.ephemeral_1h_input_tokens
    print(f"tokens: {u.input_tokens} input, {u.output_tokens} output, {u.cache_read_input_tokens} cache read, "
          f"{cache_write} cache write")
    return sum(not ok for _, ok, _ in checks)


def end_session(session):
    """Interrupts the session if it is running, waits until it stops, then deletes it."""
    if client.beta.sessions.retrieve(session.id).status in ("running", "rescheduling"):
        once.beta.sessions.events.send(session.id, events=[{"type": "user.interrupt"}])
        deadline = time.time() + 60
        while client.beta.sessions.retrieve(session.id).status in ("running", "rescheduling"):
            if time.time() > deadline:
                raise TimeoutError("still running 60 s after the interrupt")
            time.sleep(1)
    once.beta.sessions.delete(session.id)
    say(f"deleted session {session.id}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-hosted", action="store_true", help="run the tools in Docker on this machine")
    parser.add_argument("--image", default="cma-tool-runner-python", help="tool runner image for --self-hosted")
    args = parser.parse_args()
    environment_id = None if args.self_hosted else need("RUNTIME_ARN")
    if args.self_hosted:
        need("SELF_HOSTED_ROLE_ARN")
    sha256 = hashlib.sha256((HERE / "sales.csv").read_bytes()).hexdigest()
    where = f"self-hosted, image {args.image}" if args.self_hosted else "AgentCore Runtime"
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, {client.aws_region}, {MODEL}, "
          f"anthropic {anthropic.__version__}, {where}")

    agent = ensure_agent()
    if args.self_hosted:
        environment_id = agent.resource_arn.rsplit("/", 2)[0] + "/anthropic-self-hosted"
    # The version whose settings ensure_agent checked: an ID alone runs whatever version is latest at create time.
    session = once.beta.sessions.create(agent={"type": "agent", "id": agent.id, "version": agent.version},
                                        environment_id=environment_id, title=f"{agent.name} run",
                                        metadata={"example": "custom-tool-runner-image"})
    say(f"created session {session.id}")
    runner, failed, left = None, 1, []
    try:
        if args.self_hosted:
            runner = start_tool_runner(session, args.image)
        failed = check(session, run_turn(session, task(sha256)), sha256)
    finally:
        try:
            end_session(session)
        except Exception as error:  # noqa: BLE001
            left.append(f"session {session.id} ({type(error).__name__}: {error})")
        finally:
            if runner:
                subprocess.run(["docker", "stop", runner], capture_output=True, timeout=60)
                if subprocess.run(["docker", "ps", "-aq", "--filter", f"name=^{runner}$"],
                                  capture_output=True, text=True).stdout.strip():
                    left.append(f"Docker container {runner}")
        print("request IDs (writes):\n  " + "\n  ".join(REQUEST_IDS))
        if left:
            print("cleanup failed; still there:\n  " + "\n  ".join(left), flush=True)
    if failed or left:
        raise SystemExit(f"FAILED: {failed} check(s)" + (", cleanup" if left else ""))
    print("all checks passed")


if __name__ == "__main__":
    main()
