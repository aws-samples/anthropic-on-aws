"""Observe one Claude Managed Agents session from every source AWS gives you.

    export AWS_PROFILE=<a role with the ClaudeManagedAgentsCaller policy and the reads in README.md>  AWS_REGION=us-east-1
    python observe.py sesn_...                 # a session you already ran
    python observe.py --demo                   # runs a short session with a called agent first
                                               # (needs SESSION_ROLE_ARN and RUNTIME_ARN)

Writes runs/<session id>/ (git-ignored): session.json (the raw session, threads and events), transcript.jsonl,
timeline.txt, spans.json, sources.json and report.txt, and prints the report. These hold the session's user
messages, tool results and CloudTrail records with the caller's role session name, so they stay out of the
repo. Review a run before you share any of it.
"""
import argparse
import json
import os
import secrets
import time
from pathlib import Path

import anthropic
import boto3
from anthropic import AnthropicBedrock, APIConnectionError, NotFoundError

import aws_sources
import cma_trace

REGION = os.environ.get("AWS_REGION", "us-east-1")
# One JSON object per line for every agent and session --demo creates. ../agents-as-code/cleanup.py --ledger
# created.jsonl archives and deletes exactly these IDs.
LEDGER = os.environ.get("CMA_LEDGER") or str(Path(__file__).with_name("created.jsonl"))
CHECKER = "cma-examples-observe-checker"
COORDINATOR = "cma-examples-observe-coordinator"
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
TURNS = [
    "Do these steps in order. 1. Read the file /mnt/workspace/config.yaml (it may not exist; if it doesn't, say so "
    "and go on). 2. Use bash to write the numbers 12, 7, 30 and 51, one per line, to /mnt/workspace/numbers.txt. "
    "3. Use bash with awk to compute their sum. 4. Ask the checker agent to read /mnt/workspace/numbers.txt and "
    "confirm the sum independently. 5. Reply with the sum and whether the checker agreed.",
    "Use bash to append the number 9 to /mnt/workspace/numbers.txt, then compute and report the new sum yourself. "
    "Don't ask the checker this time.",
]


# ---------- the demo session ----------

