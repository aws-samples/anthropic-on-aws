"""Your first Claude Managed Agents agent on Amazon Bedrock.

Uses an agent of this example whose settings already match, or creates one, and never changes an existing
agent. Starts a session, sends one task that makes the agent use bash and the file tools, prints each event as
it happens, then prints the answer and the token usage and deletes the session. Exits 1 if the turn didn't end
well (a refusal, exhausted retries, a terminated session, no end within TURN_TIMEOUT) or cleanup failed.

    export AWS_PROFILE=<a role with the ClaudeManagedAgentsCaller policy>  AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn>  RUNTIME_ARN=<stack output RuntimeArn>
    python3 first_agent.py

    # Tools on this machine, in Docker, instead of on AgentCore Runtime:
    export SELF_HOSTED_ROLE_ARN=<stack output SelfHostedRoleArn>
    python3 first_agent.py --self-hosted

Set CMA_MODEL to use another model ID, such as eu.anthropic.claude-sonnet-5-5 in the EU Regions.
"""
import argparse
import itertools
import json
import os
import queue
import secrets
import subprocess
import threading
import time

import anthropic
import boto3
from anthropic import AnthropicBedrock, APIConnectionError, Timeout

AGENT_NAME = "cma-examples-start-first-agent"
MODEL = os.environ.get("CMA_MODEL", "us.anthropic.claude-sonnet-5-5")
# Name the reply language: Sonnet 5.5 has answered short English tasks in another language through CMA.
SYSTEM = "You are a careful assistant. Use your tools to check facts before you state them. Reply in English."
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
TASK = (
    "Use bash to find this machine's OS, kernel, CPU architecture and CPU count. "
    "Write what you found to report.md as a short Markdown list, then read report.md back "
    "and reply with its contents."
)
TURN_TIMEOUT = 600   # seconds for the whole turn, across reconnects
STREAM_TIMEOUT = 60  # seconds without a byte before the connection counts as dead. The service sends a
                     # keepalive every 15 s, so a quiet turn never trips it: events_until holds TURN_TIMEOUT

client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION"))
# Creates and sends are not idempotent: a retry can make a second agent or send the task twice.
once = client.with_options(max_retries=0)
START = time.time()


def say(text):
    print(f"{time.time() - START:6.1f}s  {text}", flush=True)


def need(name):
    if not os.environ.get(name):
        raise SystemExit(f"{name} is not set. It is an output of the account stack: see 0_quickstart/account-setup/README.md, "
                         "then run 0_quickstart/check-setup/check_setup.py")
    return os.environ[name]


def tool_settings(tools):
    """What matters about a tools list: each toolset's type, permission policy, on or off, and per-tool configs."""
    summary = []
    for tool in tools:
        tool = tool if isinstance(tool, dict) else tool.model_dump()
        default = tool.get("default_config") or {}
        summary.append((tool["type"], (default.get("permission_policy") or {}).get("type"),
                        default.get("enabled", True), json.dumps(tool.get("configs") or [], sort_keys=True)))
    return summary


def matches(agent, role_arn):
    """True if the live agent already has this example's settings, so using it changes nothing."""
    return (agent.model.id == MODEL and agent.system == SYSTEM and tool_settings(agent.tools) == tool_settings(TOOLS)
            and not agent.mcp_servers and not agent.skills and not agent.multiagent
            and agent.execution_identity.role_arn == role_arn)


