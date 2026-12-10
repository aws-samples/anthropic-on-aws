# AFTER: the same app on Claude Managed Agents for Amazon Bedrock.
#
# Ported from before_anthropic.py, which is adapted from Anthropic's claude-cookbooks,
# managed_agents/CMA_iterate_fix_failing_tests.ipynb and utilities.py (commit 8ad5de6).
# Copyright (c) 2023 Anthropic. MIT License: see LICENSE-claude-cookbooks in this folder.
#
# Each changed block starts with a "BEDROCK:" comment that names the Amazon Bedrock user guide section
# behind it. The README's "What changes" table has the same list. See every change with
#     diff before_anthropic.py after_bedrock.py
#
# The tools run in Docker on this machine (a self-hosted tool runner), because the task needs python3
# and the guide's sample image has none. Run it with:
#     export AWS_PROFILE=<a role with the ClaudeManagedAgentsCaller policy> AWS_REGION=us-east-1
#     export SESSION_ROLE_ARN=<stack output SessionRoleArn> SELF_HOSTED_ROLE_ARN=<stack output SelfHostedRoleArn>
#     docker build --target runner -t cma-examples-migrate-runner . && docker build --target check -t cma-examples-migrate-check .
#     python after_bedrock.py        # exit code 0 only if the turns ended well, the check passed and cleanup worked
#
# BEDROCK: cleanup also runs on failure (atexit), the tools and the final check run in Docker, and the
# event log, usage and request IDs are saved to runs/<time>/ before the session is deleted.
import atexit
import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

# BEDROCK: API reference, "Use Anthropic's SDKs": AnthropicBedrock signs with SigV4 and reads AWS_REGION.
from anthropic import AnthropicBedrock, DefaultHttpxClient, __version__ as SDK_VERSION

from runner import copy_output, save, start_tool_runner, stop_tool_runner  # BEDROCK: Self-hosted, "Run it in a container"

# BEDROCK: API reference, "How this API differs" (Models): an inference profile ID, not a Claude model name.
MODEL = os.environ.get("COOKBOOK_MODEL", "us.anthropic.claude-sonnet-5-5")
IMAGE, CHECK_IMAGE = "cma-examples-migrate-runner", "cma-examples-migrate-check"  # see Dockerfile
# BEDROCK: API reference, "Endpoint and signing": keep x-amzn-requestid (the SDK's _request_id is None here).
REQUEST_IDS = []
# BEDROCK: Sessions, "Stream events": the service sends a keepalive every 15 s, so a read timeout never fires on
# a quiet stream. These bound the whole turn and the final check with a wall-clock deadline instead.
TURN_TIMEOUT, CHECK_TIMEOUT = 900, 120  # seconds


def log_request_id(response):
    REQUEST_IDS.append(f"{response.request.method} {response.request.url.path} {response.status_code} "
                       f"{response.headers.get('x-amzn-requestid')}")


client = AnthropicBedrock(http_client=DefaultHttpxClient(event_hooks={"response": [log_request_id]}))
# Not a Bedrock change: these examples' scripts print a header, so a captured run says when, where and with what.
print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, region {client.aws_region}, model {MODEL}, "
      f"anthropic {SDK_VERSION}")
# BEDROCK: API reference, "Errors and retries": creates and sends are not idempotent, so no retries for them.
once = client.with_options(max_retries=0)
FIXTURE = Path(__file__).parent / "example_data" / "iterate"
# BEDROCK: Limitations, "Files and vaults": no files API. The runner mounts OUTPUTS read-write, so the agent
# controls what is in it. The host writes only to RUNS, which nothing mounts.
STAMP = time.strftime("%Y%m%d-%H%M%S")
OUTPUTS = Path(__file__).parent / "outputs" / STAMP
RUNS = Path(__file__).parent / "runs" / STAMP


def wait_for_idle_status(client, session_id, max_wait=5.0):
    """Poll until the session's server-side status is idle, so archive() doesn't race it."""
    deadline, status = time.monotonic() + max_wait, None
    while time.monotonic() < deadline:
        # BEDROCK: Sessions, "Delete a session": a running session can't be deleted, so cleanup needs the status.
        status = client.beta.sessions.retrieve(session_id).status
        if status in ("idle", "terminated"):
            return status
        time.sleep(0.5)
    return status


