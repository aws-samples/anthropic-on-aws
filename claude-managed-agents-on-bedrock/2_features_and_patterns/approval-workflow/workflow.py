"""What intake.py, approve.py and cleanup.py share: the client, the agent, the rules, sending and following events,
and the state file."""
import itertools
import json
import os
import pathlib
import queue
import secrets
import threading
import time

from anthropic import APIConnectionError, APIStatusError, AnthropicBedrock

HERE = pathlib.Path(__file__).parent
DATA = json.loads((HERE / "data.json").read_text())
STATE_FILE = HERE / "state.json"
# Everything a run writes goes to runs/<run_id>/, which git ignores: the journal and audit file name the approver,
# and the logs and results hold the account ID.
RUNS = HERE / "runs"

AGENT_NAME = "cma-examples-approval-workflow"
MODEL = os.environ.get("MODEL", "us.anthropic.claude-sonnet-5-5")
LEDGER_PREFIX = "/ledger/"

client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION"))
# Creates and sends are not idempotent: a retry can make a second session or send an answer twice.
once = client.with_options(max_retries=0)
START = time.time()


def say(text):
    print(f"{time.time() - START:6.1f}s  {text}", flush=True)


def save_state(state):
    """Writes state.json whole or not at all. The scripts call it right after each create and each decision."""
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)

SYSTEM = """You review purchase requests for AnyCompany's finance team. Reply in English.

For each request:
1. Call get_budget for its cost center and get_policy for its category.
2. Decide with these rules, in this order. The first rule that matches decides.
   a. The category is not allowed: reject, reason prohibited_category.
   b. The vendor is in blocked_vendors: reject, reason blocked_vendor.
   c. The amount is more than the cost center's remaining budget: reject, reason over_budget.
   d. The policy has a quotes_required_over value, the amount is more than it, and the request has fewer
      than 2 quotes: reject, reason missing_quotes.
   e. Otherwise: approve, reason within_policy.
3. Write a short working note with the facts you used to /mnt/workspace/notes/<request_id>.md.
4. Call submit_decision once.
5. If you rejected, reply with one line that starts REJECTED and stop. Don't write to the ledger.
6. If you approved, record the purchase: call memory_write once, with the path /ledger/<request_id>.json and,
   as the content, one JSON object with request_id, cost_center, category, vendor and amount (a number).
   A person must allow this write, and that can take hours.
7. When the write has been answered, read /mnt/workspace/notes/<request_id>.md. Files in /mnt/workspace can be
   lost while you wait, and that is expected. Then reply with two lines: the first starts RECORDED if the write
   was allowed, or DENIED with the approver's reason if it was denied; the second is NOTE PRESENT or NOTE MISSING.
   Never retry a denied write.

Use no other memory path."""

LEDGER_INSTRUCTIONS = ("The purchase ledger. Write one memory per approved request at /ledger/<request_id>.json. "
                       "Never change or delete an existing entry.")

TOOLS = [
    # Built-in tools, for the working note only. They run in the session's container.
    {"type": "agent_toolset_20260401",
     "default_config": {"permission_policy": {"type": "always_allow"}},
     "configs": [{"name": n, "enabled": False} for n in ("bash", "edit", "glob", "grep")]},
    # Memory tools run in the service. Reading is free; writing to the ledger waits for a person.
    {"type": "memory_toolset_20261030",
     "default_config": {"permission_policy": {"type": "always_allow"}},
     "configs": [{"name": "memory_write", "permission_policy": {"type": "always_ask"}}]
     + [{"name": n, "enabled": False} for n in ("memory_str_replace", "memory_append", "memory_delete")]},
    # Custom tools run in this application. Permission policies don't apply to them.
    {"type": "custom", "name": "get_budget",
     "description": "Get a cost center's budget for this quarter: the total, what is spent, and what remains.",
     "input_schema": {"type": "object", "properties": {"cost_center": {"type": "string"}},
                      "required": ["cost_center"]}},
    {"type": "custom", "name": "get_policy",
     "description": "Get the purchasing policy for a category, and the list of blocked vendors.",
     "input_schema": {"type": "object", "properties": {"category": {"type": "string"}},
                      "required": ["category"]}},
    {"type": "custom", "name": "submit_decision",
     "description": "Record your decision on one request. Call it exactly once per request.",
     "input_schema": {"type": "object", "properties": {
         "request_id": {"type": "string"},
         "decision": {"type": "string", "enum": ["approve", "reject"]},
         "reason_code": {"type": "string", "enum": ["within_policy", "prohibited_category", "blocked_vendor",
                                                    "over_budget", "missing_quotes"]},
         "summary": {"type": "string", "description": "One sentence a person can read."}},
         "required": ["request_id", "decision", "reason_code", "summary"]}},
]


