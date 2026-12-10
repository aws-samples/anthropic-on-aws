"""Turns a Claude Managed Agents session's events into a transcript, a span tree and a summary.

Everything here works on plain dicts, so you can save a session once and analyze it offline:

    data = fetch_session(client, "sesn_...")      # the session, its threads, and every thread's events
    events = transcript(data)                      # one merged, ordered list, each event tagged with its thread
    tree = spans(data, prices)                     # OpenTelemetry-like spans: session > turn > model request > tool call
    print(summary_text(summarize(data, tree)))

The session's own event list holds the primary thread. A called agent's tool calls are only in its
thread's event list, so fetch_session reads every thread. Needs only the anthropic SDK for fetching.
"""
import hashlib
import json
import re
from datetime import datetime

TOOL_USES = {"agent.tool_use": "builtin", "agent.mcp_tool_use": "mcp", "agent.custom_tool_use": "custom"}
TOOL_RESULTS = ("user.tool_result", "agent.tool_result", "agent.mcp_tool_result", "user.custom_tool_result")


# ---------- fetching ----------

def fetch_session(client, session_id):
    """Reads a session, its threads and all their events, as plain JSON-ready dicts."""
    dump = lambda obj: obj.model_dump(mode="json")  # noqa: E731
    session = dump(client.beta.sessions.retrieve(session_id))
    threads = [dump(t) for t in client.beta.sessions.threads.list(session_id)]
    events = {"session": [dump(e) for e in client.beta.sessions.events.list(session_id)]}
    for thread in threads:
        if thread.get("parent_thread_id"):  # the primary thread's events are the session's own list
            events[thread["id"]] = [dump(e) for e in
                                    client.beta.sessions.threads.events.list(thread["id"], session_id=session_id)]
    return {"session": session, "threads": threads, "events": events}


def from_events(events, session_id=None, model=None):
    """Builds the same shape from a bare list of session events, such as a saved events.jsonl.
    Without the threads list, a called agent's tool calls are missing (they are only in its thread)."""
    usage = next((e.get("usage") for e in reversed(events) if e.get("type") == "session.usage"), None)
    times = [e["processed_at"] for e in events]
    session = {"id": session_id or "session", "created_at": min(times, key=parse_time) if times else None,
               "updated_at": max(times, key=parse_time) if times else None, "resource_arn": "",
               "status": None, "usage": usage, "agent": {"model": model}}
    return {"session": session, "threads": [], "events": {"session": list(events)}}


# ---------- small helpers ----------

_RFC3339 = re.compile(r"(?P<base>\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:\.(?P<frac>\d+))?(?P<tz>[Zz]|[+-]\d\d:?\d\d)?$")


def parse_time(text):
    """RFC 3339 to an aware datetime. Keeps the offset and at most microseconds of the fraction
    (the API sends up to 9 digits; Python 3.10's fromisoformat takes only 3 or 6). No offset means UTC."""
    m = _RFC3339.match(text.strip())
    if not m:
        raise ValueError(f"not an RFC 3339 time: {text!r}")
    frac = (m["frac"] or "")[:6].ljust(6, "0")
    tz = m["tz"] or "Z"
    tz = "+00:00" if tz in ("Z", "z") else (tz if ":" in tz else f"{tz[:3]}:{tz[3:]}")
    return datetime.fromisoformat(f"{m['base'].replace(' ', 'T')}.{frac}{tz}")


def text_of(content, limit=None):
    text = "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
    return text if limit is None or len(text) <= limit else text[:limit] + "..."


def hex_id(seed, length):
    return hashlib.sha256(seed.encode()).hexdigest()[:length]


def use_id_of(event):
    return event.get("tool_use_id") or event.get("mcp_tool_use_id") or event.get("custom_tool_use_id")


def model_of(agent):
    model = (agent or {}).get("model")
    return model.get("id") if isinstance(model, dict) else model


def primary_thread(data):
    return next((t for t in data["threads"] if not t.get("parent_thread_id")), None)


def thread_events(data):
    """{thread_id: [events]} with the primary thread built from the session's own list."""
    primary = primary_thread(data)
    pid = primary["id"] if primary else "session"
    out = {pid: [e for e in data["events"]["session"]
                 if not e.get("session_thread_id") or e.get("session_thread_id") == pid]}
    for tid, evs in data["events"].items():
        if tid != "session":
            out[tid] = evs
    return out