def ensure_agent():
    """Uses an agent of this example whose live settings match, or creates one. Never changes an existing agent.

    In a shared account another person may own an agent with this name. Updating it would change their agent, so
    an agent with other settings is left alone, and this run creates its own with a random suffix.
    """
    role_arn = need("SESSION_ROLE_ARN")
    taken = []
    for item in client.beta.agents.list(limit=100):
        if item.name == AGENT_NAME or item.name.startswith(AGENT_NAME + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if matches(agent, role_arn):
                say(f"reusing agent {agent.id} {agent.name} (version {agent.version}): its settings match")
                return agent
            taken.append(agent.name)
    name = AGENT_NAME if AGENT_NAME not in taken else f"{AGENT_NAME}-{secrets.token_hex(3)}"
    if taken:
        say(f"left unchanged: {', '.join(taken)}, whose settings differ (model, prompt, tools or role)")
    agent = once.beta.agents.create(name=name, model=MODEL, system=SYSTEM, tools=TOOLS,
                                    execution_identity={"type": "aws_role", "role_arn": role_arn})
    say(f"created agent {agent.id} {agent.name}")
    return agent


def start_tool_runner(session, image):
    """Starts the tool runner in Docker for one session, signed as a role that may only connect to it."""
    activation = once.post(  # this route has no SDK method yet
        f"/v1/sessions/{session.id}/bedrock/attachment",
        body={"workspace_directory": "/mnt/workspace"},
        cast_to=object,
        options={"headers": {"anthropic-beta": "managed-agents-2026-04-01"}, "qualifiers": {"bedrock": "true"}},
    )
    scope = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Resource": session.resource_arn,
             "Action": "bedrock:CreateAnthropicSessionConnection"}]}
    creds = boto3.client("sts").assume_role(
        RoleArn=need("SELF_HOSTED_ROLE_ARN"), RoleSessionName="cma-first-agent-runner",
        Policy=json.dumps(scope))["Credentials"]
    env = {**os.environ, "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
           "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"], "AWS_SESSION_TOKEN": creds["SessionToken"]}
    name = f"cma-runner-{session.id[-12:].lower()}"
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
                say("tool runner connected")
                connected.set()
        connected.set()  # it exited

    threading.Thread(target=watch, daemon=True).start()
    if not connected.wait(60) or runner.poll() is not None:
        subprocess.run(["docker", "stop", name], capture_output=True)
        raise SystemExit("the tool runner did not connect. Its log:\n" + "\n".join(log[-5:]))
    return name