def expected_decision(request):
    """The rules in SYSTEM, in code. The checks compare the agent's decisions with these."""
    policy = DATA["policies"].get(request["category"], {"allowed": False, "quotes_required_over": None})
    budget = DATA["budgets"][request["cost_center"]]
    if not policy["allowed"]:
        return "reject", "prohibited_category"
    if request["vendor"] in DATA["blocked_vendors"]:
        return "reject", "blocked_vendor"
    if request["amount"] > budget["quarter_budget"] - budget["spent"]:
        return "reject", "over_budget"
    limit = policy["quotes_required_over"]
    if limit is not None and request["amount"] > limit and request["quotes"] < 2:
        return "reject", "missing_quotes"
    return "approve", "within_policy"


def run_custom_tool(name, args):
    """Answers the read-only custom tools. submit_decision is recorded by the caller."""
    if name == "get_budget":
        b = DATA["budgets"].get(args.get("cost_center"))
        if not b:
            return {"error": f"unknown cost center {args.get('cost_center')}"}
        return {"cost_center": args["cost_center"], **b, "remaining": b["quarter_budget"] - b["spent"]}
    if name == "get_policy":
        p = DATA["policies"].get(args.get("category"))
        if not p:
            return {"error": f"unknown category {args.get('category')}"}
        return {"category": args["category"], **p, "blocked_vendors": DATA["blocked_vendors"]}
    if name == "submit_decision":
        return {"status": "recorded"}
    return {"error": f"unknown tool {name}"}


def tool_settings(tools):
    """What matters about a tools list, in a form that this file's TOOLS and the API's copy agree on. The API fills
    in defaults: each config gets `enabled` and the toolset's permission policy."""
    out = []
    for tool in tools:
        tool = tool if isinstance(tool, dict) else tool.model_dump()
        if tool["type"] == "custom":
            out.append(("custom", tool["name"], tool["description"], json.dumps(tool["input_schema"], sort_keys=True)))
            continue
        default = tool.get("default_config") or {}
        policy = (default.get("permission_policy") or {}).get("type")
        configs = sorted((c["name"], c.get("enabled", True), (c.get("permission_policy") or {}).get("type", policy))
                         for c in tool.get("configs") or [])
        out.append((tool["type"], policy, default.get("enabled", True), tuple(configs)))
    return out


def matches(agent, role_arn):
    """True if the live agent already has this example's settings, so using it changes nothing."""
    return (agent.model.id == MODEL and agent.system == SYSTEM and tool_settings(agent.tools) == tool_settings(TOOLS)
            and not agent.mcp_servers and not agent.skills and not agent.multiagent
            and agent.execution_identity.role_arn == role_arn)


