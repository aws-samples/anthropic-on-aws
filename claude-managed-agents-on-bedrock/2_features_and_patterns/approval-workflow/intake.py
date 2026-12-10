"""Step 1: the agent reviews each purchase request in its own session, then waits for a person.

For each request in data.json, opens a session, sends the request, and answers the agent's custom tool calls.
A request the agent rejects ends there. A request it approves ends with a ledger write that waits for a
person to allow it (`always_ask`). This script then leaves that session parked and goes on to the next one.
It writes state.json, which approve.py reads later, in another process, and logs to runs/<run_id>/.

    export AWS_PROFILE=<a role with ClaudeManagedAgentsCaller>  AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn>  RUNTIME_ARN=<stack output RuntimeArn>
    python intake.py [--only REQ-101,REQ-106]
"""
import argparse
import json
import os
import time
import uuid

from workflow import (DATA, LEDGER_INSTRUCTIONS, LEDGER_PREFIX, STATE_FILE, Conflict, DeliveryUnknown, ensure_agent,
                      follow, log_request_ids, now, once, outcome, run_dir, run_custom_tool, save_state, say,
                      send_once, text_of, usage_of)


def review(agent, store_id, state, request):
    """Runs one request's session until it parks on the ledger write or its turn ends. Fills in its state record.
    A send whose delivery is unknown is not sent again: the request is left with a problem for a person."""
    rid = request["request_id"]
    # The version ensure_agent() checked: an ID alone would run whatever version is latest when the session starts.
    session = once.beta.sessions.create(
        agent={"type": "agent", "id": agent.id, "version": agent.version},
        environment_id=os.environ["RUNTIME_ARN"], title=f"{rid} purchase review",
        metadata={"run_id": state["run_id"], "request_id": rid},
        resources=[{"type": "memory_store", "memory_store_id": store_id, "access": "read_write",
                    "instructions": LEDGER_INSTRUCTIONS}])
    record = state["requests"][rid] = {"session_id": session.id, "decision": None, "parked": False, "pending": None}
    save_state(state)  # before anything else, so cleanup.py can find the session
    say(f"{rid}: session {session.id}")
    try:
        follow_review(session, rid, record, request)
    except (DeliveryUnknown, Conflict) as error:
        record["problem"] = str(error)
        say(f"{rid}: {error}; not sent again, left for a person to look at")


def follow_review(session, rid, record, request):
    message = {"type": "user.message", "content": [{"type": "text", "text": json.dumps(request)}]}
    events = {}
    for event in follow(session.id, send=lambda: send_once(session.id, [message])):
        events[event.id] = event
        if event.type == "agent.custom_tool_use":
            say(f"{rid}: custom tool {event.name} {json.dumps(event.input)[:90]}")
            if event.name == "submit_decision":
                record["decision"] = event.input
        elif event.type == "agent.tool_use":
            say(f"{rid}: tool {event.name} ({event.evaluated_permission}) {json.dumps(event.input)[:90]}")
        elif event.type == "agent.message":
            say(f"{rid}: agent says: {text_of(event)[:100]}")
        elif event.type == "session.error":
            say(f"{rid}: error {event.error.message}")
        elif event.type == "session.status_terminated":
            record.update(outcome={"stop_reason": "terminated", "stop_details": None}, usage=usage_of(session.id))
            say(f"{rid}: the session was terminated")
            return
        elif event.type == "session.status_idle":
            if event.stop_reason.type != "requires_action":
                record.update(outcome=outcome(event), usage=usage_of(session.id))
                say(f"{rid}: turn ended ({event.stop_reason.type}" + (", refusal" if record["outcome"]["stop_details"]
                                                                      else "") + ")")
                return
            waiting = [events[i] for i in event.stop_reason.event_ids]
            answers = [{"type": "user.custom_tool_result", "custom_tool_use_id": e.id,
                        "content": [{"type": "text", "text": json.dumps(run_custom_tool(e.name, e.input))}]}
                       for e in waiting if e.type == "agent.custom_tool_use"]
            if answers:
                send_once(session.id, answers)
                continue
            # Only a person can go on. This example expects exactly one waiting call: the write of this request.
            path = f"{LEDGER_PREFIX}{rid}.json"
            if len(waiting) != 1 or waiting[0].name != "memory_write" or waiting[0].input.get("path") != path:
                record["problem"] = f"expected one memory_write to {path}, got " + ", ".join(
                    f"{e.name} {getattr(e, 'input', {}).get('path')}" for e in waiting)
                say(f"{rid}: {record['problem']}; left for a person to look at")
                return
            call = waiting[0]
            record.update(parked=True, parked_at=time.time(), parked_at_text=now(), usage=usage_of(session.id),
                          pending={"tool_use_id": call.id, "name": call.name, "input": call.input})
            say(f"{rid}: parked, waiting for a person to allow {call.name}")
            return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", help="comma-separated request IDs to run (default: all)")
    args = parser.parse_args()
    if STATE_FILE.exists():
        raise SystemExit("state.json exists from an earlier run. Run approve.py, or cleanup.py, first.")

    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    log_request_ids(run_dir(run_id) / "request-ids.log")
    say(f"run {run_id}: its files go to runs/{run_id}/")
    agent, created = ensure_agent()
    state = {"run_id": run_id, "agent_id": agent.id, "agent_version": agent.version, "agent_created": created,
             "memory_store_id": None, "started": now(), "requests": {}}
    save_state(state)
    # The ledger. A memory store stands in for your system of record: the service keeps it, outside every
    # container, and this script and approve.py can read it through the API.
    store = once.beta.memory_stores.create(name=f"cma-examples-approvals-ledger-{run_id}",
                                           description="Purchase ledger: one JSON entry per approved request.",
                                           metadata={"run_id": run_id})
    state["memory_store_id"] = store.id
    save_state(state)
    say(f"ledger memory store {store.id}")
    wanted = set(args.only.split(",")) if args.only else None
    for request in DATA["requests"]:
        if wanted and request["request_id"] not in wanted:
            continue
        review(agent, store.id, state, request)
        save_state(state)
    parked = [r for r, v in state["requests"].items() if v["parked"]]
    say(f"done: {len(state['requests'])} reviewed, {len(parked)} waiting for a person: {', '.join(parked)}")
    say("Run approve.py later. Waiting uses no model tokens, but each parked session's container can stay up, "
        "and AgentCore Runtime bills it, while it waits.")


if __name__ == "__main__":
    main()
