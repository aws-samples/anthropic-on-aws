#!/usr/bin/env python3
"""Find Claude Managed Agents sessions that wait for a person, and answer them.

A tool whose permission policy is always_ask stops the turn before it runs. The session goes idle
until someone sends a user.tool_confirmation. Nothing needs to hold a stream open in the meantime.
This script is the other end of that wait:

    python3 approvals.py                              # list every tool call that waits (read only)
    python3 approvals.py allow SESSION_ID EVENT_ID    # let one call run
    python3 approvals.py deny  SESSION_ID EVENT_ID --message "PO is not signed"

It needs boto3 and credentials for a role that can list sessions, list their events and send
events (the ClaudeManagedAgentsCaller policy from the tool runner bundle is enough). The Region
comes from --region, AWS_REGION or your profile.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

HEADERS = {"content-type": "application/json", "anthropic-version": "2023-06-01",
           "anthropic-beta": "managed-agents-2026-04-01"}
TOOL_CALLS = ("agent.tool_use", "agent.mcp_tool_use")
RELEVANT = TOOL_CALLS + ("agent.custom_tool_use", "user.tool_confirmation", "user.custom_tool_result")


class ApiError(Exception):
    def __init__(self, method, path, status, body):
        super().__init__(f"{method} {path} -> {status}: {body}")
        self.status = status


class Api:
    """A small signed client for https://bedrock.{region}.amazonaws.com/anthropic/v1."""

    def __init__(self, region=None):
        self.session = boto3.Session(region_name=region)
        self.region = self.session.region_name
        if not self.region:
            raise SystemExit("No Region. Pass --region or set AWS_REGION.")
        self.endpoint = f"https://bedrock.{self.region}.amazonaws.com/anthropic/v1"

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(5):
            request = AWSRequest(method=method, url=f"{self.endpoint}/{path}", data=data, headers=dict(HEADERS))
            SigV4Auth(self.session.get_credentials().get_frozen_credentials(), "bedrock", self.region).add_auth(request)
            signed = urllib.request.Request(request.url, data=data, headers=dict(request.headers), method=method)
            try:
                with urllib.request.urlopen(signed, timeout=60) as response:
                    text = response.read()
                return json.loads(text) if text else {}
            except urllib.error.HTTPError as error:
                detail = error.read().decode()
                # Retry throttling and overload on reads only. A send is not idempotent.
                if method != "GET" or error.code not in (429, 503, 529) or attempt == 4:
                    raise ApiError(method, path, error.code, detail) from None
                time.sleep(2 ** attempt)

    def pages(self, path, **query):
        """Every item of a list, following next_page."""
        page = None
        while True:
            params = [(k, v) for k, values in query.items() for v in (values if isinstance(values, list) else [values])]
            if page:
                params.append(("page", page))
            result = self.call("GET", f"{path}?{urllib.parse.urlencode(params)}" if params else path)
            yield from result.get("data", [])
            page = result.get("next_page")
            if not page:
                return


def last_status(events_newest_first):
    """The newest session.status_* event, or None."""
    return next((e for e in events_newest_first if e.get("type", "").startswith("session.status_")), None)


def pending_calls(status_event, events):
    """The tool calls a requires_action idle still waits on a person for.

    Leaves out a call the service already allowed (a coordinator session can go idle on one of
    those while a called agent's tool runs), a call that already has an answer, and a custom tool
    call, which needs a result from your application and not a yes or no.
    """
    stop = (status_event or {}).get("stop_reason") or {}
    if (status_event or {}).get("type") != "session.status_idle" or stop.get("type") != "requires_action":
        return []
    by_id = {e["id"]: e for e in events}
    answered = {e.get("tool_use_id") for e in events if e.get("type") == "user.tool_confirmation"}
    waiting = []
    for event_id in stop.get("event_ids", []):
        event = by_id.get(event_id)
        if event is None or event.get("type") not in TOOL_CALLS:
            continue
        if event.get("evaluated_permission") == "allow" or event_id in answered:
            continue
        waiting.append(event)
    return waiting


def waiting_sessions(api):
    """(session, status event, pending calls) for every idle session that waits on a confirmation."""
    for session in api.pages("sessions", limit=100):
        if session.get("status") != "idle" or session.get("archived_at"):
            continue
        sid = session["id"]
        newest = api.call("GET", f"sessions/{sid}/events?order=desc&limit=50").get("data", [])
        status = last_status(newest)
        if not status or (status.get("stop_reason") or {}).get("type") != "requires_action":
            continue
        events = list(api.pages(f"sessions/{sid}/events", **{"limit": 1000, "types[]": list(RELEVANT)}))
        calls = pending_calls(status, events)
        if calls:
            yield session, status, calls


def waited(since):
    try:
        then = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return "unknown"
    minutes = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h" if minutes < 2880 else f"{minutes // 1440} d"


def show_input(event, width=300):
    value = event.get("input", {})
    if isinstance(value, dict) and set(value) == {"command"}:
        value = value["command"]
    text = value if isinstance(value, str) else json.dumps(value)
    text = " ".join(text.split())
    return text if len(text) <= width else text[:width] + " ..."


def list_waiting(api):
    count = 0
    for session, status, calls in waiting_sessions(api):
        agent = (session.get("agent") or {}).get("id", "?")  # a session summary carries the agent's ID, not its name
        print(f"\n{session['id']}  agent: {agent}  title: {session.get('title') or '-'}"
              f"  waiting: {waited(status.get('processed_at') or status.get('created_at'))}")
        for call in calls:
            count += 1
            server = f" ({call['mcp_server_name']})" if call.get("mcp_server_name") else ""
            print(f"  {call['id']}  {call.get('name')}{server}: {show_input(call)}")
    print(f"\n{count} tool call(s) waiting for a person in {api.region}." if count
          else f"Nothing is waiting for a person in {api.region}.")
    if count:
        print("Answer one with: approvals.py allow|deny SESSION_ID EVENT_ID")
    return count


def decide(api, verdict, session_id, event_id, message=None):
    """Answers one waiting call, after checking that it really is waiting."""
    newest = api.call("GET", f"sessions/{session_id}/events?order=desc&limit=50").get("data", [])
    events = list(api.pages(f"sessions/{session_id}/events", **{"limit": 1000, "types[]": list(RELEVANT)}))
    calls = {c["id"]: c for c in pending_calls(last_status(newest), events)}
    if event_id not in calls:
        raise SystemExit(f"{event_id} is not waiting for a confirmation in {session_id}. "
                         f"Waiting now: {', '.join(calls) or 'nothing'}.")
    reply = {"type": "user.tool_confirmation", "tool_use_id": event_id, "result": verdict}
    if verdict == "deny" and message:
        reply["deny_message"] = message
    api.call("POST", f"sessions/{session_id}/events", {"events": [reply]})  # one confirmation per request
    call = calls[event_id]
    print(f"{'allowed' if verdict == 'allow' else 'denied'} {call.get('name')}: {show_input(call, 120)}")
    print("The session goes on by itself. Read its result with the console or GET sessions/{id}/events.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--region")
    sub = parser.add_subparsers(dest="command")
    for verdict in ("allow", "deny"):
        p = sub.add_parser(verdict)
        p.add_argument("session_id")
        p.add_argument("event_id")
        if verdict == "deny":
            p.add_argument("--message", help="what the agent is told about why")
    args = parser.parse_args(argv)
    api = Api(args.region)
    try:
        if args.command in ("allow", "deny"):
            decide(api, args.command, args.session_id, args.event_id, getattr(args, "message", None))
        else:
            list_waiting(api)
    except ApiError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
