"""The conversation outlives the container; the files don't.

Turn 1 writes a file in the session's working directory. Then the session sits idle past the runtime's
idle timeout (`idleRuntimeSessionTimeout`, 900 s on our runtime), and AgentCore stops its container. Turn 2
asks for the file. The agent still remembers turn 1, because the conversation lives in the service, but the
file is gone, because the next turn starts a new, empty container.

    python files_vs_conversation.py --wait 960
"""
import argparse
import os
import time

from common import (AGENT_NAME, client, delete_session, ensure_agent, header, limiter, once, run_turn, say,
                    text_of, usage_line)

WRITE = ("Use bash to write the line 'ticket 4817 approved by Dana' to /mnt/workspace/notes.txt and print "
         "`hostname` and `cat /proc/sys/kernel/random/boot_id`. Then reply 'saved'.")
READ = ("Earlier you saved a note. First tell me, from memory, what the note said. Then use bash to run "
        "`cat /mnt/workspace/notes.txt; hostname; cat /proc/sys/kernel/random/boot_id` and report exactly what it "
        "prints.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--wait", type=int, default=960, help="seconds to stay idle between the turns")
    args = p.parse_args()

    header("files_vs_conversation.py")
    agent = ensure_agent()
    session = limiter.call(once.beta.sessions.create, agent=agent.id, environment_id=os.environ["RUNTIME_ARN"],
                           title=f"{AGENT_NAME} files", metadata={"part": "files"})
    say(f"session {session.id}")
    try:
        say("--- turn 1: write the file")
        run_turn(session.id, WRITE)  # exits 1 if the turn doesn't end well; finally still deletes the session

        say(f"--- idle for {args.wait} s (the runtime stops an idle container after 900 s)")
        time.sleep(args.wait)
        say(f"session status after the wait: {client.beta.sessions.retrieve(session.id).status}")

        say("--- turn 2: what was in the file?")
        events = run_turn(session.id, READ)
        answer = [e for e in events if e.type == "agent.message"]
        say("final answer: " + (text_of(answer[-1].content) if answer else "(none)"))
        say(f"summary: {usage_line(session.id)}")
    finally:
        delete_session(session.id)


if __name__ == "__main__":
    main()
