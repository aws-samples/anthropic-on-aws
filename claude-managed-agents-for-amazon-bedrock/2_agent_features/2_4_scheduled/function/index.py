"""2.4: the scheduled job. Opens a CMA session on a memory store, has Claude add 1 to /runs/count.md,
and logs the result.

EventBridge Scheduler invokes this function every minute while the schedule is on. The agent and
memory store come from its SSM parameter, as JSON.

Its CMA calls use the Anthropic Python SDK, bundled with this function at deploy time (see
requirements.txt). anthropic.AnthropicBedrock signs them with SigV4 as this function's role, from the
Lambda environment's credentials and AWS_REGION.
"""
import json
import os
import re
import time

import anthropic
import boto3

PROMPT = ("Scheduled run. Read /runs/count.md from your memory store (if it does not exist yet, the count is 0). "
          "Add 1 to the number, write the new number back to /runs/count.md as just the number, "
          "then reply with only the new number.")

# Created once per container and reused by later invocations. timeout is how long a quiet stream may
# go without an event before the SDK gives up. CMA creates are not idempotent, so no SDK retries.
client = anthropic.AnthropicBedrock(timeout=60, max_retries=0)


def run_turn(session_id, deadline):
    """Sends the prompt and reads the session's stream until the turn ends. Returns Claude's last message."""
    reply = ""
    # Open the stream first, then send, so the stream sees every event of the turn.
    with client.beta.sessions.events.stream(session_id) as stream:
        client.beta.sessions.events.send(session_id, events=[
            {"type": "user.message", "content": [{"type": "text", "text": PROMPT}]}])
        for event in stream:
            if event.type == "agent.message":
                reply = "".join(block.text for block in event.content if block.type == "text")
            elif event.type == "session.error":
                raise RuntimeError(f"session.error: {event.error}")
            elif event.type == "session.status_idle" and event.stop_reason.type != "requires_action":
                return reply
            if time.time() > deadline:
                break
    raise RuntimeError("the turn did not finish before the deadline")


def delete_session(session_id):
    for _ in range(10):  # a running session can't be deleted yet
        try:
            client.beta.sessions.delete(session_id)
            return
        except anthropic.NotFoundError:
            return
        except anthropic.APIStatusError:
            time.sleep(3)


def handler(event, context):
    settings = json.loads(boto3.client("ssm").get_parameter(Name=os.environ["AGENT_PARAMETER"])["Parameter"]["Value"])
    session_id, started = None, time.time()
    try:
        # The session inherits the agent's execution role, so this function needs no PassRole.
        session_id = client.beta.sessions.create(
            agent=settings["agent_id"], environment_id=os.environ["ENVIRONMENT_ID"], title="scheduled run",
            resources=[{"type": "memory_store", "memory_store_id": settings["memory_store_id"], "access": "read_write"}],
        ).id
        reply = run_turn(session_id, started + context.get_remaining_time_in_millis() / 1000 - 25)
        numbers = re.findall(r"\d+", reply)
        count = int(numbers[-1]) if numbers else None
        # scheduled.py looks for this line in the function's log group.
        print("RUN_RESULT " + json.dumps({"count": count, "reply": reply.strip()[:200], "session_id": session_id,
                                          "seconds": round(time.time() - started, 1)}))
        return {"count": count}
    finally:
        if session_id:
            delete_session(session_id)
