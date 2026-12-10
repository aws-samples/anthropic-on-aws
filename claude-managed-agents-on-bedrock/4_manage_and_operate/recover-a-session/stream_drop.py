"""The event stream drops mid-turn. Resume with no gap and no duplicate.

A stream can close at any time: a network blip, a proxy, a deploy of your app, or the service closing a stream
that carried no event for 10 minutes. The session goes on without you. To resume:

1. Reopen the stream first, so nothing that happens from now on is missed.
2. Then list the events since the last one you saw (`created_at_gte` its `processed_at`), to catch up on what
   happened while you were away.
3. Skip every event ID you have already handled, from the list and from the stream.

This script closes the stream on purpose after the second tool call, waits while the turn goes on, resumes, and
at the end checks what it printed against the session's full event list.

    python stream_drop.py
"""
import os
import time

from common import (AGENT_NAME, check_turn, client, delete_session, ensure_agent, header, limiter, line, once,
                    say, send_message, turn_ended, usage_line)

TASK = ("Run these five bash commands one at a time, one tool call each, and don't combine them: "
        "`sleep 3; echo step 1`, `sleep 3; echo step 2`, `sleep 3; echo step 3`, `sleep 3; echo step 4`, "
        "`sleep 3; echo step 5`. Then reply 'all five done'.")


def main():
    header("stream_drop.py")
    agent = ensure_agent()
    session = limiter.call(once.beta.sessions.create, agent=agent.id, environment_id=os.environ["RUNTIME_ARN"],
                           title=f"{AGENT_NAME} stream-drop", metadata={"part": "stream-drop"})
    say(f"session {session.id}")
    try:
        ok = drop_and_resume(session)
        say(f"summary: {usage_line(session.id)}")
    finally:
        delete_session(session.id)
    if not ok:
        raise SystemExit("CHECK FAILED: events were missed, repeated or out of order")


def drop_and_resume(session):
    handled, order, last, end = set(), [], None, None
    replayed = from_list = 0

    def handle(event, source):
        nonlocal last, end
        if event.id in handled:
            return False
        handled.add(event.id)
        order.append(event.id)
        last = event
        say(f"[{source:6}] {event.id[-8:]} {line(event)}")
        if turn_ended(event):
            end = event
            return True
        return False

    # The turn boundary: events already in the session belong to earlier turns (none in this new session).
    earlier = {e.id for e in client.beta.sessions.events.list(session.id)}

    # First connection: open, send, read until the second tool call, then drop it.
    stream = client.beta.sessions.events.stream(session.id)
    send_message(session.id, TASK)
    tool_calls = 0
    for event in stream:
        if handle(event, "stream"):
            break  # the turn ended before the second tool call
        if event.type == "agent.tool_use":
            tool_calls += 1
            if tool_calls == 2:
                break
    stream.close()  # the connection is gone; the turn goes on
    say("--- stream closed mid-turn; waiting 10 s while the turn goes on")
    time.sleep(10)

    # Resume: reopen first, then catch up from the list, then read the stream.
    say("--- resume")
    stream = client.beta.sessions.events.stream(session.id)
    done = False
    # If no event arrived before the drop, there is no `last`: list the whole session and skip earlier turns.
    backlog = (client.beta.sessions.events.list(session.id, created_at_gte=last.processed_at) if last
               else client.beta.sessions.events.list(session.id))
    for event in backlog:
        if event.id in handled or event.id in earlier:
            continue  # created_at_gte includes the last event we saw, and maybe others with the same time
        from_list += 1
        done = handle(event, "list") or done
    if not done:
        for event in stream:
            if event.id in handled:
                replayed += 1
                continue
            if handle(event, "stream"):
                break
    stream.close()
    check_turn(end)  # exits 1 on a refusal, retries_exhausted or a terminated session

    # Check: every event in the session printed exactly once, in the session's order.
    listed = [e.id for e in client.beta.sessions.events.list(session.id)]
    gaps = [i for i in listed if i not in handled]
    dupes = len(order) - len(set(order))
    say(f"--- check: {len(listed)} events in the session, {len(order)} printed, {len(gaps)} missing, "
        f"{dupes} printed twice, same order: {order == listed}")
    say(f"caught up {from_list} event(s) from the list; the reopened stream repeated {replayed} event(s) "
        "we already had (skipped)")
    return not gaps and not dupes and order == listed


if __name__ == "__main__":
    main()
