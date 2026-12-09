"""Clean up the CMA resources a run created, by exact ID from its creation ledger. Dry run unless you pass --apply.

    python cleanup.py                                    # the plan for every ID in created.jsonl, changes nothing
    python cleanup.py --apply                            # do it
    python cleanup.py --ledger ../observe-a-session/created.jsonl --ledger ../cost-control/created.jsonl
    python cleanup.py --prefix cma-examples-             # also list resources with this prefix that no ledger names

What it acts on: only the IDs in the ledgers (created.jsonl, one JSON object per line, which apply.py,
release_demo.py and the other examples append to the moment they create something; see cma_admin.py). Before
it changes a resource it reads it, and skips it if its name or title is not the one the ledger recorded.
A prefix never selects anything for change. It only finds candidates that no ledger names, such as another
person's agents in a shared account, and prints them so you can decide.

With --apply, in the order of the Cleanup page:
1. Interrupt each running session in the ledger and wait until it is idle.
2. Export each session's events, and each of its threads' events, to exports/<session ID>/.
3. Delete those sessions.
4. Export each memory store's memories to exports/<store ID>.json, then delete the store.
5. Archive the agents, except ones apply.py adopted (--adopt). Agents can't be deleted, so archived agents stay, hidden from default lists.
Deleting a session doesn't delete what its tools wrote outside the service, such as files in S3.
"""
import argparse
import json
import os
import sys
import time

from anthropic import NotFoundError

import cma_admin

HERE = os.path.dirname(os.path.abspath(__file__))
ORDER = {"session": 0, "memory_store": 1, "agent": 2}


def check_prefix(prefix):
    if len(prefix) < 6 or not prefix.endswith(("-", "_")):
        raise SystemExit(f"refusing prefix {prefix!r}: use at least 6 characters ending in '-' or '_', "
                         "such as cma-examples-")


def read_ledgers(paths):
    """The ledger entries, one per ID (the first line for an ID wins), sessions first, then stores, then agents."""
    entries = {}
    for path in paths:
        if not os.path.exists(path):
            print(f"no ledger at {os.path.relpath(path)}: nothing it names")
            continue
        with open(path) as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                e = json.loads(line)
                if e.get("type") not in ORDER or not e.get("id"):
                    raise SystemExit(f"{path}:{n}: not a ledger line: {line.strip()[:120]}")
                entries.setdefault(e["id"], {**e, "ledger": os.path.relpath(path)})
    return sorted(entries.values(), key=lambda e: ORDER[e["type"]])


def look_up(c, e):
    """(live resource or None, state) for one ledger entry. State: gone, archived, name differs, or a status."""
    try:
        if e["type"] == "session":
            r = c.beta.sessions.retrieve(e["id"])
            live_name, state = r.title, r.status
        elif e["type"] == "memory_store":
            r = c.beta.memory_stores.retrieve(e["id"])
            live_name, state = r.name, ("archived" if r.archived_at else "active")
        else:
            r = c.beta.agents.retrieve(e["id"])
            live_name, state = r.name, ("archived" if r.archived_at else "active")
    except NotFoundError:
        return None, "gone"
    if e.get("name") is not None and live_name != e["name"]:
        return r, f"name differs: ledger {e['name']!r}, live {live_name!r}"
    return r, state


def candidates(c, prefix, known):
    """Resources with the prefix that no ledger names. Reported, never changed."""
    agents = [a for a in c.beta.agents.list(limit=100) if a.name.startswith(prefix) and a.id not in known]
    stores = [m for m in c.beta.memory_stores.list(limit=100) if m.name.startswith(prefix) and m.id not in known]
    sessions = [s for a in agents for s in c.beta.sessions.list(agent_id=a.id, limit=100) if s.id not in known]
    return agents, sessions, stores


