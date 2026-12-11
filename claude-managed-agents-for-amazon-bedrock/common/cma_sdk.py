"""Shared helpers for Claude Managed Agents (CMA) on Amazon Bedrock, built on the Anthropic Python SDK.

The SDK does the API work. `anthropic.AnthropicBedrock` sends the Managed Agents calls
(`client.beta.agents`, `client.beta.sessions`, `client.beta.memory_stores`) to
https://bedrock.<region>.amazonaws.com/anthropic and signs each one with SigV4, service `bedrock`.

This file adds only what the SDK doesn't have:
- `bedrock_client`: a client signed with a role's temporary credentials (CMA takes role credentials only).
- `ensure_agent`: reuse an agent while its configuration stays the same.
- `attachment`: the activation for a self-hosted tool runner, a Bedrock-only route with no SDK method.
- `run_turn`: send one message, answer custom tools and approvals, and return when the turn is over.
- `delete_session`, and `show`, `text_of`, `Checks` for printing and testing.

Needs `anthropic>=2.18` and `boto3`.
"""
import hashlib
import itertools
import json
import time

import anthropic
import boto3

BETA = "managed-agents-2026-04-01"


def log(message):
    print(f"* {message}", flush=True)


def stack_outputs(stack_name, region):
    cfn = boto3.Session(region_name=region).client("cloudformation")
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


# ---------- the client ----------

def bedrock_client(credentials, region):
    """An Anthropic SDK client for CMA on Bedrock, signed with these temporary role credentials
    (the `Credentials` of an STS assume_role answer)."""
    # The SDK retries 408, 409, 429, 5xx and dropped connections by itself. CMA creates are not
    # idempotent, so a retried create whose first answer was lost can make a second agent or session.
    return anthropic.AnthropicBedrock(
        aws_region=region,
        aws_access_key=credentials["AccessKeyId"],
        aws_secret_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
    )


def ensure_agent(client, name, **config):
    """An agent with this configuration. The configuration is hashed into the name, so a rerun reuses
    the agent, and a changed model, prompt or tool list makes a new one."""
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:8]
    full = f"{name} {digest}"
    for agent in client.beta.agents.list(limit=100):  # the SDK fetches every page
        if agent.name == full and not agent.archived_at:
            log(f"reusing agent {full}: {agent.id}")
            return agent
    agent = client.beta.agents.create(name=full, **config)
    log(f"created agent {full}: {agent.id}")
    return agent


def attachment(client, session_id, workspace_directory):
    """The activation a self-hosted tool runner needs to join this session, with its one-time
    attachment_token. `POST /sessions/{id}/bedrock/attachment` has no SDK method, so this calls it with
    the client's generic post(). The `bedrock` qualifier is what the SDK's own CMA methods set: it sends
    the request to the CMA endpoint, with the version and beta as headers."""
    return client.post(
        f"/v1/sessions/{session_id}/bedrock/attachment",
        body={"workspace_directory": workspace_directory},
        cast_to=object,  # the activation as a plain dict
        options={"headers": {"anthropic-beta": BETA}, "qualifiers": {"bedrock": "true"}},
    )


def delete_session(client, session_id):
    """Delete a session. A running session can't be deleted, so interrupt it and try again."""
    for _ in range(10):
        try:
            client.beta.sessions.delete(session_id)
            return
        except anthropic.NotFoundError:
            return
        except anthropic.APIStatusError:
            try:
                client.beta.sessions.events.send(session_id, events=[{"type": "user.interrupt"}])
            except anthropic.APIStatusError:
                pass
            time.sleep(3)


# ---------- one turn ----------

class Turn:
    """What a turn did: every event it produced, and how it ended."""

    def __init__(self):
        self.events = []
        self.stop = None

    @property
    def ok(self):
        return self.stop == "end_turn"

    def of_type(self, kind):
        return [e for e in self.events if e.type == kind]

    def last_message(self):
        messages = [e for e in self.of_type("agent.message") if not getattr(e, "session_thread_id", None)]
        return text_of(messages[-1].content) if messages else ""


def run_turn(client, session_id, content, on_custom_tool=None, on_confirm=None, timeout=900, quiet=False):
    """Send one user message and follow the turn until the agent finishes it.

    content is a string or a list of content blocks. on_custom_tool(event) returns the result text,
    or raises an exception whose message becomes an error result. on_confirm(event) returns True to
    allow a tool call, or a string to deny it with that message. A call with no handler ends the turn
    with user.interrupt. Returns a Turn.
    """
    turn = Turn()
    seen = {e.id for e in client.beta.sessions.events.list(session_id, limit=1000)}  # earlier turns' events
    by_id, answered = {}, set()
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    pending = [{"type": "user.message", "content": blocks}]
    deadline = time.time() + timeout
    reconnecting = False

    while time.time() < deadline:
        try:
            # Open the stream first, then send, so the stream sees every event of the turn.
            with client.beta.sessions.events.stream(session_id) as stream:
                _send(client, session_id, pending)
                pending = []
                # After a dropped stream, list what arrived while none was open, then follow the stream.
                backlog = client.beta.sessions.events.list(session_id, limit=1000) if reconnecting else []
                for event in itertools.chain(backlog, stream):
                    if event.id in seen:
                        continue
                    seen.add(event.id)
                    by_id[event.id] = event
                    turn.events.append(event)
                    if not quiet:
                        print(f"  {show(event)}", flush=True)
                    outcome = _settle(event, by_id, answered, on_custom_tool, on_confirm)
                    if outcome == "done":
                        turn.stop = _stop_type(turn)
                        return turn
                    if outcome:
                        _send(client, session_id, outcome)
                    if time.time() > deadline:
                        break
        except anthropic.APIConnectionError as error:  # includes timeouts
            log(f"stream dropped ({error}); reconnecting")
            reconnecting = True
    log(f"the turn did not finish in {timeout}s")
    turn.stop = "timeout"
    return turn


