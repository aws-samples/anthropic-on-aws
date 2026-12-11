# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.6's converter: a CMA session's events, as the OpenTelemetry spans AgentCore Evaluations reads.

AgentCore Evaluations scores spans, and CMA writes none for a session. So this reads the session's
events and writes spans in the form a Strands agent's spans take, which AgentCore knows how to read.
It works on the events as plain JSON: session_spans turns the SDK's objects into dicts first.
Each user turn becomes one trace:

    invoke_agent <agent name>        the whole turn, from its user.message to the session going idle
      chat                           one model request, span.model_request_start to _end
      execute_tool <tool name>       one tool use and its result

Each span is a span document plus a log record that carries the span's input and output messages.
AgentCore picks how to read a span by its scope name, so every document names the Strands tracer.
The judges don't see the model's thinking: the events don't carry it.

    uv run 2_6_evaluation/spans.py SESSION_ID > spans.json     (prints one session's spans)
"""
import hashlib
import json
import os
import sys
from datetime import datetime

SCOPE = "strands.telemetry.tracer"


def hex_id(seed, length):
    """A span or trace ID made from SEED, so the same session always gets the same IDs."""
    return hashlib.sha256(seed.encode()).hexdigest()[:length]


def text_message(role, text):
    return {"content": {"content": json.dumps([{"text": text}])}, "role": role}


def blocks_message(role, blocks):
    return {"content": {"content": json.dumps(blocks)}, "role": role}


def reply_message(blocks, finish_reason):
    return {"content": {"message": json.dumps(blocks), "finish_reason": finish_reason}, "role": "assistant"}


def tool_result_message(call_id, output, is_error):
    return blocks_message("tool", [{"toolResult": {
        "toolUseId": call_id, "status": "error" if is_error else "success", "content": [{"text": output}]}}])


class SpanWriter:
    """Collects the span documents and log records of one session."""

    def __init__(self, session_id, agent_name, system, model, provider):
        self.session_id = session_id
        self.agent_name = agent_name
        self.system = system
        self.model = model
        self.provider = provider
        self.resource = {"service.name": agent_name, "aws.service.type": "gen_ai_agent"}
        self.documents = []

    def span(self, trace_id, span_id, parent_id, name, start, end, attributes, is_error=False):
        common = {"session.id": self.session_id, "gen_ai.system": self.provider}
        if self.model:
            common["gen_ai.request.model"] = self.model
        self.documents.append({
            "resource": {"attributes": self.resource},
            "scope": {"name": SCOPE, "version": ""},
            "traceId": trace_id,
            "spanId": span_id,
            "parentSpanId": parent_id,
            "flags": 256,
            "name": name,
            "kind": "INTERNAL" if parent_id else "SERVER",
            "startTimeUnixNano": start,
            "endTimeUnixNano": end,
            "durationNano": end - start,
            "attributes": {**common, **attributes},
            "status": {"code": "ERROR" if is_error else "UNSET"},
        })

    def log(self, trace_id, span_id, end, inputs, outputs):
        self.documents.append({
            "resource": {"attributes": self.resource},
            "scope": {"name": SCOPE},
            "timeUnixNano": end,
            "observedTimeUnixNano": end + 100_000,
            "severityNumber": 9,
            "severityText": "",
            "body": {"input": {"messages": inputs}, "output": {"messages": outputs}},
            "attributes": {"event.name": SCOPE, "session.id": self.session_id},
            "flags": 1,
            "traceId": trace_id,
            "spanId": span_id,
        })

    def agent(self, trace_id, span_id, start, end, user_text, final_text):
        """The root span of one turn."""
        self.span(trace_id, span_id, None, f"invoke_agent {self.agent_name}", start, end, {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": self.agent_name,
        })
        system = [{"content": {"content": self.system}, "role": "system"}] if self.system else []
        self.log(trace_id, span_id, end, system + [text_message("user", user_text)],
                 [reply_message([{"text": final_text}], "end_turn")])

    def chat(self, trace_id, span_id, root_id, start, end, history, output, usage=None, is_error=False):
        """One model request. HISTORY is what the model saw, and OUTPUT the blocks it returned."""
        attributes = {"gen_ai.operation.name": "chat"}
        if usage:
            attributes["gen_ai.usage.input_tokens"] = usage.get("input_tokens", 0)
            attributes["gen_ai.usage.output_tokens"] = usage.get("output_tokens", 0)
        self.span(trace_id, span_id, root_id, "chat", start, end, attributes, is_error)
        uses_tools = any("toolUse" in block for block in output)
        self.log(trace_id, span_id, end, list(history),
                 [reply_message(output, "tool_use" if uses_tools else "end_turn")])

    def tool(self, trace_id, span_id, root_id, start, end, call_id, name, tool_input, output,
             is_error=False, description=""):
        """One tool call."""
        self.span(trace_id, span_id, root_id, f"execute_tool {name}", start, end, {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.id": call_id,
            "gen_ai.tool.description": description,
        }, is_error)
        self.log(trace_id, span_id, end,
                 [{"content": {"content": json.dumps(tool_input), "role": "tool", "id": call_id}, "role": "tool"}],
                 [{"content": {"message": json.dumps([{"text": output}]), "id": call_id}, "role": "assistant"}])


TOOL_USES = ("agent.tool_use", "agent.mcp_tool_use", "agent.custom_tool_use")
TOOL_RESULTS = ("user.tool_result", "agent.tool_result", "agent.mcp_tool_result", "user.custom_tool_result")


def nanos(timestamp):
    return int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp() * 1_000_000_000)


def text_of(content):
    return "\n".join(block.get("text", "") for block in content or [] if block.get("type") == "text")


def use_id_of(result):
    return result.get("tool_use_id") or result.get("mcp_tool_use_id") or result.get("custom_tool_use_id")


def ends_turn(event):
    """Whether EVENT ends a turn. An idle that waits on a tool confirmation does not, nor does a
    called agent's idle."""
    return (event["type"] == "session.status_idle" and not event.get("session_thread_id")
            and (event.get("stop_reason") or {}).get("type") != "requires_action")


def convert(session, events):
    agent = session.get("agent") or {}
    model = agent.get("model")
    writer = SpanWriter(session["id"], agent.get("name") or "agent", agent.get("system") or "",
                        model.get("id") if isinstance(model, dict) else model, "anthropic")
    turn = []
    for event in events:
        turn.append(event)
        if ends_turn(event):
            convert_turn(writer, turn)
            turn = []
    convert_turn(writer, turn)
    return writer.documents


def convert_turn(writer, events):
    users = [e for e in events if e["type"] == "user.message"]
    if not users:
        return
    trace_id = hex_id(users[0]["id"], 32)
    root_id = hex_id("root" + users[0]["id"], 16)
    user_text = "\n".join(text_of(e["content"]) for e in users)
    replies = [text_of(e["content"]) for e in events
               if e["type"] == "agent.message" and not e.get("session_thread_id")]
    writer.agent(trace_id, root_id, nanos(users[0]["processed_at"]), nanos(events[-1]["processed_at"]),
                 user_text, replies[-1] if replies else "")

    by_id = {e["id"]: e for e in events}
    results = {use_id_of(e): e for e in events if e["type"] in TOOL_RESULTS}
    # The conversation each model request saw, built up as the turn goes.
    history = [text_message("user", user_text)]
    output = []
    for e in events:
        kind = e["type"]
        if kind == "span.model_request_start":
            output = []
        elif kind == "agent.message":
            output.append({"text": text_of(e["content"])})
        elif kind in TOOL_USES:
            output.append({"toolUse": {"toolUseId": e["id"], "name": e["name"], "input": e.get("input", {})}})
            result = results.get(e["id"])
            start = nanos(e["processed_at"])
            writer.tool(trace_id, hex_id("tool" + e["id"], 16), root_id, start,
                        nanos(result["processed_at"]) if result else start, e["id"], e["name"],
                        e.get("input", {}), text_of(result.get("content")) if result else "",
                        bool(result and result.get("is_error")), e.get("mcp_server_name", ""))
        elif kind == "span.model_request_end":
            begin = by_id.get(e.get("model_request_start_id")) or e
            writer.chat(trace_id, hex_id("chat" + e["id"], 16), root_id, nanos(begin["processed_at"]),
                        nanos(e["processed_at"]), history, output, e.get("model_usage"), e.get("is_error", False))
            history.append(blocks_message("assistant", output))
        elif kind in TOOL_RESULTS:
            history.append(tool_result_message(use_id_of(e), text_of(e.get("content")), e.get("is_error")))


def session_spans(client, session_id):
    """The spans of one session. The SDK returns typed objects; to_dict(mode="json") gives each one's
    JSON, as the API sent it, with timestamps as strings."""
    session = client.beta.sessions.retrieve(session_id).to_dict(mode="json")
    events = [e.to_dict(mode="json") for e in client.beta.sessions.events.list(session_id, limit=1000)]
    return convert(session, events)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from features import cma_client, outputs  # noqa: E402

    if len(sys.argv) != 2:
        sys.exit("usage: uv run 2_6_evaluation/spans.py SESSION_ID")
    json.dump(session_spans(cma_client(outputs()), sys.argv[1]), sys.stdout, indent=1)
