"""A CMA agent that loads a skill from this folder and answers from it.

Starts a tool runner in Docker on this machine with agent-skills/ mounted read-only at
/mnt/workspace/skills, gives the agent that folder as a `sandbox_path` skill, and asks a question that only the
cma-build-agent skill answers. Then it checks, from the session's events, that the agent read the skill
file, and deletes the session. build.py reuses the helpers here.

    export AWS_PROFILE=<a role with the ClaudeManagedAgentsCaller policy>  AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn>  SELF_HOSTED_ROLE_ARN=<stack output SelfHostedRoleArn>
    python3 run.py

Set CMA_MODEL to use another model ID, such as eu.anthropic.claude-sonnet-5-5 in the EU Regions.
"""
import argparse
import itertools
import json
import os
import pathlib
import queue
import secrets
import subprocess
import sys
import threading
import time

import anthropic
import boto3
from anthropic import AnthropicBedrock, APIConnectionError

AGENT_NAME = "cma-examples-skills-reader"
MODEL = os.environ.get("CMA_MODEL", "us.anthropic.claude-sonnet-5-5")
SKILLS_ON_HOST = pathlib.Path(__file__).resolve().parent / "agent-skills"
SYSTEM = ("You help developers build Claude Managed Agents on Amazon Bedrock. Answer from your skills, not from "
          "memory, and name the skill file you used. Reply in English.")
# The service lists skills to the model only when the agent has bash, and the model reads SKILL.md with read.
# Write and edit are off: the skills folder is read-only and this agent only answers questions.
TOOLS = [{"type": "agent_toolset_20260401",
          "default_config": {"permission_policy": {"type": "always_allow"}},
          "configs": [{"name": "write", "enabled": False}, {"name": "edit", "enabled": False}]}]
QUESTION = ("I'm starting a self-hosted tool runner for a CMA session on Bedrock. What must I pass as "
            "workspace_directory when I ask for the activation, and what goes wrong if I leave it out?")

client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION"))
# Creates and sends are not idempotent: a retry can make a second agent or send the question twice.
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
    """What matters about a tools list: each toolset's type, permission policy, on or off, and per-tool configs.
    The live agent fills each config with a `type` that repeats its name and with the toolset's permission policy,
    so both are dropped before the comparison."""
    summary = []
    for tool in tools:
        tool = tool if isinstance(tool, dict) else tool.model_dump()
        default = tool.get("default_config") or {}
        policy = default.get("permission_policy")
        configs = [{k: v for k, v in c.items() if v is not None and not (k == "type" and v == c.get("name"))
                    and not (k == "permission_policy" and v == policy)} for c in tool.get("configs") or []]
        summary.append((tool["type"], (policy or {}).get("type"), default.get("enabled", True),
                        json.dumps(configs, sort_keys=True)))
    return summary


def matches(agent, config, role_arn):
    """True if the live agent already has these settings, so using it changes nothing."""
    skills = [(s.type, getattr(s, "path", None)) for s in (agent.skills or [])]
    return (agent.model.id == config["model"] and agent.system == config["system"]
            and tool_settings(agent.tools) == tool_settings(config["tools"])
            and skills == [(s["type"], s.get("path")) for s in config.get("skills", [])]
            and not agent.mcp_servers and not agent.multiagent and agent.execution_identity.role_arn == role_arn)


