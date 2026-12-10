"""A release, a rollback and drift with real calls, on an agent this run creates for itself.

    python release_demo.py                                   # needs the same environment as apply.py
    python release_demo.py --definition agents/<other>.json  # the same demo with another definition file

The demo never touches the agent your definition file names. It applies a copy named <name>-demo-<random>,
so two people running it in one account each get their own agent.
1. Applies the copy (v1).
2. Applies a changed copy of it, as a pull request would: one more line in the system prompt (v2).
3. Starts one session pinned to v1 and one pinned to v2, prints each session's stored copy of the
   agent, and sends both the same ticket.
4. Rolls back by content: applies v1's manifest again. The agent gets version 3, with v1's config.
5. Starts an unpinned session, which gets version 3, and sends the ticket again.
6. Lists the versions.
7. Drift: changes its own agent outside apply.py, as a console edit would (prompt, a tool, a metadata key,
   then the model's effort), and applies again after each change. apply.py reports the drift and fixes it.
8. Creates a memory store, so that inventory.py and cleanup.py have one to find.

Every agent, session and memory store it creates goes into the creation ledger (created.jsonl), and
it leaves them in place for cleanup.py, which acts only on those IDs. It never deletes anything.
"""
import argparse
import copy
import itertools
import json
import os
import queue
import secrets
import sys
import threading
import time

from anthropic import APIConnectionError, Timeout

import apply
import cma_admin

DEFINITION = "agents/cma-examples-agents-as-code-triage.json"
TICKET = "Since 9:00 this morning nobody on our team can log in. The login page shows error 500."
V2_LINE = " On a second line, give the priority: P1 if customers can't work, otherwise P2."
START = time.time()
c = cma_admin.client()
once = cma_admin.no_retries(c)


def say(text=""):
    print(f"{time.time() - START:6.1f}s  {text}" if text else "", flush=True)


FAILURES = []


TURN_TIMEOUT = 600   # seconds for the whole turn, across reconnects
STREAM_TIMEOUT = 60  # seconds without a byte before the connection counts as dead. The service sends a
                     # keepalive every 15 s, so a quiet turn never trips it: events_until holds TURN_TIMEOUT


def outcome(last):
    """None if the turn ended well, otherwise what went wrong (first-agent's rule)."""
    if last is None:
        return f"the turn did not end within {TURN_TIMEOUT} s"
    if last.type != "session.status_idle":
        return f"the session ended ({last.type})"
    if last.stop_reason.type != "end_turn":
        return f"the turn stopped with {last.stop_reason.type}"
    details = getattr(last, "stop_details", None)
    if details and details.type == "refusal":
        return f"the model refused ({details.category})"
    return None


