"""Interrupt a Claude Managed Agents session once it passes a cost or token threshold. Best effort, not a bound.

CMA on Amazon Bedrock refuses session budgets, so this guard does the job in your app: it follows the
session's events, prices each model request (span.model_request_end) with prices.py, keeps a running
total, and sends user.interrupt once the total passes the cap. It can only react after a request has
ended, so the session always goes past the cap by the request that crossed it, and by anything that
ends before the interrupt lands. Then it reports how far past the cap the session went, and compares its
total with the session's own `usage`.

    export AWS_PROFILE=... AWS_REGION=us-east-1 SESSION_ROLE_ARN=... RUNTIME_ARN=...
    python budget.py --task long --max-usd 0.05                       # Sonnet 5.5, stopped early
    python budget.py --task long --max-usd 0.05 --stay-under          # predicts the next request, stops sooner
    python budget.py --task long --model haiku --max-tokens 150000
    python budget.py --task small --model haiku --tenant tenant-b     # runs to the end
    python budget.py --task long --max-usd 0.05 --drop-stream-after 3 # test: drop the stream once, then resume

    # Any existing session, from any agent: its earlier turns count toward the cap.
    python budget.py --session sesn_... --max-usd 1.00                # price it; if running, watch it
    python budget.py --session sesn_... --max-usd 1.00 --message "Continue."

Watching: it opens the stream first, then lists the events already in the session, and skips every event
ID it has seen, so nothing is missed or counted twice. If the session is running and already over the
cap when it attaches, it interrupts at once. If the stream fails or closes while the session is still
running, it reconnects the same way. After --max-reconnects failures in a row, or after --deadline
seconds, it interrupts the session rather than leave it spending unwatched, and says so.

It follows the primary thread only. A coordinator's subagents report their model requests in their own
threads, which no stream carries, so the guard can't count them as they happen. On a session whose agent is
a coordinator (or that has subagent threads), it adds the subagents' recorded usage at attach, priced at each
subagent's model, and then refuses to watch a turn or send a message, because it would undercount, unless you
pass --primary-thread-only. An idle coordinator session is priced in full and left alone.

Attaching with --message: it first looks at the session itself. If a turn is running and the session is
already past the cap, it interrupts that turn and waits until the session stops, whatever the message. It
sends the message only if the session is under the cap.

Exit codes: 0 the turn ended with end_turn (finished, or interrupted at the cap), or there was nothing to
watch. 1 the guard lost the session, couldn't confirm an interrupt, or the turn failed (refusal, another stop
reason). 2 refused: a coordinator session, without --primary-thread-only. 3 the message was not sent because
the session was already past the cap (any running turn was interrupted and stopped).
Every agent and session it creates goes into created.jsonl.
"""
import argparse
import json
import os
import queue
import secrets
import threading
import time

import anthropic
from anthropic import AnthropicBedrock

try:
    import httpx2 as httpx  # the HTTP library anthropic 2.17 uses; a dropped stream raises its errors
except ImportError:
    import httpx

import prices

MODELS = {"sonnet": "us.anthropic.claude-sonnet-5-5", "haiku": "us.anthropic.claude-haiku-5-5"}
TASKS = {
    # About 80 model requests if nothing stops it.
    "long": (
        "Work in /mnt/workspace. First use bash to create data/file_01.txt to data/file_40.txt, each with 300 "
        "lines of the form 'row N: VALUE', where VALUE is a random number (seq and $RANDOM work). Then handle the "
        "files one at a time, in order: read the file with the read tool, then use the write tool to save "
        "data/file_NN.summary.md with its line count, smallest and largest VALUE, and one sentence about it. "
        "Use one read call and one write call per file, and don't use bash for the analysis. When all 40 are "
        "done, reply with a table of the results."
    ),
    # The first-agent task: three tool calls.
    "small": (
        "Use bash to find this machine's OS, kernel, CPU architecture and CPU count. Write what you found to "
        "report.md as a short Markdown list, then read report.md back and reply with its contents."
    ),
}
SYSTEM = "You are a careful assistant. Follow the task's instructions exactly. Reply in English."
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
LEDGER = os.environ.get("CMA_LEDGER") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "created.jsonl")
STREAM_ERRORS = (anthropic.APIError, httpx.HTTPError)

