"""A create whose answer is lost may still have made the session. Find it before you create another.

Creates aren't idempotent: the service takes no idempotency key, and the Anthropic SDK sends none. So after a
lost answer (a timeout, a dropped connection, a crash right after the request) you don't know whether the
session exists. Put a run ID in the session's title and metadata, and look for it before you try again.

1. The answer arrived and the app lost it: find the session by its run ID and reuse it.
2. The answer never arrived: read timeouts from 50 ms up, retries off. Which ones still made a session?
3. The same lost answer with one SDK retry on (the SDK's default is 2): does the retry make a second session?

    python find_before_retry.py
"""
import datetime
import os
import time
import uuid

import anthropic
import httpx2

from common import AGENT_NAME, client, delete_session, ensure_agent, header, limiter, once, say

creates_sent = []
run_ids = []  # every run ID this script used: cleanup looks for each one, so a lost answer leaves nothing behind


def count_creates(request):
    if request.method == "POST" and request.url.path.endswith("/v1/sessions"):
        creates_sent.append(request.headers.get("x-stainless-retry-count"))


client._client.event_hooks["request"].append(count_creates)  # every client here shares this HTTP client


def find_sessions(run_id, since, wait=15):
    """Sessions this caller created since `since` with this run ID.

    A list item has `title` but no `metadata`, so match the run ID in the title, then confirm it in the full
    session's metadata. A new session can take a moment to show in the list, so look for a while.
    """
    deadline = time.time() + wait
    while True:
        found = []
        for item in client.beta.sessions.list(created_by_me=True, created_at_gte=since, limit=100):
            if item.title and run_id in item.title:
                full = client.beta.sessions.retrieve(item.id)
                if (full.metadata or {}).get("run_id") == run_id:
                    found.append(full)
        if found or time.time() > deadline:
            return found
        time.sleep(2)


def create_or_find(create, agent_id, run_id, since):
    """Creates the run's session. If the answer is lost, looks for it instead of retrying.
    Returns (sessions that exist for the run, whether the answer was lost)."""
    try:
        session = limiter.call(create, agent=agent_id, environment_id=os.environ["RUNTIME_ARN"],
                               title=f"{AGENT_NAME} {run_id}", metadata={"run_id": run_id})
        return [session], False
    except (anthropic.APITimeoutError, anthropic.APIConnectionError) as error:
        say(f"  lost the answer ({type(error).__name__}); looking for {run_id} before any retry")
        return find_sessions(run_id, since), True


def new_run():
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    run_ids.append((run_id, datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)))
    return run_ids[-1]


def main():
    header("find_before_retry.py")
    agent = ensure_agent()
    client.beta.agents.list(limit=1)  # open the connection, so the next request goes out at once
    made = {}
    try:
        lose_answers(agent, made)
    finally:
        # Delete what this run made: the sessions it knows, and any other session with one of its run IDs.
        for run_id, since in run_ids:
            made.update({s.id: s for s in find_sessions(run_id, since, wait=0)})
        for session_id in made:
            delete_session(session_id)
        say(f"summary: {len(run_ids)} run IDs, {len(made)} session(s) made and deleted")


def lose_answers(agent, made):
    say("--- 1. the answer arrived, then the app lost it")
    run_id, since = new_run()
    limiter.call(once.beta.sessions.create, agent=agent.id, environment_id=os.environ["RUNTIME_ARN"],
                 title=f"{AGENT_NAME} {run_id}", metadata={"run_id": run_id})  # the result is dropped
    found = find_sessions(run_id, since)
    made.update({s.id: s for s in found})
    say(f"found {len(found)} session(s) for {run_id}: {[s.id for s in found]}. Reuse it; no second create.")

    say("--- 2. the answer never arrived (retries off)")
    hit = None
    for read in (0.05, 0.1, 0.15, 0.2, 0.3, 0.5):
        run_id, since = new_run()
        before = len(creates_sent)
        create = once.with_options(timeout=httpx2.Timeout(10.0, read=read)).beta.sessions.create
        found, lost = create_or_find(create, agent.id, run_id, since)
        made.update({s.id: s for s in found})
        say(f"read timeout {read:.2f}s: {len(creates_sent) - before} request sent, answer "
            f"{'lost' if lost else 'received'}, {len(found)} session(s) exist {[s.id for s in found]}")
        if lost and found:
            hit = read
            say("  this is the case to guard against: the session exists, and the app never got its ID")
            break
        if not lost:
            break  # the answer comes back faster than this, so longer timeouts won't lose it

    say("--- 3. one SDK retry on, same lost answer")
    if hit is None:
        say("no timeout lost an answer after the session existed, so a retry would not have made a duplicate here")
    else:
        run_id, since = new_run()
        before = len(creates_sent)
        retrying = client.with_options(max_retries=1, timeout=httpx2.Timeout(10.0, read=hit)).beta.sessions.create
        found, lost = create_or_find(retrying, agent.id, run_id, since)
        made.update({s.id: s for s in found})
        sent = creates_sent[before:]
        say(f"the SDK sent the create {len(sent)} times (x-stainless-retry-count {sent}); answer "
            f"{'lost' if lost else 'received'}; {len(found)} session(s) exist for one intended create")



if __name__ == "__main__":
    main()
