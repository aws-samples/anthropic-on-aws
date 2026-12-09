#!/usr/bin/env python3
"""An improvement loop for a Claude Managed Agents agent on Amazon Bedrock.

The agent under test answers due diligence questions about a fictional company from a dataroom it can read only
through custom tools. One round of the loop:

    python3 loop.py run      --harness agent/harness/v1 --label v1     # traced runs: every task, 5 reps
    python3 loop.py run      --harness agent/harness/v1 --label v1b    # the same harness again: the control
    python3 loop.py feedback --label v1                                # LLM reviewer + feedback/human.jsonl
    python3 loop.py evals    --label v1 [--freeze]                     # evals generated from runs and feedback
    python3 loop.py gate     --label v1                                # grade: the baseline score (and v1b)
    python3 loop.py diagnose --label v1                                # why train runs failed
    python3 loop.py change   --label v1 --to agent/harness/v3          # Claude Code edits a copy (v2 is committed)
                                                                       # (stage-train + guards, for your own coder)
    python3 loop.py run      --harness agent/harness/v3 --label v3
    python3 loop.py gate     --label v3
    python3 loop.py compare  v1 v3 --control v1b                       # the gate rule; exits 1 if it fails
    python3 loop.py promote  v3 --baseline v1                          # new agent version, only after a pass
    python3 loop.py clean    [--archive-agent]
    python3 loop.py stage-train --label v1 --out DIR                   # what a coding agent may see: train only
    python3 loop.py guards   --base agent/harness/v1 --candidate agent/harness/v3   # exit 1 on any problem

Set RUNTIME_ARN and SESSION_ROLE_ARN (outputs of the account stack) and use a profile that can call Claude Managed
Agents. Global options (--profile, --region, --model, --agent-name) go before the subcommand. Needs
anthropic[bedrock]==2.17.0. The file is split into # %% cells, one per step, so an editor can run it cell by cell.
prices.py and cma_trace.py are shared with the cost-control and observe-a-session examples, unchanged.
"""
# %% Setup
import argparse
import concurrent.futures
import difflib
import hashlib
import importlib.util
import itertools
import json
import os
import queue
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import anthropic
from anthropic import AnthropicBedrock

import cma_trace
import graders
import prices

HERE = os.path.dirname(os.path.abspath(__file__))
DATAROOM = os.path.join(HERE, "agent", "dataroom")
RUNS = os.path.join(HERE, "runs")
SUITE = os.path.join(HERE, "evals", "suite.json")
HARNESS_FILES = ("system.md", "tools.json", "checks.py")
CHANGE_SURFACE = ("system.md", "tools.json")  # what the coding agent may edit; checks.py is yours, and runs on your host
INFRA_STOPS = {"retries_exhausted", "session.status_terminated", "session.deleted", "stream_failed", "client_error"}
ANALYST_MODEL = "us.anthropic.claude-sonnet-5-5"  # reviewer, eval generator, diagnosis, judge
TASKS = json.load(open(os.path.join(HERE, "agent", "tasks.json")))


def say(text):
    print(f"{datetime.now().strftime('%H:%M:%S')}  {text}", flush=True)


def jdump(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=1, default=str)


def jload(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def usd(model, usage):
    """Estimated USD for one model request's usage (an SDK object or a dict), with prices.py's rates."""
    return prices.request_cost(model, usage)


def ledger(command, label, cost, detail="", sessions=0):
    """Every command that spends money appends a line, so the loop's total spend is a sum, not a counter.
    sessions counts the CMA sessions the command ran (0 for analyst-only and Claude Code commands)."""
    os.makedirs(RUNS, exist_ok=True)
    with open(os.path.join(RUNS, "ledger.jsonl"), "a") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "command": command,
                            "label": label, "cost_usd": round(cost, 4), "sessions": sessions, "detail": detail}) + "\n")
    total = sum(row["cost_usd"] for row in jsonl(os.path.join(RUNS, "ledger.jsonl")))
    say(f"spend: ${cost:.3f} for this command, ${total:.2f} for the loop so far (estimate from token usage)")


# %% Clients: the official SDK, retries off for creates and sends, and a write limiter
class Api:
    """The SDK client, plus a pace for writes. The docs' rate limits give each group of writes its own 60 a minute
    per account and Region: session creates, sends, interrupts and deletes (a send of interrupts only counts as an
    interrupt), and agent writes. Other apps in the account share each group, so each one is paced here at
    --writes-per-minute. Every custom tool result is a send. Reads are not paced."""

    CREATE, SEND, STOP, AGENT = "create", "send", "interrupt or delete", "agent"

    def __init__(self, args):
        self.client = AnthropicBedrock(aws_region=args.region, aws_profile=args.profile)
        self.once = self.client.with_options(max_retries=0)  # creates and sends are not idempotent
        self.gap, self.cond = 60.0 / args.writes_per_minute, threading.Condition()
        self.next = {group: 0.0 for group in (self.CREATE, self.SEND, self.STOP, self.AGENT)}

    def _turn(self, group):
        with self.cond:
            while (wait := self.next[group] - time.monotonic()) > 0:
                self.cond.wait(wait)
            self.next[group] = time.monotonic() + self.gap

    def write(self, fn, *a, group=SEND, **kw):
        for attempt in range(8):
            self._turn(group)
            try:
                return fn(*a, **kw)
            except anthropic.APIStatusError as error:
                # The CMA on Bedrock sessions guide, "Retries": "A 503, a 529, and a 500 with the message `overloaded,
                # shedding load` changed nothing. Retry them with backoff." A 429 is the rate limit. Any other error,
                # including any other 500 on a send, is not retried: the events may already be stored.
                if error.status_code not in (429, 503, 529) or attempt == 7:
                    raise
                wait = float(error.response.headers.get("retry-after", 0) or 0) or min(30, 2 ** attempt)
                with self.cond:  # every thread in this group backs off, not just this one
                    self.next[group] = max(self.next[group], time.monotonic() + wait + random.random())
                    self.cond.notify_all()


def request_id(raw):
    return raw.headers.get("x-amzn-requestid") or raw.headers.get("x-request-id")


# %% The agent under test: its harness and its dataroom tools
def load_harness(path):
    """A harness's files and hash. Nothing in it runs here: checks.py is imported only by load_checks, for a run."""
    path = os.path.join(HERE, path) if not os.path.isabs(path) else path
    text = {name: open(os.path.join(path, name)).read() for name in HARNESS_FILES}
    digest = hashlib.sha256("".join(text[n] for n in HARNESS_FILES).encode()).hexdigest()[:12]
    return {"path": os.path.relpath(path, HERE), "system": text["system.md"].strip(), "text": text,
            "tools": json.loads(text["tools.json"]), "hash": digest}