def events_until(stream, deadline):
    """Yields the stream's events, and raises TimeoutError at the deadline, even while the stream is quiet.

    Copied from 0_quickstart/first-agent/first_agent.py, with time.monotonic. A loop that checks the deadline only
    when an event arrives runs past it while the session works silently, and closing the stream from another
    thread doesn't wake a blocked read. So a thread reads, and this waits on its queue with the time that is left.
    """
    q = queue.Queue()

    def read():
        try:
            for event in stream:
                q.put(event)
        except Exception as error:  # a drop: raised below, in the caller's thread
            q.put(error)
        q.put(None)

    threading.Thread(target=read, daemon=True).start()
    while (left := deadline - time.monotonic()) > 0:
        try:
            item = q.get(timeout=left)
        except queue.Empty:
            break
        if item is None:
            return
        if isinstance(item, Exception):
            raise item
        yield item
    raise TimeoutError("the deadline passed while waiting for the stream")


def stream_until_end_turn(client, session_id, events=None):
    """Stream a session's events and print them until the agent finishes its turn."""
    # BEDROCK: API reference, "List and stream events": open the stream before you send. Sessions, "Stop
    # reasons": a turn that ends any way but end_turn with no refusal is a failure, and so is a stream that
    # closes before the turn ends, or that passes TURN_TIMEOUT. SystemExit runs the cleanup (atexit), which
    # interrupts a running session before it deletes it, and exits 1.
    deadline = time.monotonic() + TURN_TIMEOUT
    with client.beta.sessions.events.stream(session_id) as stream:
        if events:
            once.beta.sessions.events.send(session_id=session_id, events=events)
        try:
            for ev in events_until(stream, deadline):
                match ev.type:
                    case "agent.message":
                        for block in ev.content:
                            if block.type == "text":
                                print(block.text, end="")
                    case "agent.tool_use":
                        print(f"\n[{ev.name}]")
                    case "session.error":
                        retry = getattr(getattr(ev.error, "retry_status", None), "type", None)
                        print(f"\n[session.error {ev.error.type}, {retry}: {ev.error.message}]")
                        if retry == "terminal":
                            raise SystemExit(f"TURN FAILED: session.error {ev.error.type} (terminal)")
                    case "session.status_idle" if ev.stop_reason and ev.stop_reason.type == "end_turn":
                        if ev.stop_details and ev.stop_details.type == "refusal":
                            raise SystemExit(f"TURN FAILED: refusal ({ev.stop_details.category})")
                        break
                    case "session.status_idle":
                        # retries_exhausted, or requires_action, which always_allow should never need
                        raise SystemExit(f"TURN FAILED: the turn stopped with {ev.stop_reason.type}")
                    case "session.status_terminated":
                        raise SystemExit("TURN FAILED: the session terminated")
            else:
                raise SystemExit("TURN FAILED: the event stream closed before the turn ended")
        except TimeoutError:  # the deadline passed, even if the stream was quiet
            raise SystemExit(f"TURN FAILED: the turn did not end within {TURN_TIMEOUT} s") from None
    wait_for_idle_status(client, session_id)