def ensure_agent(name, config):
    """Uses an agent of this example whose live settings match, or creates one. Never changes an existing agent.

    In a shared account another person may own an agent with this name. Updating it would change their agent, so
    an agent with other settings is left alone, and this run creates its own with a random suffix.
    """
    role_arn = need("SESSION_ROLE_ARN")
    taken = []
    for item in client.beta.agents.list(limit=100):
        if item.name == name or item.name.startswith(name + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if matches(agent, config, role_arn):
                say(f"reusing agent {agent.id} {agent.name} (version {agent.version}): its settings match")
                return agent
            taken.append(agent.name)
    new_name = name if name not in taken else f"{name}-{secrets.token_hex(3)}"
    if taken:
        say(f"left unchanged: {', '.join(taken)}, whose settings differ")
    agent = once.beta.agents.create(name=new_name, execution_identity={"type": "aws_role", "role_arn": role_arn},
                                    **config)
    say(f"created agent {agent.id} {agent.name}")
    return agent


def start_tool_runner(session, image, mounts, extra_args=()):
    """Starts the tool runner in Docker for one session, signed as a role that may only connect to it.

    `mounts` are (host folder, container path) pairs, mounted read-only. `extra_args` go to `docker run` as is.
    """
    activation = once.post(  # this route has no SDK method yet
        f"/v1/sessions/{session.id}/bedrock/attachment",
        body={"workspace_directory": "/mnt/workspace"},
        cast_to=object,
        options={"headers": {"anthropic-beta": "managed-agents-2026-04-01"}, "qualifiers": {"bedrock": "true"}},
    )
    scope = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Resource": session.resource_arn,
             "Action": "bedrock:CreateAnthropicSessionConnection"}]}
    creds = boto3.client("sts").assume_role(
        RoleArn=need("SELF_HOSTED_ROLE_ARN"), RoleSessionName="cma-skills-runner",
        Policy=json.dumps(scope))["Credentials"]
    env = {**os.environ, "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
           "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"], "AWS_SESSION_TOKEN": creds["SessionToken"]}
    name = f"cma-runner-{session.id[-12:].lower()}"
    volumes = [arg for host, path in mounts for arg in ("-v", f"{host}:{path}:ro")]
    # Only the mounts named here go in, read-only, and only the connection role's credentials.
    runner = subprocess.Popen(
        ["docker", "run", "-i", "--rm", "--name", name, "-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY",
         "-e", "AWS_SESSION_TOKEN", "-e", f"AWS_REGION={client.aws_region}", *volumes, *extra_args,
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
    """Yields the stream's events until it ends. Raises TimeoutError at the deadline (time.monotonic()), even while
    the stream is quiet: the service sends a keepalive every 15 s, so a read timeout never fires, and closing the
    stream from another thread doesn't wake a blocked read. So a thread reads, and this waits on its queue."""
    q = queue.Queue()

    def read():
        try:
            for event in stream:
                q.put(event)
        except Exception as error:
            q.put(error)
        q.put(None)

    threading.Thread(target=read, daemon=True).start()
    while (left := deadline - time.monotonic()) > 0:
        try:
            item = q.get(timeout=left)
        except queue.Empty:
            break
        if item is None:
            return
        if isinstance(item, Exception):
            raise item
        yield item
    raise TimeoutError("the turn's deadline passed")


def send_message(session_id, text, before):
    """Sends one user message, once. A send that gets no answer may still have stored the message, so look for it
    among the events that are not in `before` (the IDs from before this turn), and send again only if it's not
    there."""
    message = {"type": "user.message", "content": [{"type": "text", "text": text}]}
    try:
        once.beta.sessions.events.send(session_id, events=[message])
        return
    except (APIConnectionError, anthropic.InternalServerError) as error:
        say(f"the send got no answer ({type(error).__name__}); looking for the message before sending it again")
    time.sleep(2)
    for e in client.beta.sessions.events.list(session_id, types=["user.message"]):
        if e.id not in before and text_of(e) == text:
            say(f"the message is stored ({e.id}); not sending it again")
            return
    once.beta.sessions.events.send(session_id, events=[message])


def run_turn(session, text, timeout=600, on_event=None):
    """Sends one message and prints events until the turn ends. Returns the last event: the idle that ended the
    turn, or the event that ended the session. `on_event` sees each event first, for example to watch the cost.

    The stream is opened before the send. If it drops or ends before the turn does, even before its first event,
    the loop reopens it, then lists the session's events, and skips every ID it has seen. `seen` starts with the
    earlier turns' events, so a reconnect can't return an earlier turn's idle. A send failure is not a stream
    failure: send_message handles it, and an error from it ends the turn.
    """
    seen = {e.id for e in client.beta.sessions.events.list(session.id)}  # earlier turns: the turn boundary
    before, sent, reconnecting = set(seen), False, False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stream = client.beta.sessions.events.stream(session.id)  # open before sending, to miss nothing
        if not sent:
            sent = True
            try:
                send_message(session.id, text, before)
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
                if on_event:
                    on_event(event)
                if event.type == "session.status_idle" and event.stop_reason.type != "requires_action":
                    return event
                if event.type in ("session.status_terminated", "session.deleted"):
                    return event
            say("stream ended before the turn did: reopening it, then listing what was missed")
        except APIConnectionError:
            say("stream dropped: reopening it, then listing what was missed")
        finally:
            stream.close()
        reconnecting = True
        time.sleep(1)
    raise TimeoutError(f"the turn did not finish in {timeout} s")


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


def clean_up(session_id, timeout=60):
    """Deletes the session, after an interrupt if it is still running. Says what is left if that fails."""
    try:
        if client.beta.sessions.retrieve(session_id).status in ("running", "rescheduling"):
            once.beta.sessions.events.send(session_id, events=[{"type": "user.interrupt"}])
            deadline = time.time() + timeout
            while client.beta.sessions.retrieve(session_id).status in ("running", "rescheduling"):
                if time.time() > deadline:
                    raise TimeoutError(f"still running after {timeout} s")
                time.sleep(2)
        once.beta.sessions.delete(session_id)
        say(f"deleted session {session_id}")
    except Exception as error:  # report, so the person running this knows what to delete by hand
        say(f"LEFT BEHIND: session {session_id} ({error})")
        raise


def text_of(event):
    return " ".join(b.text for b in (event.content or []) if b.type == "text")


def check(results, name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f": {detail}" if detail else ""))


def skill_calls(events, skills_path, skill="cma-build-agent"):
    """Prints the agent's calls on the skill's files with their results. Returns the calls that got SKILL.md."""
    results_by_call = {e.tool_use_id: e for e in events if e.type == "user.tool_result"}
    got = []
    print(f"--- the agent's calls on {skill}/, and their results, from the session's events ---")
    for e in events:
        if e.type != "agent.tool_use" or f"{skills_path}/{skill}/" not in json.dumps(e.input):
            continue
        result = results_by_call.get(e.id)
        text = text_of(result) if result else ""
        print(json.dumps({"id": e.id, "type": e.type, "name": e.name, "input": e.input,
                          "evaluated_permission": getattr(e, "evaluated_permission", None)}))
        print(json.dumps({"type": "user.tool_result", "tool_use_id": e.id,
                          "is_error": result.is_error if result else None, "content": text[:120]}))
        if result and result.is_error:
            print(f"note  a call on the skill failed: {' '.join(text.split())[:100]}")
        elif f"name: {skill}" in text:
            got.append(f"{e.name} {e.id}")
    print()
    return got


def usage_line(session_id):
    u = client.beta.sessions.retrieve(session_id).usage
    cache_write = u.cache_creation.ephemeral_5m_input_tokens + u.cache_creation.ephemeral_1h_input_tokens
    return (f"tokens: {u.input_tokens} input, {u.output_tokens} output, {u.cache_read_input_tokens} cache read, "
            f"{cache_write} cache write; {u.active_seconds:.1f} s active")


def last_reply(events):
    replies = [e for e in events if e.type == "agent.message" and not getattr(e, "session_thread_id", None)]
    return "".join(b.text for b in replies[-1].content if b.type == "text") if replies else ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="cma-tool-runner-local", help="tool runner image")
    parser.add_argument("--skills", default=str(SKILLS_ON_HOST), help="host folder that holds the skill folders")
    parser.add_argument("--skills-path", default="/mnt/workspace/skills",
                        help="where the runner sees them; the read tool refuses paths outside /mnt/workspace")
    args = parser.parse_args()
    skills_dir = pathlib.Path(args.skills).resolve()
    if not (skills_dir / "cma-build-agent" / "SKILL.md").is_file():
        raise SystemExit(f"no cma-build-agent/SKILL.md under {skills_dir}")
    need("SELF_HOSTED_ROLE_ARN")
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, {client.aws_region}, {MODEL}, "
          f"anthropic {anthropic.__version__}, self-hosted, skills at {args.skills_path}")

    config = dict(model=MODEL, system=SYSTEM, tools=TOOLS,
                  skills=[{"type": "sandbox_path", "path": args.skills_path}])
    agent = ensure_agent(AGENT_NAME, config)
    project_arn = agent.resource_arn.rsplit("/", 2)[0]
    # The version whose settings were checked: an ID alone runs the latest version.
    session = once.beta.sessions.create(agent={"type": "agent", "id": agent.id, "version": agent.version},
                                        environment_id=f"{project_arn}/anthropic-self-hosted",
                                        title=AGENT_NAME)
    say(f"created session {session.id}")
    results = []
    try:
        runner = None
        try:
            runner = start_tool_runner(session, args.image, [(skills_dir, args.skills_path)])
            last = run_turn(session, QUESTION)
        finally:
            if runner:
                subprocess.run(["docker", "stop", runner], capture_output=True)
                say(f"stopped container {runner}")
        events = list(client.beta.sessions.events.list(session.id))
        answer = last_reply(events)
        print("\n--- answer ---\n" + answer + "\n")
        got_skill = skill_calls(events, args.skills_path)
        failure = outcome(last)
        check(results, "turn ended well (end_turn, no refusal)", failure is None, failure or "end_turn")
        check(results, "agent got the text of cma-build-agent/SKILL.md", bool(got_skill), ", ".join(got_skill))
        check(results, "answer names /mnt/workspace", "/mnt/workspace" in answer)
        print(f"\n{sum(results)}/{len(results)} checks passed. {usage_line(session.id)}")
    finally:
        clean_up(session.id)
    sys.exit(0 if results and all(results) else 1)


if __name__ == "__main__":
    main()
