"""Offline tests of approve.py's failure paths, against a fake service: no AWS calls, no cost.

    python test_offline.py

They cover what a live run rarely shows: a write that doesn't match its request (a wrong amount, a denied vendor, a
blocked vendor, at the right path), a crash at each step of the journal, a send whose response is lost, another
answer already in the session, and two approvers at once. Each test uses its own journal in a temporary folder.
"""
import json
import multiprocessing
import os
import pathlib
import re
import shutil
import tempfile
import time
from types import SimpleNamespace

os.environ.setdefault("AWS_REGION", "us-east-1")  # the client is built at import; nothing here calls AWS

import httpx2  # noqa: E402  (the HTTP library this SDK version uses)
from anthropic import APIConnectionError  # noqa: E402

import approve  # noqa: E402
import workflow  # noqa: E402

STORE = "memstore_test"
REQUEST = {r["request_id"]: r for r in workflow.DATA["requests"]}


class Obj(SimpleNamespace):
    def model_dump(self, **_):
        return {k: v.model_dump() if isinstance(v, Obj) else v for k, v in vars(self).items()}


class Crash(BaseException):
    """Stands in for the process dying: nothing in approve.py catches it."""


class FakeService:
    """Sessions with stored events. A confirmation sent to it ends the turn the way the real service does: a tool
    result (is_error on a deny), the agent's reply, then idle with end_turn."""

    def __init__(self):
        self.events, self.sends, self.fault, self.n = {}, [], None, 0
        sessions = Obj(retrieve=self.retrieve, events=Obj(list=self.list, send=self.send, stream=self.stream))
        self.beta = Obj(sessions=sessions)

    def new_id(self):
        self.n += 1
        return f"sevt_fake{self.n:04d}"

    def store(self, session_id, **fields):
        event = Obj(id=self.new_id(), **fields)
        self.events.setdefault(session_id, []).append(event)
        return event

    def retrieve(self, session_id):
        usage = Obj(input_tokens=8, output_tokens=700, cache_read_input_tokens=100, active_seconds=6.0,
                    cache_creation=Obj(ephemeral_5m_input_tokens=50, ephemeral_1h_input_tokens=0))
        return Obj(id=session_id, status="idle", usage=usage)

    def list(self, session_id, types=None, **_):
        return [e for e in self.events.get(session_id, []) if not types or e.type in types]

    def stream(self, session_id, **_):
        class Stream:
            def __iter__(self):
                raise AssertionError("the test's turn should end in the listed events, before the stream is read")
                yield

            def close(self):
                pass
        return Stream()

    def send(self, session_id, events):
        fault, self.fault = self.fault, None
        if fault == "fail-before":
            raise APIConnectionError(request=httpx2.Request("POST", "https://fake.invalid"))
        stored = []
        for e in events:
            self.sends.append(e)
            stored.append(self.store(session_id, **e))
            if e["type"] == "user.tool_confirmation":
                deny = e["result"] == "deny"
                self.store(session_id, type="agent.tool_result", tool_use_id=e["tool_use_id"], is_error=deny)
                reply = f"DENIED: {e.get('deny_message')}" if deny else "RECORDED"
                self.store(session_id, type="agent.message",
                           content=[Obj(type="text", text=reply + "\nNOTE PRESENT")])
                self.store(session_id, type="session.status_idle", stop_reason=Obj(type="end_turn"),
                           stop_details=None)
        if fault == "lost-response":
            raise APIConnectionError(request=httpx2.Request("POST", "https://fake.invalid"))
        if fault == "crash-after-send":
            raise Crash("after the send, before journaling it")
        return Obj(data=stored)

    def confirmations(self, session_id):
        return [(e.result, e.deny_message if hasattr(e, "deny_message") else None)
                for e in self.list(session_id, types=["user.tool_confirmation"])]


def setup(name, rid="REQ-101", **changes):
    """A fresh fake service and a run with one parked write for `rid`, its content changed by `changes`."""
    fake = FakeService()
    workflow.client = workflow.once = approve.client = fake
    workflow.LOOK_TRIES, workflow.LOOK_PAUSE = 2, 0
    content = {k: REQUEST[rid][k] for k in approve.LEDGER_FIELDS} | changes
    sid, tid = f"sesn_{name}", f"sevt_call_{name}"
    fake.store(sid, type="agent.tool_use", name="memory_write")
    rec = {"session_id": sid, "decision": {"decision": "approve", "reason_code": "within_policy"}, "parked": True,
           "parked_at": time.time(), "usage": {"input": 8, "output": 700, "cache_read": 100, "cache_write": 50},
           "pending": {"tool_use_id": tid, "name": "memory_write",
                       "input": {"store": STORE, "path": f"/ledger/{rid}.json", "content": json.dumps(content)}}}
    state = {"run_id": f"test-{name}", "memory_store_id": STORE, "requests": {rid: rec}}
    return fake, state, approve.Journal(state["run_id"]), rid, rec


