#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.9 S3: an agent reads skills from S3 through S3 Files, and writes its work to an S3 folder of
its own, which no other session can reach.

    uv run 2_9_s3/s3_folders.py

Needs the S3 stack. Its runtime mounts the bucket's skills/ folder at /mnt/skills for every
session, through S3 Files, read-only. Each session also names its own folder,
outputs/{session_id}/, as an s3_mount resource at /mnt/outputs.

1. Read. The script puts revision 1 of a ticket-triage skill in the bucket and waits until a
   session sees it on the mount. A session triages a ticket by the skill, and cannot write to
   /mnt/skills.
2. Write. The same session saved its triage to /mnt/outputs. The script reads it from
   outputs/<session id>/ in the bucket.
3. Change. The script puts revision 2 in the bucket. A new session follows it, with no new image.
4. Isolation. A session that names the first session's folder is refused: the runtime role may
   reach outputs/<its own session id>/ only.

It passes when every check does. Waiting for S3 Files to copy a change in can take a few minutes.
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import (AGENT_PREFIX, MODEL, REGION, TOOLSET, aws_session, cma_client, outputs, session,  # noqa: E402
                      session_role, tool_results)  # (also puts common/ on the path)
from cma_helpers import Checks, ensure_agent, log, run_turn, text_of  # noqa: E402

SYNC_TIMEOUT = 900  # seconds to wait for a change in the bucket to reach the S3 Files mount
TICKET = ("Ticket 8812: Customers in the EU cannot complete card payments since 10:05 UTC. "
          "About a third of checkouts fail with 'issuer unavailable'.")
SKILL = """---
name: ticket-triage
description: How the support team triages a ticket. Use it whenever you are asked to triage one.
---

# Ticket triage, revision {rev}

Answer with exactly one line, and nothing else:

`TRIAGE rev {rev}: <priority> <team>`

- Priority is P1 when customers cannot pay, P2 when a feature is broken but there is a way around
  it, and P3 otherwise.
- Team is {teams}.
"""
TEAMS = {1: "`payments` for anything about paying, and `support` for everything else",
         2: "`payments-eu` for paying in the EU, `payments` for paying anywhere else, and `support` for everything else"}


def put_skill(rev):
    s3.put_object(Bucket=bucket, Key="skills/ticket-triage/SKILL.md", ContentType="text/markdown",
                  Body=SKILL.format(rev=rev, teams=TEAMS[rev]).encode())
    log(f"put revision {rev} of skills/ticket-triage/SKILL.md in s3://{bucket}")


def own_folder():
    """This session's own folder: the service fills in {session_id} when it creates the session."""
    return [{"type": "s3_mount", "s3_uri": f"s3://{bucket}/outputs/{{session_id}}/", "region": REGION,
             "mount_path": "/mnt/outputs", "mount_as": "read_write", "is_output": True,
             "description": "Your own folder in S3. Save your finished work here."}]


def wait_for_revision(rev):
    """Seconds until a new session sees revision rev on /mnt/skills, or None."""
    started = time.time()
    with session(client, agent, s3_stack["RuntimeArn"], title=f"s3: wait for revision {rev}") as sid:
        while time.time() - started < SYNC_TIMEOUT:
            turn = run_turn(client, sid, "Run this with bash and reply with only its output: "
                                      "`grep -o 'revision [0-9]*' /mnt/skills/ticket-triage/SKILL.md`", quiet=True)
            if f"revision {rev}" in " ".join(text_of(e.content) for e in tool_results(turn)):
                return int(time.time() - started)
            log(f"revision {rev} is not on the mount yet; trying again in 20 s")
            time.sleep(20)
    return None


s3_stack = outputs(os.environ["S3_STACK"])  # RuntimeArn, BucketName
stack = outputs()                           # the main stack: CallerRoleArn, SessionRoleArn
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
s3, bucket = aws_session(stack).client("s3"), s3_stack["BucketName"]  # S3, as the caller role too
agent = ensure_agent(
    client, f"{AGENT_PREFIX}s3-triage",
    model=MODEL,
    execution_identity=session_role(stack),
    system="You help the support team. Use your skills.",
    tools=[TOOLSET],
    # The skills folder is the S3 Files mount. The service lists the skills it finds there.
    skills=[{"type": "sandbox_path", "path": "/mnt/skills"}],
)
checks = Checks()

print("\n1. Read: a skill from S3, through S3 Files")
put_skill(1)
seconds = wait_for_revision(1)
checks.check("revision 1 reached the mount", seconds is not None, f"after {seconds} s")
with session(client, agent, s3_stack["RuntimeArn"], title="s3: triage", resources=own_folder()) as first:
    turn = run_turn(client, first, f"Triage this ticket, then save your one-line answer to /mnt/outputs/triage.md.\n\n{TICKET}")
    checks.check("the triage follows revision 1", re.search(r"TRIAGE rev 1: P1 payments\b", turn.last_message()),
                 turn.last_message()[:120])
    turn = run_turn(client, first, "Run this with bash and reply with only its output: "
                                "`echo test > /mnt/skills/ticket-triage/NOTES.md; echo EXIT=$?`")
    output = " ".join(text_of(e.content) for e in tool_results(turn))
    checks.check("the S3 Files mount is read-only", "EXIT=0" not in output and "EXIT=" in output, " ".join(output.split())[:120])

print("\n2. Write: the session's own s3_mount folder")
saved = s3.list_objects_v2(Bucket=bucket, Prefix=f"outputs/{first}/").get("Contents", [])
text = s3.get_object(Bucket=bucket, Key=saved[0]["Key"])["Body"].read().decode() if saved else ""
checks.check(f"the triage is in s3://{bucket}/outputs/{first}/", "TRIAGE rev 1" in text,
             ", ".join(o["Key"] for o in saved) or "nothing there")

print("\n3. Change: revision 2 of the skill, with no new image")
put_skill(2)
seconds = wait_for_revision(2)
checks.check("revision 2 reached the mount", seconds is not None, f"after {seconds} s")
with session(client, agent, s3_stack["RuntimeArn"], title="s3: triage again") as second:
    turn = run_turn(client, second, f"Triage this ticket.\n\n{TICKET}")
    checks.check("the triage follows revision 2", re.search(r"TRIAGE rev 2: P1 payments-eu\b", turn.last_message()),
                 turn.last_message()[:120])

print("\n4. Isolation: a session names the first session's folder")
other = [{"type": "s3_mount", "s3_uri": f"s3://{bucket}/outputs/{first}/", "region": REGION,
          "mount_path": "/mnt/outputs", "mount_as": "read_only"}]
# The caller may name the folder. The runtime role, signed for this other session, may not reach it,
# so the tool runner cannot mount it and the turn ends before the model is called.
with session(client, agent, s3_stack["RuntimeArn"], title="s3: another session's folder", resources=other) as intruder:
    turn = run_turn(client, intruder, "List the files in /mnt/outputs.")
errors = [e.error for e in turn.of_type("session.error")]
checks.check("the mount was refused with s3_access_denied_error",
             any(e.type == "s3_access_denied_error" for e in errors),
             "; ".join(f"{e.type} at {getattr(e, 'path', None)}" for e in errors) or f"no error; the turn ended {turn.stop}")

log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