def record_created(kind, resource, name):
    project = resource.resource_arn.split(":project/", 1)[1].split("/", 1)[0]
    with open(LEDGER, "a") as f:
        f.write(json.dumps({"type": kind, "id": resource.id, "name": name, "project": project, "by": "observe.py",
                            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")


def settings(agent_or_config):
    """What this demo sets on an agent, in a form that compares the same live and in the config."""
    a = agent_or_config if isinstance(agent_or_config, dict) else agent_or_config.model_dump(mode="json")
    model = a["model"] if isinstance(a["model"], str) else a["model"]["id"]
    tools = []
    for t in a.get("tools") or []:
        d = t.get("default_config") or {}
        tools.append((t["type"], d.get("enabled", True), json.dumps(d.get("permission_policy"), sort_keys=True),
                      json.dumps(sorted((c["name"], c.get("enabled", d.get("enabled", True))) for c in t.get("configs") or []))))
    multi = a.get("multiagent") or {}
    return (model, a.get("system"), tools, multi.get("type"), [x["id"] for x in multi.get("agents", [])],
            a.get("skills") or [], a.get("mcp_servers") or [], (a.get("execution_identity") or {}).get("role_arn"))


def ensure_agent(client, once, name, **config):
    """Uses an agent of this name whose live settings match, or creates one. Never changes an existing agent:
    in a shared account it may be someone else's, so one with other settings is left alone."""
    role = {"type": "aws_role", "role_arn": os.environ["SESSION_ROLE_ARN"]}
    want = settings({**config, "execution_identity": role})
    taken = []
    for item in client.beta.agents.list(limit=100):
        if item.name == name or item.name.startswith(name + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if settings(agent) == want:
                print(f"reusing agent {agent.id} {agent.name}: its settings match", flush=True)
                return agent
            taken.append(agent.name)
    new_name = name if name not in taken else f"{name}-{secrets.token_hex(3)}"
    agent = once.beta.agents.create(name=new_name, execution_identity=role, **config)
    record_created("agent", agent, new_name)
    print(f"created agent {agent.id} {new_name}" + (f" ({', '.join(taken)} left unchanged: other settings)"
                                                   if taken else ""), flush=True)
    return agent


def outcome(last):
    """None if the turn ended well, otherwise what went wrong (first-agent's rule)."""
    if last.type != "session.status_idle":
        return f"the session ended ({last.type})"
    if last.stop_reason.type != "end_turn":
        return f"the turn stopped with {last.stop_reason.type}"
    details = getattr(last, "stop_details", None)
    if details and details.type == "refusal":
        return f"the model refused (category {details.category})"
    return None


def wait_for_turn(client, session_id, before, timeout=300):
    """Polls until the turn ends: a new idle (not in BEFORE) whose stop reason isn't requires_action, or the end of
    the session. Returns (the event that ended it or None, the failure or None).

    This polls the session and its event list instead of streaming, so there is no stream to drop: a poll that
    fails on the network is tried again until the deadline.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(3)
        try:
            status = client.beta.sessions.retrieve(session_id).status
            if status not in ("idle", "terminated"):
                continue
            ends = [e for e in client.beta.sessions.events.list(
                        session_id, types=["session.status_idle", "session.status_terminated"]) if e.id not in before]
        except APIConnectionError as error:
            print(f"poll failed ({type(error).__name__}); polling again", flush=True)
            continue
        # A coordinator can go idle with requires_action for a called agent's allowed call, and
        # resumes by itself (preview limitation), so only another stop reason ends the turn.
        for event in reversed(ends):
            if event.type == "session.status_terminated" or event.stop_reason.type != "requires_action":
                return event, outcome(event)
        if status == "terminated":
            return None, "the session ended (terminated, with no status event)"
    return None, f"the turn did not finish in {timeout} s"


def run_demo(client):
    """Runs the demo session. Returns (its ID, the first failed turn or None). Stops at the first failed turn."""
    once = client.with_options(max_retries=0)  # creates and sends are not idempotent
    checker = ensure_agent(client, once, CHECKER, model="us.anthropic.claude-haiku-5-5", tools=TOOLS,
                           system="You check numbers. Use bash or read to look at files. Answer in English, briefly.")
    coordinator = ensure_agent(client, once, COORDINATOR, model="us.anthropic.claude-sonnet-5-5", tools=TOOLS,
                               system="You are a careful assistant. Always answer in English. Use your tools.",
                               multiagent={"type": "coordinator", "agents": [{"type": "agent", "id": checker.id}]})
    # The version ensure_agent checked: an ID alone runs whatever version is latest when the session starts.
    session = once.beta.sessions.create(agent={"type": "agent", "id": coordinator.id, "version": coordinator.version},
                                        environment_id=os.environ["RUNTIME_ARN"],
                                        title="cma-examples-observe-demo", metadata={"example": "observe-a-session"})
    record_created("session", session, "cma-examples-observe-demo")
    print(f"demo session {session.id} (agents {coordinator.id}, {checker.id})", flush=True)
    for n, text in enumerate(TURNS, 1):
        before = {e.id for e in client.beta.sessions.events.list(
            session.id, types=["session.status_idle", "session.status_terminated"])}
        once.beta.sessions.events.send(
            session.id, events=[{"type": "user.message", "content": [{"type": "text", "text": text}]}])
        t0 = time.time()
        event, failure = wait_for_turn(client, session.id, before)
        if failure:
            print(f"turn {n}: FAILED, {failure} after {time.time() - t0:.1f} s", flush=True)
            return session.id, f"turn {n}: {failure}"
        print(f"turn {n}: {event.stop_reason.type} after {time.time() - t0:.1f} s", flush=True)
    return session.id, None


# ---------- observing ----------

def compare(summary, sources, models_seen):
    """Lines that set each source against the session's own record."""
    lines = []
    m = sources["metrics"]
    if "error" in m:
        lines.append(f"CloudWatch metrics: not read ({m['error']})")
    else:
        lines.append(f"CloudWatch AWS/Bedrock, project {m['project']}, {m['start'][11:16]} to {m['end'][11:16]} UTC "
                     "(no session dimension: other traffic in the project and window counts too):")
        names = {"input_tokens": "InputTokenCount", "output_tokens": "OutputTokenCount",
                 "cache_read_input_tokens": "CacheReadInputTokenCount",
                 "cache_creation_input_tokens": "CacheWriteInputTokenCount", "requests": "Invocations"}
        for model in sorted(set(m["by_model"]) | set(summary["by_model"])):
            got, want = m["by_model"].get(model, {}), summary["by_model"].get(model)
            if not want:
                lines.append(f"  {model}: in the metrics only ({got.get('Invocations', 0)} invocations), "
                             "not in this session's spans: other traffic, or `auto` permission checks")
                continue
            diffs = [f"{k} {want[k]} vs {got.get(v, 0)}" for k, v in names.items() if want[k] != got.get(v, 0)]
            lines.append(f"  {model}: " + ("matches the spans exactly" if not diffs else
                                            "spans vs metrics: " + ", ".join(diffs)))
    c = sources["cloudtrail"]
    if "error" in c:
        lines.append(f"CloudTrail: not read ({c['error']})")
    else:
        requests = sum(v["requests"] for v in summary["by_model"].values())
        served = sorted({x["served_in"] for x in c["model_calls"] if x["served_in"]})
        lines.append(f"CloudTrail: {len(c['model_calls'])} model calls as the session role "
                     f"({c['records_as_session_role']} records), against {requests} model request spans; "
                     f"served in {', '.join(served) or 'n/a'}")
        lines.append(f"  service AssumeRole of the session role: {len(c['assume_role'])}; "
                     f"API calls naming the session: " + (", ".join(f"{x['event']} by {x['by']}" for x in c["api_calls"])
                                                          or "none yet"))
        if len(c["model_calls"]) < requests:
            lines.append("  fewer calls than spans: CloudTrail can take several minutes. Run again later.")
    r = sources["runner_log"]
    if "error" in r:
        lines.append(f"tool runner log: not read ({r['error']})")
    else:
        msgs = [l.get("fields", {}).get("message") for l in r["lines"]]
        lines.append(f"tool runner log {r['log_stream']}: {len(msgs)} lines, {msgs.count('connected to the relay')} "
                     f"connections, {sources['runner_matched']} of {summary['builtin_tool_calls']} built-in tool "
                     "calls matched by tool_use_id (custom and MCP tools never reach the tool runner)")
    return lines


def load(client, session_id, events_file, project, model):
    """The session from the API, or rebuilt from a saved events.jsonl (for a session already deleted)."""
    if not events_file:
        try:
            return cma_trace.fetch_session(client, session_id)
        except NotFoundError as e:
            raise SystemExit(f"{e}\nThe session was deleted, or is in another project (--project). For a deleted "
                             "session, pass its saved events with --events.")
    with open(events_file) as f:
        data = cma_trace.from_events([json.loads(line) for line in f if line.strip()], session_id, model)
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    data["session"]["resource_arn"] = (f"arn:aws:bedrock:{REGION}:{account}:project/{project or 'default'}"
                                       f"/anthropic-session/{session_id}")
    data["session"]["environment_id"] = os.environ.get("RUNTIME_ARN")
    return data


def observe(client, session_id, out_root, wait, events_file=None, project=None, model=None):
    data = load(client, session_id, events_file, project, model)
    out = Path(out_root) / session_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "session.json").write_text(json.dumps(data, indent=1))
    models = sorted({cma_trace.model_of(a) for a in cma_trace.thread_agents(data).values()} - {None})
    prices = aws_sources.prices_for(models, REGION)
    if "error" in prices:
        print(f"prices: not read ({prices['error']}); costs are left out")
        prices = {}

    events = cma_trace.transcript(data)
    with open(out / "transcript.jsonl", "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    (out / "timeline.txt").write_text(cma_trace.timeline(events, data["session"]["created_at"]) + "\n")
    tree = cma_trace.spans(data, prices)
    summary = cma_trace.summarize(data, tree)
    requests = sum(v["requests"] for v in summary["by_model"].values())

    deadline = time.time() + wait
    while True:  # metrics and CloudTrail arrive minutes after the work; --wait polls until they catch up
        sources = {"metrics": aws_sources.metrics(data, REGION), "cloudtrail": aws_sources.cloudtrail(data, REGION),
                   "runner_log": aws_sources.runner_log(data, REGION)}
        got_calls = len(sources["cloudtrail"].get("model_calls", []))
        got_metrics = sum(v.get("Invocations", 0) for k, v in sources["metrics"].get("by_model", {}).items()
                          if k in summary["by_model"])
        if (got_calls >= requests and got_metrics >= requests) or time.time() > deadline:
            break
        print(f"waiting for CloudTrail ({got_calls}/{requests}) and metrics ({got_metrics}/{requests})", flush=True)
        time.sleep(30)
    sources["runner_matched"] = aws_sources.join_runner_log(tree, sources["runner_log"])
    sources["prices_usd_per_million_tokens"] = prices
    (out / "spans.json").write_text(json.dumps(tree, indent=1))
    (out / "sources.json").write_text(json.dumps(sources, indent=1, default=str))
    head = (f"# observed {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, Region {REGION}, "
            f"model {', '.join(models) or 'unknown'}, anthropic {anthropic.__version__}\n")
    report = head + cma_trace.summary_text(summary) + "\n\n" + "\n".join(compare(summary, sources, models)) + "\n"
    (out / "report.txt").write_text(report)
    print(report + f"\nwrote {out}/")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session_id", nargs="?")
    parser.add_argument("--demo", action="store_true", help="run a short demo session first, then observe it")
    parser.add_argument("--out", default="runs",
                        help="where to write the files (default: runs/, git-ignored)")
    parser.add_argument("--wait", type=int, default=None,
                        help="seconds to wait for CloudTrail and metrics to catch up (default: 300 with --demo, else 0)")
    parser.add_argument("--delete", action="store_true", help="delete the session afterwards")
    parser.add_argument("--keep", action="store_true", help="with --demo, keep the demo session")
    parser.add_argument("--project", help="the project ID, for a session outside the default project (not run)")
    parser.add_argument("--events", help="a saved events.jsonl of a deleted session; AWS sources are still read")
    parser.add_argument("--model", help="with --events, the agent's model ID (the events don't name it)")
    args = parser.parse_args()
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, Region {REGION}, models "
          f"{'us.anthropic.claude-sonnet-5-5 and us.anthropic.claude-haiku-5-5' if args.demo else 'from the session'}, "
          f"anthropic {anthropic.__version__}", flush=True)
    if bool(args.demo) == bool(args.session_id):
        parser.error("give a session ID or --demo")
    headers = {"anthropic-workspace-id": args.project} if args.project else None
    client = AnthropicBedrock(aws_region=REGION, default_headers=headers)
    session_id, failure = run_demo(client) if args.demo else (args.session_id, None)
    try:
        # A failed demo turn is observed too: the report shows how it ended.
        observe(client, session_id, args.out, args.wait if args.wait is not None else (300 if args.demo else 0),
                args.events, args.project, args.model)
    finally:
        if args.delete or (args.demo and not args.keep):
            delete_session(client, session_id)
    if failure:
        raise SystemExit(f"FAILED: {failure}")


def delete_session(client, session_id, deadline=60):
    """A running session can't be deleted: interrupt it and wait until it stops, then delete it."""
    once = client.with_options(max_retries=0)
    if client.beta.sessions.retrieve(session_id).status == "running":
        once.beta.sessions.events.send(session_id, events=[{"type": "user.interrupt"}])
        end = time.time() + deadline
        while client.beta.sessions.retrieve(session_id).status == "running" and time.time() < end:
            time.sleep(2)
    once.beta.sessions.delete(session_id)
    print(f"deleted session {session_id}")


if __name__ == "__main__":
    main()