def cleanup():
    """Saves the event log and usage, deletes the session, stops the tool runner, archives the agent.

    BEDROCK: Self-hosted, "Stop it", and Sessions, "Delete a session". Each step runs even if an earlier one
    fails, the runner is stopped in its own finally, and the IDs still left are printed. Returns them."""
    atexit.unregister(cleanup)
    g, left = globals(), []
    try:
        if "session" in g:
            try:
                status = client.beta.sessions.retrieve(session.id).status
                if status == "running":  # interrupt, then wait for idle with a deadline before delete
                    once.beta.sessions.events.send(session_id=session.id, events=[{"type": "user.interrupt"}])
                    status = wait_for_idle_status(client, session.id, max_wait=60)
                    print(f"\ninterrupted session {session.id}: now {status}")
                usage = client.beta.sessions.retrieve(session.id).usage
                print(f"\nusage: {usage.model_dump_json()}")
                save(RUNS, "usage.json", usage.model_dump_json(indent=1))
                events = [ev.model_dump(mode="json") for ev in client.beta.sessions.events.list(session.id)]
                save(RUNS, "events.json", json.dumps(events, indent=1))
                if status == "running":
                    left.append(f"session {session.id} (still running 60 s after the interrupt; not deleted)")
                else:
                    once.beta.sessions.delete(session.id)  # Limitations, "Data retention": kept until you delete it
                    print(f"deleted session {session.id} ({len(events)} events saved to runs/{STAMP}/events.json)")
            except Exception as e:
                print(f"cleanup: session {session.id}: {type(e).__name__}: {e}")
                left.append(f"session {session.id}")
    finally:
        if g.get("runner") and not stop_tool_runner(runner):
            left.append(f"tool runner container {runner}")
    if "agent" in g:
        try:
            once.beta.agents.archive(agent.id)  # API reference, "Operations": agents can't be deleted, only archived
            print(f"archived agent {agent.id}")
        except Exception as e:
            print(f"cleanup: agent {agent.id}: {type(e).__name__}: {e}")
            left.append(f"agent {agent.id} (not archived)")
    try:
        save(RUNS, "request_ids.txt", "\n".join(REQUEST_IDS) + "\n")
    except Exception as e:
        print(f"cleanup: request_ids.txt: {type(e).__name__}: {e}")
    if left:
        print("CLEANUP INCOMPLETE. Left: " + "; ".join(left))
    return left


# 1. Create the agent
agent = once.beta.agents.create(
    name="cma-examples-migrate-iterate",  # BEDROCK: renamed with the repo's prefix
    # Kept from the cookbook. On Bedrock, metadata is stored with the agent in your account.
    metadata={"anthropic_cookbook": "claude-cookbooks/cma-iterate-fix-failing-tests"},
    model=MODEL,
    # BEDROCK: API reference, "Create an agent": execution_identity, the role its sessions run as, is required.
    execution_identity={"type": "aws_role", "role_arn": os.environ["SESSION_ROLE_ARN"]},
    system=(
        "You are a debugging agent. Your job is to make failing tests pass. "
        "Run the tests, read the failures, fix the code, repeat until green. "
        "Stop when every assertion passes."
        " Write your replies in English."  # BEDROCK: not a docs rule; we name the reply language (see README)
    ),
    tools=[
        {
            "type": "agent_toolset_20260401",  # On Bedrock: bash, read, write, edit, glob, grep; no web tools
            "default_config": {
                "enabled": True,
                "permission_policy": {"type": "always_allow"},  # Keep it explicit: Bedrock's default is auto
            },
        }
    ],
)
atexit.register(cleanup)
OUTPUTS.mkdir(parents=True)
RUNS.mkdir(parents=True)

# 2. Where the tools run
# BEDROCK: API reference, "How this API differs" (Environments): there is no environments API. Self-hosted,
# "Create the session and its activation": environment_id is the project ARN plus /anthropic-self-hosted.
project_arn = agent.resource_arn.rsplit("/", 2)[0]
environment_id = f"{project_arn}/anthropic-self-hosted"

# 3. Give the session its files
# BEDROCK: Limitations, "Compared with Anthropic's API": no Files API and no file resources. Docker mounts the
# fixture read-only at /mnt/workspace/uploads and OUTPUTS read-write at /mnt/workspace/outputs.
mounts = [(FIXTURE, "/mnt/workspace/uploads", "ro"), (OUTPUTS, "/mnt/workspace/outputs", "rw")]