def thread_agents(data):
    """{thread_id: agent snapshot}. Falls back to the session's agent for a session with no threads list."""
    agents = {t["id"]: t.get("agent") or {} for t in data["threads"]}
    if not agents:
        agents["session"] = data["session"].get("agent") or {}
    return agents


# ---------- transcript ----------

def transcript(data):
    """Every event once, oldest first, with `_thread_id` and `_agent` added."""
    agents, seen, merged = thread_agents(data), set(), []
    per_thread = thread_events(data)
    primary_id = next(iter(per_thread))
    for tid, evs in per_thread.items():
        for i, e in enumerate(evs):
            if e["id"] in seen:
                continue
            seen.add(e["id"])
            merged.append((e["processed_at"], tid != primary_id, i,
                           {**e, "_thread_id": tid, "_agent": agents.get(tid, {}).get("name")}))
    merged.sort(key=lambda x: (parse_time(x[0]), x[1], x[2]))
    return [m[3] for m in merged]


def describe(event):
    """One short line for a timeline."""
    kind = event["type"]
    if kind in TOOL_USES:
        inp = event.get("input") or {}
        detail = inp.get("command") or inp.get("file_path") or inp.get("path") or json.dumps(inp)
        return f"{event.get('name')}: {' '.join(str(detail).split())[:90]}"
    if kind in TOOL_RESULTS:
        flag = "ERROR " if event.get("is_error") else ""
        return flag + " ".join(text_of(event.get("content")).split())[:90]
    if kind in ("agent.message", "user.message", "agent.thread_message_sent", "agent.thread_message_received"):
        who = event.get("to_agent_name") or event.get("from_agent_name")
        return (f"[{who}] " if who else "") + " ".join(text_of(event.get("content")).split())[:90]
    if kind == "span.model_request_end":
        u = event.get("model_usage") or {}
        return (f"{u.get('input_tokens', 0)} in, {u.get('output_tokens', 0)} out, "
                f"{u.get('cache_read_input_tokens', 0)} cache read, {u.get('cache_creation_input_tokens', 0)} cache write"
                + (" ERROR" if event.get("is_error") else ""))
    if kind.endswith("status_idle"):
        return (event.get("stop_reason") or {}).get("type", "") + (" refusal" if event.get("stop_details") else "")
    if kind == "session.error":
        return json.dumps(event.get("error"))[:120]
    if kind == "user.tool_confirmation":
        return event.get("result", "")
    return ""


def timeline(events, start=None):
    """A readable timeline: seconds since the first event, thread agent, type, detail."""
    if not events:
        return ""
    t0 = parse_time(start) if start else parse_time(events[0]["processed_at"])
    width = max(len(str(e.get("_agent") or "")) for e in events)
    lines = []
    for e in events:
        dt = (parse_time(e["processed_at"]) - t0).total_seconds()
        lines.append(f"{dt:7.2f}s  {str(e.get('_agent') or ''):{width}}  {e['type']:32}  {describe(e)}".rstrip())
    return "\n".join(lines)


# ---------- spans ----------

def cost_of(model, usage, prices):
    """Estimated USD for one usage dict, or None when there is no price for the model."""
    p = (prices or {}).get(model)
    if not p:
        return None
    cache_write = usage.get("cache_creation_input_tokens")
    if cache_write is None:  # a session or thread usage splits the cache writes by lifetime
        cw = usage.get("cache_creation") or {}
        write_cost = (cw.get("ephemeral_5m_input_tokens", 0) * p["cache_write_5m"]
                      + cw.get("ephemeral_1h_input_tokens", 0) * p["cache_write_1h"])
    else:  # a model request reports one number; priced at the 5-minute rate
        write_cost = cache_write * p["cache_write_5m"]
    return (usage.get("input_tokens", 0) * p["input"] + usage.get("output_tokens", 0) * p["output"]
            + usage.get("cache_read_input_tokens", 0) * p["cache_read"] + write_cost) / 1e6


def _span(trace_id, seed, parent, name, start, end, attributes, error=None):
    s, e = parse_time(start), parse_time(end)
    return {"trace_id": trace_id, "span_id": hex_id(seed, 16), "parent_span_id": parent, "name": name,
            "start_time": start, "end_time": end, "duration_ms": round((e - s).total_seconds() * 1000, 1),
            "status": {"code": "ERROR", "message": error} if error else {"code": "OK"},
            "attributes": {k: v for k, v in attributes.items() if v is not None}}


