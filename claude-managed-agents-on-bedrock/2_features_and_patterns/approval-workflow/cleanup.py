"""Deletes what intake.py made for one run: its sessions and its ledger memory store.

    python cleanup.py                 # the run in state.json
    python cleanup.py --archive-agent # also archive the agent, if this run created it (agents can't be deleted)

A running session can't be deleted: it is interrupted, then deleted once it stops. Cleanup goes on past a failure,
lists what is left, and keeps state.json until nothing is. The run's files stay in runs/<run_id>/.
"""
import argparse
import json
import time

from anthropic import NotFoundError

from workflow import STATE_FILE, client, once, run_dir


def delete_session(session_id, deadline=60):
    status = client.beta.sessions.retrieve(session_id).status
    if status in ("running", "rescheduling"):
        once.beta.sessions.events.send(session_id, events=[{"type": "user.interrupt"}])
        start = time.monotonic()
        while status in ("running", "rescheduling"):
            if time.monotonic() - start > deadline:
                raise TimeoutError(f"still {status} {deadline} s after the interrupt")
            time.sleep(2)
            status = client.beta.sessions.retrieve(session_id).status
        print(f"  {session_id} was running: interrupted, {status} after {time.monotonic() - start:.0f} s")
    once.beta.sessions.delete(session_id)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive-agent", action="store_true")
    args = parser.parse_args()
    if not STATE_FILE.exists():
        raise SystemExit("no state.json: nothing to clean up")
    state = json.loads(STATE_FILE.read_text())
    left = []

    def attempt(what, action):
        try:
            action()
            print(f"done: {what}")
        except NotFoundError:
            print(f"already gone: {what}")
        except Exception as error:  # keep going, and report it
            left.append(what)
            print(f"FAILED: {what}: {type(error).__name__}: {error}")

    for rid, rec in state["requests"].items():
        attempt(f"delete session {rec['session_id']} ({rid})", lambda sid=rec["session_id"]: delete_session(sid))
    if state.get("memory_store_id"):
        attempt(f"delete memory store {state['memory_store_id']}",
                lambda: once.beta.memory_stores.delete(state["memory_store_id"]))
    if args.archive_agent and state.get("agent_created"):
        attempt(f"archive agent {state['agent_id']}", lambda: once.beta.agents.archive(state["agent_id"]))
    elif args.archive_agent:
        print(f"left agent {state['agent_id']} as it is: this run reused it and didn't create it")
    if left:
        print(f"left over: {'; '.join(left)}. state.json is kept; run cleanup.py again.")
        raise SystemExit(1)
    STATE_FILE.rename(run_dir(state["run_id"]) / "state.json")
    print(f"nothing left; moved state.json to runs/{state['run_id']}/state.json")


if __name__ == "__main__":
    main()