def ensure_agent():
    """Returns (agent, created). Uses an agent of this example whose live settings match, or creates one. Never
    changes an existing agent: in a shared account someone else may own one with this name, so an agent with other
    settings is left alone and this run creates its own, with a random suffix."""
    role_arn, taken = os.environ["SESSION_ROLE_ARN"], []
    for item in client.beta.agents.list(limit=100):
        if item.name == AGENT_NAME or item.name.startswith(AGENT_NAME + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if matches(agent, role_arn):
                say(f"reusing agent {agent.id} {agent.name} (version {agent.version}): its settings match")
                return agent, False
            taken.append(agent.name)
    if taken:
        say(f"left unchanged: {', '.join(taken)}, whose settings differ")
    name = AGENT_NAME if AGENT_NAME not in taken else f"{AGENT_NAME}-{secrets.token_hex(3)}"
    agent = once.beta.agents.create(name=name, model=MODEL, system=SYSTEM, tools=TOOLS,
                                    execution_identity={"type": "aws_role", "role_arn": role_arn})
    say(f"created agent {agent.id} {agent.name}")
    return agent, True


class Conflict(Exception):
    """The session holds a different answer to the same call than the one this application would send."""


class DeliveryUnknown(Exception):
    """A send failed in a way that may have stored it, and the session's events don't show it yet."""


def event_key(event):
    """Which call an event this application sends answers: the type and the tool call ID, or the text of a message."""
    e = event if isinstance(event, dict) else event.model_dump()
    if e["type"] == "user.message":
        return e["type"], json.dumps([b.get("text") for b in e["content"]])
    return e["type"], e.get("custom_tool_use_id") or e.get("tool_use_id")


def same(sent, stored):
    """True if every field this application sent has the same value in the stored copy, which adds an ID and times."""
    if isinstance(sent, dict):
        return isinstance(stored, dict) and all(same(v, stored.get(k)) for k, v in sent.items())
    if isinstance(sent, list):
        return isinstance(stored, list) and len(sent) == len(stored) and all(map(same, sent, stored))
    return sent == stored


def find_stored(session_id, events):
    """The stored IDs of events already in the session, or None if none of them is there. Raises Conflict if the
    session holds another answer to the same call, such as a deny where this sends an allow: that answer is someone
    else's, and must not be recorded as this one."""
    stored = {}
    for e in client.beta.sessions.events.list(session_id, types=sorted({e["type"] for e in events})):
        stored.setdefault(event_key(e), []).append(e)
    found = []
    for event in events:
        copies = stored.get(event_key(event), [])
        match = [c.id for c in copies if same(event, c.model_dump())]
        if copies and not match:
            raise Conflict(f"{session_id} already holds another {event['type']} for this call: "
                           f"{json.dumps(copies[0].model_dump(exclude_none=True, mode='json'))}")
        found.append(match[0] if match else None)
    if all(found):
        return found
    if any(found):
        raise SystemExit(f"{session_id}: only some of the events were stored; a person must look at the session")
    return None


LOOK_TRIES, LOOK_PAUSE = 6, 5  # the first send on AgentCore can store its events a few seconds later


def send_once(session_id, events):
    """Sends events once and returns their stored IDs. A send is not idempotent, and the service may store events
    from a send whose response was lost (a dropped connection, a timeout or a 5xx). So after such a failure this
    looks for them in the session's events for 30 s, and if they aren't there it raises DeliveryUnknown. It never
    sends them again on its own: what to do next is a person's call."""
    try:
        return [e.id for e in once.beta.sessions.events.send(session_id, events=events).data]
    except (APIConnectionError, APIStatusError) as error:
        if isinstance(error, APIStatusError) and error.status_code < 500:
            raise  # refused: nothing was stored
        say(f"  send uncertain ({type(error).__name__}); looking for it in the session's events")
        problem = f"{type(error).__name__}: {error}"
    for _ in range(LOOK_TRIES):
        found = find_stored(session_id, events)
        if found:
            say("  it was stored")
            return found
        time.sleep(LOOK_PAUSE)
    raise DeliveryUnknown(f"{session_id}: the send failed ({problem}) and its events aren't in the session yet")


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
    raise TimeoutError("the deadline passed while waiting for the stream")


def follow(session_id, send=None, after_id=None, minutes=10):
    """Yields this turn's events, each once, until the caller stops.

    The same order as 4_manage_and_operate/recover-a-session/common.py run_turn: open the stream, then send (`send` returns
    the stored IDs), then list. The turn boundary is the last event sent, `after_id`, rather than every event seen
    so far, because approve.py also resumes a turn that an earlier process started: then there is no send, and
    the list holds what happened after the confirmation. After a drop, or a stream that closes, it reopens the
    stream, then lists again, and skips IDs it has seen. The turn has a deadline, which holds while the stream is
    quiet.
    """
    seen, deadline = {after_id}, time.monotonic() + minutes * 60
    while True:
        stream = client.beta.sessions.events.stream(session_id, timeout=120)
        try:
            if send:
                sent, send = send(), None
                seen.update(sent)  # the stream echoes what we sent; this turn starts after it
                after_id = sent[-1]
            backlog = list(itertools.dropwhile(lambda e: e.id != after_id, client.beta.sessions.events.list(session_id)))
            for event in itertools.chain(backlog[1:], events_until(stream, deadline)):
                if time.monotonic() > deadline:
                    raise SystemExit(f"{session_id}: the turn didn't end within {minutes} minutes")
                if event.id not in seen:
                    seen.add(event.id)
                    yield event
            say("  stream closed before the turn ended; reopening it, then listing what was missed")
        except APIConnectionError as error:  # a dropped stream, or a dead one: no byte for 120 s
            say(f"  stream dropped ({type(error).__name__}); reopening it, then listing what was missed")
        except TimeoutError:  # the deadline passed while the stream was quiet
            raise SystemExit(f"{session_id}: the turn didn't end within {minutes} minutes") from None
        finally:
            stream.close()
        time.sleep(1)


def outcome(idle_event):
    """How a turn ended: the stop reason, and a refusal if there was one."""
    details = getattr(idle_event, "stop_details", None)
    return {"stop_reason": idle_event.stop_reason.type, "stop_details": details.model_dump() if details else None}


def ended_well(out):
    return bool(out) and out["stop_reason"] == "end_turn" and not out.get("stop_details")


def usage_of(session_id):
    u = client.beta.sessions.retrieve(session_id).usage
    return {"input": u.input_tokens, "output": u.output_tokens, "cache_read": u.cache_read_input_tokens,
            "cache_write": u.cache_creation.ephemeral_5m_input_tokens + u.cache_creation.ephemeral_1h_input_tokens,
            "active_seconds": round(u.active_seconds or 0, 1)}


def text_of(event):
    return " ".join("".join(b.text for b in (event.content or []) if b.type == "text").split())


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S %Z")


def run_dir(run_id):
    path = RUNS / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_request_ids(path):
    """The SDK reads a request-id header that Bedrock doesn't send, so log x-amzn-requestid from the HTTP client."""
    out = open(path, "a")

    def hook(response):
        r = response.request
        out.write(f"{time.strftime('%H:%M:%S')} {r.method} {r.url.path} {response.status_code} "
                  f"{response.headers.get('x-amzn-requestid')}\n")
        out.flush()

    for c in {id(client._client): client._client, id(once._client): once._client}.values():
        c.event_hooks["response"].append(hook)