def _thread_spans(trace_id, tid, events, agent, parent_of, prices, out):
    """Model request and tool call spans for one thread. parent_of(event) gives the parent span ID."""
    model = model_of(agent)
    by_id = {e["id"]: e for e in events}
    results = {use_id_of(e): e for e in events if e["type"] in TOOL_RESULTS}
    confirmations = {e.get("tool_use_id"): e for e in events if e["type"] == "user.tool_confirmation"}
    open_request, request_span, thinking = None, {}, {}
    for e in events:
        kind = e["type"]
        if kind == "span.model_request_start":
            open_request = e["id"]
            request_span[e["id"]] = hex_id("chat" + e["id"], 16)
        elif kind == "agent.thinking" and open_request:
            thinking[open_request] = thinking.get(open_request, 0) + 1
        elif kind == "span.model_request_end":
            begin = by_id.get(e.get("model_request_start_id")) or e
            u = e.get("model_usage") or {}
            total_in = sum(u.get(k, 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            out.append(_span(trace_id, "chat" + begin["id"], parent_of(begin), f"chat {model}",
                             begin["processed_at"], e["processed_at"], {
                                 "gen_ai.operation.name": "chat", "gen_ai.provider.name": "aws.bedrock",
                                 "gen_ai.request.model": model, "gen_ai.usage.input_tokens": total_in,
                                 "gen_ai.usage.output_tokens": u.get("output_tokens", 0),
                                 "cma.usage.input_tokens": u.get("input_tokens", 0),
                                 "cma.usage.cache_read_input_tokens": u.get("cache_read_input_tokens", 0),
                                 "cma.usage.cache_creation_input_tokens": u.get("cache_creation_input_tokens", 0),
                                 "cma.thinking_blocks": thinking.get(begin["id"]),
                                 "cma.thread_id": tid, "cma.event_id": e["id"],
                                 "cma.cost_usd": cost_of(model, u, prices)},
                             error="model request failed" if e.get("is_error") else None))
            open_request = None
        elif kind in TOOL_USES:
            result = results.get(e["id"])
            confirm = confirmations.get(e["id"])
            parent = request_span.get(open_request) or parent_of(e)
            is_error = bool(result and result.get("is_error"))
            out.append(_span(trace_id, "tool" + e["id"], parent, f"execute_tool {e.get('name')}",
                             e["processed_at"], result["processed_at"] if result else e["processed_at"], {
                                 "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": e.get("name"),
                                 "gen_ai.tool.call.id": e["id"], "gen_ai.tool.type": TOOL_USES[kind],
                                 "cma.tool.input": json.dumps(e.get("input"))[:500],
                                 "cma.tool.result": text_of(result.get("content"), 500) if result else None,
                                 "cma.tool.result_event": result["type"] if result else "missing",
                                 "cma.mcp_server_name": e.get("mcp_server_name"),
                                 "cma.evaluated_permission": e.get("evaluated_permission"),
                                 "cma.confirmation": confirm.get("result") if confirm else None,
                                 "cma.thread_id": tid},
                             error="tool returned an error" if is_error else None))
            if not result:  # never answered, for example a final custom tool the app didn't reply to
                out[-1]["status"] = {"code": "UNSET", "message": "no result in the event log"}


def spans(data, prices=None):
    """The span tree: one trace per session, a span per turn, a span per called-agent run inside a turn,
    then model requests, with each tool call under the model request that asked for it."""
    session, agents = data["session"], thread_agents(data)
    trace_id, root_id = hex_id(session["id"], 32), hex_id("root" + session["id"], 16)
    per_thread = thread_events(data)
    primary_id = next(iter(per_thread))
    primary_events = per_thread[primary_id]
    out = []

    # Turns: from a user message (or the first event) to an idle that isn't waiting on you, or the end.
    turns, current = [], []
    for e in primary_events:
        current.append(e)
        if (e["type"] == "session.status_idle" and (e.get("stop_reason") or {}).get("type") != "requires_action") \
                or e["type"] in ("session.status_terminated", "session.deleted"):
            turns.append(current)
            current = []
    if current:
        turns.append(current)
    turns = [t for t in turns if any(x["type"] == "user.message" for x in t) or len(t) > 1]

    windows = []  # (start, end, span_id)
    for n, turn in enumerate(turns, 1):
        users = [x for x in turn if x["type"] == "user.message"]
        first = users[0] if users else turn[0]
        idle = next((x for x in reversed(turn) if x["type"] == "session.status_idle"), None)
        errors = [x for x in turn if x["type"] == "session.error"]
        stop = (idle or {}).get("stop_reason", {}).get("type") if idle else "unfinished"
        span_id = hex_id(f"turn{n}{first['id']}", 16)
        replies = [x for x in turn if x["type"] == "agent.message"]
        out.append(_span(trace_id, f"turn{n}{first['id']}", root_id, f"turn {n}", first["processed_at"],
                         turn[-1]["processed_at"], {
                             "cma.turn": n, "cma.stop_reason": stop,
                             "cma.refusal": json.dumps(idle.get("stop_details")) if idle and idle.get("stop_details") else None,
                             "cma.user_message": text_of(first.get("content"), 300) if users else None,
                             "cma.reply": text_of(replies[-1].get("content"), 300) if replies else None,
                             "cma.errors": len(errors) or None},
                         error=(errors[0].get("error") or {}).get("message") if errors else
                         (stop if stop in ("retries_exhausted", "unfinished") else None)))
        windows.append((parse_time(first["processed_at"]), parse_time(turn[-1]["processed_at"]), span_id))

    def turn_for(event):
        t = parse_time(event["processed_at"])
        for start, end, span_id in windows:
            if start <= t <= end:
                return span_id
        return windows[-1][2] if windows else root_id

    _thread_spans(trace_id, primary_id, primary_events, agents.get(primary_id), turn_for, prices, out)

    # Called agents: each run of a thread (running to idle) is an invoke_agent span inside its turn.
    for tid, evs in per_thread.items():
        if tid == primary_id:
            continue
        agent = agents.get(tid, {})
        runs, run = [], []
        for e in evs:
            run.append(e)
            if e["type"] == "session.thread_status_idle" and (e.get("stop_reason") or {}).get("type") != "requires_action":
                runs.append(run)
                run = []
        if run:
            runs.append(run)
        for k, run in enumerate(runs, 1):
            run_id = hex_id(f"agent{tid}{k}", 16)
            idle = run[-1] if run[-1]["type"] == "session.thread_status_idle" else None
            out.append(_span(trace_id, f"agent{tid}{k}", turn_for(run[0]), f"invoke_agent {agent.get('name')}",
                             run[0]["processed_at"], run[-1]["processed_at"], {
                                 "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": agent.get("name"),
                                 "gen_ai.agent.id": agent.get("id"), "gen_ai.request.model": model_of(agent),
                                 "cma.thread_id": tid, "cma.run": k,
                                 "cma.stop_reason": (idle or {}).get("stop_reason", {}).get("type") if idle else "unfinished"}))
            _thread_spans(trace_id, tid, run, agent, lambda e, r=run_id: r, prices, out)

    usage = session.get("usage") or {}
    first_t = primary_events[0]["processed_at"] if primary_events else session["created_at"]
    last_t = max((e["processed_at"] for evs in per_thread.values() for e in evs), key=parse_time,
                 default=session["updated_at"])
    out.insert(0, _span(trace_id, "root" + session["id"], None, f"session {session.get('title') or session['id']}",
                        min(first_t, session.get("created_at") or first_t, key=parse_time), last_t, {
                            "gen_ai.conversation.id": session["id"], "cma.session_id": session["id"],
                            "cma.status": session.get("status"), "cma.environment_id": session.get("environment_id"),
                            "cma.role_arn": (session.get("execution_identity") or {}).get("role_arn"),
                            "cma.usage": json.dumps(usage), "cma.turns": len(turns), "cma.threads": len(per_thread)}))
    return out


# ---------- summary ----------

def summarize(data, tree, top=5):
    """Facts for the summary: slowest steps, errors, tool error rate, tokens and cost by model, usage check."""
    chats = [s for s in tree if s["attributes"].get("gen_ai.operation.name") == "chat"]
    tools = [s for s in tree if s["attributes"].get("gen_ai.operation.name") == "execute_tool"]
    by_model = {}
    for s in chats:
        a = s["attributes"]
        m = by_model.setdefault(a["gen_ai.request.model"], {"requests": 0, "input_tokens": 0, "output_tokens": 0,
                                                            "cache_read_input_tokens": 0,
                                                            "cache_creation_input_tokens": 0, "cost_usd": 0.0})
        m["requests"] += 1
        m["output_tokens"] += a["gen_ai.usage.output_tokens"]
        for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            m[k] += a[f"cma.usage.{k}"]
        m["cost_usd"] = None if m["cost_usd"] is None or a.get("cma.cost_usd") is None else m["cost_usd"] + a["cma.cost_usd"]
    per_tool = {}
    for s in tools:
        t = per_tool.setdefault(s["attributes"]["gen_ai.tool.name"], {"calls": 0, "errors": 0})
        t["calls"] += 1
        t["errors"] += s["status"]["code"] == "ERROR"
    usage = data["session"].get("usage") or {}
    cw = usage.get("cache_creation") or {}
    span_totals = {k: sum(m[k] for m in by_model.values())
                   for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
    session_totals = {"input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0),
                      "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
                      "cache_creation_input_tokens": cw.get("ephemeral_5m_input_tokens", 0) + cw.get("ephemeral_1h_input_tokens", 0)}
    return {
        "session_id": data["session"]["id"],
        "status": data["session"].get("status"),
        "duration_ms": tree[0]["duration_ms"] if tree else None,
        "active_seconds": usage.get("active_seconds"),
        "turns": [{"name": s["name"], "stop_reason": s["attributes"].get("cma.stop_reason"),
                   "duration_ms": s["duration_ms"]} for s in tree if s["name"].startswith("turn ")],
        "threads": [{"id": t["id"], "agent": (t.get("agent") or {}).get("name"), "model": model_of(t.get("agent")),
                     "list_cost": (t.get("usage") or {}).get("list_cost")} for t in data["threads"]],
        "slowest": [{"name": s["name"], "duration_ms": s["duration_ms"], "thread_id": s["attributes"].get("cma.thread_id")}
                    for s in sorted(chats + tools, key=lambda s: -s["duration_ms"])[:top]],
        "errors": [{"name": s["name"], "message": s["status"]["message"],
                    "detail": s["attributes"].get("cma.tool.result") or s["attributes"].get("cma.reply")}
                   for s in tree if s["status"]["code"] == "ERROR"],
        "tools": per_tool,
        "builtin_tool_calls": sum(s["attributes"].get("gen_ai.tool.type") == "builtin" for s in tools),
        "tool_error_rate": round(sum(t["errors"] for t in per_tool.values()) / len(tools), 3) if tools else None,
        "by_model": by_model,
        "span_totals": span_totals,
        "session_usage": session_totals,
        "usage_gap": {k: session_totals[k] - span_totals[k] for k in span_totals},
        "list_cost": usage.get("list_cost"),
    }


def summary_text(s):
    lines = [f"session {s['session_id']}  status {s['status']}  {s['duration_ms'] / 1000:.1f} s wall, "
             f"{s['active_seconds'] or 0:.1f} s active, {len(s['turns'])} turns, {len(s['threads'])} threads"]
    for t in s["turns"]:
        lines.append(f"  {t['name']}: {t['stop_reason']}, {t['duration_ms'] / 1000:.1f} s")
    lines.append("slowest steps:")
    lines += [f"  {x['duration_ms'] / 1000:6.2f} s  {x['name']}" for x in s["slowest"]]
    lines.append(f"errors: {len(s['errors'])}")
    lines += [f"  {x['name']}: {x['message']}: {' '.join(str(x['detail'] or '').split())[:100]}" for x in s["errors"]]
    rate = "n/a" if s["tool_error_rate"] is None else f"{s['tool_error_rate']:.0%}"
    lines.append(f"tool calls: {sum(t['calls'] for t in s['tools'].values())}, error rate {rate}  "
                 + ", ".join(f"{k} {v['calls']} ({v['errors']} failed)" for k, v in s["tools"].items()))
    lines.append("tokens and cost by model (from the model request spans):")
    for model, m in s["by_model"].items():
        cost = "no price" if m["cost_usd"] is None else f"${m['cost_usd']:.4f}"
        lines.append(f"  {model}: {m['requests']} requests, {m['input_tokens']} in, {m['output_tokens']} out, "
                     f"{m['cache_read_input_tokens']} cache read, {m['cache_creation_input_tokens']} cache write, {cost}")
    gap = {k: v for k, v in s["usage_gap"].items() if v}
    lines.append("session usage vs spans: " + ("they match" if not gap else
                 "session usage is higher by " + ", ".join(f"{v} {k}" for k, v in gap.items())
                 + " (for example `auto` permission checks, which have no span)"))
    if s.get("list_cost"):
        lines.append(f"service list_cost: {s['list_cost']} (undocumented; it reads as whole cents)")
    return "\n".join(lines)
