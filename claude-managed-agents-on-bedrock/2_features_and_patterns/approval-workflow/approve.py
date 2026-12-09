"""Step 2, later and in a new process: a person answers the parked ledger writes, then the checks run.

Reads state.json from intake.py. For each parked session it shows the waiting write and checks it against the
request in data.json and the rules: path, store, vendor, amount and the rest, and the decision. A write that doesn't
match is denied. One that matches is decided from approver_rules.json, matched against what the write would record,
or by you with --interactive. Then it sends one user.tool_confirmation and follows the turn to its end.

Each step is journaled once, under its own key, in runs/<run_id>/journal/: decided, send-1, sent, answered. One
approve.py at a time answers a call: it holds a lock per call. The audit file, runs/<run_id>/audit.jsonl, is built
from the journal. So a run that stops anywhere can be started again: it never decides a call twice, and it never
sends a confirmation a second time on its own. If it can't tell whether a send arrived, the request stays pending
until a person has looked at the session and runs approve.py --resend REQ-nnn. Then it checks the whole run and
prints PASS or FAIL.

    python approve.py [--interactive] [--resend REQ-106] [--check-only]
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time

import boto3

from workflow import (DATA, HERE, LEDGER_PREFIX, STATE_FILE, Conflict, DeliveryUnknown, client, ended_well,
                      expected_decision, find_stored, follow, log_request_ids, now, outcome, run_dir, say, send_once,
                      text_of, usage_of)

REQUESTS = {r["request_id"]: r for r in DATA["requests"]}
RULES = json.loads((HERE / "approver_rules.json").read_text())["rules"]
LEDGER_FIELDS = ("request_id", "cost_center", "category", "vendor", "amount")


def shown(arn):
    """The approver as printed on screen: the role name, and the role session name masked, because it is often a
    person's user name. The journal keeps the full ARN, since that is the approver's identity."""
    kind, _, rest = arn.split(":")[-1].partition("/")
    if kind == "assumed-role" and "/" in rest:
        role, session = rest.split("/", 1)
        return f"role {role}, session sha256:{hashlib.sha256(session.encode()).hexdigest()[:8]}"
    return f"an identity of type {kind}"


def check_write(request, decision, call, store_id):
    """Reads the write the agent asks for and checks it against the request it came from and the rules, so that an
    allow authorizes only what was reviewed. Returns (what the write would record, problems). No problems: it
    matches."""
    rid, args, problems = request["request_id"], call["input"], []
    try:
        content = json.loads(args.get("content") or "null")
    except ValueError:
        content = None
    if call["name"] != "memory_write":
        problems.append(f"tool {call['name']}, not memory_write")
    if args.get("path") != f"{LEDGER_PREFIX}{rid}.json":
        problems.append(f"path {args.get('path')}, not {LEDGER_PREFIX}{rid}.json")
    if args.get("store") != store_id:
        problems.append(f"store {args.get('store')}, not this run's ledger {store_id}")
    if not isinstance(content, dict) or sorted(content) != sorted(LEDGER_FIELDS):
        problems.append(f"the content is not one JSON object with {', '.join(LEDGER_FIELDS)}")
        content = content if isinstance(content, dict) else {}
    problems += [f"{k} {content[k]!r}, the request says {request[k]!r}"
                 for k in LEDGER_FIELDS if k in content and content[k] != request[k]]
    want = expected_decision(request)
    if want != ("approve", "within_policy"):
        problems.append(f"the rules say {want[0]}/{want[1]} for this request")
    got = (decision or {}).get("decision"), (decision or {}).get("reason_code")
    if got != ("approve", "within_policy"):
        problems.append(f"the agent's decision was {got[0]}/{got[1]}")
    return content, problems


def decide(content, problems, call, interactive):
    """Returns (result, deny_message) for one waiting write. A write that failed check_write is denied, whoever
    answers. The approver's rules match what the write would record, not the request it came from."""
    if problems:
        return "deny", f"The write does not match the reviewed request: {'; '.join(problems)}. Do not retry it."
    if interactive:
        answer = input(f"  allow {call['name']} {call['input'].get('path')}? [y/N/reason to deny] ").strip()
        if answer.lower() in ("y", "yes"):
            return "allow", None
        return "deny", answer if len(answer) > 1 else "Denied by the approver."
    for rule in RULES:
        if all(content.get(k) == v for k, v in rule["match"].items()):
            return rule["result"], rule.get("deny_message")
    return "deny", "No approver rule matched."


