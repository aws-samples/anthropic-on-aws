"""What every script here shares: the client, the limiter, the demo agent, one line per event, the turn check,
and session cleanup."""
import itertools
import json
import os
import secrets
import time

import anthropic
from anthropic import AnthropicBedrock, APIConnectionError, Timeout

from pace import Limiter

REGION = os.environ.get("AWS_REGION", "us-east-1")
client = AnthropicBedrock(aws_region=REGION)
once = client.with_options(max_retries=0)  # creates and sends are not idempotent; the limiter retries what is safe
START = time.time()

AGENT_NAME = "cma-examples-recover-a-session"
MODEL = os.environ.get("CMA_MODEL", "us.anthropic.claude-sonnet-5-5")
SYSTEM = "You are a careful assistant. Run commands exactly as asked, one tool call at a time. Reply in English."
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
TURN_TIMEOUT = 600   # seconds for the whole turn, across reconnects
STREAM_TIMEOUT = 60  # seconds without a byte before the connection counts as dead. The service sends a
                     # keepalive every 15 s, so a quiet turn never trips it: events_until holds TURN_TIMEOUT


def say(text):
    print(f"{time.strftime('%H:%M:%S')} {time.time() - START:7.1f}s  {text}", flush=True)


def header(script):
    say(f"{script}: {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, Region {REGION}, model {MODEL}, "
        f"anthropic {anthropic.__version__}")


limiter = Limiter(log=say)


def tool_settings(tools):
    """Each toolset's type, permission policy and per-tool on or off."""
    out = []
    for tool in tools or []:
        tool = tool if isinstance(tool, dict) else tool.model_dump(exclude_none=True)
        policy = ((tool.get("default_config") or {}).get("permission_policy") or {}).get("type")
        configs = sorted((c["name"], c.get("enabled", True)) for c in tool.get("configs") or [])
        out.append((tool["type"], policy, configs))
    return out


def matches(agent, role_arn):
    """True if the live agent already has this example's settings, so using it changes nothing."""
    return (agent.model.id == MODEL and agent.system == SYSTEM and tool_settings(agent.tools) == tool_settings(TOOLS)
            and not agent.mcp_servers and not agent.skills and agent.execution_identity.role_arn == role_arn)


