#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.5 Session storage: a session's files outlast its container.

    uv run 2_5_session_storage/session_storage.py

AgentCore stops an idle session's container, and the session's next turn starts in a new one. The
main stack has two runtimes that differ only in session storage. The script runs the same session
on both, at the same time:

  turn 1   writes files to the working directory, /mnt/workspace, with bash and with the write
           tool, and a marker to /tmp
  wait     until AgentCore has stopped the idle container
  turn 2   reads them back, in the same session

The /tmp marker must be gone on both, which shows the container was replaced. On the runtime with
session storage the files must be back; on the control runtime they must be gone. The checks read
the commands' output from the tool results, not what the agent says. It takes about 8 minutes.
"""
import os
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import AGENT_PREFIX, MODEL, TOOLSET, cma_client, outputs, session, session_role, tool_results  # noqa: E402  (also puts common/ on the path)
from cma_helpers import Checks, ensure_agent, log, run_turn, text_of  # noqa: E402

# The tool runner reports itself busy to AgentCore for as long as a turn lease lasts, up to five
# minutes, and the lease runs past the end of the turn. The idle timeout (60 s in the main stack)
# starts only after that. So wait for both, plus a margin.
WAIT = 300 + 60 + 90

WRITE = """set -u
mkdir -p /mnt/workspace/project
head -c 8388608 /dev/urandom > /mnt/workspace/project/blob.bin && echo "BLOB=$(sha256sum /mnt/workspace/project/blob.bin | cut -c1-16)"
echo "MOUNT=$(awk '$2 == "/mnt/workspace" {print $3}' /proc/mounts)"
echo here > /tmp/marker && echo TMP=written"""
READ = """echo "BLOB=$( [ -f /mnt/workspace/project/blob.bin ] && sha256sum /mnt/workspace/project/blob.bin | cut -c1-16 || echo missing)"
if [ -e /tmp/marker ]; then echo TMP=present; else echo TMP=gone; fi"""


def values(turn):
    """KEY=value lines from the turn's tool results, later lines winning."""
    found = {}
    for event in tool_results(turn):
        for key, value in re.findall(r"^([A-Z]+)=(.*)$", text_of(event.content), re.M):
            found[key] = value.strip()
    return found


def run_on(label, runtime_arn):
    nonce = uuid.uuid4().hex[:12]
    with session(client, agent, runtime_arn, title=f"session storage: {label}") as sid:
        first = run_turn(client, sid, f"1. Run this with bash:\n```\n{WRITE}\n```\n"
                                   f"2. Use the write tool to write /mnt/workspace/notes.md containing `nonce {nonce}`.\n"
                                   "Then reply DONE.", quiet=True)
        log(f"[{label}] turn 1: {values(first)}; waiting {WAIT} s for AgentCore to stop the idle container")
        time.sleep(WAIT)
        second = run_turn(client, sid, f"1. Run this with bash:\n```\n{READ}\n```\n"
                                    "2. Use the read tool to read /mnt/workspace/notes.md, and reply with what it says "
                                    "or the error it gives.", quiet=True)
        notes = " ".join(text_of(e.content) for e in tool_results(second))
        log(f"[{label}] turn 2: {values(second)}")
    return {"first": first, "second": second, "before": values(first), "after": values(second),
            "notes_back": nonce in notes}


stack = outputs()  # RuntimeArn (session storage), ControlRuntimeArn (none), ...
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(
    client, f"{AGENT_PREFIX}storage-probe",
    model=MODEL,
    execution_identity=session_role(stack),
    system=("You run commands for a test harness. Run each command with bash exactly as written, in one call. "
            "When asked to use a file tool, use that tool and no other. Do not explain the output."),
    tools=[TOOLSET],
)
with ThreadPoolExecutor(max_workers=2) as pool:
    kept, control = pool.map(lambda r: run_on(*r), [("with storage", stack["RuntimeArn"]),
                                                     ("control", stack["ControlRuntimeArn"])])

checks = Checks()
for label, result in (("with storage", kept), ("control", control)):
    checks.check(f"{label}: both turns ended normally", result["first"].ok and result["second"].ok)
    checks.check(f"{label}: the container was replaced between the turns (/tmp marker gone)",
                 result["after"].get("TMP") == "gone", f"/tmp marker {result['after'].get('TMP', '?')}")
checks.check("with storage: the working directory is a mount", kept["before"].get("MOUNT"), kept["before"].get("MOUNT", "none"))
checks.check("with storage: the bash file came back, the same", kept["after"].get("BLOB") == kept["before"].get("BLOB"),
             kept["after"].get("BLOB", "?"))
checks.check("with storage: the write tool's file came back", kept["notes_back"])
checks.check("control: the files are gone", control["after"].get("BLOB") == "missing" and not control["notes_back"])
log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