# 4. Create the session
# BEDROCK: API reference, "Session resources": a sandbox_path names a folder the tool runner holds.
session = once.beta.sessions.create(
    environment_id=environment_id,
    agent={"type": "agent", "id": agent.id, "version": agent.version},
    resources=[
        {"type": "sandbox_path", "path": "/mnt/workspace/uploads", "description": "calc.py and test_calc.py (read-only)"},
        {"type": "sandbox_path", "path": "/mnt/workspace/outputs", "is_output": True, "description": "Write results here"},
    ],
    title="Get the tests green",
)
print(f"session: {session.id}")
# BEDROCK: Self-hosted: start the tool runner before the first message.
runner = start_tool_runner(client, session, IMAGE, os.environ["SELF_HOSTED_ROLE_ARN"], mounts)
print(f"tool runner connected: {runner}")

# 5. Drive the agent and watch it work
# BEDROCK: both turns go through stream_until_end_turn, which fails on every stop but a clean end_turn.
# Paths: Self-hosted, "Create the session and its activation": the tools work in /mnt/workspace.
print("--- iterate loop ---")
stream_until_end_turn(
    client,
    session.id,
    events=[
        {
            "type": "user.message",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "The tests in /mnt/workspace/uploads/test_calc.py are "
                        "failing. Copy both files into /mnt/workspace, iterate "
                        "on calc.py until every test passes, then write the "
                        "final calc.py to /mnt/workspace/outputs/calc.py. "
                        "pytest isn't installed here, run the assertions "
                        "directly with `python3 -c ...` instead."
                    ),
                }
            ],
        }
    ],
)

# 6. Verify: don't take the agent's word for it
stream_until_end_turn(
    client,
    session.id,
    events=[
        {
            "type": "user.message",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Re-run every assertion from "
                        "/mnt/workspace/uploads/test_calc.py one more time "
                        "against your final calc.py with `python3 -c ...` "
                        "to confirm they all pass, then cat the final "
                        "/mnt/workspace/outputs/calc.py."
                    ),
                }
            ],
        }
    ],
)
# BEDROCK: no files API, so calc.py comes from the mounted folder. copy_output refuses symlinks and anything
# that is not a regular file in OUTPUTS, and copies it to RUNS. The original test file then runs with pytest
# on that copy, in a fresh container with no network and no credentials. The agent wrote that code, so the
# container is named and gets CHECK_TIMEOUT: killing `docker run` on a timeout leaves the container running,
# so it is removed by name.
try:
    final = copy_output(OUTPUTS, "calc.py", RUNS)
except ValueError as e:
    raise SystemExit(f"CHECK FAILED: {e}")
check_name = f"cma-examples-migrate-check-{STAMP}"
try:
    check = subprocess.run(
        ["docker", "run", "--rm", "--name", check_name, "--network", "none", "-e", "PYTHONDONTWRITEBYTECODE=1",
         "-v", f"{final}:/check/calc.py:ro", "-v", f"{FIXTURE / 'test_calc.py'}:/check/test_calc.py:ro",
         "--entrypoint", "python3", CHECK_IMAGE, "-m", "pytest", "-q", "-p", "no:cacheprovider", "/check/test_calc.py"],
        capture_output=True, text=True, timeout=CHECK_TIMEOUT)
except subprocess.TimeoutExpired:
    subprocess.run(["docker", "rm", "-f", check_name], capture_output=True, timeout=60)
    still = subprocess.run(["docker", "ps", "-aq", "--filter", f"name=^{check_name}$"], capture_output=True, text=True)
    gone = still.returncode == 0 and not still.stdout.strip()
    raise SystemExit(f"CHECK FAILED: pytest did not finish within {CHECK_TIMEOUT} s; container {check_name} "
                     + ("removed" if gone else "NOT removed: run docker rm -f " + check_name))
print(f"\n--- check: pytest test_calc.py on runs/{STAMP}/calc.py ---\n{check.stdout}{check.stderr}")
print("CHECK PASSED" if check.returncode == 0 else "CHECK FAILED")

# 7. Cleanup
# BEDROCK: delete the session (there is no environment to archive), stop the runner, archive the agent.
# The exit code is 0 only if the check passed and nothing was left behind.
wait_for_idle_status(client, session.id)
left = cleanup()
print("cleaned up" if not left else "cleanup incomplete")
raise SystemExit(1 if check.returncode or left else 0)