def ensure_agent():
    """Uses an agent of this example whose live settings match, or creates one. Never changes an existing agent.

    In a shared account another person may own an agent with this name. An agent with other settings is left
    alone, and this run creates its own with a random suffix. The pattern is first-agent's (0_quickstart/first-agent).
    """
    role_arn = os.environ["SESSION_ROLE_ARN"]
    taken = []
    for item in client.beta.agents.list(limit=100):
        if item.name == AGENT_NAME or item.name.startswith(AGENT_NAME + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if matches(agent, role_arn):
                say(f"reusing agent {agent.id} {agent.name} (version {agent.version}): its settings match")
                return agent
            taken.append(agent.name)
    if taken:
        say(f"left unchanged: {', '.join(taken)}, whose settings differ")
    name = AGENT_NAME if AGENT_NAME not in taken else f"{AGENT_NAME}-{secrets.token_hex(3)}"
    agent = limiter.call(once.beta.agents.create, name=name, model=MODEL, system=SYSTEM, tools=TOOLS,
                         execution_identity={"type": "aws_role", "role_arn": role_arn})
    say(f"created agent {agent.id} {agent.name}")
    return agent


def text_of(blocks):
    return " ".join("".join(getattr(b, "text", "") for b in (blocks or [])).split())


def line(event):
    """One readable line for an event."""
    kind = event.type
    if kind == "agent.tool_use":
        detail = event.input.get("command") or event.input.get("file_path") or json.dumps(event.input)
        return f"{kind} {event.name}: {' '.join(str(detail).split())[:90]}"
    if kind in ("user.tool_result", "agent.tool_result"):
        return f"{kind}{' (error)' if getattr(event, 'is_error', False) else ''}: {text_of(event.content)[:90]}"
    if kind in ("agent.message", "user.message"):
        return f"{kind}: {text_of(event.content)[:110]}"
    if kind == "session.status_idle":
        return f"{kind} ({event.stop_reason.type})"
    if kind == "session.error":
        return f"{kind}: {event.error.message}"
    return kind


def turn_ended(event):
    """True for the event that ends a turn: an idle that isn't waiting on us, or the end of the session."""
    return ((event.type == "session.status_idle" and event.stop_reason.type != "requires_action")
            or event.type in ("session.status_terminated", "session.deleted"))


def check_turn(event):
    """Exits 1 unless the turn ended well: idle with end_turn and no refusal. The `finally` blocks still run."""
    if event is None or event.type != "session.status_idle":
        raise SystemExit(f"TURN FAILED: {'no end of turn' if event is None else event.type}")
    if event.stop_reason.type != "end_turn":
        raise SystemExit(f"TURN FAILED: the turn stopped with {event.stop_reason.type}")
    details = getattr(event, "stop_details", None)
    if details and details.type == "refusal":
        raise SystemExit("TURN FAILED: refusal")


def send_message(session_id, text):
    return limiter.call(once.beta.sessions.events.send, session_id,
                        events=[{"type": "user.message", "content": [{"type": "text", "text": text}]}])


def run_turn(session_id, text, show=True):
    """Sends one message and prints events until the turn ends. Exits 1 if it didn't end well. Returns this
    turn's events.

    The stream is opened before the send. If it drops or closes before the turn ends, even before its first
    event, the loop reopens the stream first, then lists the session's events, and skips every ID it has seen.
    `seen` starts with the events of earlier turns, so a reconnect can't return an earlier turn's idle.
    """
    import queue
    import threading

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

    seen = {e.id for e in client.beta.sessions.events.list(session_id)}  # earlier turns: the turn boundary
    events, end, sent, reconnecting = [], None, False, False
    deadline = time.time() + TURN_TIMEOUT
    while end is None and time.time() < deadline:
        stream = client.beta.sessions.events.stream(session_id, timeout=Timeout(STREAM_TIMEOUT, connect=10))
        if not sent:
            sent = True
            try:
                send_message(session_id, text)  # once: a failed send raises, because it may have arrived anyway
            except BaseException:
                stream.close()
                raise
        try:
            backlog = list(client.beta.sessions.events.list(session_id)) if reconnecting else []
            for event in itertools.chain(backlog, events_until(stream, deadline)):
                if event.id in seen:
                    continue
                seen.add(event.id)
                events.append(event)
                if show:
                    say(line(event))
                if turn_ended(event):
                    end = event
                    break
                if time.time() > deadline:
                    break
            else:
                say("--- stream closed before the turn ended; reopening it, then listing what was missed")
        except APIConnectionError as error:  # a dropped stream, or a dead one: no byte for STREAM_TIMEOUT
            say(f"--- stream dropped ({type(error).__name__}); reopening it, then listing what was missed")
        except TimeoutError:  # the deadline passed while the stream was quiet; check_turn reports it
            break
        finally:
            stream.close()
        reconnecting = True
        if end is None:
            time.sleep(1)
    check_turn(end)
    return events


def usage_line(session_id):
    u = client.beta.sessions.retrieve(session_id).usage
    return (f"{u.input_tokens} input, {u.output_tokens} output, {u.cache_read_input_tokens} cache-read tokens"
            if u else "no usage")


def delete_session(session_id, deadline=60):
    """Deletes a session this script created. A running session can't be deleted, so interrupt it first and
    wait until it stops. Prints what is left if it can't."""
    try:
        if client.beta.sessions.retrieve(session_id).status == "running":
            limiter.call(once.beta.sessions.events.send, session_id, events=[{"type": "user.interrupt"}])
            end = time.time() + deadline
            while client.beta.sessions.retrieve(session_id).status == "running" and time.time() < end:
                time.sleep(2)
        limiter.call(once.beta.sessions.delete, session_id)
        say(f"deleted session {session_id}")
    except anthropic.NotFoundError:
        say(f"session {session_id} is already gone")
    except Exception as e:  # keep cleaning up the others; say what is left
        say(f"LEFT BEHIND: session {session_id} ({type(e).__name__}: {str(e)[:120]}). Delete it by hand.")
