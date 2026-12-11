#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.4 Scheduled sessions: EventBridge Scheduler runs a CMA session every minute, with no one at the
keyboard, and a memory store carries a count from one run to the next.

    uv run 2_4_scheduled/scheduled.py

The script makes a memory store and the counter agent, and writes both IDs to the SSM parameter
the main stack's counter function reads. Then it turns the schedule on, waits for two runs, and
turns it off again, also if you press Ctrl-C. Each run is a new session: the function opens it with
the store attached, Claude adds 1 to /runs/count.md, and the function logs the new count and
deletes the session.

It passes when two runs logged counts 1 and 2, and the store holds the count. The store is deleted at the end.
It takes about two minutes: a rate schedule runs at most once a minute.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import AGENT_PREFIX, MODEL, aws_session, cma_client, outputs, session_role  # noqa: E402  (also puts common/ on the path)
from cma_helpers import Checks, ensure_agent, log  # noqa: E402

WAIT = 200  # seconds for two runs: the first can start up to a minute after the schedule goes on

stack = outputs()  # ScheduleName, CounterAgentParameter, CounterFunctionLogs, ...
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
aws = aws_session(stack)  # the Scheduler, SSM and CloudWatch Logs calls below run as the caller role too
scheduler, ssm, logs = (aws.client(c) for c in ("scheduler", "ssm", "logs"))


def set_schedule(state):
    """Turns the schedule on or off. An update replaces the whole schedule, so send its fields back."""
    current = scheduler.get_schedule(Name=stack["ScheduleName"])
    keep = ("Name", "GroupName", "ScheduleExpression", "ScheduleExpressionTimezone", "FlexibleTimeWindow",
            "Target", "Description", "StartDate", "EndDate", "KmsKeyArn", "ActionAfterCompletion")
    scheduler.update_schedule(**{k: current[k] for k in keep if k in current}, State=state)
    log(f"schedule {stack['ScheduleName']} is {state}")


def runs_since(start_ms):
    """The RUN_RESULT lines the function logged since start_ms, oldest first."""
    found = logs.filter_log_events(logGroupName=stack["CounterFunctionLogs"], startTime=start_ms,
                                   filterPattern='"RUN_RESULT"').get("events", [])
    return [json.loads(e["message"].split("RUN_RESULT ", 1)[1]) for e in sorted(found, key=lambda e: e["timestamp"])]


# 1. The store, empty, and the agent. The function reads both IDs on every run.
agent = ensure_agent(
    client, f"{AGENT_PREFIX}scheduled-counter",
    model=MODEL,
    execution_identity=session_role(stack),
    system="You run as a scheduled job. Keep your state in your memory store.",
    tools=[{"type": "memory_toolset_20261030"}],
)
store = client.beta.memory_stores.create(name="scheduled-counter", description="2.4: the count of scheduled runs")
log(f"created memory store {store.id}")
ssm.put_parameter(Name=stack["CounterAgentParameter"], Overwrite=True,
                  Value=json.dumps({"agent_id": agent.id, "memory_store_id": store.id}))

checks, runs = Checks(), []
try:
    # 2. Turn the schedule on. From here on, nobody starts a session: the schedule does.
    started_ms = int(time.time() * 1000)
    set_schedule("ENABLED")
    deadline = time.time() + WAIT
    while len(runs) < 2 and time.time() < deadline:
        time.sleep(10)
        latest = runs_since(started_ms)
        for run in latest[len(runs):]:
            print(f"  run: count {run['count']} in {run['seconds']} s ({run['session_id']})")
        runs = latest
finally:
    # 3. Off again, so nothing keeps running after the sample.
    set_schedule("DISABLED")

counts = [r["count"] for r in runs[:2]]
checks.check("the schedule started two runs by itself", len(runs) >= 2, f"{len(runs)} runs in {WAIT} s")
checks.check("the count went 1, then 2: the second run read what the first wrote", counts == [1, 2], str(counts))
stored = [m for m in client.beta.memory_stores.memories.list(store.id, view="full", limit=20)
          if m.type == "memory" and m.path == "/runs/count.md"]
held = (stored[0].content or "").strip() if stored else "nothing"
# A run that started just before the schedule went off may have added one more.
checks.check("the store holds the count", held.isdigit() and int(held) >= 2, f"/runs/count.md: {held}")

client.beta.memory_stores.delete(store.id)
log(f"deleted memory store {store.id}")
log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