class Journal:
    """One run's journal: a file per transition, runs/<run_id>/journal/<tool_use_id>.<stage>.json. A file appears
    whole, because it is written aside and then linked into place, and only once, because linking to a name that
    exists fails. So the journal, not state.json, is the record of what was decided and sent, and the audit file is
    built from it. In production, use a table with a conditional put on the same key, and a lease for the lock."""

    def __init__(self, run_id):
        self.dir = run_dir(run_id) / "journal"
        self.dir.mkdir(exist_ok=True)

    def write(self, tool_use_id, stage, row):
        """Journals one transition. Returns False, and changes nothing, if this call's stage is already there."""
        path, tmp = self.dir / f"{tool_use_id}.{stage}.json", self.dir / f".{tool_use_id}.{stage}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps({"at_ns": time.time_ns(), "time": now(), "stage": stage, "tool_use_id": tool_use_id,
                                   **row}))
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
        finally:
            tmp.unlink()

    def rows(self, tool_use_id="*"):
        return sorted((json.loads(p.read_text()) for p in self.dir.glob(f"{tool_use_id}.*.json")),
                      key=lambda r: r["at_ns"])

    def stages(self, tool_use_id):
        return {r["stage"]: r for r in self.rows(tool_use_id)}

    def lock(self, tool_use_id):
        """The call's lock, held until the returned file is closed, or None if another approve.py holds it. The
        operating system releases it if this process dies."""
        f = open(self.dir / f"{tool_use_id}.lock", "w")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            f.close()
            return None

    def audit(self, state):
        """Writes runs/<run_id>/audit.jsonl from the journal: each request's rows, in the order they happened. Two
        approvers can finish at once, so a rebuild holds the run's lock and writes through a temporary file of its
        own: each rebuild reads the whole journal, and the last one to finish leaves a complete file."""
        order = {r["pending"]["tool_use_id"]: n for n, r in enumerate(state["requests"].values()) if r.get("pending")}
        with open(self.dir / "audit.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # waits for another rebuild, which takes milliseconds
            rows = sorted(self.rows(), key=lambda r: order.get(r["tool_use_id"], len(order)))  # stable: time order
            fd, tmp = tempfile.mkstemp(dir=self.dir.parent, prefix=".audit-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    f.write("".join(json.dumps(r) + "\n" for r in rows))
                os.replace(tmp, self.dir.parent / "audit.jsonl")
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return rows


def finish(session_id, tool_use_id, send=None, after_id=None):
    """Sends the confirmation (or starts after one already sent) and follows the turn to its end. Returns what the
    checks and the audit need."""
    out = {"result_event": {}, "final": "", "outcome": None}
    for event in follow(session_id, send=send, after_id=after_id):
        if getattr(event, "tool_use_id", None) == tool_use_id:
            out["result_event"] = {"id": event.id, "type": event.type, "is_error": getattr(event, "is_error", None)}
        if event.type == "agent.tool_use":
            say(f"  tool {event.name} ({event.evaluated_permission}) {json.dumps(event.input)[:80]}")
        elif event.type == "agent.message":
            out["final"] = text_of(event)
            say(f"  agent says: {out['final'][:110]}")
        elif event.type == "session.status_terminated":
            out["outcome"] = {"stop_reason": "terminated", "stop_details": None}
            return out
        elif event.type == "session.status_idle":
            if event.stop_reason.type != "requires_action":
                out["outcome"] = outcome(event)
                return out
            # Not expected: the agent asks for something else. Leave it for a person; the checks fail.
            out["outcome"] = {"stop_reason": "requires_action", "stop_details": None,
                              "waiting": list(event.stop_reason.event_ids)}
            say("  the session waits for another answer; left for a person to look at")
            return out


def answer(state, journal, rid, rec, approver, interactive=False, resend=False):
    """Answers one parked call, picking up wherever an earlier run stopped. Returns answered, pending, conflict or
    locked."""
    call, sid = rec["pending"], rec["session_id"]
    tid, request = call["tool_use_id"], REQUESTS[rid]
    lock = journal.lock(tid)
    if lock is None:
        say(f"{rid}: another approve.py is answering this call; left to it")
        return "locked"
    with lock:
        done = journal.stages(tid)
        if "answered" in done or "conflict" in done:
            say(f"{rid}: {'answered' if 'answered' in done else 'a conflict was journaled'} earlier; nothing to do")
            return "answered" if "answered" in done else "conflict"
        if "decided" in done:
            say(f"{rid}: decided earlier by {shown(done['decided']['approver'])}: {done['decided']['result']}")
        else:
            waited = round((time.time() - rec["parked_at"]) / 60, 1)
            usage, status = usage_of(sid), client.beta.sessions.retrieve(sid).status
            say(f"{rid}: {request['vendor']}, {request['amount']} for {request['cost_center']}; session {sid} "
                f"{status}, parked {waited} min")
            say(f"  waiting: {call['name']} {call['input'].get('path')} {call['input'].get('content')}")
            content, problems = check_write(request, rec["decision"], call, state["memory_store_id"])
            for problem in problems:
                say(f"  does not match: {problem}")
            result, message = decide(content, problems, call, interactive)
            if journal.write(tid, "decided", {"request_id": rid, "session_id": sid, "tool": call["name"],
                                              "path": call["input"].get("path"), "content": content,
                                              "problems": problems, "result": result, "deny_message": message,
                                              "approver": approver, "waited_minutes": waited,
                                              "usage_before_answer": usage}):
                say(f"  {result}" + (f": {message}" if message else ""))
            done = journal.stages(tid)
        decided = done["decided"]
        event = {"type": "user.tool_confirmation", "tool_use_id": tid, "result": decided["result"]}
        if decided["deny_message"]:
            event["deny_message"] = decided["deny_message"]
        attempts = [int(stage[5:]) for stage in done if stage.startswith("send-")]
        row = {"request_id": rid, "session_id": sid, "by": approver}
        try:
            sent = (done.get("sent") or {}).get("confirmation_event_id")
            if not sent:
                found = find_stored(sid, [event])  # an earlier run, or someone else, may have answered it
                if found:
                    sent = found[0]
                    journal.write(tid, "sent", {**row, "confirmation_event_id": sent, "how": "found in the session"})
                    say(f"{rid}: the confirmation is already in the session: {sent}")
                elif attempts and not resend:
                    raise DeliveryUnknown(f"send-{max(attempts)} may have reached session {sid}, and its events don't "
                                          "show it")

            def send_and_journal():
                n = max(attempts, default=0) + 1
                journal.write(tid, f"send-{n}", {**row, "result": decided["result"]})  # before the request leaves
                ids = send_once(sid, [event])
                journal.write(tid, "sent", {**row, "confirmation_event_id": ids[0], "how": "acknowledged"})
                return ids

            out = finish(sid, tid, after_id=sent) if sent else finish(sid, tid, send=send_and_journal)
        except DeliveryUnknown as error:
            say(f"{rid}: {error}. Left pending: look at the session's events, then run approve.py --resend {rid}")
            return "pending"
        except Conflict as error:
            journal.write(tid, "conflict", {**row, "problem": str(error)})
            say(f"{rid}: {error}. Not recorded as this decision; left for a person")
            return "conflict"
        journal.write(tid, "answered", {
            "request_id": rid, "session_id": sid,
            "confirmation_event_id": journal.stages(tid)["sent"]["confirmation_event_id"],
            "tool_result_event_id": out["result_event"].get("id"),
            "tool_result_is_error": out["result_event"].get("is_error"), **(out["outcome"] or {}),
            "agent_reply": out["final"], "note": "missing" if "NOTE MISSING" in out["final"]
            else "present" if "NOTE PRESENT" in out["final"] else "unknown"})
        return "answered"


def check_run(state, journal):
    """The checks. Each line is PASS or FAIL; a FAIL keeps the evidence on screen."""
    results, store = [], state["memory_store_id"]

    def check(ok, text):
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'}  {text}")

    print("\n--- checks ---")
    for rid, rec in state["requests"].items():
        want = expected_decision(REQUESTS[rid])
        got = (rec["decision"] or {}).get("decision"), (rec["decision"] or {}).get("reason_code")
        check(got == want, f"{rid} decision {got[0]}/{got[1]}, rules say {want[0]}/{want[1]}")
    for rid, rec in state["requests"].items():
        if (rec["decision"] or {}).get("decision") == "approve":
            check(rec["parked"], f"{rid} was approved and reached the ledger write's confirmation"
                  + (f" ({rec['problem']})" if rec.get("problem") else ""))
        else:
            check(not rec["parked"] and ended_well(rec.get("outcome")),
                  f"{rid} was rejected, asked for no ledger write, and its turn ended well: {rec.get('outcome')}")

    stages = {rid: journal.stages(rec["pending"]["tool_use_id"]) for rid, rec in state["requests"].items()
              if rec["parked"]}
    result = {rid: (s.get("decided") or {}).get("result") for rid, s in stages.items()}
    allowed = {rid for rid, r in result.items() if r == "allow"}
    ledger = {}
    for item in client.beta.memory_stores.memories.list(store, path_prefix=LEDGER_PREFIX):
        if getattr(item, "type", "memory") == "memory":
            memory = client.beta.memory_stores.memories.retrieve(item.id, memory_store_id=store)
            ledger[memory.path] = json.loads(memory.content)
    want_paths = {f"{LEDGER_PREFIX}{rid}.json" for rid in allowed}
    check(set(ledger) == want_paths, f"ledger holds {sorted(ledger)}, expected {sorted(want_paths)}")
    for rid in sorted(allowed):
        row, req = ledger.get(f"{LEDGER_PREFIX}{rid}.json", {}), REQUESTS[rid]
        same = all(row.get(k) == req[k] for k in LEDGER_FIELDS)
        check(same, f"{rid} ledger entry matches the request: {json.dumps(row)}")

    for rid, rec in state["requests"].items():
        if not rec["parked"]:
            continue
        decided, answered = stages[rid].get("decided") or {}, stages[rid].get("answered") or {}
        check(decided.get("problems") == [],
              f"{rid} the write asked for matches its request and the rules, checked before the answer: "
              + ("; ".join(decided.get("problems") or []) or ("yes" if decided else "not decided")))
        # Every change to a memory adds a version that names the session that made it.
        versions = list(client.beta.memory_stores.memory_versions.list(store, session_id=rec["session_id"]))
        if result[rid] == "deny":
            check(not versions and f"{LEDGER_PREFIX}{rid}.json" not in ledger,
                  f"{rid} denied write never ran: {len(versions)} memory versions from its session")
        elif result[rid] == "allow":
            check(len(versions) == 1, f"{rid} allowed write ran once: {len(versions)} memory version(s)")
        word = {"allow": "RECORDED", "deny": "DENIED"}.get(result[rid], "?")
        check(ended_well(answered) and answered.get("agent_reply", "").startswith(word),
              f"{rid} turn after the {result[rid]} ended well and the reply starts {word}: "
              f"{ {k: answered.get(k) for k in ('stop_reason', 'stop_details')} }")
        order = " ".join(stages[rid])
        check(re.fullmatch(r"decided( send-\d+)* sent answered", order) is not None
              and answered.get("confirmation_event_id") == stages[rid]["sent"]["confirmation_event_id"],
              f"{rid} journal, one row per stage: {order or 'no rows'}")
        check(answered.get("tool_result_event_id") not in (None, answered.get("confirmation_event_id"))
              and bool(answered.get("tool_result_is_error")) == (result[rid] == "deny"),
              f"{rid} the write's result event {answered.get('tool_result_event_id')} has is_error "
              f"{answered.get('tool_result_is_error')}")
        before, after = rec["usage"], decided.get("usage_before_answer")
        same = after is not None and all(before[k] == after[k] for k in ("input", "output", "cache_read",
                                                                          "cache_write"))
        check(same, f"{rid} usage unchanged while parked {decided.get('waited_minutes', '?')} min: "
                    f"{before['output']} output tokens at park, {(after or {}).get('output')} before the answer")
    waits = [s["decided"]["waited_minutes"] for s in stages.values() if "decided" in s]
    notes = [s["answered"]["note"] for s in stages.values() if "answered" in s]
    print(f"INFO  waited {min(waits, default=0):.1f} to {max(waits, default=0):.1f} min; working note in "
          f"/mnt/workspace after the wait: {', '.join(notes) or 'not checked'}")
    print(f"\n{sum(results)} of {len(results)} checks passed")
    return all(results)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--interactive", action="store_true", help="ask for each decision instead of the rules")
    parser.add_argument("--resend", default="", metavar="REQ-nnn,...",
                        help="send again a confirmation whose delivery is unknown, after you have looked at the session")
    parser.add_argument("--check-only", action="store_true", help="answer nothing, run the checks again")
    args = parser.parse_args()
    if not STATE_FILE.exists():
        raise SystemExit("no state.json: run intake.py first")
    state = json.loads(STATE_FILE.read_text())
    folder, journal = run_dir(state["run_id"]), Journal(state["run_id"])
    log_request_ids(folder / "request-ids.log")
    approver = boto3.client("sts").get_caller_identity()["Arn"]
    say(f"run {state['run_id']}, approver {shown(approver)} (full ARN in runs/{state['run_id']}/audit.jsonl)")

    resend, left = set(filter(None, args.resend.split(","))), {}
    for rid, rec in state["requests"].items():
        if args.check_only or not rec["parked"]:
            continue
        status = answer(state, journal, rid, rec, approver, args.interactive, rid in resend)
        if status != "answered":
            left[rid] = status

    rows = journal.audit(state)
    ok = check_run(state, journal)
    (folder / "results.json").write_text(json.dumps({**state, "journal": rows}, indent=2))
    say(f"journal, audit.jsonl and results.json are in runs/{state['run_id']}/")
    if left:
        say("not answered: " + ", ".join(f"{rid} ({status})" for rid, status in left.items()))
    raise SystemExit(0 if ok and not left else 1)


if __name__ == "__main__":
    main()