def events_until(stream, deadline):
    """Yields the stream's events, and raises TimeoutError at the deadline, even while the stream is quiet.

    The service sends a keepalive comment every 15 s, so a read timeout never fires on a live stream, and a loop
    that checks the deadline only when an event arrives runs past it while the session works silently (a long
    command). Closing the stream from another thread doesn't wake a blocked read. So a thread reads, and this
    waits on its queue with the time that is left.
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
    while (left := deadline - time.time()) > 0:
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


def ask(session, text, label):
    """Sends one message and returns the agent's reply once the turn ends. A turn that doesn't end with
    end_turn and no refusal is recorded in FAILURES, and the script exits 1 at the end.

    The stream is opened before the send. If it drops or closes before the turn ends, the loop reopens it
    first, then lists the session's events to catch up, and handles each event once, by ID. The message is
    sent once: a failed send raises, because it may have arrived anyway.
    """
    seen = {e.id for e in c.beta.sessions.events.list(session.id)}  # events from earlier turns
    reply, last, sent, reconnecting = [], None, False, False
    deadline = time.time() + TURN_TIMEOUT
    while last is None and time.time() < deadline:
        stream = c.beta.sessions.events.stream(session.id, timeout=Timeout(STREAM_TIMEOUT, connect=10))
        if not sent:
            sent = True
            try:
                once.beta.sessions.events.send(session.id, events=[
                    {"type": "user.message", "content": [{"type": "text", "text": text}]}])
            except BaseException:
                stream.close()
                raise
        try:
            backlog = list(c.beta.sessions.events.list(session.id)) if reconnecting else []
            for event in itertools.chain(backlog, events_until(stream, deadline)):
                if event.id in seen:
                    continue
                seen.add(event.id)
                if event.type == "agent.message":
                    reply.append("".join(b.text for b in event.content if b.type == "text"))
                elif ((event.type == "session.status_idle" and event.stop_reason.type != "requires_action")
                      or event.type in ("session.status_terminated", "session.deleted")):
                    last = event
                    break
                if time.time() > deadline:
                    break
            else:
                say(f"    {label}: stream closed before the turn ended, reconnecting")
        except APIConnectionError as error:  # a dropped stream, or a dead one: no byte for STREAM_TIMEOUT
            say(f"    {label}: stream dropped ({type(error).__name__}), reconnecting")
        except TimeoutError:  # the deadline passed while the stream was quiet; outcome() reports it
            break
        finally:
            stream.close()
        reconnecting = True
        if last is None:
            time.sleep(1)
    failure = outcome(last)
    if failure:
        FAILURES.append(f"{label}: {failure}")
    return "\n".join(reply).strip(), failure or "end_turn"


def release_of(agent, version):
    """The manifest apply.py wrote for this agent at this version, checked to be that agent's."""
    path = apply.manifest_path(agent.model_copy(update={"version": version}))
    release = json.load(open(path))
    if (release["agent"]["id"], release["agent"]["version"]) != (agent.id, version):
        raise SystemExit(f"{path} names {release['agent']['id']} v{release['agent']['version']}, not {agent.id} v{version}")
    return path, release


