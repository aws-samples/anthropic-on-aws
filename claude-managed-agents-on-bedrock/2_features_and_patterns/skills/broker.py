"""A signing broker for the CMA API: the agent's commands call it, and it calls Amazon Bedrock for them.

It runs in its own container next to the tool runner (build.py starts both on a private Docker network, with no
port published). It holds the AWS credentials, so they are never in the runner's container. It forwards only these
requests, re-signed with SigV4, and refuses everything else with 403:

- create an agent whose name starts with BROKER_PREFIX, with a model in BROKER_MODELS, the session role
  SESSION_ROLE_ARN, only built-in and custom tools, and no other fields (no subagents, MCP servers or skills);
  then read or archive only agents it created;
- create a session on one of those agents, by ID or as {"type": "agent", "id", "version"} (no overrides), on the
  AgentCore Runtime RUNTIME_ARN, with no other fields; then read it, delete it, stream its events, read them, and
  send it events: messages, interrupts, tool confirmations and custom tool results;
- list agents and sessions, cut down to the ones it created.

Limits: BROKER_MAX_CREATES agents and as many sessions (default 3), reserved before the call goes out, so parallel
requests can't pass them; BROKER_MAX_MESSAGES user messages per session (default 2). A message can still start a
long turn, so build.py also watches the cost of every session the broker made and interrupts them at its budget.

Before it deletes a session, it saves the session's events and usage to its log (a line that starts with
SNAPSHOT), so the script that started it can check the child's outcome after the child is gone. It uses only the
standard library and botocore (installed with anthropic[bedrock]).
"""
import http.client
import http.server
import json
import os
import re
import threading
import time
import urllib.parse

import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

REGION = os.environ["AWS_REGION"]
PREFIX = os.environ["BROKER_PREFIX"]
ROLE_ARN = os.environ["SESSION_ROLE_ARN"]
RUNTIME_ARN = os.environ["RUNTIME_ARN"]
MODELS = set(os.environ.get("BROKER_MODELS", "us.anthropic.claude-haiku-5-5").split(","))
MAX_CREATES = int(os.environ.get("BROKER_MAX_CREATES", "3"))
MAX_MESSAGES = int(os.environ.get("BROKER_MAX_MESSAGES", "2"))
UPSTREAM = f"bedrock.{REGION}.amazonaws.com"
CREDENTIALS = botocore.session.get_session().get_credentials()  # from this container's environment only
FORWARD_HEADERS = ("anthropic-beta", "anthropic-version", "content-type", "accept")
AGENT_FIELDS = {"name", "model", "system", "tools", "execution_identity", "description", "metadata"}
TOOL_TYPES = {"agent_toolset_20260401", "custom"}
SESSION_FIELDS = {"agent", "environment_id", "title", "metadata"}
EVENT_TYPES = {"user.message", "user.interrupt", "user.tool_confirmation", "user.custom_tool_result"}
ID = r"([A-Za-z0-9_]+)"

lock = threading.Lock()
made = {"agents": set(), "sessions": set()}  # IDs AWS returned for this broker's creates
reserved = {"agents": 0, "sessions": 0}      # creates allowed and not yet answered
messages = {}                                # user messages sent, per session


def log(text):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())}Z broker {text}", flush=True)