def load_checks(harness):
    """Imports the harness's check_submission. It runs in this process, with this process's access, so run calls
    it only for a harness whose checks.py is the incumbent's (guards) or for the first harness, which you wrote."""
    spec = importlib.util.spec_from_file_location(f"checks_{harness['hash']}",
                                                  os.path.join(HERE, harness["path"], "checks.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.check_submission


def dataroom_files():
    out = []
    for root, _, files in os.walk(DATAROOM):
        out += [os.path.relpath(os.path.join(root, f), DATAROOM) for f in files]
    return sorted(out)


def dataroom_hash():
    """One hash over every dataroom file: runs on different datarooms are not comparable."""
    h = hashlib.sha256()
    for rel in dataroom_files():
        h.update(rel.encode() + b"\0" + open(os.path.join(DATAROOM, rel), "rb").read() + b"\0")
    return h.hexdigest()[:12]


def read_dataroom(path):
    """The file at a dataroom path, or None. Only files under agent/dataroom can be served."""
    clean = str(path).strip().lstrip("/")
    for prefix in ("dataroom/", "./"):
        clean = clean[len(prefix):] if clean.startswith(prefix) else clean
    full = os.path.realpath(os.path.join(DATAROOM, clean))
    if not full.startswith(os.path.realpath(DATAROOM) + os.sep) or not os.path.isfile(full):
        return None, clean
    return open(full).read(), clean


class Tools:
    """Plays the dataroom behind the custom tools for one session, and records what the agent did."""

    def __init__(self, check):
        self.check, self.files_read, self.submissions, self.accepted, self.errors = check, [], [], None, 0
        self.files_read_at_accept = []

    def __call__(self, event):
        name, args = event.name, event.input or {}
        if name == "list_files":
            return "\n".join(dataroom_files()), False
        if name == "read_file":
            text, clean = read_dataroom(args.get("path", ""))
            if text is None:
                self.errors += 1
                return f"No such file: {args.get('path')!r}. Call list_files to see the paths.", True
            self.files_read.append(clean)
            return text, False
        if name == "submit_answer":
            try:
                problems = list(self.check(dict(args), list(self.files_read)))
            except Exception as error:  # a broken check is the harness's fault; show it to the agent
                problems = [f"check_submission raised {error!r}"]
            self.submissions.append({"input": args, "problems": problems})
            if problems:
                self.errors += 1
                return "Not accepted:\n- " + "\n- ".join(problems), True
            self.accepted, self.files_read_at_accept = dict(args), list(self.files_read)
            return "Answer recorded.", False
        self.errors += 1
        return f"No tool named {name}.", True


# %% Step 1: traced runs. One session per task and rep; the whole session is saved before it is deleted.
def agent_state():
    return jload(os.path.join(RUNS, "agent.json"), {})


def ensure_agent(api, args, harness):
    """The stored agent, created from the first harness it sees. Later harnesses are scored with overrides and only
    become a version through promote."""
    state = agent_state()
    if state.get("name") == args.agent_name:
        return state
    for agent in api.client.beta.agents.list(limit=100):
        if agent.name == args.agent_name:
            raise SystemExit(f"agent {args.agent_name} exists ({agent.id}) but runs/agent.json is missing; "
                             "use another --agent-name or restore runs/agent.json")
    raw = api.write(api.once.beta.agents.with_raw_response.create, group=Api.AGENT,
                    name=args.agent_name, model=args.model,
                    system=harness["system"], tools=harness["tools"],
                    execution_identity={"type": "aws_role", "role_arn": os.environ["SESSION_ROLE_ARN"]})
    agent = raw.parse()
    state = {"name": args.agent_name, "id": agent.id, "model": args.model, "latest": agent.version,
             "versions": {str(agent.version): {"harness": harness["path"], "hash": harness["hash"]}}}
    jdump(os.path.join(RUNS, "agent.json"), state)
    say(f"created agent {agent.id} version {agent.version} ({request_id(raw)})")
    record(args, "CMA agent", agent.id, f"{args.agent_name}, version {agent.version}")
    return state


def agent_ref(state, harness, model):
    """Pin the stored version when the harness is that version; otherwise override it for this session only."""
    latest = str(state["latest"])
    if state["versions"][latest]["hash"] == harness["hash"] and model == state["model"]:
        return {"type": "agent", "id": state["id"], "version": state["latest"]}, False
    ref = {"type": "agent_with_overrides", "id": state["id"], "version": state["latest"],
           "system": harness["system"], "tools": harness["tools"]}
    if model != state["model"]:
        ref["model"] = model
    return ref, True


JOURNAL_LOCK = threading.Lock()


def journal(event, session_id, **fields):
    """runs/sessions.jsonl: every session this loop created, the moment it was created, and when it was deleted.
    clean deletes only what is here."""
    with JOURNAL_LOCK, open(os.path.join(RUNS, "sessions.jsonl"), "a") as f:
        f.write(json.dumps({"event": event, "session_id": session_id,
                            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields}) + "\n")


def caller_account(args):
    import boto3  # installed with anthropic[bedrock]
    return boto3.Session(profile_name=args.profile, region_name=args.region).client("sts").get_caller_identity()["Account"]


def record(args, kind, rid, note):
    if args.record:
        with open(args.record, "a") as f:
            f.write(f"| {datetime.now().strftime('%H:%M:%S')} | {kind} | {rid} | {args.region} | {note} |\n")


class Spend:
    def __init__(self, budget):
        self.budget, self.total, self.lock = budget, 0.0, threading.Lock()

    def add(self, amount):
        with self.lock:
            self.total += amount
            return self.total

    @property
    def exhausted(self):
        return self.total >= self.budget


def close_session(api, session_id, out):
    """Stops the session (interrupt, then poll with a deadline: a running session can't be deleted), saves it, and
    deletes it. Never raises. Returns (data or None, deleted)."""
    try:
        if api.client.beta.sessions.retrieve(session_id).status == "running":
            api.write(api.once.beta.sessions.events.send, session_id, group=Api.STOP,
                      events=[{"type": "user.interrupt"}])
            deadline = time.monotonic() + 60
            while api.client.beta.sessions.retrieve(session_id).status == "running" and time.monotonic() < deadline:
                time.sleep(2)
    except Exception as error:
        say(f"  could not stop {session_id}: {error!r}")
    data = None
    try:
        data = cma_trace.fetch_session(api.client, session_id)  # the session, its threads and every event
        jdump(os.path.join(out, "session.json"), data)
        jdump(os.path.join(out, "spans.json"), cma_trace.spans(data, prices.PRICES))
    except Exception as error:
        say(f"  could not save {session_id}: {error!r}")
    try:
        api.write(api.once.beta.sessions.delete, session_id, group=Api.STOP)
        journal("deleted", session_id)
        return data, True
    except Exception as error:
        say(f"  could not delete {session_id}: {error!r}; loop.py clean deletes it later")
        return data, False


def attempt_settled(attempt):
    """True once the journal shows the attempt's session was found ("created") or you gave it up ("abandoned")."""
    return any(e.get("attempt") == attempt and e["event"] in ("created", "abandoned")
               for e in jsonl(os.path.join(RUNS, "sessions.jsonl")))


def find_attempt(api, agent_id, attempt, since, wait=15):
    """The session created with this attempt ID, or None. A list item has a title but no metadata, so match the
    title, then confirm the metadata in the full session. A new session can take a moment to be listed."""
    deadline = time.monotonic() + wait
    while True:
        for item in api.client.beta.sessions.list(agent_id=agent_id, created_at_gte=since):
            if item.title and attempt in item.title:
                full = api.client.beta.sessions.retrieve(item.id)
                if (full.metadata or {}).get("attempt") == attempt:
                    return full
        if time.monotonic() >= deadline:
            return None
        time.sleep(3)


def create_or_find(api, agent_id, attempt, since, **create):
    """Creates a session. Creates are not idempotent: if the answer is lost (a timeout, a dropped connection, a 5xx),
    the session may exist, and a retry would make a second one. So look for the attempt ID first (the sessions
    guide, "Retries": "Do not retry a create whose answer you lost until you have listed what exists").
    Returns (session, request ID or None if it was found). Raises if no session has the attempt ID."""
    try:
        raw = api.write(api.once.beta.sessions.with_raw_response.create, group=Api.CREATE, **create)
        return raw.parse(), request_id(raw)
    except Exception as error:
        if isinstance(error, anthropic.APIStatusError) and error.status_code < 500 and error.status_code != 408:
            raise  # refused: nothing was made
        session = find_attempt(api, agent_id, attempt, since)
        if session is None:
            raise
        say(f"  lost the create's answer ({type(error).__name__}); found {session.id} by attempt {attempt}")
        return session, None


def events_until(events, deadline):
    """Yields events, and raises TimeoutError at the deadline even while the stream is quiet. The service sends a
    keepalive comment every 15 s, so a read timeout never fires on a live stream, and the SDK yields nothing for
    comments. Closing a stream from another thread doesn't wake a blocked read. So a thread reads, and this waits
    on its queue with the time that is left (as 0_quickstart/first-agent does). deadline is on time.monotonic()."""
    q = queue.Queue()

    def read():
        try:
            for event in events:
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


def run_session(api, args, state, harness, check, label, task, rep, spend):
    out = os.path.join(RUNS, label, f"{task['id']}-r{rep}")
    if os.path.exists(os.path.join(out, "meta.json")):
        return jload(os.path.join(out, "meta.json"))  # already ran: runs are kept, not redone
    where = {"label": label, "task": task["id"], "rep": rep, "agent": state["id"], "region": args.region,
             "account": args.account}
    if os.path.exists(out):  # an attempt that died before it wrote meta.json: keep it, start again
        prior = jload(os.path.join(out, "started.json"), {})
        if prior.get("attempt") and not prior.get("session_id") and not attempt_settled(prior["attempt"]):
            # Its create may have made a session. Until a lookup finds it or you abandon it, make no other.
            found = find_attempt(api, state["id"], prior["attempt"], prior["since"])
            if found:
                journal("created", found.id, attempt=prior["attempt"], found_by="retry", **where)
                close_session(api, found.id, out)
            elif args.abandon_pending:
                journal("abandoned", None, attempt=prior["attempt"], **where)
            else:
                return {"task": task["id"], "rep": rep, "failed": f"create attempt {prior['attempt']} is pending: no "
                        "session has it yet. Run clean or wait, or rerun with --abandon-pending"}
        keep_attempt(out)
    if spend.exhausted:
        return {"task": task["id"], "rep": rep, "skipped": "budget"}
    ref, overridden = agent_ref(state, harness, args.model)
    started, t0, attempt = time.time(), time.monotonic(), uuid.uuid4().hex[:12]
    since = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(timespec="seconds")
    # The attempt ID goes on disk and in the journal before the create, so a lost answer can be found later.
    jdump(os.path.join(out, "started.json"), {"attempt": attempt, "since": since, "started": started})
    journal("creating", None, attempt=attempt, since=since, **where)
    session, create_rid = create_or_find(
        api, state["id"], attempt, since, agent=ref, environment_id=os.environ["RUNTIME_ARN"],
        title=f"{label} {task['id']} r{rep} {attempt}", initial_events=[
            {"type": "user.message", "content": [{"type": "text", "text": task["question"]}]}],
        metadata={"loop_label": label, "task": task["id"], "rep": str(rep), "harness": harness["hash"],
                  "attempt": attempt})
    journal("created", session.id, attempt=attempt, request_id=create_rid,
            **({"found_by": "lookup"} if create_rid is None else {}), **where)
    jdump(os.path.join(out, "started.json"), {"attempt": attempt, "since": since, "started": started,
                                              "session_id": session.id})
    record(args, "CMA session", session.id, f"{label} {task['id']} r{rep}; deleted after it is saved")
    tools, usage, stop, seen, answered = Tools(check), {}, None, set(), set()
    pending, cost, deadline, reconnects, failure = {}, 0.0, t0 + args.timeout, 0, None

    def interrupt(reason):
        try:
            api.write(api.once.beta.sessions.events.send, session.id, group=Api.STOP,
                      events=[{"type": "user.interrupt"}])
        except anthropic.APIStatusError:
            pass
        return reason

    try:
        while stop is None:
            reconnects += 1
            if reconnects > 30:
                stop = interrupt("stream_failed")
                break
            # Open before listing, to miss nothing. events_until stops at the deadline even on a quiet stream.
            stream = api.client.beta.sessions.events.stream(session.id, timeout=60.0)
            try:
                for event in events_until(itertools.chain(api.client.beta.sessions.events.list(session.id), stream),
                                          deadline):
                    if event.id in seen:
                        continue
                    seen.add(event.id)
                    if event.type == "span.model_request_end":
                        u = event.model_usage.model_dump()
                        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                  "cache_creation_input_tokens"):
                            usage[k] = usage.get(k, 0) + (u.get(k) or 0)
                        step = prices.request_cost(args.model, event.model_usage)
                        cost += step
                        spend.add(step)
                        if cost > args.session_cap_usd:  # no session budgets on Bedrock: cap it here
                            stop = interrupt("session_cap")
                            break
                    elif event.type == "agent.custom_tool_use":
                        pending[event.id] = event
                    elif event.type == "session.status_idle":
                        reason = event.stop_reason.type
                        if reason != "requires_action":
                            stop = reason
                            break
                        replies = []
                        for event_id in event.stop_reason.event_ids:
                            if event_id in pending and event_id not in answered:
                                text, is_error = tools(pending[event_id])
                                answered.add(event_id)
                                replies.append({"type": "user.custom_tool_result", "custom_tool_use_id": event_id,
                                                "content": [{"type": "text", "text": text}], "is_error": is_error})
                        if replies:  # all of one idle's calls go back in one send
                            api.write(api.once.beta.sessions.events.send, session.id, events=replies)
                    elif event.type in ("session.status_terminated", "session.deleted"):
                        stop = event.type
                        break
            except anthropic.APIStatusError:
                raise
            except Exception:  # the stream dropped or timed out; the list catches up on reconnect
                pass
            finally:
                stream.close()
            if stop is None and time.monotonic() >= deadline:
                stop = interrupt("timeout")
    except Exception as error:  # an API error or a bug: the run is an infra failure, not the agent's
        stop, failure = "client_error", repr(error)[:300]
    finally:  # always: stop, save and delete the session, even on Ctrl-C
        data, deleted = close_session(api, session.id, out)
    events = (data or {}).get("events", {}).get("session", [])
    meta = {"task": task["id"], "rep": rep, "split": task["split"], "session_id": session.id,
            "create_request_id": create_rid, "attempt": attempt,
            "agent": ref["id"], "agent_version": ref.get("version"),
            "overrides": overridden, "model": args.model, "harness": harness["path"], "harness_hash": harness["hash"],
            "stop": stop, "failed": failure, "errors": [e.get("error") for e in events if e["type"] == "session.error"],
            "usage_spans": usage, "usage_session": ((data or {}).get("session") or {}).get("usage"),
            "cost_usd": round(cost, 5), "seconds": round(time.monotonic() - t0, 1), "events": len(events),
            "tool_errors": tools.errors, "deleted": deleted}
    jdump(os.path.join(out, "answer.json"), {"accepted": tools.accepted, "files_read": tools.files_read,
                                             "files_read_at_accept": tools.files_read_at_accept,
                                             "submissions": tools.submissions})
    jdump(os.path.join(out, "meta.json"), meta)
    return meta


def keep_attempt(path):
    """Moves a run folder aside as T01-r1.attempt-1 (then -2, ...). Attempts are kept, and never graded."""
    n = 1
    while os.path.exists(f"{path}.attempt-{n}"):
        n += 1
    os.rename(path, f"{path}.attempt-{n}")


def cmd_run(api, args):
    harness = load_harness(args.harness)
    tasks = [t for t in TASKS if not args.tasks or t["id"] in args.tasks.split(",")]
    label_dir = os.path.join(RUNS, args.label)
    tasks_sha = hashlib.sha256(open(os.path.join(HERE, "agent", "tasks.json"), "rb").read()).hexdigest()[:12]
    prior = jload(os.path.join(label_dir, "run.json"))
    if prior and (prior["harness_hash"] != harness["hash"] or prior["model"] != args.model
                  or prior.get("dataroom_hash") != dataroom_hash() or prior.get("tasks_sha256") != tasks_sha):
        raise SystemExit(f"runs/{args.label} holds runs of another harness, model, dataroom or task set; use a new --label")
    state = agent_state()
    incumbent = state and state["versions"][str(state["latest"])]["harness"]
    if incumbent and state["versions"][str(state["latest"])]["hash"] != harness["hash"]:
        problems = guards(os.path.join(HERE, incumbent), os.path.join(HERE, harness["path"]))
        if problems:  # before anything of the candidate's runs on this host
            raise SystemExit(f"{harness['path']} fails the guards against {incumbent}: {problems}")
    check = load_checks(harness)
    state = ensure_agent(api, args, harness)
    args.account = caller_account(args)
    if args.retry_failed and os.path.isdir(label_dir):
        for name, meta in run_dirs(args.label):
            if meta.get("stop") in INFRA_STOPS or meta.get("failed"):
                keep_attempt(os.path.join(label_dir, name))
                say(f"  {name}: kept as an attempt ({meta.get('stop')}); running it again")
    spend = Spend(args.budget_usd)
    jobs = [(t, r) for r in range(1, args.reps + 1) for t in tasks]
    say(f"{args.label}: {len(jobs)} sessions ({len(tasks)} tasks x {args.reps} reps), harness {harness['path']} "
        f"({harness['hash']}), model {args.model}, agent {state['id']}, budget ${args.budget_usd}")
    planned = sorted(set((prior or {}).get("planned", [])) | {f"{t['id']}-r{r}" for t, r in jobs})
    jdump(os.path.join(label_dir, "run.json"), {"label": args.label, "harness": harness["path"],
          "harness_hash": harness["hash"], "model": args.model, "dataroom_hash": dataroom_hash(),
          "tasks_sha256": tasks_sha, "reps": max(args.reps, (prior or {}).get("reps", 0)), "planned": planned,
          "started": (prior or {}).get("started") or datetime.now(timezone.utc).isoformat(timespec="seconds")})
    metas = []
    with concurrent.futures.ThreadPoolExecutor(args.concurrency) as pool:
        futures = {pool.submit(run_session, api, args, state, harness, check, args.label, t, r, spend): (t, r)
                   for t, r in jobs}
        for future in concurrent.futures.as_completed(futures):
            t, r = futures[future]
            try:
                m = future.result()
            except Exception as error:  # the create failed, and no session has its attempt ID
                m = {"task": t["id"], "rep": r, "failed": repr(error)[:300]}
            metas.append(m)
            answer = jload(os.path.join(label_dir, f"{t['id']}-r{r}", "answer.json"), {}).get("accepted")
            shown = json.dumps({k: answer.get(k) for k in ("value", "status")}) if answer else "no answer"
            say(f"  {t['id']} r{r}: {m.get('stop') or m.get('skipped') or m.get('failed')}, {shown}, "
                f"${m.get('cost_usd', 0):.4f}, {m.get('seconds', 0)}s")
    spent = sum(m.get("cost_usd", 0) for m in metas if not m.get("skipped"))
    unfinished = [m for m in metas if m.get("failed") or m.get("skipped") or m.get("stop") in INFRA_STOPS]
    ledger("run", args.label, spend.total, f"model {args.model}",
           sessions=sum(1 for m in metas if m.get("session_id") and not m.get("skipped")))
    say(f"{args.label}: done. {sum(1 for m in metas if m.get('session_id'))} sessions, {len(unfinished)} did not "
        f"finish, ${spent:.3f} in all runs (${spent / max(1, len(metas)):.4f} a session).")
    if unfinished:
        say(f"incomplete: re-run with --retry-failed (earlier attempts are kept), then grade")
        sys.exit(1)
    say(f"Grade with: python3 loop.py gate --label {args.label}")


# %% Reading a saved run. Rendering never includes the answer key.
def load_run(label, run):
    """The saved session in cma_trace's shape. Runs saved before session.json existed kept only the session's
    event list, so they are rebuilt from that (these sessions have no subagent threads)."""
    path = os.path.join(RUNS, label, run)
    data = jload(os.path.join(path, "session.json"))
    if data:
        return data
    meta = jload(os.path.join(path, "meta.json"))
    return cma_trace.from_events(jsonl(os.path.join(path, "events.jsonl")), meta["session_id"], meta["model"])


def render_run(label, run):
    """A run as [ACTION]/[OBSERVATION]/[ERROR] lines, for the reviewer, the diagnosis and the coding agent."""
    lines = []
    for e in cma_trace.transcript(load_run(label, run)):
        kind = e["type"]
        if kind == "user.message":
            lines.append("[QUESTION] " + cma_trace.text_of(e.get("content")))
        elif kind in cma_trace.TOOL_USES:
            lines.append(f"[ACTION] {e['name']} {json.dumps(e.get('input', {}))[:600]}")
        elif kind in cma_trace.TOOL_RESULTS:
            # Shortened for the reader only. Say so: a reader that thinks the agent saw 500 characters of a file
            # will call every figure from the rest of it unsupported.
            text = " ".join(cma_trace.text_of(e.get("content")).split())
            if len(text) > 1500:
                text = (f"{text[:1500]} [... {len(text) - 1500} more characters not shown in this transcript; "
                        "the agent received the full result]")
            lines.append(f"[{'ERROR' if e.get('is_error') else 'OBSERVATION'}] {text}")
        elif kind == "agent.message":
            lines.append("[MESSAGE] " + " ".join(cma_trace.text_of(e.get("content")).split()))
        elif kind == "session.status_idle" and (e.get("stop_reason") or {}).get("type") != "requires_action":
            lines.append(f"[END] {cma_trace.describe(e)}")
        elif kind == "session.error":
            lines.append(f"[ERROR] session error: {cma_trace.describe(e)}")
    return "\n".join(lines)


def run_dirs(label, split=None):
    tasks = {t["id"]: t for t in TASKS}
    out = []
    for name in sorted(os.listdir(os.path.join(RUNS, label))):
        meta = None if ".attempt-" in name else jload(os.path.join(RUNS, label, name, "meta.json"))
        if meta and (split is None or tasks[meta["task"]]["split"] == split):
            out.append((name, meta))
    return out


def analyst(api, prompt, max_tokens=16000):
    """One call to the analyst model (Sonnet 5.5) through the Bedrock runtime. Returns (text, cost)."""
    with api.client.messages.stream(model=ANALYST_MODEL, max_tokens=max_tokens,
                                    messages=[{"role": "user", "content": prompt}]) as stream:
        message = stream.get_final_message()
    return "".join(b.text for b in message.content if b.type == "text"), usd(ANALYST_MODEL, message.usage.model_dump())


def extract_json(text):
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=-1)
    if start < 0:
        raise ValueError("no JSON in the reply")
    return json.JSONDecoder().raw_decode(text[start:])[0]