def show(event):
    kind = event.type
    if kind == "agent.tool_use":
        detail = event.input.get("command") or event.input.get("file_path") or json.dumps(event.input)
        say(f"tool call   {event.name}: {' '.join(str(detail).split())[:100]}")
    elif kind == "user.tool_result":
        text = " ".join(b.text for b in (event.content or []) if b.type == "text")
        say(f"tool result {'(error) ' if event.is_error else ''}{' '.join(text.split())[:100]}")
    elif kind == "agent.message":
        say("agent       " + " ".join("".join(b.text for b in event.content if b.type == "text").split())[:100])
    elif kind == "span.model_request_end":
        u = event.model_usage
        say(f"model call  {u.input_tokens} in, {u.output_tokens} out, {u.cache_read_input_tokens} cache read")
    elif kind == "session.error":
        say(f"error       {event.error.message}")
    elif kind in ("session.status_running", "session.status_idle"):
        reason = f" ({event.stop_reason.type})" if kind == "session.status_idle" else ""
        say(kind.replace("session.status_", "session ") + reason)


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

    The stream is opened before the send, so no event is missed. If it drops or closes, even before its first
    event, the loop reopens it and then lists the session's events to catch up. Each event is handled once, by ID.
    The message is sent once: a failed send raises, because it may have arrived anyway.
    """
    seen = {event.id for event in client.beta.sessions.events.list(session.id)}  # events from earlier turns
    deadline, sent, reconnecting = time.time() + TURN_TIMEOUT, False, False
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
                if event.type in ("session.status_terminated", "session.deleted"):
                    return event
                if time.time() > deadline:
                    break
            else:
                say("stream closed, reconnecting")
        except APIConnectionError as error:  # a dropped stream, or a dead one: no byte for STREAM_TIMEOUT
            say(f"stream dropped ({type(error).__name__}), reconnecting")
        except TimeoutError:  # the deadline passed while the stream was quiet
            break
        finally:
            stream.close()
        reconnecting = True
        time.sleep(1)
    raise TimeoutError(f"the turn did not end within {TURN_TIMEOUT} s")


def outcome(last):
    """None if the turn ended well, otherwise what went wrong."""
    if last.type != "session.status_idle":
        return f"the session ended ({last.type})"
    if last.stop_reason.type != "end_turn":
        return f"the turn stopped with {last.stop_reason.type}"
    details = getattr(last, "stop_details", None)
    if details and details.type == "refusal":
        return f"the model refused (category {details.category})"
    return None


def report(session, last):
    """Prints the final answer and the token usage. Returns None if the turn ended well, else the failure."""
    failure = outcome(last)
    say(f"turn ended: {failure or 'end_turn'}")
    if last.type == "session.status_idle":
        replies = [e for e in client.beta.sessions.events.list(session.id, types=["agent.message"])
                   if not getattr(e, "session_thread_id", None)]
        answer = "".join(b.text for b in replies[-1].content if b.type == "text") if replies else ""
        print("\n--- final answer ---\n" + answer + "\n")
        u = client.beta.sessions.retrieve(session.id).usage
        cache_write = u.cache_creation.ephemeral_5m_input_tokens + u.cache_creation.ephemeral_1h_input_tokens
        print(f"tokens: {u.input_tokens} input, {u.output_tokens} output, {u.cache_read_input_tokens} cache read, "
              f"{cache_write} cache write; {u.active_seconds:.1f} s active")
    return failure


def end_session(session):
    """Interrupts the session if it is running, waits until it stops, then deletes it."""
    status = client.beta.sessions.retrieve(session.id).status
    if status in ("running", "rescheduling"):
        once.beta.sessions.events.send(session.id, events=[{"type": "user.interrupt"}])
        say("sent user.interrupt, waiting for the session to stop")
        deadline = time.time() + 60
        while client.beta.sessions.retrieve(session.id).status in ("running", "rescheduling"):
            if time.time() > deadline:  # a running session can't be deleted
                raise TimeoutError("still running 60 s after the interrupt")
            time.sleep(1)
    once.beta.sessions.delete(session.id)
    say(f"deleted session {session.id}")


def stop_runner(name):
    """Stops the tool runner's container. True when no container of that name is left."""
    subprocess.run(["docker", "stop", name], capture_output=True, timeout=60)
    left = subprocess.run(["docker", "ps", "-aq", "--filter", f"name=^{name}$"], capture_output=True, text=True)
    return left.returncode == 0 and not left.stdout.strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-hosted", action="store_true", help="run the tools in Docker on this machine")
    parser.add_argument("--image", default="cma-tool-runner-local", help="tool runner image for --self-hosted")
    args = parser.parse_args()
    need("SELF_HOSTED_ROLE_ARN" if args.self_hosted else "RUNTIME_ARN")
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, {client.aws_region}, {MODEL}, "
          f"anthropic {anthropic.__version__}, {'self-hosted' if args.self_hosted else 'AgentCore Runtime'}")

    agent = ensure_agent()
    if args.self_hosted:
        project_arn = agent.resource_arn.rsplit("/", 2)[0]
        environment_id = f"{project_arn}/anthropic-self-hosted"
    else:
        environment_id = need("RUNTIME_ARN")
    # Pin the version whose settings ensure_agent checked. An agent ID alone runs the latest version, which the
    # agent's owner may have changed since the check.
    session = once.beta.sessions.create(agent={"type": "agent", "id": agent.id, "version": agent.version},
                                        environment_id=environment_id, title=agent.name)
    say(f"created session {session.id}")
    runner, failure, left = None, None, []
    try:
        # The version doesn't pin the role: a role-only update makes no new version, and the session runs as the
        # agent's role at create time. So check the role it got before sending anything.
        role_arn = need("SESSION_ROLE_ARN")
        if session.execution_identity.role_arn != role_arn:
            failure = (f"the session runs as role {session.execution_identity.role_arn.rsplit('/', 1)[-1]}, not "
                       f"{role_arn.rsplit('/', 1)[-1]}: the agent's role changed after the check. Nothing was sent")
        else:
            if args.self_hosted:
                runner = start_tool_runner(session, args.image)
            failure = report(session, run_turn(session, TASK))
    finally:
        # Each cleanup step runs even if the one before it fails, and whatever is left gets printed.
        try:
            end_session(session)
        except Exception as error:  # noqa: BLE001
            left.append(f"session {session.id} ({type(error).__name__}: {error})")
        finally:
            if runner and not stop_runner(runner):
                left.append(f"Docker container {runner}")
        if left:
            print("cleanup failed; still there:\n  " + "\n  ".join(left), flush=True)
    if failure or left:
        raise SystemExit(f"FAILED: {failure or 'cleanup'}")


if __name__ == "__main__":
    main()