def check(method, path, body):
    """Returns (reason, slot). The reason is None if the request is allowed. For a create, slot names the kind it
    reserved, which the caller releases if AWS answers with an error. Call it holding `lock`."""
    if method == "GET" and path in ("/v1/agents", "/v1/sessions"):
        return None, None
    if method == "POST" and path == "/v1/agents":
        extra = set(body) - AGENT_FIELDS
        if extra:
            return f"agents may not set {', '.join(sorted(extra))}", None
        if not str(body.get("name", "")).startswith(PREFIX):
            return f"agent names must start with {PREFIX}", None
        if body.get("model") not in MODELS:
            return f"the model must be one of {', '.join(sorted(MODELS))}", None
        if (body.get("execution_identity") or {}).get("role_arn") != ROLE_ARN:
            return "agents must use the session role SESSION_ROLE_ARN", None
        if any(not isinstance(t, dict) or t.get("type") not in TOOL_TYPES for t in body.get("tools") or []):
            return f"tools must be of type {', '.join(sorted(TOOL_TYPES))}", None
        return reserve("agents")
    m = re.fullmatch(rf"/v1/agents/{ID}(/archive)?", path)
    if m:
        if m.group(1) not in made["agents"]:
            return "not an agent this broker created", None
        return (None, None) if (method, m.group(2)) in (("GET", None), ("POST", "/archive")) else (
            "only reads and archive", None)
    if method == "POST" and path == "/v1/sessions":
        extra = set(body) - SESSION_FIELDS
        if extra:
            return f"sessions may not set {', '.join(sorted(extra))}", None
        agent = body.get("agent")
        if isinstance(agent, dict):
            if agent.get("type") != "agent" or set(agent) - {"type", "id", "version"}:
                return "agent must be an ID or {type: agent, id, version}: no overrides", None
            agent = agent.get("id")
        if agent not in made["agents"]:
            return "sessions must use an agent this broker created", None
        if body.get("environment_id") != RUNTIME_ARN:
            return "sessions must run on the runtime RUNTIME_ARN", None
        return reserve("sessions")
    m = re.fullmatch(rf"/v1/sessions/{ID}(/events|/events/stream)?", path)
    if m:
        session, sub = m.group(1), m.group(2) or ""
        if session not in made["sessions"]:
            return "not a session this broker created", None
        if method not in {"": ("GET", "DELETE"), "/events": ("GET", "POST"), "/events/stream": ("GET",)}[sub]:
            return "method not allowed", None
        if method == "POST":
            events = body.get("events")
            if not isinstance(events, list) or any(e.get("type") not in EVENT_TYPES for e in events):
                return f"events must be of type {', '.join(sorted(EVENT_TYPES))}", None
            sent = sum(e["type"] == "user.message" for e in events)
            if messages.get(session, 0) + sent > MAX_MESSAGES:
                return f"this session has had its {MAX_MESSAGES} messages", None
            messages[session] = messages.get(session, 0) + sent
        return None, None
    return "route not allowed", None


def reserve(kind):
    if len(made[kind]) + reserved[kind] >= MAX_CREATES:
        return f"this broker has created its limit of {MAX_CREATES} {kind}", None
    reserved[kind] += 1
    return None, kind


def upstream(method, path, query="", data=None, headers=None):
    """Sends one signed request to Amazon Bedrock and returns the open response and its connection."""
    url = f"https://{UPSTREAM}/anthropic{path}" + (f"?{query}" if query else "")
    request = AWSRequest(method=method, url=url, data=data, headers={**(headers or {}), "accept-encoding": "identity"})
    SigV4Auth(CREDENTIALS.get_frozen_credentials(), "bedrock", REGION).add_auth(request)
    prepared = request.prepare()
    conn = http.client.HTTPSConnection(UPSTREAM, timeout=900)
    conn.request(method, prepared.url.split(UPSTREAM, 1)[1], body=data, headers=dict(prepared.headers))
    return conn.getresponse(), conn


def get_json(path, query, headers):
    res, conn = upstream("GET", path, query, headers=headers)
    try:
        if res.status != 200:
            raise RuntimeError(f"GET {path} -> {res.status}")
        return json.loads(res.read())
    finally:
        conn.close()


def snapshot(session, headers):
    """Logs a session's events and usage before it is deleted, as one JSON line."""
    try:
        events, page = [], None
        while True:  # every page: a long session has more events than one page holds
            doc = get_json(f"/v1/sessions/{session}/events",
                           "limit=100" + (f"&page={urllib.parse.quote(page, safe='')}" if page else ""), headers)
            events += doc.get("data") or []
            page = doc.get("next_page") if doc.get("has_more", True) and doc.get("data") else None
            if not page:
                break
        info = get_json(f"/v1/sessions/{session}", "", headers)
    except Exception as error:  # the delete still goes ahead; the caller sees no snapshot and fails its check
        log(f"SNAPSHOT-FAILED {session}: {type(error).__name__} {error}")
        return
    keep = ("type", "id", "name", "input", "is_error", "stop_reason", "stop_details", "tool_use_id")
    compact = []
    for e in events:
        item = {k: e[k] for k in keep if k in e}
        if "content" in e:
            item["text"] = " ".join(b.get("text", "") for b in e["content"] or [] if b.get("type") == "text")[:500]
        compact.append(item)
    print("SNAPSHOT " + json.dumps({"session": session, "status": info.get("status"), "usage": info.get("usage"),
                                    "events": compact}), flush=True)