def run(state, journal, rid, rec, **kw):
    return approve.answer(state, journal, rid, rec, "arn:aws:sts::111122223333:assumed-role/Approver/test", **kw)


def rebuild_audit(runs, state, barrier, errors, times):
    """One approver's process, rebuilding the audit file `times` times as soon as the other one is ready too."""
    workflow.RUNS = pathlib.Path(runs)
    journal = approve.Journal(state["run_id"])
    barrier.wait()
    for _ in range(times):
        try:
            journal.audit(state)
        except Exception as error:
            errors.put(repr(error))


def crash_after(stage):
    """Makes Journal.write die right after it writes `stage`, once."""
    real = approve.Journal.write

    def write(self, tool_use_id, st, row):
        written = real(self, tool_use_id, st, row)
        if st == stage:
            approve.Journal.write = real
            raise Crash(f"after journaling {stage}")
        return written
    approve.Journal.write = write


def stages(journal, rec):
    return " ".join(journal.stages(rec["pending"]["tool_use_id"]))


results = []


def check(ok, text):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {text}")


def main():
    workflow.RUNS = pathlib.Path(tempfile.mkdtemp(prefix="approval-test-"))
    workflow.say = approve.say = lambda text: None
    try:
        tests()
    finally:
        shutil.rmtree(workflow.RUNS)
    print(f"\n{sum(results)} of {len(results)} checks passed")
    raise SystemExit(0 if all(results) else 1)


