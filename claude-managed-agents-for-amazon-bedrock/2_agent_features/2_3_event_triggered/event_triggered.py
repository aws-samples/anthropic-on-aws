#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.3 Event-triggered sessions: a file landing in S3 starts a CMA session, and nothing else does.

    uv run 2_3_event_triggered/event_triggered.py

The script makes the triage agent, writes its ID to the SSM parameter the main stack's ticket
function reads, and uploads tickets/ticket-1042.txt to inbox/ in the stack's bucket. That is all it
does to start the work. S3 sends "Object Created" to EventBridge, the rule invokes the function, and
the function opens a session, reads Claude's answer, deletes the session and writes the answer to
outbox/ticket-1042.json.

It passes when the answer names order B-58213, which only the ticket holds, with an urgency of low,
medium or high, and the function's session is gone.
"""
import json
import os
import sys
import time

import anthropic

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import AGENT_PREFIX, MODEL, aws_session, cma_client, outputs, session_role  # noqa: E402  (also puts common/ on the path)
from cma_helpers import Checks, ensure_agent, log  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TICKET = "ticket-1042"
WAIT = 240  # seconds: an S3 event reaches EventBridge within seconds, then the function's first start

stack = outputs()  # TicketBucket, TicketAgentParameter, TicketFunctionLogs, ...
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
aws = aws_session(stack)  # the S3 and SSM calls below run as the caller role too
s3, ssm = aws.client("s3"), aws.client("ssm")
bucket = stack["TicketBucket"]

# 1. The agent the function runs. The function reads its ID on every invocation.
agent = ensure_agent(
    client, f"{AGENT_PREFIX}ticket-triage",
    model=MODEL,
    execution_identity=session_role(stack),
    system="You triage customer support tickets. Answer only with the JSON object you are asked for.",
    tools=[{"type": "agent_toolset_20260401", "default_config": {"enabled": False}}],
)
ssm.put_parameter(Name=stack["TicketAgentParameter"], Value=agent.id, Overwrite=True)
log(f"the ticket function will run {agent.id} (SSM {stack['TicketAgentParameter']})")

# 2. Upload the ticket. From here on, nothing on this machine takes part.
s3.delete_object(Bucket=bucket, Key=f"outbox/{TICKET}.json")
with open(os.path.join(HERE, "tickets", f"{TICKET}.txt"), "rb") as f:
    s3.put_object(Bucket=bucket, Key=f"inbox/{TICKET}.txt", Body=f.read(), ContentType="text/plain")
log(f"uploaded s3://{bucket}/inbox/{TICKET}.txt; waiting for outbox/{TICKET}.json")

# 3. Wait for the answer the function writes.
answer, started = None, time.time()
while answer is None and time.time() - started < WAIT:
    time.sleep(5)
    try:
        answer = json.loads(s3.get_object(Bucket=bucket, Key=f"outbox/{TICKET}.json")["Body"].read())
    except s3.exceptions.NoSuchKey:
        pass
if answer is None:
    sys.exit(f"FAIL: no outbox/{TICKET}.json after {WAIT} s. Read the function's log group {stack['TicketFunctionLogs']}")
log(f"the function answered after {time.time() - started:.0f} s:\n{json.dumps(answer, indent=2)}")

# 4. Check it.
checks = Checks()
triage = answer.get("triage") or {}
checks.check("the function ran a session and got an answer", "triage" in answer, answer.get("error", ""))
checks.check("the order ID came from the ticket", triage.get("order_id") == "B-58213", str(triage.get("order_id")))
checks.check("the urgency is low, medium or high", triage.get("urgency") in ("low", "medium", "high"), str(triage.get("urgency")))
try:
    client.beta.sessions.retrieve(answer.get("session_id"))
    checks.check("the function deleted its session", False, "the session still exists")
except anthropic.NotFoundError:  # the SDK's error for a 404
    checks.check("the function deleted its session", True)
log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