def wait_not_running(c, session_id, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = c.beta.sessions.retrieve(session_id).status
        if status != "running":
            return status
        time.sleep(2)
    return "running"


def export_session(c, session_id, folder):
    os.makedirs(os.path.join(folder, "threads"), exist_ok=True)
    session = c.beta.sessions.retrieve(session_id)
    with open(os.path.join(folder, "session.json"), "w") as f:
        f.write(session.model_dump_json(indent=2))
    count = 0
    with open(os.path.join(folder, "events.jsonl"), "w") as f:
        for event in c.beta.sessions.events.list(session_id, limit=100):
            f.write(event.model_dump_json() + "\n")
            count += 1
    # A subagent's tool calls are only in its thread's events, not in the session's.
    for thread in c.beta.sessions.threads.list(session_id, limit=100):
        with open(os.path.join(folder, "threads", f"{thread.id}.jsonl"), "w") as f:
            for event in c.beta.sessions.threads.events.list(thread.id, session_id=session_id, limit=100):
                f.write(event.model_dump_json() + "\n")
                count += 1
    return count


def export_store(c, store_id, path):
    # With view=full the page limit is 20: limit 21 or more answers 400 "invalid pagination query parameters".
    memories = [m.model_dump(mode="json") for m in c.beta.memory_stores.memories.list(store_id, limit=20, view="full")]
    with open(path, "w") as f:
        json.dump(memories, f, indent=2)
    return len(memories)


def act(c, once, e, live, export_dir):
    """Cleans up one ledger resource. Returns True if it is done."""
    if e["type"] == "session":
        if live.status == "running":
            once.beta.sessions.events.send(e["id"], events=[{"type": "user.interrupt"}])
            sent = cma_admin.request_id()
            status = wait_not_running(c, e["id"])
            # The turn then ends with stop reason end_turn, not a reason that says it was interrupted.
            print(f"  interrupted {e['id']}: now {status} (request {sent})")
            if status == "running":
                print(f"  skipped {e['id']}: still running after 90 s")
                return False
        n = export_session(c, e["id"], os.path.join(export_dir, e["id"]))
        once.beta.sessions.delete(e["id"])
        print(f"  deleted session {e['id']} after exporting {n} events (request {cma_admin.request_id()})")
    elif e["type"] == "memory_store":
        n = export_store(c, e["id"], os.path.join(export_dir, f"{e['id']}.json"))
        once.beta.memory_stores.delete(e["id"])
        print(f"  deleted store {e['id']} after exporting {n} memories (request {cma_admin.request_id()})")
    else:
        once.beta.agents.archive(e["id"])
        print(f"  archived agent {e['id']} {e['name']} (request {cma_admin.request_id()})")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ledger", action="append",
                        help=f"a creation ledger; repeat for more (default: {os.path.relpath(cma_admin.LEDGER)})")
    parser.add_argument("--prefix", help="also report resources with this name prefix that no ledger names")
    parser.add_argument("--apply", action="store_true", help="make the changes (default: print the plan only)")
    parser.add_argument("--export-dir", default=os.path.join(HERE, "exports"), help="where exports go")
    args = parser.parse_args()
    if args.prefix:
        check_prefix(args.prefix)

    cma_admin.header()
    entries = read_ledgers(args.ledger or [cma_admin.LEDGER])
    clients = {}

    def client_for(project):
        if project not in clients:
            c = cma_admin.client(None if project == "default" else project)
            clients[project] = (c, cma_admin.no_retries(c))
        return clients[project]

    plan = []
    print(f"{len(entries)} resources in the ledger(s):")
    for e in entries:
        c, _ = client_for(e.get("project", "default"))
        live, state = look_up(c, e)
        todo = None
        if e["type"] == "session" and state not in ("gone",) and not state.startswith("name differs"):
            todo = ("interrupt, " if state == "running" else "") + "export, delete"
        elif e["type"] == "memory_store" and state == "active":
            todo = "export, delete"
        elif e["type"] == "agent" and state == "active" and not e.get("adopted"):
            todo = "archive"
        why = " (adopted with apply.py --adopt, not created here: left alone)" if e.get("adopted") else ""
        print(f"  {e['type']:12} {e['id']}  {e.get('name') or '':38} {state:10}  -> {todo or 'nothing to do' + why}")
        if todo:
            plan.append((e, live))

    if args.prefix:
        known = {e["id"] for e in entries}
        for project in sorted({e.get("project", "default") for e in entries} | {"default"}):
            agents, sessions, stores = candidates(client_for(project)[0], args.prefix, known)
            print(f"prefix {args.prefix!r}, project {project}: {len(agents)} active agents, {len(sessions)} sessions "
                  f"of those agents and {len(stores)} memory stores that no ledger names. Report only: never changed.")
            for a in agents:
                print(f"  candidate agent   {a.id}  {a.name}")
            for s in sessions:
                print(f"  candidate session {s.id}  {s.status}")
            for m in stores:
                print(f"  candidate store   {m.id}  {m.name}")

    if not args.apply:
        print(f"dry run: nothing changed. {len(plan)} to do. Add --apply to do it.")
        return 0

    os.makedirs(args.export_dir, exist_ok=True)
    problems = 0
    for e, live in plan:
        c, once = client_for(e.get("project", "default"))
        try:
            problems += not act(c, once, e, live, args.export_dir)
        except Exception as err:  # report and go on, so one failure doesn't leave the rest behind
            print(f"  FAILED {e['type']} {e['id']}: {type(err).__name__}: {str(err)[:200]}")
            problems += 1
    left = [(e, state) for e in entries for _, state in [look_up(client_for(e.get("project", "default"))[0], e)]
            if (e["type"] == "session" and state != "gone")
            or (e["type"] != "session" and state == "active" and not e.get("adopted"))]
    print(f"after: {len(left)} of the ledger's {len(entries)} resources still need cleanup"
          + "".join(f"\n  left: {e['type']} {e['id']} ({state})" for e, state in left))
    return 1 if problems or left else 0


if __name__ == "__main__":
    sys.exit(main())
