"""Breaks first_agent.py on purpose, to show that it recovers or cleans up. Takes first_agent.py's arguments too.

    python3 recovery_drills.py drop-stream [--self-hosted]     # the stream drops after the send, before any event
    python3 recovery_drills.py stop-mid-turn [--self-hosted]   # the app fails while the session is running

drop-stream: the first stream waits 12 s, while the turn runs and ends unseen, then raises a connection error
before its first event. The run must still print each event once and end with end_turn.
stop-mid-turn: the app raises an error after the first tool call. Cleanup must interrupt the running session,
wait until it stops, and delete it.
Both then check that the session is gone (404). Exit 0 means the drill passed.
"""
import sys
import time

from anthropic import APIConnectionError, NotFoundError

import first_agent


class Drill(Exception):
    pass


def drop_stream():
    events = first_agent.client.beta.sessions.events
    real, opened = events.stream, []

    def stream(session_id, **options):
        live = real(session_id, **options)
        opened.append(session_id)
        if len(opened) > 1:
            return live

        class Dropped:
            def __iter__(self):
                time.sleep(12)  # the turn runs, and ends, while nobody listens
                live.close()
                first_agent.say("drill: the stream drops before its first event")
                raise APIConnectionError(message="drill: stream dropped", request=live.response.request)
                yield  # noqa: unreachable; makes this a generator

            def close(self):
                live.close()

        return Dropped()

    events.stream = stream


def stop_mid_turn():
    real_show = first_agent.show

    def show(event):
        real_show(event)
        if event.type == "agent.tool_use":
            raise Drill("drill: the app failed after the first tool call, while the session ran")

    first_agent.show = show


drills = {"drop-stream": drop_stream, "stop-mid-turn": stop_mid_turn}
if len(sys.argv) < 2 or sys.argv[1] not in drills:
    raise SystemExit(f"usage: python3 recovery_drills.py {{{','.join(drills)}}} [first_agent.py options]")
drills[sys.argv.pop(1)]()

real_end, ended = first_agent.end_session, []


def end_session(session):
    ended.append(session.id)
    real_end(session)


first_agent.end_session = end_session
try:
    first_agent.main()
except Drill as error:
    print(f"\n{error}")
if not ended:
    raise SystemExit("drill FAILED: no session reached cleanup")
for session_id in ended:
    try:
        first_agent.client.beta.sessions.retrieve(session_id)
        raise SystemExit(f"drill FAILED: {session_id} still exists")
    except NotFoundError:
        print(f"checked: {session_id} is gone (404)")
print("drill passed")