def start_session(agent, pin, label):
    """Pins a version, or takes the latest. The session's copy of the agent has no metadata, so the app
    records which release it used in the session's own metadata."""
    agent_ref = {"type": "agent", "id": agent.id, "version": pin} if pin else agent.id
    version = pin or agent.version
    _, release = release_of(agent, version)
    title = f"{agent.name} {label}"
    session = once.beta.sessions.create(
        agent=agent_ref, environment_id=os.environ["RUNTIME_ARN"], title=title,
        metadata={"release_demo": label, "agent_version": str(version), "config_sha256": release["config_sha256"][:16]})
    cma_admin.record_created("session", session, title)
    stored = session.agent
    say(f"session {session.id} ({label}): stored agent version {stored.version}, model {stored.model.id} "
        f"effort {stored.model.effort.type if stored.model.effort else None}")
    say(f"    stored system prompt == release v{version} system prompt: {stored.system == release['definition']['system']}"
        f"; ends ...{stored.system[-60:]!r}")
    return session


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--definition", default=DEFINITION, help=f"the agent definition (default: {DEFINITION})")
    definition = parser.parse_args().definition
    cma_admin.header(apply.load_definition(definition)["model"])

    say("step 1: apply the definition in git, as this run's own agent")
    v1_def = apply.load_definition(definition)
    v1_def["name"] = f"{v1_def['name']}-demo-{secrets.token_hex(3)}"
    source = {**apply.git_source(definition), "note": f"demo copy named {v1_def['name']}"}
    agent, _, _ = apply.apply(v1_def, source, say=say)
    v1 = agent.version

    say()
    say("step 2: a prompt change, applied as a new version")
    v2_def = copy.deepcopy(v1_def)
    v2_def["system"] += V2_LINE
    say(f"    system prompt, added at the end: {V2_LINE.strip()!r}")
    os.makedirs(".state", exist_ok=True)
    with open(".state/proposed.json", "w") as f:
        json.dump(v2_def, f, indent=2)
    agent, _, _ = apply.apply(v2_def, {**source, "note": "demo: changed copy of the file"}, say=say)
    v2 = agent.version

    say()
    say("step 3: one session pinned to each version, the same ticket to both")
    pinned = {label: start_session(agent, version, label) for label, version in (("v1", v1), ("v2", v2))}
    for label, session in pinned.items():
        reply, stop = ask(session, TICKET, label)
        say(f"    {label} replied ({stop}): {reply!r}")

    say()
    say("step 4: roll back by content: apply v1's manifest again")
    v1_path, release = release_of(agent, v1)
    agent, _, wrote = apply.apply(*apply.from_release(v1_path), say=say)
    v3_hash = json.load(open(wrote))["config_sha256"] if wrote else None
    say(f"    version {agent.version} config {str(v3_hash)[:12]} == version {v1} config {release['config_sha256'][:12]}: "
        f"{v3_hash == release['config_sha256']}")

    say()
    say("step 5: an unpinned session now gets the latest version")
    latest = start_session(agent, None, "latest")
    reply, stop = ask(latest, TICKET, "latest")
    say(f"    latest replied ({stop}): {reply!r}")

    say()
    say("step 6: versions of the agent")
    for item in c.beta.agents.versions.list(agent.id, limit=100):
        # List items carry no config; GET /agents/{id}?version=N returns that version's whole config.
        v = c.beta.agents.retrieve(agent.id, version=item.version)
        say(f"    version {v.version}  written {v.updated_at:%H:%M:%S}  config {v.metadata.get('config_sha256', '?')[:12]}"
            f"  system ends ...{v.system[-45:]!r}")

    say()
    say("step 7: drift: change this run's agent outside apply.py, then apply again")
    rollback_def, rollback_source = apply.from_release(v1_path)
    live = c.beta.agents.retrieve(agent.id)
    tools = [t.model_dump(mode="json", exclude_none=True) for t in live.tools]
    tools[0]["configs"][0]["enabled"] = True  # bash on
    # A console edit leaves config_sha256 in the metadata, because metadata is a patch.
    edited = once.beta.agents.update(agent.id, version=live.version, system=live.system + " Be playful.",
                                     tools=tools, metadata={"owner": "console-edit"})
    say(f"    outside apply.py: system += ' Be playful.', bash on, metadata owner=console-edit -> version {edited.version}")
    agent, _, _ = apply.apply(rollback_def, rollback_source, say=say)
    edited = once.beta.agents.update(agent.id, version=agent.version,
                                     model={"id": agent.model.id, "effort": {"type": "low"}})
    say(f"    outside apply.py: model effort low, a setting the file doesn't set -> version {edited.version}")
    agent, _, _ = apply.apply(rollback_def, rollback_source, say=say)
    agent, action, _ = apply.apply(rollback_def, rollback_source, say=say)
    final = c.beta.agents.retrieve(agent.id)
    say(f"    version {final.version}: effort {final.model.effort.type}, bash enabled {final.tools[0].configs[0].enabled}, "
        f"metadata owner {final.metadata.get('owner')}, system ends ...{final.system[-22:]!r}")
    if action != "unchanged":
        FAILURES.append(f"drift: the last apply was {action!r}, not 'unchanged'")

    say()
    say("step 8: a memory store for inventory.py and cleanup.py")
    store = once.beta.memory_stores.create(name=f"{agent.name}-notes", description="Release notes for the triage agent")
    cma_admin.record_created("memory_store", store, f"{agent.name}-notes")
    once.beta.memory_stores.memories.create(store.id, path="/releases.md",
                                            content=f"v{v2} added a priority line. v{agent.version} rolled back to v{v1}.\n")
    say(f"    created {store.id} with one memory")
    say()
    say("left in place for cleanup.py, recorded in " + os.path.relpath(cma_admin.LEDGER) + ": "
        + ", ".join([agent.id] + [s.id for s in pinned.values()] + [latest.id, store.id]))
    if FAILURES:
        say("FAILED: " + "; ".join(FAILURES))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
