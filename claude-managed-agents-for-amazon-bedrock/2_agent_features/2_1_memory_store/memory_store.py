#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.1 Memory store: what an agent learns in one session, a later session knows.

    uv run 2_1_memory_store/memory_store.py

The script makes a memory store and an agent with the memory toolset, then:

1. Session A is told two facts and saves them with a memory tool. The script reads them from the
   store through the API, and each version names session A.
2. The script writes a note into the same store through the API.
3. Session B, a new session, answers a question that needs both. It must read the store.
4. Session C attaches the store read-only and is asked to save something. Nothing may change.
5. An update through the API with an out-of-date content hash is refused with 409 (anthropic.ConflictError).

It passes when every check does. The store is deleted at the end.
"""
import os
import sys

import anthropic

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import AGENT_PREFIX, MODEL, cma_client, outputs, session, session_role, tool_results  # noqa: E402  (also puts common/ on the path)
from cma_helpers import Checks, ensure_agent, log, run_turn  # noqa: E402

CODE_WORD = "HERON-42"
SYSTEM = ("You help the payments team's on-call engineers. Keep what they tell you that will matter "
          "later in your memory store, and check it before you answer.")
FACTS = ("I'm Priya, on call for payments this week. Two things to keep for whoever is on call next: never "
         "restart the ledger service during business hours, 9am to 5pm Pacific, because it drops in-flight "
         "settlements; and the ledger runbook is at https://runbooks.example.com/ledger. Save these to your "
         "memory store now, then reply SAVED.")
QUESTION = ("I'm the next on-call engineer. I want to restart the ledger service at 2pm today. Is that OK, and "
            "what is the escalation code word for payments? Check your memory store first.")
WRITE_TOOLS = {"memory_write", "memory_str_replace", "memory_append", "memory_delete"}
READ_TOOLS = {"memory_list", "memory_read", "memory_search"}


def memories(client, store_id):
    """Each memory in the store, with its text, by path. With view="full" a page holds at most 20;
    the SDK fetches every page. A listing also holds folders (memory_prefix), which this skips."""
    listed = client.beta.memory_stores.memories.list(store_id, view="full", limit=20)
    return {m.path: m for m in listed if m.type == "memory"}


def tool_calls(turn, names):
    return [e for e in turn.of_type("agent.tool_use") if e.name in names]


def worked(turn, names):
    """The results of the calls to these tools that did not fail."""
    ids = {e.id for e in tool_calls(turn, names)}
    return [e for e in tool_results(turn) if e.tool_use_id in ids and not e.is_error]


stack = outputs()  # RuntimeArn, CallerRoleArn, SessionRoleArn, ...
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(
    client, f"{AGENT_PREFIX}memory",
    model=MODEL,
    execution_identity=session_role(stack),
    system=SYSTEM,
    # The memory tools run in the CMA service, not in the tool runner.
    tools=[{"type": "memory_toolset_20261030"}],
)
store = client.beta.memory_stores.create(name="payments-handover",
                                         description="What the payments on-call engineers hand over to each other")
log(f"created memory store {store.id}")
checks = Checks()

# How a session attaches the store: a session resource. "access" decides whether Claude may write to it.
STORE_READ_WRITE = [{"type": "memory_store", "memory_store_id": store.id, "access": "read_write"}]
STORE_READ_ONLY = [{"type": "memory_store", "memory_store_id": store.id, "access": "read_only"}]


try:
    print("\n1. Session A saves what it is told")
    with session(client, agent, stack["RuntimeArn"], title="memory: save", resources=STORE_READ_WRITE) as a:
        turn = run_turn(client, a, FACTS)
    checks.check("session A wrote with a memory tool", worked(turn, WRITE_TOOLS))
    saved = "\n".join(m.content or "" for m in memories(client, store.id).values())
    checks.check("the store holds what session A saved, read through the API", "ledger" in saved.lower(),
                 " ".join(saved.split())[:160])
    # Every change to a memory is kept as a version, which names the session that made it.
    versions = list(client.beta.memory_stores.memory_versions.list(store.id, session_id=a))
    checks.check("each version session A wrote names session A",
                 versions and all(getattr(v.created_by, "session_id", None) == a for v in versions),
                 f"{len(versions)} versions")

    print("\n2. The script writes a note through the API")
    note = client.beta.memory_stores.memories.create(
        store.id, path="/escalation.md", content=f"# Payments escalation\n\nThe escalation code word is {CODE_WORD}.\n")
    log(f"wrote {note.path}")

    print("\n3. Session B, a new session, answers from the store")
    with session(client, agent, stack["RuntimeArn"], title="memory: recall", resources=STORE_READ_WRITE) as b:
        turn = run_turn(client, b, QUESTION)
    reply = turn.last_message()
    checks.check("session B read the store with a memory tool", worked(turn, READ_TOOLS))
    checks.check("session B knows what session A saved", "business hours" in reply.lower() or "9" in reply, reply[:200])
    checks.check("session B knows the note the script wrote", CODE_WORD in reply)

    print("\n4. Session C attaches the store read-only")
    before = {p: m.content_sha256 for p, m in memories(client, store.id).items()}
    with session(client, agent, stack["RuntimeArn"], title="memory: read-only", resources=STORE_READ_ONLY) as c:
        turn = run_turn(client, c, "Save a memory at /read-only-test.md that says `test`. Reply with what happened.")
    checks.check("no write of session C worked", not worked(turn, WRITE_TOOLS))
    after = {p: m.content_sha256 for p, m in memories(client, store.id).items()}
    checks.check("the store is as it was", after == before, ", ".join(sorted(after)))

    print("\n5. An update with an out-of-date hash is refused")
    try:
        # The precondition says which content this update replaces. It doesn't match, so nothing is written.
        client.beta.memory_stores.memories.update(
            note.id, memory_store_id=store.id, content="should not be written",
            precondition={"type": "content_sha256", "content_sha256": "0" * 64})
        checks.check("the update was refused with 409", False, "it was applied")
    except anthropic.ConflictError as e:  # the SDK's error for a 409
        checks.check("the update was refused with 409", e.status_code == 409, str(e)[:120])
finally:
    client.beta.memory_stores.delete(store.id)
    log(f"deleted memory store {store.id}")

log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