def prompt_file(name, **values):
    text = open(os.path.join(HERE, "prompts", name)).read()
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    return text


# %% Step 2: feedback on the runs. An LLM reviewer reads each train task's runs; a human file sits beside it.
def cmd_feedback(api, args):
    tasks = {t["id"]: t for t in TASKS}
    by_task = {}
    for name, meta in run_dirs(args.label, "train"):
        by_task.setdefault(meta["task"], []).append((name, meta))
    out_path = os.path.join(HERE, "feedback", f"llm-{args.label}.jsonl")
    rows, failed, total, calls = [], {}, 0.0, 0
    try:
        for task_id, runs in sorted(by_task.items()):
            transcripts = "\n\n".join(f"## Run {name} (session {m['session_id']})\n{render_run(args.label, name)}"
                                      for name, m in runs)
            prompt = prompt_file("reviewer.md", question=tasks[task_id]["question"], transcripts=transcripts)
            for attempt in (1, 2):  # a reply that isn't a JSON object gets one retry; API errors are the SDK's
                calls += 1
                text, cost = analyst(api, prompt, max_tokens=8000)
                total += cost
                try:
                    item = extract_json(text)
                    if not isinstance(item, dict):
                        raise ValueError(f"the reply's JSON is a {type(item).__name__}, not an object")
                    failed.pop(task_id, None)
                    break
                except ValueError as e:  # json.JSONDecodeError is a ValueError
                    item, failed[task_id] = None, f"{type(e).__name__}: {e}"[:160]
                    say(f"  {task_id}: reply {attempt} unusable ({failed[task_id]})")
            if item is None:
                continue
            item.update({"task_id": task_id, "source_type": "llm_reviewer", "model": ANALYST_MODEL,
                         "sessions": [m["session_id"] for _, m in runs]})
            rows.append(item)
            say(f"  {task_id}: {len(item.get('observations', []))} observations, "
                f"{len(item.get('concerns', []))} concerns")
        with open(out_path, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
        human = jsonl(os.path.join(HERE, "feedback", "human.jsonl"))
        say(f"wrote {os.path.relpath(out_path, HERE)} ({len(rows)} tasks). Human feedback in feedback/human.jsonl: "
            f"{len(human)} items")
    finally:  # the calls made so far are spent, whatever stopped the command
        ledger("feedback", args.label, total,
               f"{calls} reviewer calls" + (f", failed {sorted(failed)}" if failed else ""))
    if failed:
        raise SystemExit(f"no usable reviewer reply after a retry for {', '.join(sorted(failed))}; the other "
                         f"{len(rows)} tasks are in {os.path.relpath(out_path, HERE)}. Rerun feedback to redo them all")


def train_feedback(label):
    """The feedback the eval generator, the diagnosis and the coding agent may see: rows for train tasks only, and
    human rows that name a session only if it is one of this label's train runs. Returns (human, llm, dropped)."""
    train = {t["id"] for t in TASKS if t["split"] == "train"}
    sessions = {m["session_id"] for _, m in run_dirs(label, "train")}
    human, llm, dropped = [], [], []
    for row in jsonl(os.path.join(HERE, "feedback", "human.jsonl")):
        ok = row.get("task_id") in train and (not row.get("session_id") or row["session_id"] in sessions)
        (human if ok else dropped).append(row)
    for row in jsonl(os.path.join(HERE, "feedback", f"llm-{label}.jsonl")):
        (llm if row.get("task_id") in train else dropped).append(row)
    if dropped:
        say(f"  left out {len(dropped)} feedback rows that name a test task or a session outside {label}'s train runs")
    return human, llm, dropped


# %% Step 3: evals generated from the runs and the feedback, validated, then frozen by a person
def cmd_evals(api, args):
    draft_path = os.path.join(HERE, "evals", "suite.draft.json")
    if args.freeze:
        draft = jload(draft_path)
        if not draft:
            raise SystemExit("no evals/suite.draft.json; run without --freeze first")
        jdump(SUITE, draft["accepted"])
        digest = hashlib.sha256(open(SUITE, "rb").read()).hexdigest()
        open(SUITE.replace(".json", ".sha256"), "w").write(digest + "\n")
        say(f"froze {len(draft['accepted'])} evals in evals/suite.json (sha256 {digest[:12]}). The gate refuses to "
            "grade with a suite whose hash has changed.")
        return
    train = [t for t in TASKS if t["split"] == "train"]
    summaries = []
    for name, meta in run_dirs(args.label, "train"):
        answer = jload(os.path.join(RUNS, args.label, name, "answer.json"))
        summaries.append({"run": name, "task": meta["task"], "files_read": answer["files_read"],
                          "answer": answer["accepted"], "tool_errors": meta["tool_errors"]})
    human, llm, _ = train_feedback(args.label)
    text, cost = analyst(api, prompt_file(
        "eval_generation.md", tasks=json.dumps([{k: t[k] for k in ("id", "tags", "question")} for t in train], indent=1),
        runs=json.dumps(summaries, indent=1), human=json.dumps(human, indent=1), llm=json.dumps(llm, indent=1)))
    proposed = extract_json(text)
    accepted, rejected = graders.validate_suite(proposed, graders.load_key(), TASKS)
    jdump(draft_path, {"from_label": args.label, "model": ANALYST_MODEL, "accepted": accepted, "rejected": rejected})
    for c in accepted:
        detail = c.get("rubric") or c.get("files") or c.get("value") or c.get("status") or ""
        say(f"  + {c['id']} [{c['kind']}] {c.get('applies_to')}: {detail}")
    for c in rejected:
        say(f"  - {c['id']} rejected: {c['rejected']}")
    say(f"wrote evals/suite.draft.json: {len(accepted)} accepted, {len(rejected)} rejected. Read it, edit it if a "
        "check is wrong, then freeze it: python3 loop.py evals --freeze")
    ledger("evals", args.label, cost, f"{len(accepted)} accepted, {len(rejected)} rejected")


# %% Step 4: the eval gate. Fixed answer-key checks, plus the frozen suite, on every run of a label.
def suite_or_none(required):
    if not os.path.exists(SUITE):
        if required:
            raise SystemExit("no frozen evals/suite.json; run evals and evals --freeze first")
        return None, None
    digest = hashlib.sha256(open(SUITE, "rb").read()).hexdigest()
    if digest != open(SUITE.replace(".json", ".sha256")).read().strip():
        raise SystemExit("evals/suite.json changed after it was frozen; re-freeze it and re-grade every label")
    return jload(SUITE), digest


def cmd_gate(api, args):
    key, tasks = graders.load_key(), {t["id"]: t for t in TASKS}
    suite, digest = (None, None) if args.answer_key_only else suite_or_none(required=False)
    judge = graders.Judge(api.client, usd)

    def grade(item):
        name, meta = item
        task = tasks[meta["task"]]
        answer = jload(os.path.join(RUNS, args.label, name, "answer.json"))
        events = load_run(args.label, name)["events"]["session"]
        # A run the service broke is ungraded, not a fail. A timeout or the session cap is the agent's fail.
        infra = answer["accepted"] is None and meta.get("stop") in INFRA_STOPS
        checks = graders.grade_run(key[task["id"]], answer["accepted"], events)
        suite_results, reasons = {}, {}
        for check in suite or []:
            if graders.applies(check, task):
                suite_results[check["id"]], reasons[check["id"]] = graders.run_suite_check(
                    check, task, answer["accepted"], answer["files_read_at_accept"], judge)
        key_pass = all(checks.values())
        suite_pass = all(suite_results.values()) if suite_results and None not in suite_results.values() else None
        incomplete = infra or None in suite_results.values()  # an ungraded check: neither a pass nor a fail
        return {"run": name, "task": task["id"], "split": task["split"], "rep": meta["rep"],
                "session_id": meta["session_id"], "stop": meta["stop"], "infra_error": infra, "incomplete": incomplete,
                "answer": answer["accepted"], "checks": checks, "suite": suite_results, "suite_reasons": reasons,
                "answer_key_pass": key_pass, "suite_pass": suite_pass,
                "gate_pass": None if incomplete else key_pass and suite_pass is not False, "cost_usd": meta["cost_usd"]}

    with concurrent.futures.ThreadPoolExecutor(8) as pool:  # judge calls are the slow part
        results = list(pool.map(grade, run_dirs(args.label)))
    summary = summarize(results)
    summary.update({"label": args.label, "suite_sha256": digest, "graded_at": datetime.now(timezone.utc).isoformat(
        timespec="seconds"), "judge_calls": judge.calls, "judge_failures": judge.failures,
        "answer_key_sha256": hashlib.sha256(open(os.path.join(HERE, "answers", "answers.json"), "rb").read()).hexdigest(),
        "graders_sha256": hashlib.sha256(open(os.path.join(HERE, "graders.py"), "rb").read()).hexdigest(),
        "run": jload(os.path.join(RUNS, args.label, "run.json"))})
    rows = "".join(json.dumps(r, default=str) + "\n" for r in results)
    summary["results_sha256"] = hashlib.sha256(rows.encode()).hexdigest()
    # Each file is replaced whole, results first. A gate stopped between the two leaves an old summary whose hash
    # is not the new results' hash, and compare refuses that label until it is graded again.
    for name, body in (("results.jsonl", rows), ("summary.json", json.dumps(summary, indent=1, default=str))):
        path = os.path.join(RUNS, args.label, name)
        with open(path + ".tmp", "w") as f:
            f.write(body)
        os.replace(path + ".tmp", path)
    print_summary(summary)
    if suite:
        print_agreement(results)
    if judge.calls:
        ledger("gate", args.label, judge.cost, f"{judge.calls} judge calls, {judge.failures} ungraded")


def summarize(results):
    per_task = {}
    for r in results:
        t = per_task.setdefault(r["task"], {"split": r["split"], "reps": 0, "graded": 0, "key": 0, "gate": 0,
                                            "suite": 0, "suite_graded": 0, "infra": 0, "incomplete": 0, "values": []})
        t["reps"] += 1
        t["values"].append((r["answer"] or {}).get("value"))
        if r["incomplete"]:
            t["infra" if r["infra_error"] else "incomplete"] += 1
            continue
        t["graded"] += 1
        t["key"] += r["answer_key_pass"]
        t["gate"] += r["gate_pass"]
        if r["suite_pass"] is not None:
            t["suite_graded"] += 1
            t["suite"] += r["suite_pass"]
    out = {"tasks": per_task, "runs": len(results), "infra_errors": sum(t["infra"] for t in per_task.values()),
           "incomplete": sum(t["incomplete"] for t in per_task.values()),
           "cost_usd": round(sum(r["cost_usd"] for r in results), 4)}
    for split in ("train", "test", "all"):
        rows = [t for t in per_task.values() if (split == "all" or t["split"] == split) and t["graded"]]
        for kind, n in (("key", "graded"), ("gate", "graded"), ("suite", "suite_graded")):
            scored = [t for t in rows if t[n]]
            out[f"{split}_{kind}"] = round(sum(t[kind] / t[n] for t in scored) / len(scored), 3) if scored else None
        out[f"{split}_n"] = sum(t["graded"] for t in rows)
    return out


def print_summary(s):
    print(f"\n{'task':5} {'split':5}  answer key  suite  gate   values")
    for task_id, t in sorted(s["tasks"].items()):
        suite = f"{t['suite']}/{t['suite_graded']}" if t["suite_graded"] else "-"
        print(f"{task_id:5} {t['split']:5}  {t['key']}/{t['graded']:<9} {suite:6} {t['gate']}/{t['graded']:<4} "
              f"{json.dumps(t['values'])[:70]}" + (f"  ({t['infra']} infra)" if t["infra"] else "")
              + (f"  ({t['incomplete']} incomplete)" if t["incomplete"] else ""))
    for split in ("train", "test", "all"):
        tasks_n = sum(1 for t in s["tasks"].values() if split == "all" or t["split"] == split)
        print(f"{split:5} score: answer key {s[f'{split}_key']}, generated suite {s[f'{split}_suite']}, "
              f"gate (both) {s[f'{split}_gate']}  ({s[f'{split}_n']} graded runs of {tasks_n} tasks; runs of one "
              "task are not independent samples)")
    print(f"runs {s['runs']}, infra errors {s['infra_errors']}, incomplete {s['incomplete']}, agent cost "
          f"${s['cost_usd']:.3f}, judge calls {s.get('judge_calls', 0)} ({s.get('judge_failures', 0)} ungraded)\n")


def print_agreement(results):
    """How often the generated suite agrees with the answer key on train runs, and what only the suite caught."""
    train = [r for r in results if r["split"] == "train" and not r["incomplete"] and r["suite_pass"] is not None]
    if not train:
        return
    agree = sum(r["suite_pass"] == r["answer_key_pass"] for r in train)
    only_suite = [r for r in train if r["answer_key_pass"] and not r["suite_pass"]]
    only_key = [r for r in train if not r["answer_key_pass"] and r["suite_pass"]]
    print(f"suite vs answer key on {len(train)} train runs: agree {agree} ({agree / len(train):.0%}); "
          f"suite failed a run the key passed: {len(only_suite)}; key failed a run the suite passed: {len(only_key)}")
    for r in only_suite[:8]:
        failed = [k for k, v in r["suite"].items() if v is False]
        print(f"  only the suite caught {r['run']}: {failed}, answer {json.dumps(r['answer'])[:160]}")
    print()


# %% Step 5: diagnosis, from train runs only
def census(label):
    """Counts the diagnoser should not have to redo: per train task, which checks failed, what it answered, and
    which files the failing and passing runs read."""
    results = [r for r in jsonl(os.path.join(RUNS, label, "results.jsonl")) if r["split"] == "train"]
    if not results:
        raise SystemExit(f"grade {label} first: python3 loop.py gate --label {label}")
    lines = [f"# Census of {label}, train split only", "",
             "| task | passed (gate) | failing checks | values submitted | files read only by failing runs |",
             "|---|---|---|---|---|"]
    for task_id in sorted({r["task"] for r in results}):
        rows = [r for r in results if r["task"] == task_id]
        fails = {}
        for r in rows:
            for k, v in list(r["checks"].items()) + list(r["suite"].items()):
                fails[k] = fails.get(k, 0) + (v is False)
        read = {r["run"]: set(jload(os.path.join(RUNS, label, r["run"], "answer.json"))["files_read"]) for r in rows}
        good = set().union(*[read[r["run"]] for r in rows if r["gate_pass"]] or [set()])
        bad = set().union(*[read[r["run"]] for r in rows if r["gate_pass"] is False] or [set()])
        lines.append(f"| {task_id} | {sum(bool(r['gate_pass']) for r in rows)}/{len(rows)} | "
                     f"{', '.join(f'{k} x{v}' for k, v in fails.items() if v) or '-'} | "
                     f"{', '.join(json.dumps((r['answer'] or {}).get('value')) for r in rows)} | "
                     f"{', '.join(sorted(bad - good)) or '-'} |")
    return "\n".join(lines)


def cmd_diagnose(api, args):
    out_dir = os.path.join(RUNS, args.label, "diagnosis")
    text_census = census(args.label)
    harness = load_harness(jload(os.path.join(RUNS, args.label, "run.json"))["harness"])
    results = [r for r in jsonl(os.path.join(RUNS, args.label, "results.jsonl")) if r["split"] == "train"]
    failing = [r for r in results if r["gate_pass"] is False]
    passing = [r for r in results if r["gate_pass"]][:5]

    def failed_checks(r):
        return ", ".join(k for k, v in list(r["checks"].items()) + list(r["suite"].items()) if v is False) or "-"
    transcripts = "\n\n".join(f"## {r['run']} ({'pass' if r['gate_pass'] else 'fail: ' + failed_checks(r)})\n"
                              f"{render_run(args.label, r['run'])}" for r in failing + passing)
    human, llm, _ = train_feedback(args.label)
    text, cost = analyst(api, prompt_file(
        "diagnosis.md", census=text_census, system=harness["system"], tools=json.dumps(harness["tools"], indent=1),
        checks=harness["text"]["checks.py"], human=json.dumps(human, indent=1), llm=json.dumps(llm, indent=1),
        suite=json.dumps(jload(SUITE, []), indent=1), transcripts=transcripts))
    os.makedirs(out_dir, exist_ok=True)
    open(os.path.join(out_dir, "census.md"), "w").write(text_census + "\n")
    open(os.path.join(out_dir, "diagnosis.md"), "w").write(text.strip() + "\n")
    say(f"wrote runs/{args.label}/diagnosis/census.md and diagnosis.md ({len(failing)} failing, "
        f"{len(passing)} passing train runs read)")
    ledger("diagnose", args.label, cost)


# %% Step 6: the change, made by Claude Code in a scratch folder that holds only what it may see
def forbidden_strings():
    """Answer values, dataroom file names, and the names and terms in agent/forbidden.txt. A harness that contains
    one has learned the test, not the job."""
    key = graders.load_key()
    values = {str(k["value"]) for k in key.values() if k["kind"] == "label"}
    for k in key.values():
        if k["kind"] == "number" and k["value"] % 1:
            exact = f"{k['value']:g}"
            values |= {exact, f"{round(k['value'], 2):g}"}
            if len(exact.split(".")[1]) <= 2:
                values.add(f"{round(k['value'], 1):g}")
    path = os.path.join(HERE, "agent", "forbidden.txt")
    listed = {line.strip() for line in open(path) if line.strip() and not line.startswith("#")} \
        if os.path.exists(path) else set()
    stems = {os.path.splitext(os.path.basename(p))[0] for p in dataroom_files()}
    files = {os.path.basename(p) for p in dataroom_files()} | {s for s in stems if "_" in s or "-" in s}
    return sorted(values | listed | files)


def guards(base_path, cand_path):
    """Problems with a candidate harness. An empty list means it may be scored. Static only: nothing in the
    candidate runs here. checks.py is outside the change surface, so it must be the base's, byte for byte."""
    problems = []
    extra = set(os.listdir(cand_path)) - set(HARNESS_FILES) - {"__pycache__"}
    if extra:
        problems.append(f"files outside the harness surfaces: {sorted(extra)}")
    read = lambda folder, name: open(os.path.join(folder, name)).read() if os.path.exists(  # noqa: E731
        os.path.join(folder, name)) else None
    if read(cand_path, "checks.py") != read(base_path, "checks.py"):
        problems.append("checks.py changed; it runs on your host, so only you change it, and then in a new baseline")
    try:
        cand, base = load_harness(cand_path), load_harness(base_path)
    except Exception as error:  # a missing file or tools.json that is not JSON
        return problems + [f"the harness does not load: {error!r}"]
    def strip(x):  # a tool definition without its descriptions, the only text the change may edit
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if not (k == "description" and isinstance(v, str))}
        return [strip(v) for v in x] if isinstance(x, list) else x

    def contract(tools):  # every definition, keyed by type, name and MCP server, so none can hide another
        keyed = {}
        for t in tools:
            key = "/".join(str(t[k]) for k in ("type", "name", "mcp_server_name") if t.get(k))
            keyed.setdefault(key, []).append(strip(t))
        return keyed
    was, now = contract(base["tools"]), contract(cand["tools"])
    if now != was:
        changed = sorted(k for k in set(was) | set(now) if was.get(k) != now.get(k))
        problems.append(f"tool definitions changed beyond their descriptions: {changed}")
    submit = next((t for t in cand["tools"] if t.get("name") == "submit_answer"), {})
    schema = submit.get("input_schema", {})
    if not {"value", "status", "sources", "explanation"} <= set(schema.get("required", [])):
        problems.append("submit_answer must still require value, status, sources and explanation")
    if schema.get("properties", {}).get("status", {}).get("enum") != ["reported", "derived", "unknown"]:
        problems.append("submit_answer's status enum changed; the graders depend on it")
    text = "\n".join(cand["text"][n] for n in CHANGE_SURFACE)
    hits = [s for s in forbidden_strings() if s.lower() in text.lower()]
    if hits:
        problems.append(f"contains dataroom-specific strings (answers, names or file names): {hits}")
    size = len(cand["system"]) + sum(len(json.dumps(t)) for t in cand["tools"])
    if size > 12000:
        problems.append(f"system prompt plus tool definitions are {size} characters; the cap is 12,000")
    return problems