def _send(client, session_id, events):
    """Send events. Tool confirmations go one per request; the API refuses more."""
    confirmations = [e for e in events if e["type"] == "user.tool_confirmation"]
    others = [e for e in events if e["type"] != "user.tool_confirmation"]
    if others:
        client.beta.sessions.events.send(session_id, events=others)
    for event in confirmations:
        client.beta.sessions.events.send(session_id, events=[event])


def _settle(event, by_id, answered, on_custom_tool, on_confirm):
    """None to keep reading, "done" when the turn is over, or a list of events to send."""
    if getattr(event, "session_thread_id", None):  # a called agent's thread; the turn follows the main one
        return None
    if event.type == "session.status_terminated":
        return "done"
    if event.type != "session.status_idle":
        return None
    if event.stop_reason.type != "requires_action":
        return "done"  # end_turn, or retries_exhausted
    return _answers(event.stop_reason.event_ids, by_id, answered, on_custom_tool, on_confirm) or None


def _answers(event_ids, by_id, answered, on_custom_tool, on_confirm):
    """The events that answer the calls a requires_action idle waits on."""
    replies = []
    for event_id in event_ids:
        event = by_id.get(event_id)
        if event is None or event_id in answered:
            continue
        # A coordinator also goes idle with requires_action while a called agent's built-in tool runs,
        # naming a call that needs no answer. The turn goes on by itself.
        if getattr(event, "evaluated_permission", None) == "allow":
            continue
        answered.add(event_id)
        if event.type == "agent.custom_tool_use" and on_custom_tool:
            try:
                result, is_error = on_custom_tool(event), False
            except Exception as failure:
                result, is_error = str(failure), True
            text = result if isinstance(result, str) else json.dumps(result)
            replies.append({"type": "user.custom_tool_result", "custom_tool_use_id": event_id, "is_error": is_error,
                            "content": [{"type": "text", "text": text}]})
        elif event.type in ("agent.tool_use", "agent.mcp_tool_use") and on_confirm:
            verdict = on_confirm(event)
            reply = {"type": "user.tool_confirmation", "tool_use_id": event_id,
                     "result": "allow" if verdict is True else "deny"}
            if verdict is not True:
                reply["deny_message"] = verdict
            replies.append(reply)
        else:
            log(f"no handler for {event.type} {getattr(event, 'name', '')}; interrupting")
            return [{"type": "user.interrupt"}]
    return replies


def _stop_type(turn):
    for event in reversed(turn.events):
        if getattr(event, "session_thread_id", None):
            continue
        if event.type == "session.status_idle":
            return event.stop_reason.type
        if event.type in ("session.status_terminated", "session.error"):
            return event.type
    return None


# ---------- printing and checks ----------

def text_of(content):
    """The text of an event's content: a string, a content block, or a list of them."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(text_of(part) for part in content)
    if isinstance(content, dict):
        return content.get("text") or json.dumps(content)
    return getattr(content, "text", None) or json.dumps(content.to_dict())  # an SDK content block


def show(event):
    """One line for an event, for the log of a turn."""
    kind = event.type
    thread_id = getattr(event, "session_thread_id", None)
    thread = f"[{thread_id[-6:]}] " if thread_id else ""
    if kind in ("agent.tool_use", "agent.mcp_tool_use", "agent.custom_tool_use"):
        detail = event.input.get("command") if isinstance(event.input, dict) else None
        detail = detail or json.dumps(event.input)
        return f"{thread}{kind} {event.name}: {' '.join(str(detail).split())[:400]}"
    if kind.endswith("tool_result"):
        error = " (error)" if getattr(event, "is_error", False) else ""
        return f"{thread}{kind}{error}: {' '.join(text_of(event.content).split())[:300]}"
    if kind in ("agent.message", "user.message"):
        return f"{thread}{kind}: {text_of(event.content)}"
    if kind == "session.error":
        return f"{thread}{kind}: {getattr(event.error, 'message', event.error)}"
    if kind == "session.status_idle":
        return f"{thread}{kind}: {event.stop_reason.type}"
    return f"{thread}{kind}"


class Checks:
    """The pass/fail checks a sample makes on what the agent did."""

    def __init__(self):
        self.results = []

    def check(self, name, passed, detail=""):
        self.results.append((name, bool(passed), detail))
        mark = "PASS" if passed else "FAIL"
        print(f"  [{mark}] {name}" + (f": {detail}" if detail else ""), flush=True)
        return passed

    @property
    def ok(self):
        return all(passed for _, passed, _ in self.results)

    def summary(self):
        passed = sum(1 for _, p, _ in self.results if p)
        return f"{passed}/{len(self.results)} checks passed"