client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION"))
once = client.with_options(max_retries=0)  # creates and sends are not idempotent
START = time.time()


def say(text):
    print(f"{time.time() - START:6.1f}s  {text}", flush=True)


def record_created(kind, resource, name):
    """One JSON line per resource this script creates. report.py and ../agents-as-code/cleanup.py read it."""
    project = resource.resource_arn.split(":project/", 1)[1].split("/", 1)[0]
    with open(LEDGER, "a") as f:
        f.write(json.dumps({"type": kind, "id": resource.id, "name": name, "project": project, "by": "budget.py",
                            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")


def settings(agent):
    """What the demo sets on its agent, from a live agent: model, prompt, tools, role."""
    a = agent.model_dump(mode="json")
    tools = [(t["type"], (t.get("default_config") or {}).get("permission_policy"),
              (t.get("default_config") or {}).get("enabled", True), t.get("configs") or []) for t in a["tools"]]
    return (a["model"]["id"], a["system"], tools, a.get("multiagent"), a.get("skills") or [],
            a.get("mcp_servers") or [], a["execution_identity"]["role_arn"])


def ensure_agent(model_key):
    """Uses an agent of the demo's name whose live settings match, or creates one. Never changes an existing
    agent: in a shared account it may be someone else's."""
    name, model, role = f"cma-examples-cost-control-{model_key}", MODELS[model_key], os.environ["SESSION_ROLE_ARN"]
    want = (model, SYSTEM, [("agent_toolset_20260401", {"type": "always_allow"}, True, [])], None, [], [], role)
    taken = []
    for item in client.beta.agents.list(limit=100):
        if item.name == name or item.name.startswith(name + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if settings(agent) == want:
                return agent
            taken.append(item.name)
    new_name = name if name not in taken else f"{name}-{secrets.token_hex(3)}"
    agent = once.beta.agents.create(
        name=new_name, model=model, system=SYSTEM, tools=TOOLS, metadata={"app": "cost-control-demo"},
        execution_identity={"type": "aws_role", "role_arn": role}, extra_body={"tags": {"app": "cost-control-demo"}})
    record_created("agent", agent, new_name)
    say(f"created agent {agent.id} {new_name}" + (f"; left unchanged: {', '.join(taken)} (other settings)" if taken else ""))
    return agent


class Guard:
    """A running total of one session's model requests, and the caps it is held to."""

    def __init__(self, model, max_usd=None, max_tokens=None, stay_under=False):
        self.model, self.max_usd, self.max_tokens = model, max_usd, max_tokens
        # stay_under is a prediction: stop when the next request, if it costs what the last one did, would pass
        # the cap. Requests usually grow with the context, but one can cost several times the last (a cache
        # that expired tripled one here), so the total can still pass the cap.
        self.stay_under = stay_under
        self.last_usd, self.last_tokens = 0.0, 0
        self.usd = 0.0
        self.tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        self.requests = 0
        self.thread_usd = 0.0  # subagent threads' spend known at attach

    def add_thread(self, model, usage):
        """A subagent thread's recorded usage (GET /sessions/{id}/threads), priced at that thread's model."""
        cc = getattr(usage, "cache_creation", None)
        cache_write = (cc.ephemeral_5m_input_tokens + cc.ephemeral_1h_input_tokens) if cc else 0
        cost = prices.session_cost(model, usage)
        self.usd += cost
        self.thread_usd += cost
        for key, value in (("input", usage.input_tokens), ("output", usage.output_tokens),
                           ("cache_read", usage.cache_read_input_tokens), ("cache_write", cache_write)):
            self.tokens[key] += value or 0
        return cost

    def add(self, usage):
        cost = prices.request_cost(self.model, usage)
        self.usd += cost
        self.requests += 1
        self.last_usd = cost
        self.last_tokens = (usage.input_tokens + usage.output_tokens + usage.cache_read_input_tokens
                            + usage.cache_creation_input_tokens)
        for key, value in (("input", usage.input_tokens), ("output", usage.output_tokens),
                           ("cache_read", usage.cache_read_input_tokens),
                           ("cache_write", usage.cache_creation_input_tokens)):
            self.tokens[key] += value
        return cost

    @property
    def total_tokens(self):
        # Count every token the model processed. A cap on input + output alone misses cache reads, which are
        # most of an agent's tokens.
        return sum(self.tokens.values())

    def over(self):
        usd = self.usd + (self.last_usd if self.stay_under else 0)
        tokens = self.total_tokens + (self.last_tokens if self.stay_under else 0)
        return ((self.max_usd is not None and usd >= self.max_usd)
                or (self.max_tokens is not None and tokens >= self.max_tokens))

    def snapshot(self):
        return {"usd": round(self.usd, 6), "tokens": self.total_tokens, "requests": self.requests}


def show(event, source):
    tag = "" if source == "stream" else " (caught up from the list)"
    if event.type == "agent.tool_use":
        detail = event.input.get("command") or event.input.get("file_path") or json.dumps(event.input)
        say(f"tool call   {event.name}: {' '.join(str(detail).split())[:80]}{tag}")
    elif event.type == "agent.message":
        say("agent       " + " ".join("".join(b.text for b in event.content if b.type == "text").split())[:100] + tag)
    elif event.type == "session.error":
        say(f"error       {event.error.message}{tag}")
    elif event.type == "user.interrupt":
        say(f"interrupt   stored by the service{tag}")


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


def wait_stopped(session_id, polls=45, every=2):
    """Polls until the session isn't running, up to polls * every seconds (90 s). Returns its last status."""
    status = client.beta.sessions.retrieve(session_id).status
    for _ in range(polls):
        if status not in ("running", "rescheduling"):
            break
        time.sleep(every)
        status = client.beta.sessions.retrieve(session_id).status
    return status


def follow(session_id, message, guard, max_reconnects=5, deadline_s=1800, drop_after=None, coordinator=False):
    """Sends `message` (if any) and follows the session until its turn ends. Returns what happened.

    Each connection opens the stream first, then lists the session's events, then reads the stream, and skips
    every event ID it has seen, so nothing is missed or counted twice. On the first connection, events already
    in the session count toward the cap, but their idle events can't end this turn.
    """
    out = {"interrupt_sent_at": None, "interrupt_reason": None, "usage_events": [], "stop_reason": None,
           "refusal": None, "late_spans": 0, "connections": 0, "caught_up": 0, "monitor_failed": None,
           "message": None, "refused": None}
    seen, before = set(), set()
    state = {"since_interrupt": 0, "stream_requests": 0, "dropped": False}
    deadline = time.time() + deadline_s
    failures = 0

    def interrupt(reason):
        once.beta.sessions.events.send(session_id, events=[{"type": "user.interrupt"}])
        if out["interrupt_sent_at"] is None:
            out["interrupt_sent_at"], out["interrupt_reason"] = guard.snapshot(), reason
        state["since_interrupt"] = 0
        say(f"INTERRUPT   {reason}: sent user.interrupt at ${guard.usd:.4f}, {guard.total_tokens:,} tokens")

    def handle(event, source, history=False):
        """Counts one event. Returns True when it ends the turn."""
        if event.id in seen:
            return False
        seen.add(event.id)
        if history:
            before.add(event.id)
        if source == "list":
            out["caught_up"] += 1
        show(event, source)
        if event.type == "span.model_request_end":
            cost = guard.add(event.model_usage)
            if not history:
                say(f"model call  #{guard.requests}: +${cost:.4f}, total ${guard.usd:.4f}, "
                    f"{guard.total_tokens:,} tokens" + ("" if source == "stream" else " (caught up from the list)"))
            if source == "stream":
                state["stream_requests"] += 1
            if out["interrupt_sent_at"] is not None:
                state["since_interrupt"] += 1
            if not history and guard.over() and (out["interrupt_sent_at"] is None or state["since_interrupt"] >= 2):
                # Sent again only if two more model requests finish after the first interrupt.
                interrupt("cap passed")
        elif event.type == "session.usage":
            u = event.usage
            out["usage_events"].append(u.model_dump(mode="json"))
            cost = u.list_cost.amount if getattr(u, "list_cost", None) else None
            if not history:
                say(f"usage evt   service totals: {u.output_tokens} output tokens, list_cost {cost}")
        elif event.id in before:
            return False  # an earlier turn's idle or end
        elif event.type == "session.status_idle" and event.stop_reason.type != "requires_action":
            out["stop_reason"] = event.stop_reason.type
            details = getattr(event, "stop_details", None)
            if details is not None and getattr(details, "type", None) == "refusal":
                out["refusal"] = details.model_dump(mode="json")
            return True
        elif event.type in ("session.status_terminated", "session.deleted"):
            out["stop_reason"] = event.type
            return True
        return False

    done = False
    while not done:
        if time.time() > deadline:
            out["monitor_failed"] = f"deadline of {deadline_s} s passed"
            break
        out["connections"] += 1
        first = out["connections"] == 1
        try:
            stream = client.beta.sessions.events.stream(session_id)  # open first, so nothing after this is missed
        except STREAM_ERRORS as e:
            failures += 1
            say(f"stream     could not open ({type(e).__name__}); attempt {failures} of {max_reconnects}")
            if failures >= max_reconnects:
                out["monitor_failed"] = f"could not open the stream {failures} times"
                break
            time.sleep(min(2 ** failures, 30))
            continue
        try:
            # Then catch up on everything already in the session. The list repeats what we saw; skip those IDs.
            for event in client.beta.sessions.events.list(session_id):
                done = handle(event, "list", history=first) or done
            if first:
                spent = (f"${guard.usd:.4f} in all: ${guard.usd - guard.thread_usd:.4f} over {guard.requests} model "
                         f"requests in the primary thread, ${guard.thread_usd:.4f} in subagent threads" if guard.thread_usd
                         else f"${guard.usd:.4f} over {guard.requests} model requests")
                say(f"attached    {len(seen)} events already in the session: {spent}, {guard.total_tokens:,} tokens")
                # The session first, whatever the message: a running turn past the cap is interrupted now.
                status = client.beta.sessions.retrieve(session_id).status
                active = status in ("running", "rescheduling")
                if active and guard.over():
                    interrupt("cap already passed when the guard attached")
                if active and guard.over() and (message or coordinator):
                    # Not going to watch this turn to its end, so confirm that it stopped.
                    done = True
                    status = wait_stopped(session_id)
                    if status in ("running", "rescheduling"):
                        out["monitor_failed"] = "the interrupted turn was still running after 90 s"
                    else:
                        say(f"interrupt   confirmed: the session is {status}")
                        out["stop_reason"] = f"interrupted at attach, now {status}"
                    if message:
                        out["message"] = "not sent: the session was already past the cap"
                        say(f"message     {out['message']}")
                elif coordinator and (message or active):
                    done = True
                    out["refused"] = ("a coordinator session: its subagents' model requests are only in their threads, "
                                      "which this guard can't follow, so it would undercount. Nothing sent, nothing "
                                      "interrupted. Pass --primary-thread-only to guard the primary thread anyway")
                    say(f"REFUSED     {out['refused']}")
                elif message and guard.over():
                    done = True
                    out["message"] = "not sent: the session was already past the cap"
                    out["stop_reason"] = f"not sent ({status})"
                    say(f"message     {out['message']}")
                elif message:
                    once.beta.sessions.events.send(session_id, events=[
                        {"type": "user.message", "content": [{"type": "text", "text": message}]}])
                    out["message"] = "sent"
                elif not active:
                    done = True
                    say(f"session is {status}: nothing to watch")
                    out["stop_reason"] = f"not running ({status})"
            elif not done and guard.over() and out["interrupt_sent_at"] is None:
                interrupt("cap passed while the stream was down")
            if not done:
                for event in events_until(stream, deadline):
                    failures = 0
                    if handle(event, "stream"):
                        done = True
                        break
                    if drop_after and not state["dropped"] and state["stream_requests"] >= drop_after:
                        state["dropped"] = True
                        stream.close()
                        raise httpx.RemoteProtocolError(f"test: dropped the stream after {drop_after} model requests")
                    if time.time() > deadline:
                        break
        except STREAM_ERRORS as e:
            failures += 1
            say(f"stream     lost ({type(e).__name__}: {e}); attempt {failures} of {max_reconnects}")
            if failures >= max_reconnects:
                out["monitor_failed"] = f"lost the stream {failures} times in a row"
                break
            time.sleep(5 if state["dropped"] and failures == 1 else min(2 ** failures, 30))
            continue
        except TimeoutError:  # the deadline passed while the stream was quiet
            out["monitor_failed"] = f"deadline of {deadline_s} s passed"
            break
        finally:
            stream.close()
        if not done:
            # The stream ended without the end of the turn. Closing a stream doesn't stop a session.
            status = client.beta.sessions.retrieve(session_id).status
            say(f"stream     closed; the session is {status}")
            if status != "running" and not first:
                out["stop_reason"] = f"stream closed, session {status}"
                done = True

    if out["monitor_failed"]:
        # Don't leave a session spending with nobody counting.
        say(f"GIVING UP   {out['monitor_failed']}")
        interrupt(f"the guard can't watch the session ({out['monitor_failed']})")
        say(f"session is {wait_stopped(session_id)} after the interrupt")
    # A request cut short by the interrupt can end after the idle event. The event list has every one.
    for event in client.beta.sessions.events.list(session_id, types=["span.model_request_end"]):
        if event.id not in seen:
            seen.add(event.id)
            guard.add(event.model_usage)
            out["late_spans"] += 1
    if out["late_spans"]:
        say(f"counted {out['late_spans']} model request(s) that ended after the stream closed")
    return out


def model_id(agent):
    return agent.model if isinstance(agent.model, str) else agent.model.id


def main():
    p = argparse.ArgumentParser(
        description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="It counts the primary thread only: a coordinator's subagents are counted from their recorded usage "
               "at attach, and a coordinator session is not watched unless --primary-thread-only.\n"
               "Exit codes: 0 end_turn or nothing to watch; 1 lost the session, an unconfirmed interrupt or a failed "
               "turn; 2 refused (coordinator session); 3 message not sent, the session was already past the cap.")
    p.add_argument("--session", help="guard an existing session (any agent) instead of starting the demo's own")
    p.add_argument("--message", help="with --session: a message to send; without it, only watch the session")
    p.add_argument("--model", choices=MODELS, default="sonnet", help="the demo's model")
    p.add_argument("--task", choices=TASKS, default="long", help="the demo's task")
    p.add_argument("--max-usd", type=float, help="interrupt once the estimated total passes this (a threshold, not a bound)")
    p.add_argument("--max-tokens", type=int, help="interrupt once the total tokens, cache reads included, pass this")
    p.add_argument("--stay-under", action="store_true",
                   help="predict: interrupt when the next request, if it costs what the last one did, would pass the "
                        "cap. Usually stops under the cap; a request that costs more than the last can still pass it")
    p.add_argument("--deadline", type=int, default=1800, help="seconds to watch before interrupting (default 1800)")
    p.add_argument("--max-reconnects", type=int, default=5, help="stream failures in a row before interrupting")
    p.add_argument("--drop-stream-after", type=int, help="test: drop the stream once after this many model requests")
    p.add_argument("--primary-thread-only", action="store_true",
                   help="guard a coordinator session anyway, counting only the primary thread live (plus the subagent "
                        "spend known at attach). Without it, a coordinator session is only priced, never watched")
    p.add_argument("--tenant", default="tenant-a")
    p.add_argument("--team", default="platform")
    p.add_argument("--delete", action="store_true", help="delete the session at the end (default: keep it for report.py)")
    args = p.parse_args()
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, Region {client.aws_region}, model "
          f"{'from the session' if args.session else MODELS[args.model]}, anthropic {anthropic.__version__}", flush=True)

    if args.session:
        session = client.beta.sessions.retrieve(args.session)
        model = model_id(session.agent)
        message = args.message
        say(f"session {session.id} ({model}), status {session.status}")
    else:
        agent = ensure_agent(args.model)
        model, message = MODELS[args.model], TASKS[args.task]
        labels = {"app": "cost-control-demo", "tenant": args.tenant, "team": args.team}
        title = f"cma-examples-cost-control {args.task}"
        # The version ensure_agent checked: an ID alone runs whatever version is latest when the session starts.
        session = once.beta.sessions.create(
            agent={"type": "agent", "id": agent.id, "version": agent.version},
            environment_id=os.environ["RUNTIME_ARN"], title=title,
            metadata={**labels, "task": args.task}, extra_body={"tags": labels})
        record_created("session", session, title)
        say(f"session {session.id}, agent {agent.id} ({model}); labels {labels}")
    guard = Guard(model, args.max_usd, args.max_tokens, args.stay_under)
    say(f"caps: max_usd={args.max_usd} max_tokens={args.max_tokens} stay_under={args.stay_under}")
    subagents = []
    if args.session:
        # A coordinator's subagents run in their own threads. Count their recorded usage at their own model's price.
        subagents = [t for t in client.beta.sessions.threads.list(session.id) if t.parent_thread_id]
        for t in subagents:
            sub_model = model_id(t.agent)
            cost = guard.add_thread(sub_model, t.usage)
            say(f"subagent    thread {t.id} ({sub_model}), {t.status}: ${cost:.4f} so far")
    coordinator = bool(getattr(session.agent, "multiagent", None)) or bool(subagents)
    if coordinator and args.primary_thread_only:
        say("coordinator session, --primary-thread-only: the guard counts the primary thread live, and the subagent "
            "spend only as known now")

    result = follow(session.id, message, guard, args.max_reconnects, args.deadline, args.drop_stream_after,
                    coordinator=coordinator and not args.primary_thread_only)
    start = None if not args.session else "see 'attached' above"

    s = client.beta.sessions.retrieve(session.id)
    u = s.usage
    service_tokens = (u.input_tokens + u.output_tokens + u.cache_read_input_tokens
                      + u.cache_creation.ephemeral_5m_input_tokens + u.cache_creation.ephemeral_1h_input_tokens)
    sent = result["interrupt_sent_at"]
    if subagents:  # the session's usage sums every thread; price each thread at its own model
        estimate = sum(prices.session_cost(model_id(t.agent), t.usage) for t in client.beta.sessions.threads.list(s.id))
    else:
        estimate = prices.session_cost(model, u)
    summary = {
        "session_id": session.id, "model": model, "task": None if args.session else args.task,
        "caps": {"max_usd": args.max_usd, "max_tokens": args.max_tokens, "stay_under": args.stay_under},
        "stop_reason": result["stop_reason"],
        "message": result["message"],
        "refused": result["refused"],
        "coordinator": coordinator,
        "subagent_threads": len(subagents),
        "subagent_usd_at_attach": round(guard.thread_usd, 6),
        "refusal": result["refusal"],
        "session_status": s.status,
        "connections": result["connections"],
        "events_caught_up_from_list": result["caught_up"],
        "monitor_failed": result["monitor_failed"],
        "guard_at_start": start,
        "guard_final": guard.snapshot(),
        "interrupt_sent_at": sent,
        "interrupt_reason": result["interrupt_reason"],
        "after_interrupt": None if not sent else {
            "usd": round(guard.usd - sent["usd"], 6), "tokens": guard.total_tokens - sent["tokens"],
            "model_requests": guard.requests - sent["requests"]},
        "past_the_cap": None if not sent else (
            {"usd": round(guard.usd - args.max_usd, 6)} if args.max_usd is not None
            else {"tokens": guard.total_tokens - args.max_tokens}),
        "service_usage": u.model_dump(mode="json"),
        "service_tokens": service_tokens,
        "guard_tokens_match_service": guard.total_tokens == service_tokens,
        "guard_tokens_by_type": guard.tokens,
        "estimate_from_service_usage_usd": round(estimate, 6),
        "late_spans": result["late_spans"],
        "session_usage_events": len(result["usage_events"]),
        "last_usage_event": result["usage_events"][-1] if result["usage_events"] else None,
    }
    print("\n--- summary ---\n" + json.dumps(summary, indent=2))
    if args.delete:
        once.beta.sessions.delete(session.id)
        say(f"deleted session {session.id}")
    return exit_code(result)


def exit_code(result):
    """0 end_turn or nothing to watch, 1 lost or failed, 2 refused (coordinator), 3 message not sent (past the cap)."""
    if result["monitor_failed"]:
        return 1
    if result["refused"]:
        return 2
    if result["message"] and result["message"].startswith("not sent"):
        return 3
    ok = (result["stop_reason"] == "end_turn" and not result["refusal"]) or \
        str(result["stop_reason"]).startswith(("not running", "interrupted at attach"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