def stage_train(label, out):
    """What the coding agent may see, in one folder: a copy of the label's harness, the diagnosis and census, the
    train runs as transcripts, and the feedback. No test runs, no answer key, no graders."""
    base = jload(os.path.join(RUNS, label, "run.json"))["harness"]
    diag = os.path.join(RUNS, label, "diagnosis")
    os.makedirs(out, exist_ok=True)
    shutil.copytree(os.path.join(HERE, base), os.path.join(out, "harness"), ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("diagnosis.md", "census.md"):
        if os.path.exists(os.path.join(diag, name)):
            shutil.copy(os.path.join(diag, name), out)
    os.makedirs(os.path.join(out, "runs"), exist_ok=True)
    for name, _ in run_dirs(label, "train"):
        open(os.path.join(out, "runs", f"{name}.txt"), "w").write(render_run(label, name) + "\n")
    os.makedirs(os.path.join(out, "feedback"), exist_ok=True)
    human, llm, _ = train_feedback(label)
    for name, rows in (("human.jsonl", human), (f"llm-{label}.jsonl", llm)):
        with open(os.path.join(out, "feedback", name), "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    return out


def cmd_stage_train(api, args):
    if os.path.exists(args.out) and os.listdir(args.out):
        raise SystemExit(f"{args.out} is not empty")
    stage_train(args.label, args.out)
    say(f"staged {len(os.listdir(os.path.join(args.out, 'runs')))} train runs, the harness, diagnosis and feedback "
        f"of {args.label} in {args.out}")


def cmd_guards(api, args):
    problems = guards(os.path.join(HERE, args.base), os.path.join(HERE, args.candidate))
    print(json.dumps({"base": args.base, "candidate": args.candidate, "problems": problems}, indent=1))
    sys.exit(1 if problems else 0)


def cmd_change(api, args):
    base = jload(os.path.join(RUNS, args.label, "run.json"))["harness"]
    target = os.path.join(HERE, args.to)
    if os.path.exists(target):
        raise SystemExit(f"{args.to} exists; pick a new folder")
    diag = os.path.join(RUNS, args.label, "diagnosis")
    scratch, config = tempfile.mkdtemp(prefix="loop-change-"), tempfile.mkdtemp(prefix="loop-claude-config-")
    stage_train(args.label, scratch)
    # Claude Code may read the scratch folder and edit two files, nothing else: no shell, no reads outside it.
    settings = {"permissions": {"allow": ["Read", "Glob", "Grep"] + [f"Edit(./harness/{n})" for n in CHANGE_SURFACE],
                                "blockReadsOutsideWorkingDirectories": True,
                                "blockWritesOutsideWorkingDirectories": True}}
    # CMA_LOOP_CLAUDE_ARGS adds arguments for a claude build that needs them (a wrapper's own flags, say).
    extra = shlex.split(os.environ.get("CMA_LOOP_CLAUDE_ARGS", ""))
    command = ["claude", *extra, "-p", "--bare", "--model", args.coder_model, "--permission-mode", "dontAsk",
               "--settings", json.dumps(settings), "--max-budget-usd", str(args.coder_budget_usd),
               "--output-format", "json", prompt_file("change.md")]
    # A clean environment and an empty config folder: the coding agent inherits no settings, credential helper,
    # model or session of whoever runs the loop.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
                                      "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
           if k in os.environ}
    env.update({"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": args.region, "CLAUDE_CONFIG_DIR": config,
                "ANTHROPIC_MODEL": args.coder_model})
    if args.profile:
        env["AWS_PROFILE"] = args.profile
    say(f"Claude Code ({args.coder_model}, cap ${args.coder_budget_usd}) is editing a copy of {base} in {scratch}")
    started = time.monotonic()
    proc = subprocess.run(command, cwd=scratch, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=1800)
    redact = lambda text: re.sub(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", "<access key ID>", text)  # noqa: E731
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError:
        result = {"raw_stdout": redact(proc.stdout[-4000:]), "stderr": redact(proc.stderr[-4000:]),
                  "returncode": proc.returncode}
    # The model that ran, from Claude Code's own usage report. A build can swap the requested model without failing.
    result["effective_models"] = sorted((result.get("modelUsage") or {}).keys())
    jdump(os.path.join(diag, "claude-code.json"), result)
    shutil.copytree(os.path.join(scratch, "harness"), target, ignore=shutil.ignore_patterns("__pycache__"))
    diff = []
    for name in HARNESS_FILES:
        a = open(os.path.join(HERE, base, name)).read().splitlines(keepends=True)
        path_b = os.path.join(target, name)
        b = open(path_b).read().splitlines(keepends=True) if os.path.exists(path_b) else []
        diff += difflib.unified_diff(a, b, f"{base}/{name}", f"{args.to}/{name}")
    open(os.path.join(diag, "change.diff"), "w").write("".join(diff))
    problems = guards(os.path.join(HERE, base), target)
    jdump(os.path.join(diag, "guards.json"), {"candidate": args.to, "problems": problems})
    cost = float(result.get("total_cost_usd") or 0)
    say(f"Claude Code finished in {time.monotonic() - started:.0f}s, ${cost:.3f} (its own estimate), requested model "
        f"{args.coder_model}, effective models {result['effective_models']}, "
        f"{len(result.get('permission_denials') or [])} permission denials. Diff: {len(diff)} lines in "
        f"runs/{args.label}/diagnosis/change.diff")
    print(str(result.get("result", ""))[:2000])
    ledger("change", args.label, cost, f"Claude Code, requested {args.coder_model}, ran {result['effective_models']}")
    shutil.rmtree(config, ignore_errors=True)
    if problems:
        say("guards FAILED:\n  - " + "\n  - ".join(problems))
        sys.exit(1)
    say(f"guards passed. Next: python3 loop.py run --harness {args.to} --label <new label>")


# %% Step 7: compare two graded labels with the gate rule, against a no-change control
def rate(t):
    return t["gate"] / t["graded"] if t["graded"] else None


def compare_inputs(labels):
    """Checks on what compare compares, run by compare and again by promote. labels: (baseline, control, candidate).
    Returns (summaries, problems, record): record is what promote later checks against the files as they are then."""
    summaries = [jload(os.path.join(RUNS, label, "summary.json")) for label in labels]
    if not all(summaries):
        raise SystemExit("grade the baseline, the candidate and the control first")
    problems = []
    if any(len({s.get(k) for s in summaries}) > 1 for k in ("suite_sha256", "answer_key_sha256", "graders_sha256")):
        problems.append("the labels were graded with different graders; re-grade all three")
    suite, suite_digest = suite_or_none(required=False)  # kept apart from each label's results hash below
    if not suite or any(s.get("suite_sha256") != suite_digest for s in summaries):
        problems.append("all three labels must be graded with the frozen, non-empty evals/suite.json "
                        "(--answer-key-only is for calibration)")
    if len(set(labels)) < 3:
        problems.append(f"the baseline, control and candidate must be three labels, not {labels}")
    sessions = [{r["session_id"] for r in jsonl(os.path.join(RUNS, label, "results.jsonl"))} for label in labels]
    if len(set(labels)) == 3 and any(x & y for i, x in enumerate(sessions) for y in sessions[i + 1:]):
        problems.append("two labels share session IDs; each label must be its own runs")
    if len({(s["run"].get("dataroom_hash"), s["run"].get("tasks_sha256")) for s in summaries}) > 1:
        problems.append("the labels ran on different datarooms or tasks")
    for label, s in zip(labels, summaries):  # the scores compare reads must be the ones results.jsonl gives
        path = os.path.join(RUNS, label, "results.jsonl")
        derived, digest = summarize(jsonl(path)), hashlib.sha256(open(path, "rb").read()).hexdigest()
        if s.get("results_sha256", digest) != digest or any(s.get(k) != v for k, v in derived.items()):
            problems.append(f"{label}: summary.json is not the summary of its results.jsonl (a gate that stopped "
                            f"part way?); grade {label} again")
    record = {"labels": list(labels), "suite_sha256": suite_digest, "results_sha256": {label: hashlib.sha256(open(
        os.path.join(RUNS, label, "results.jsonl"), "rb").read()).hexdigest() for label in labels}}
    return summaries, problems, record


def cmd_compare(api, args):
    labels = (args.baseline, args.control, args.candidate)
    (a, c, b), reasons, inputs = compare_inputs(labels)
    if c["run"]["harness_hash"] != a["run"]["harness_hash"] or c["run"]["model"] != a["run"]["model"]:
        reasons.append("the control is not the baseline's harness and model run again")
    # Every task in tasks.json, every rep, graded and complete, in all three labels: a partial run can't pass.
    reps = {s["run"]["reps"] for s in (a, b, c)}
    if len(reps) > 1:
        reasons.append(f"the labels ran different numbers of reps: {sorted(reps)}")
    need = {(t["id"], r) for t in TASKS for r in range(1, max(reps) + 1)}
    for label in (args.baseline, args.control, args.candidate):
        done = {(r["task"], r["rep"]) for r in jsonl(os.path.join(RUNS, label, "results.jsonl"))
                if r["gate_pass"] is not None}
        if need - done:
            reasons.append(f"{label} is incomplete: {len(need - done)} of {len(need)} planned runs have no complete "
                           f"grade, such as {sorted(need - done)[:4]}; re-run with --retry-failed and re-grade")
    gain = (b["test_gate"] or 0) - (a["test_gate"] or 0)
    noise = abs((c["test_gate"] or 0) - (a["test_gate"] or 0))
    if gain <= noise:
        reasons.append(f"test score moved {gain:+.3f}, not more than the control's spread {noise:.3f}")
    if gain < args.min_gain:
        reasons.append(f"test score moved {gain:+.3f}; the rule needs at least +{args.min_gain}")
    # A task regresses when it drops more than any task dropped between the baseline and its control.
    control_drop = max([max(0.0, rate(a["tasks"][k]) - rate(t)) for k, t in c["tasks"].items()
                        if rate(t) is not None and rate(a["tasks"][k]) is not None] or [0.0])
    regressions = [k for k, t in a["tasks"].items() if k in b["tasks"] and rate(t) is not None and
                   rate(b["tasks"][k]) is not None and rate(t) - rate(b["tasks"][k]) > max(0.4, control_drop)]
    if regressions:
        reasons.append(f"tasks that dropped by more than {max(0.4, control_drop):.2f}: {regressions}")
    cost_a, cost_b = a["cost_usd"] / max(1, a["runs"]), b["cost_usd"] / max(1, b["runs"])
    if cost_b > args.max_cost_ratio * cost_a:
        reasons.append(f"cost per run rose from ${cost_a:.4f} to ${cost_b:.4f}, over {args.max_cost_ratio}x")
    problems = guards(os.path.join(HERE, a["run"]["harness"]), os.path.join(HERE, b["run"]["harness"]))
    if problems:
        reasons.append(f"guards: {problems}")
    print(f"\n{'task':5} {'split':5} " + " ".join(f"{x:>8}" for x in labels))
    rows = {}
    for task_id in sorted(a["tasks"]):
        cells = [s["tasks"].get(task_id, {"gate": 0, "graded": 0}) for s in (a, c, b)]
        flip = "fixed" if rate(cells[2]) and rate(cells[2]) > (rate(cells[0]) or 0) + 0.39 else (
            "worse" if rate(cells[0]) and (rate(cells[2]) or 0) < rate(cells[0]) - 0.39 else "")
        rows[task_id] = {"split": a["tasks"][task_id]["split"], "flip": flip,
                         **{lab: f"{x['gate']}/{x['graded']}" for lab, x in zip(labels, cells)}}
        print(f"{task_id:5} {a['tasks'][task_id]['split']:5} " +
              " ".join(f"{x['gate']}/{x['graded']:<6}".rjust(8) for x in cells) + (f"  {flip}" if flip else ""))
    for split in ("train", "test"):
        print(f"{split:5} gate {a[f'{split}_gate']} (control {c[f'{split}_gate']}) -> {b[f'{split}_gate']}; "
              f"answer key {a[f'{split}_key']} -> {b[f'{split}_key']}; suite {a[f'{split}_suite']} -> {b[f'{split}_suite']}")
    print(f"test gain {gain:+.3f}, control spread {noise:.3f}; cost per run ${cost_a:.4f} -> ${cost_b:.4f}")
    passed = not reasons
    jdump(os.path.join(RUNS, args.candidate, "compare.json"), {
        "baseline": args.baseline, "candidate": args.candidate, "control": args.control, "passed": passed,
        "reasons": reasons, "test_gain": round(gain, 3), "control_spread": round(noise, 3), "regressions": regressions,
        "evaluated": {"harness": b["run"]["harness"], "harness_hash": b["run"]["harness_hash"],
                      "model": b["run"]["model"], "baseline_harness_hash": a["run"]["harness_hash"], **inputs},
        "scores": {lab: {k: s[k] for k in ("train_gate", "test_gate", "train_key", "test_key", "train_suite",
                                           "test_suite", "runs", "cost_usd")} for lab, s in zip(labels, (a, c, b))},
        "tasks": rows})
    print("\nGATE " + ("PASSED" if passed else "FAILED:\n  - " + "\n  - ".join(reasons)))
    sys.exit(0 if passed else 1)


# %% Step 8: promote a candidate that passed: the stored agent gets a new version
def cmd_promote(api, args):
    verdict = jload(os.path.join(RUNS, args.candidate, "compare.json"))
    if not verdict or not verdict["passed"] or verdict["baseline"] != args.baseline:
        raise SystemExit(f"{args.candidate} has not passed the gate against {args.baseline}; not promoting")
    state, seen = agent_state(), verdict["evaluated"]
    if "suite_sha256" not in seen or "results_sha256" not in seen:
        raise SystemExit("not promoting: this compare record predates the input checks; run compare again")
    _, stale, now = compare_inputs(tuple(seen["labels"]))  # the suite, labels and sessions as they are now
    if stale or now != {k: seen[k] for k in now}:
        raise SystemExit("not promoting: compare's inputs changed or no longer pass ("
                         + ("; ".join(stale) or "a label was re-graded or the suite re-frozen") + "); run compare again")
    harness = load_harness(seen["harness"])
    incumbent = state["versions"][str(state["latest"])]["hash"]
    problems = [f"{seen['harness']} changed after it was evaluated ({seen['harness_hash']} -> {harness['hash']})"
                if harness["hash"] != seen["harness_hash"] else None,
                f"it ran on {seen['model']}, the agent's model is {state['model']}; promote updates system and tools "
                "only" if seen["model"] != state["model"] else None,
                f"the agent's current version ({incumbent}) is not the baseline it beat ({seen['baseline_harness_hash']})"
                if incumbent != seen["baseline_harness_hash"] else None]
    if any(problems):
        raise SystemExit("not promoting: " + "; ".join(p for p in problems if p))
    # checks.py is not part of the agent: it runs in this loop (or your app). guards keep it the incumbent's.
    raw = api.write(api.once.beta.agents.with_raw_response.update, state["id"], group=Api.AGENT,
                    version=state["latest"],
                    system=harness["system"], tools=harness["tools"])
    agent = raw.parse()
    state["latest"] = agent.version
    state["versions"][str(agent.version)] = {"harness": harness["path"], "hash": harness["hash"]}
    jdump(os.path.join(RUNS, "agent.json"), state)
    say(f"promoted {harness['path']}: agent {agent.id} is now version {agent.version} ({request_id(raw)}). "
        "Callers that name the agent without a version get it on their next session; pin a version to hold back.")


def cmd_clean(api, args):
    """Deletes the sessions in runs/sessions.jsonl that were created and not yet deleted, in this account and
    Region. Sessions of this loop's agent that the journal doesn't list are reported, not deleted."""
    account, events = caller_account(args), jsonl(os.path.join(RUNS, "sessions.jsonl"))
    created = {e["session_id"]: e for e in events if e["event"] == "created"}
    found_attempts = {e.get("attempt") for e in events if e["event"] == "created"}
    abandoned = {e.get("attempt") for e in events if e["event"] == "abandoned"}
    for entry in events:  # a create whose answer was lost by a run that then died: look for its attempt ID
        if (entry["event"] == "creating" and entry["attempt"] not in found_attempts
                and (entry.get("account"), entry.get("region")) == (account, args.region)):
            # Abandoned attempts are looked up again on every clean (one listing each, no wait), until found and
            # deleted: abandoning lets a run go on, but its session may still be listed later.
            seen = entry["attempt"] in abandoned
            found = find_attempt(api, entry["agent"], entry["attempt"], entry["since"], wait=0 if seen else 15)
            fields = {k: entry.get(k) for k in ("label", "task", "rep", "agent", "region", "account")}
            if found:
                journal("created", found.id, attempt=entry["attempt"], found_by="clean", **fields)
                created[found.id] = {**entry, "session_id": found.id}
            elif not seen:  # running clean is your decision to give it up for runs
                journal("abandoned", None, attempt=entry["attempt"], **fields)
                say(f"  create attempt {entry['attempt']} ({entry.get('label')} {entry.get('task')}) made no session "
                    "that a listing shows yet; marked abandoned, and clean will look again next time")
    open_ids = set(created) - {e["session_id"] for e in events if e["event"] in ("deleted", "gone")}
    deleted = 0
    for session_id in sorted(open_ids):
        entry = created[session_id]
        if (entry.get("account"), entry.get("region")) != (account, args.region):
            say(f"  {session_id}: journaled for account {entry.get('account')} in {entry.get('region')}; not this one")
            continue
        try:
            status = api.client.beta.sessions.retrieve(session_id).status
        except anthropic.NotFoundError:
            journal("gone", session_id)
            continue
        if status == "running":
            api.write(api.once.beta.sessions.events.send, session_id, group=Api.STOP,
                      events=[{"type": "user.interrupt"}])
            time.sleep(5)
        api.write(api.once.beta.sessions.delete, session_id, group=Api.STOP)
        journal("deleted", session_id)
        deleted += 1
        say(f"  deleted {session_id} ({entry.get('label')} {entry.get('task')} r{entry.get('rep')}, {status})")
    state = agent_state()
    if state.get("id"):
        unknown = [item.id for item in api.client.beta.sessions.list(agent_id=state["id"]) if item.id not in created]
        if unknown:
            say(f"  {len(unknown)} sessions of agent {state['id']} are not in this loop's journal, so clean leaves "
                f"them: {unknown[:10]}")
    if args.archive_agent and state.get("id"):
        api.write(api.once.beta.agents.archive, state["id"], group=Api.AGENT)
        say(f"archived agent {state['id']} (agents cannot be deleted)")
    say(f"deleted {deleted} journaled sessions that were left")


# %% Export a round for publishing: account IDs replaced, nothing else changed
def scrub(text):
    """Account IDs to 111122223333; IAM unique IDs and access key IDs to placeholders; the home folder and user name
    out of paths. A session's created_by.role_id is the unique ID (AROA...) of the role that created it."""
    import getpass
    import re
    text = re.sub(r"(?<!\d)\d{12}(?!\d)", "111122223333", text)
    text = re.sub(r'("role_id":\s*")[^"]*"', r'\1AROAEXAMPLECALLERID"', text)
    text = re.sub(r"\bAROA[A-Z0-9]{12,}\b", "AROAEXAMPLECALLERID", text)
    text = re.sub(r"\b(AIDA|AGPA|ANPA|ANVA|AIPA|APKA)[A-Z0-9]{12,}\b", r"\1EXAMPLE", text)
    text = re.sub(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", "<access key ID>", text)
    text = text.replace(os.path.expanduser("~"), "~")
    user = getpass.getuser()
    return re.sub(rf"\b{re.escape(user)}\b", "user", text) if len(user) > 2 else text


def cmd_export(api, args):
    """Copies one round into output/ for publishing: summaries and per-run results for the compared labels, the
    diagnosis, the change and its guards, feedback, the frozen suite, the ledger, calibration summaries, and full
    traces (session.json and spans.json) for a few sessions: each test task the candidate fixed, before and after."""
    cmp = jload(os.path.join(RUNS, args.candidate, "compare.json"))
    if not cmp:
        raise SystemExit(f"run compare for {args.candidate} first")
    # Assembled in a temporary folder first, so a failure leaves output/ as it was.
    final, out, count = os.path.join(HERE, "output"), tempfile.mkdtemp(prefix=".export-", dir=RUNS), 0

    def put(src, rel):
        nonlocal count
        if os.path.exists(src):
            dst = os.path.join(out, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            open(dst, "w").write(scrub(open(src, errors="replace").read()))
            count += 1

    def put_tree(src, rel):  # nested folders too, such as the skill's diagnosis/skill-v3/
        for root, dirs, files in os.walk(src):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for name in sorted(f for f in files if not f.endswith(".draft.json")):
                put(os.path.join(root, name), os.path.join(rel, os.path.relpath(os.path.join(root, name), src)))

    try:
        export_round(cmp, args, out, put, put_tree)
        # Replace what this round owns; output/console/, other labels' folders and earlier rounds' traces stay.
        nested = ("runs", "sessions")
        owned = [os.path.join(top, name) for top in nested if os.path.isdir(os.path.join(out, top))
                 for name in os.listdir(os.path.join(out, top))]
        owned += [name for name in os.listdir(out) if name not in nested]
        for rel in owned:
            dst = os.path.join(final, rel)
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            elif os.path.exists(dst):
                os.remove(dst)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(os.path.join(out, rel), dst)
    finally:
        shutil.rmtree(out, ignore_errors=True)
    say(f"wrote {count} files to output/ (account IDs replaced by 111122223333, IAM unique IDs and key IDs by "
        f"placeholders, home folder and user name removed); full traces for test tasks fixed by {cmp['candidate']}")


def export_round(cmp, args, out, put, put_tree):
    labels = [cmp["baseline"], cmp["control"], cmp["candidate"]]
    for label in labels + sorted(set(args.also or [])):
        for name in ("run.json", "summary.json", "results.jsonl", "compare.json"):
            put(os.path.join(RUNS, label, name), f"runs/{label}/{name}")
    put_tree(os.path.join(RUNS, cmp["baseline"], "diagnosis"), f"runs/{cmp['baseline']}/diagnosis")
    for folder in ("feedback", "evals"):
        put_tree(os.path.join(HERE, folder), folder)
    put(os.path.join(RUNS, "ledger.jsonl"), "runs/ledger.jsonl")
    fixed = [k for k, row in cmp["tasks"].items() if row.get("flip") == "fixed" and row["split"] == "test"]
    for task in fixed:
        for label in (cmp["baseline"], cmp["candidate"]):
            runs = [name for name, meta in run_dirs(label) if meta["task"] == task]
            results = {r["run"]: r for r in jsonl(os.path.join(RUNS, label, "results.jsonl"))}
            want = label == cmp["candidate"]  # a passing run of the candidate, a failing run of the baseline
            pick = next((n for n in runs if results.get(n, {}).get("gate_pass") == want), None)
            for name in ("session.json", "spans.json", "answer.json", "meta.json") if pick else ():
                put(os.path.join(RUNS, label, pick, name), f"sessions/{label}-{pick}/{name}")
            if pick:
                open(os.path.join(out, "sessions", f"{label}-{pick}", "transcript.txt"), "w").write(
                    scrub(render_run(label, pick)) + "\n")
    say(f"  full traces for test tasks fixed by {cmp['candidate']}: {fixed}")


# %% Command line
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    p.add_argument("--region", default=os.environ.get("AWS_REGION"))
    p.add_argument("--model", default="us.anthropic.claude-haiku-5-5", help="the agent's model")
    p.add_argument("--agent-name", default="improvement-loop-dataroom-analyst")
    p.add_argument("--writes-per-minute", type=float, default=50,
                   help="session creates and sends a minute; the account allows about 60, shared")
    p.add_argument("--record", help="append each created resource ID to this markdown table")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("run")
    s.add_argument("--harness", required=True)
    s.add_argument("--label", required=True)
    s.add_argument("--reps", type=int, default=5)
    s.add_argument("--tasks", help="comma-separated task IDs (default: all)")
    s.add_argument("--concurrency", type=int, default=6)
    s.add_argument("--timeout", type=int, default=600, help="seconds per session")
    s.add_argument("--abandon-pending", action="store_true",
                   help="give up create attempts whose session no lookup finds, and run those tasks again")
    s.add_argument("--session-cap-usd", type=float, default=0.5)
    s.add_argument("--budget-usd", type=float, default=10)
    s.add_argument("--retry-failed", action="store_true", help="run again the runs that ended in an infra failure")
    for name in ("feedback", "diagnose"):
        sub.add_parser(name).add_argument("--label", required=True)
    s = sub.add_parser("evals")
    s.add_argument("--label")
    s.add_argument("--freeze", action="store_true")
    s = sub.add_parser("gate")
    s.add_argument("--label", required=True)
    s.add_argument("--answer-key-only", action="store_true", help="skip the generated suite (calibration)")
    s = sub.add_parser("change")
    s.add_argument("--label", required=True, help="the graded, diagnosed label whose harness is the base")
    s.add_argument("--to", required=True, help="new harness folder, such as agent/harness/v2")
    s.add_argument("--coder-model", default="us.anthropic.claude-opus-5-5",
                   help="a Bedrock model ID or a Claude Code alias (opus, sonnet)")
    s.add_argument("--coder-budget-usd", type=float, default=3)
    s = sub.add_parser("stage-train", help="copy what the coding agent may see (train only) into a folder")
    s.add_argument("--label", required=True)
    s.add_argument("--out", required=True)
    s = sub.add_parser("guards", help="check a candidate harness against its base; exit 1 on any problem")
    s.add_argument("--base", required=True)
    s.add_argument("--candidate", required=True)
    s = sub.add_parser("compare")
    s.add_argument("baseline")
    s.add_argument("candidate")
    s.add_argument("--control", required=True, help="the baseline's harness run again under another label")
    s.add_argument("--min-gain", type=float, default=0.10)
    s.add_argument("--max-cost-ratio", type=float, default=1.5)
    s = sub.add_parser("promote")
    s.add_argument("candidate")
    s.add_argument("--baseline", required=True)
    s = sub.add_parser("clean")
    s.add_argument("--archive-agent", action="store_true")
    s = sub.add_parser("export", help="copy one compared round into output/, redacted, for publishing")
    s.add_argument("candidate", help="the candidate label you ran compare for")
    s.add_argument("--also", nargs="*", help="more labels whose summaries to include, such as calibration runs")
    args = p.parse_args()
    if not args.region:
        raise SystemExit("set AWS_REGION or pass --region")
    commands = {"run": cmd_run, "feedback": cmd_feedback, "evals": cmd_evals, "gate": cmd_gate,
                "diagnose": cmd_diagnose, "stage-train": cmd_stage_train, "guards": cmd_guards, "change": cmd_change, "compare": cmd_compare, "promote": cmd_promote,
                "clean": cmd_clean, "export": cmd_export}
    commands[args.command](Api(args), args)


if __name__ == "__main__":
    main()