def tests():
    # 1. The proposed write against its request and the rules, at the right path.
    for name, rid, changes, want in [
            ("matches", "REQ-101", {}, ("allow", None)),
            ("wrong-amount", "REQ-101", {"amount": 12000}, ("deny", "amount 12000, the request says 1200")),
            ("denied-vendor", "REQ-101", {"vendor": "Cirrus Cloud Ltd"}, ("deny", "vendor 'Cirrus Cloud Ltd'")),
            ("blocked-vendor", "REQ-101", {"vendor": "Pinecrest Supplies"}, ("deny", "vendor 'Pinecrest Supplies'")),
            ("rule-denies", "REQ-106", {}, ("deny", "under legal review")),
            ("rules-reject", "REQ-108", {}, ("deny", "the rules say reject/blocked_vendor"))]:
        fake, state, journal, rid, rec = setup(name, rid, **changes)
        status = run(state, journal, rid, rec)
        sent = fake.confirmations(rec["session_id"])
        ok = (status == "answered" and len(sent) == 1 and sent[0][0] == want[0]
              and (want[1] is None or want[1] in (sent[0][1] or "")))
        check(ok, f"{name}: {rid} write {json.dumps(changes) if changes else 'as requested'} at /ledger/{rid}.json "
                  f"got {sent[0][0] if sent else 'nothing'}" + (f": {sent[0][1]}" if sent and sent[0][1] else ""))

    # 2. A crash right after the decision is journaled, before anything is sent: the rerun sends it once.
    fake, state, journal, rid, rec = setup("crash-after-decided")
    crash_after("decided")
    try:
        run(state, journal, rid, rec)
    except Crash:
        pass
    first = stages(journal, rec)
    status = run(state, journal, rid, rec)
    check(first == "decided" and status == "answered" and stages(journal, rec) == "decided send-1 sent answered"
          and len(fake.sends) == 1,
          f"crash after decided: journal '{first}', after the rerun '{stages(journal, rec)}', "
          f"{len(fake.sends)} confirmation sent")

    # 3. A crash right after the outcome is journaled: the rerun changes nothing and sends nothing.
    fake, state, journal, rid, rec = setup("crash-after-answered")
    crash_after("answered")
    try:
        run(state, journal, rid, rec)
    except Crash:
        pass
    status = run(state, journal, rid, rec)
    rows = [r for r in journal.audit(state) if r["stage"] == "answered"]
    check(status == "answered" and stages(journal, rec) == "decided send-1 sent answered" and len(fake.sends) == 1
          and len(rows) == 1,
          f"crash after answered: rerun '{status}', journal '{stages(journal, rec)}', {len(fake.sends)} sent, "
          f"{len(rows)} answered row in audit.jsonl")

    # 4. A crash after the service stored the confirmation, before it was journaled: the rerun finds it.
    fake, state, journal, rid, rec = setup("crash-after-send")
    fake.fault = "crash-after-send"
    try:
        run(state, journal, rid, rec)
    except Crash:
        pass
    status = run(state, journal, rid, rec)
    how = journal.stages(rec["pending"]["tool_use_id"]).get("sent", {}).get("how")
    check(status == "answered" and len(fake.sends) == 1 and how == "found in the session",
          f"crash after the send: rerun '{status}', sent '{how}', {len(fake.sends)} confirmation sent")

    # 5. A crash after send-1 is journaled, before the request leaves: unknown, so pending until --resend.
    fake, state, journal, rid, rec = setup("crash-after-send-1")
    crash_after("send-1")
    try:
        run(state, journal, rid, rec)
    except Crash:
        pass
    pending = run(state, journal, rid, rec)
    sends_before = len(fake.sends)
    status = run(state, journal, rid, rec, resend=True)
    check(pending == "pending" and sends_before == 0 and status == "answered" and len(fake.sends) == 1
          and stages(journal, rec) == "decided send-1 send-2 sent answered",
          f"crash after send-1: rerun '{pending}' with {sends_before} sent; --resend '{status}', "
          f"journal '{stages(journal, rec)}'")

    # 6. A lost response, and the events never appear: left pending, not sent again.
    fake, state, journal, rid, rec = setup("lost-not-stored")
    fake.fault = "fail-before"
    first, second = run(state, journal, rid, rec), run(state, journal, rid, rec)
    check(first == second == "pending" and not fake.sends and stages(journal, rec) == "decided send-1",
          f"lost response, nothing stored: '{first}', then '{second}', {len(fake.sends)} sent, "
          f"journal '{stages(journal, rec)}'")

    # 7. A lost response whose events were stored: found, not sent again.
    fake, state, journal, rid, rec = setup("lost-but-stored")
    fake.fault = "lost-response"
    status = run(state, journal, rid, rec)
    check(status == "answered" and len(fake.sends) == 1 and stages(journal, rec) == "decided send-1 sent answered",
          f"lost response, stored: '{status}', {len(fake.sends)} sent, journal '{stages(journal, rec)}'")

    # 8. The session already holds another answer (a deny) to the call this run would allow.
    fake, state, journal, rid, rec = setup("conflict")
    fake.store(rec["session_id"], type="user.tool_confirmation", tool_use_id=rec["pending"]["tool_use_id"],
               result="deny", deny_message="Denied from the console.")
    status = run(state, journal, rid, rec)
    check(status == "conflict" and not fake.sends and stages(journal, rec) == "decided conflict",
          f"another answer in the session: '{status}', {len(fake.sends)} sent, journal '{stages(journal, rec)}'")

    # 9. Two approvers at once: the second finds the call locked, and decides and sends nothing.
    fake, state, journal, rid, rec = setup("locked")
    held = journal.lock(rec["pending"]["tool_use_id"])
    status = run(state, journal, rid, rec)
    held.close()
    check(status == "locked" and not fake.sends and stages(journal, rec) == "",
          f"second approver while the first holds the lock: '{status}', {len(fake.sends)} sent, "
          f"{len(journal.rows())} journal rows")
    status = run(state, journal, rid, rec)
    check(status == "answered" and len(fake.sends) == 1, f"after the lock is released: '{status}'")

    # 10. The journal's keys: a second write of a stage changes nothing.
    first = journal.stages(rec["pending"]["tool_use_id"])["decided"]
    again = journal.write(rec["pending"]["tool_use_id"], "decided", {"result": "deny", "approver": "someone else"})
    check(again is False and journal.stages(rec["pending"]["tool_use_id"])["decided"] == first,
          "a second decided row for the same call is refused, and the first is kept")
    order = stages(journal, rec)
    check(re.fullmatch(r"decided( send-\d+)* sent answered", order) is not None,
          f"audit view built from the journal: {order}")

    # 11. Two approvers that finish at once rebuild the audit file together: neither fails, and the file is whole.
    ctx = multiprocessing.get_context("spawn")
    barrier, errors = ctx.Barrier(2), ctx.Queue()
    procs = [ctx.Process(target=rebuild_audit, args=(str(workflow.RUNS), state, barrier, errors, 200)) for _ in "ab"]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
    failed = []
    while not errors.empty():
        failed.append(errors.get())
    folder = journal.dir.parent
    lines = (folder / "audit.jsonl").read_text().splitlines()
    check(not failed and all(p.exitcode == 0 for p in procs) and len(lines) == len(journal.rows())
          and not list(folder.glob("*.tmp")),
          f"two processes rebuilding audit.jsonl 200 times each at once: {len(failed)} errors"
          + (f" ({failed[0]})" if failed else "") + f", {len(lines)} rows, "
          f"{len(list(folder.glob('*.tmp')))} temporary files left")


if __name__ == "__main__":
    main()
