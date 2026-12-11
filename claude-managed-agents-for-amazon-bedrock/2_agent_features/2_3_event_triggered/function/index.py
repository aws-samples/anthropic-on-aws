"""2.3: starts a CMA session for each ticket that lands in the bucket's inbox/.

EventBridge invokes this function on S3 "Object Created" under inbox/. It reads the ticket, opens a
session with the agent named in its SSM parameter, asks Claude for a JSON triage, deletes the
session, and writes the answer to outbox/<ticket>.json.

Its CMA calls use the Anthropic Python SDK, bundled with this function at deploy time (see
requirements.txt). anthropic.AnthropicBedrock signs them with SigV4 as this function's role, from the
Lambda environment's credentials and AWS_REGION.
"""
import json
import os
import time

import anthropic
import boto3

PROMPT = """A customer ticket arrived. Reply with one JSON object and nothing else, with these keys:
ticket_id, customer, order_id, summary (one sentence), urgency (low, medium or high), reason (one sentence).
Use null for anything the ticket doesn't say.

ticket_id: {ticket_id}
---
{text}"""
TURN_DEADLINE = 150  # seconds; the function's timeout is 180

# Created once per container and reused by later invocations. timeout is how long a quiet stream may
# go without an event before the SDK gives up. CMA creates are not idempotent, so no SDK retries.
client = anthropic.AnthropicBedrock(timeout=60, max_retries=0)


def ask(session_id, text, deadline):
    """Sends one message and reads the session's stream until the turn ends. Returns Claude's last reply."""
    reply = None
    # Open the stream first, then send, so the stream sees every event of the turn.
    with client.beta.sessions.events.stream(session_id) as stream:
        client.beta.sessions.events.send(session_id, events=[
            {"type": "user.message", "content": [{"type": "text", "text": text}]}])
        for event in stream:
            if event.type == "agent.message":
                reply = "".join(block.text for block in event.content if block.type == "text")
            elif event.type == "session.status_terminated":
                raise RuntimeError("the session ended before Claude answered")
            elif event.type == "session.status_idle" and reply is not None:
                return reply
            if time.time() > deadline:
                break
    raise RuntimeError(f"no answer after {TURN_DEADLINE} s")


def delete_session(session_id):
    for _ in range(10):  # a running session can't be deleted yet
        try:
            client.beta.sessions.delete(session_id)
            return True
        except anthropic.NotFoundError:
            return True
        except anthropic.APIStatusError:
            time.sleep(3)
    return False


def handler(event, context):
    bucket, key = event["detail"]["bucket"]["name"], event["detail"]["object"]["key"]
    if bucket != os.environ["BUCKET"] or not key.startswith("inbox/") or not key.endswith(".txt"):
        print(f"ignored {bucket}/{key}")
        return {"ignored": key}
    ticket_id = key.rsplit("/", 1)[-1][:-len(".txt")]
    s3 = boto3.client("s3")
    text = s3.get_object(Bucket=bucket, Key=key)["Body"].read(20_000).decode("utf-8", "replace")
    agent_id = boto3.client("ssm").get_parameter(Name=os.environ["AGENT_PARAMETER"])["Parameter"]["Value"]

    result, session_id, started = {"ticket": key}, None, time.time()
    try:
        # The session inherits the agent's execution role, so this function needs no PassRole.
        session_id = client.beta.sessions.create(agent=agent_id, environment_id=os.environ["ENVIRONMENT_ID"],
                                                 title=f"ticket {ticket_id}").id
        result["session_id"] = session_id
        print(f"session {session_id} for {key}")
        reply = ask(session_id, PROMPT.format(ticket_id=ticket_id, text=text), started + TURN_DEADLINE)
        result["triage"] = json.loads(reply[reply.find("{"):reply.rfind("}") + 1])
    except Exception as error:  # write the error, so whoever waits for the answer sees it
        result["error"] = str(error)[:500]
        print(f"error: {result['error']}")
    finally:
        if session_id:
            result["session_deleted"] = delete_session(session_id)
    result["seconds"] = round(time.time() - started, 1)
    out_key = f"outbox/{ticket_id}.json"
    s3.put_object(Bucket=bucket, Key=out_key, Body=json.dumps(result, indent=2).encode(), ContentType="application/json")
    print(f"wrote {out_key} in {result['seconds']} s")
    return {"outbox": out_key, "ok": "triage" in result}