class Broker(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close after each response, so a stream needs no length

    def log_message(self, *args):
        pass

    def refuse(self, status, reason):
        payload = json.dumps({"type": "error", "error": {"type": "permission_error",
                                                          "message": f"refused by the broker: {reason}"}}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def handle_any(self):
        raw_path, _, query = self.path.partition("?")
        path = raw_path.removeprefix("/anthropic")
        data = self.rfile.read(int(self.headers.get("content-length") or 0)) or None
        try:
            body = json.loads(data) if data else {}
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self.refuse(400, "the body is not a JSON object")
        slot = None
        if self.headers.get("anthropic-workspace-id"):
            reason = "only the default project"
        else:
            with lock:
                reason, slot = check(self.command, path, body)
        if reason:
            log(f"REFUSED {self.command} {path}: {reason}")
            return self.refuse(403, reason)

        headers = {k: self.headers[k] for k in FORWARD_HEADERS if self.headers.get(k)}
        if self.command == "DELETE":
            snapshot(path.rsplit("/", 1)[1], headers)
        # If this call fails without an answer, the reserved slot stays used: the create may have happened.
        res, conn = upstream(self.command, path, query, data, headers)
        note = ""
        if "text/event-stream" in (res.getheader("content-type") or ""):
            self.send_response(res.status)
            for name in ("content-type", "x-amzn-requestid", "request-id"):
                if res.getheader(name):
                    self.send_header(name, res.getheader(name))
            self.end_headers()
            while chunk := res.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        else:
            payload = res.read()
            payload, note = self.record_or_filter(path, payload, res.status, slot)
            self.send_response(res.status)
            for name in ("content-type", "x-amzn-requestid", "request-id", "retry-after", "x-should-retry"):
                if res.getheader(name):
                    self.send_header(name, res.getheader(name))
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        conn.close()
        log(f"{self.command} {path} -> {res.status} {res.getheader('x-amzn-requestid') or ''}{note}")

    def record_or_filter(self, path, payload, status, slot):
        """Records what a create made (or frees its slot), and cuts lists down to what this broker made."""
        with lock:
            if slot:
                reserved[slot] -= 1
            if status != 200:
                return payload, ""
            try:
                doc = json.loads(payload)
            except ValueError:
                return payload, ""
            if slot:
                made[slot].add(doc["id"])
                return payload, f" created {slot[:-1]} {doc['id']} {doc.get('name', '')}".rstrip()
            if self.command == "GET" and path in ("/v1/agents", "/v1/sessions") and isinstance(doc.get("data"), list):
                mine = made["agents" if path == "/v1/agents" else "sessions"]
                total = len(doc["data"])
                doc["data"] = [item for item in doc["data"] if item.get("id") in mine]
                return json.dumps(doc).encode(), f" (list: kept {len(doc['data'])} of {total})"
        return payload, ""

    do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = handle_any


if __name__ == "__main__":
    # Loopback unless told otherwise. build.py sets BROKER_HOST=0.0.0.0 inside the broker's container, on a Docker
    # network shared only with the tool runner, and publishes no port. On Linux the host itself can still reach a
    # container's IP on that network; see the README.
    host, port = os.environ.get("BROKER_HOST", "127.0.0.1"), int(os.environ.get("BROKER_PORT", "8080"))
    log(f"listening on {host}:{port}; prefix {PREFIX}; models {','.join(sorted(MODELS))}; region {REGION}")
    http.server.ThreadingHTTPServer((host, port), Broker).serve_forever()
