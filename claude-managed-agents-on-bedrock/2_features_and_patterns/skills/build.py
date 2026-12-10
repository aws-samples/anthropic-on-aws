"""A CMA agent that uses the cma-build-agent skill to build, run and clean up another CMA agent.

The parent agent runs in a self-hosted tool runner with agent-skills/ mounted read-only. Its task: create a
child agent that answers a question with a known answer, run one session on it, report the answer and the usage,
and clean up. Its commands call the CMA API through broker.py, a signing broker in a second container on a private
Docker network. The broker holds the AWS credentials and forwards only the calls the build needs, for agents whose
name starts with a prefix made for this run. The commands get placeholder credentials and never see the broker's.
This script watches the cost of the parent and every child session, and stops them all at --max-usd.

    export AWS_PROFILE=<a role with the ClaudeManagedAgentsCaller policy>  AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn>  RUNTIME_ARN=<stack output RuntimeArn>
    export SELF_HOSTED_ROLE_ARN=<stack output SelfHostedRoleArn>
    export BUILDER_ROLE_ARN=<a role for the broker; see the README>     # or pass --broker-profile
    docker build --build-arg BASE=cma-tool-runner-python -t cma-tool-runner-builder .
    python3 build.py
"""
import argparse
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time

import anthropic
import boto3

import prices
from run import (SKILLS_ON_HOST, MODEL, check, clean_up, client, ensure_agent, last_reply, need, once, outcome,
                 run_turn, say, skill_calls, start_tool_runner, text_of, usage_line)

AGENT_NAME = "cma-examples-skills-builder"
SKILLS_PATH = "/mnt/workspace/skills"
CHILD_MODEL = "us.anthropic.claude-haiku-5-5"
CHILD_QUESTION = "Use bash to compute 2 to the power of 20. Reply with only the number."
CHILD_ANSWER = "1048576"
SYSTEM = ("You build Claude Managed Agents on Amazon Bedrock with your cma-build-agent skill. Read the skill before "
          "you write code, and follow it. Work in /mnt/workspace. Set timeout_ms to 600000 on commands that run a "
          "session. Reply in English.")
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
TASK = """Use the cma-build-agent skill to create an agent whose name starts with {prefix} that answers this \
question with the built-in toolset and no custom tools: "{question}" Give it the model {model}. Run one session on it, \
then report the agent's answer and the session's usage, and clean up what you created: delete the session and \
archive the agent.

Your environment: AWS_REGION is us-east-1. The session role is {role}. Run the session on the AgentCore Runtime \
{runtime}. Use /opt/venv/bin/python, which has the anthropic SDK. You reach the CMA API only through a broker that \
signs your calls: `AnthropicBedrock(aws_region="us-east-1")` finds it through ANTHROPIC_BEDROCK_BASE_URL, which is \
set, and the AWS credentials your commands see are placeholders. The broker refuses anything but agents with that \
name prefix and that model, and their sessions on that runtime, with at most 2 messages each. There is no aws CLI. Skip the skill's setup checks 1, 3 and 4: \
they need IAM and AgentCore calls that the broker doesn't make, and the person who started you ran them.

End your reply with three lines: CHILD_AGENT=<agent id>, CHILD_SESSION=<session id>, CHILD_ANSWER=<its answer>."""
BROKER_HOST_NAME = "cma-broker"
POLL_SECONDS = 5


def builder_policy(account, region, runtime_arn, role_arn, models=(CHILD_MODEL,)):
    """The session policy for a dedicated builder role (BUILDER_ROLE_ARN): the CMA calls the broker forwards, in
    the default project, on the one runtime, with the child's model, passing the one session role. IAM can't see
    agent names, so the broker adds the name prefix and the rule that sessions use only agents it created."""
    project = f"arn:aws:bedrock:{region}:{account}:project/default"
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Resource": [project, f"{project}/anthropic-agent/*", f"{project}/anthropic-session/*"],
         "Action": ["bedrock:CreateAnthropicAgent", "bedrock:GetAnthropicAgent", "bedrock:ArchiveAnthropicAgent",
                    "bedrock:ListAnthropicAgents", "bedrock:CreateAnthropicSession", "bedrock:GetAnthropicSession",
                    "bedrock:ListAnthropicSessions", "bedrock:DeleteAnthropicSession",
                    "bedrock:GetAnthropicSessionEvents", "bedrock:SendAnthropicSessionEvents",
                    "bedrock:GetAnthropicSessionEventsWithResponseStream"]},
        {"Effect": "Allow", "Action": "bedrock:CreateAnthropicAgent",  # also checked on the model's profile
         "Resource": [f"arn:aws:bedrock:{region}:{account}:inference-profile/{m}" for m in models]},
        {"Effect": "Allow", "Action": "bedrock:CreateAnthropicSession", "Resource": runtime_arn},
        {"Effect": "Allow", "Action": "iam:PassRole", "Resource": role_arn,
         "Condition": {"StringEquals": {"iam:PassedToService": "bedrock.amazonaws.com"}}}]}


def broker_credentials(args):
    """Credentials for the broker only. A customer assumes a builder role with the session policy above; these examples'
    test run used a profile instead (--broker-profile)."""
    if os.environ.get("BUILDER_ROLE_ARN"):
        account = boto3.client("sts").get_caller_identity()["Account"]
        policy = builder_policy(account, client.aws_region, need("RUNTIME_ARN"), need("SESSION_ROLE_ARN"))
        c = boto3.client("sts").assume_role(RoleArn=os.environ["BUILDER_ROLE_ARN"], RoleSessionName="cma-builder",
                                           Policy=json.dumps(policy), DurationSeconds=3600)["Credentials"]
        return c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"]
    if not args.broker_profile:
        raise SystemExit("set BUILDER_ROLE_ARN (see the README), or pass --broker-profile")
    c = boto3.Session(profile_name=args.broker_profile).get_credentials().get_frozen_credentials()
    return c.access_key, c.secret_key, c.token


def start_broker(args, network, prefix, made):
    """Starts broker.py in its own container on `network`. Fills `made` from its log as it runs: the IDs AWS
    returned for the broker's creates, and each child session's snapshot from before it was deleted."""
    key, secret, token = broker_credentials(args)
    env = {**os.environ, "AWS_ACCESS_KEY_ID": key, "AWS_SECRET_ACCESS_KEY": secret, "AWS_SESSION_TOKEN": token or ""}
    name = f"cma-broker-{prefix.rstrip('-')[-6:]}"
    # No -p: the broker's port is reachable only from containers on this network, which is the tool runner.
    broker = subprocess.Popen(
        ["docker", "run", "--rm", "--name", name, "--network", network, "--network-alias", BROKER_HOST_NAME,
         "-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY", "-e", "AWS_SESSION_TOKEN",
         "-e", f"AWS_REGION={client.aws_region}", "-e", f"BROKER_PREFIX={prefix}", "-e", "BROKER_HOST=0.0.0.0",
         "-e", f"BROKER_MODELS={CHILD_MODEL}", "-e", f"SESSION_ROLE_ARN={need('SESSION_ROLE_ARN')}",
         "-e", f"RUNTIME_ARN={need('RUNTIME_ARN')}",
         "-v", f"{pathlib.Path(__file__).resolve().parent / 'broker.py'}:/opt/broker/broker.py:ro",
         "--entrypoint", "/opt/venv/bin/python3", args.image, "-u", "/opt/broker/broker.py"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ready = threading.Event()

    def watch():
        for line in broker.stdout:
            line = line.rstrip()
            if line.startswith("SNAPSHOT "):
                snap = json.loads(line[len("SNAPSHOT "):])
                made["snapshots"][snap["session"]] = snap
                line = f"SNAPSHOT {snap['session']}: {len(snap['events'])} events, status {snap['status']}"
            elif m := re.search(r" broker POST /v1/agents -> 200 \S* ?created agent (agent_\w+) (\S+)$", line):
                made["agents"][m.group(1)] = m.group(2)
            elif m := re.search(r" broker POST /v1/sessions -> 200 \S* ?created session (sesn_\w+)$", line):
                made["sessions"].append(m.group(1))
            made["log"].append(line)
            say(line)
            if "listening on" in line:
                ready.set()
        ready.set()

    threading.Thread(target=watch, daemon=True).start()
    if not ready.wait(30) or broker.poll() is not None:
        raise SystemExit("the broker did not start:\n" + "\n".join(made["log"][-5:]))
    return name


def watch_budget(args, session, made, spent, broker, stop):
    """CMA has no session budget, so this is one, and it is best effort. Every POLL_SECONDS it adds the children's
    cost (from each session's usage, or its snapshot once deleted) to the parent's (from its span events). Above
    --max-usd it kills the broker, so the parent's commands can make no more calls, and interrupts every session.
    A usage read that fails keeps the last cost it read, and says so: `spent["stale"]` lists those sessions."""
    while not stop.wait(POLL_SECONDS):
        for sid in list(made["sessions"]):
            usage = (made["snapshots"].get(sid) or {}).get("usage")
            if usage is None:
                try:
                    usage = client.beta.sessions.retrieve(sid).usage
                except anthropic.APIError as error:  # deleted before its snapshot came in, or a failed read
                    if sid not in spent["stale"]:
                        say(f"budget: can't read {sid}'s usage ({type(error).__name__}); its cost stays at "
                            f"{spent['children'].get(sid, 0):.4f} USD until a read works")
                    spent["stale"][sid] = type(error).__name__
                    continue
            spent["stale"].pop(sid, None)
            spent["children"][sid] = prices.session_cost(CHILD_MODEL, usage)
        total = spent["parent"] + sum(spent["children"].values())
        if total > args.max_usd and not spent["stopped"]:
            spent["stopped"] = True
            say(f"cost {total:.2f} USD is over {args.max_usd}: killing the broker and interrupting every session")
            subprocess.Popen(["docker", "kill", broker], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for sid in [*made["sessions"], session.id]:
                try:
                    once.beta.sessions.events.send(sid, events=[{"type": "user.interrupt"}])
                    say(f"budget: interrupt sent to {sid}")
                except anthropic.APIError as error:
                    say(f"budget: interrupt {sid}: {type(error).__name__}")


def child_record(sid, made):
    """The child session's events and usage: the broker's snapshot from before the parent deleted it, or the
    session itself if it is still there."""
    if sid in made["snapshots"]:
        return made["snapshots"][sid]
    try:
        info = client.beta.sessions.retrieve(sid)
    except anthropic.NotFoundError:
        return None
    events = [{**e.model_dump(mode="json"), "text": text_of(e) if getattr(e, "content", None) else ""}
              for e in client.beta.sessions.events.list(sid)]
    return {"session": sid, "status": info.status, "usage": info.usage.model_dump(mode="json"), "events": events}


def child_outcome(record):
    """What the child did, from its own events: how its last turn ended, its bash calls that printed the answer
    without an error, and its last reply."""
    events = record["events"] if record else []
    idles = [e for e in events if e["type"] == "session.status_idle"]
    end = idles[-1] if idles else {}
    ended = (end.get("stop_reason") or {}).get("type")
    refused = (end.get("stop_details") or {}).get("type") == "refusal"
    results = {e.get("tool_use_id"): e for e in events if e["type"] == "user.tool_result"}
    bash = [e for e in events if e["type"] == "agent.tool_use" and e.get("name") == "bash"]
    proved = [e for e in bash if (r := results.get(e.get("id"))) and not r.get("is_error")
              and CHILD_ANSWER in r.get("text", "")]
    replies = [e for e in events if e["type"] == "agent.message"]
    return ended, refused, bash, proved, (replies[-1].get("text", "").strip() if replies else "")


def clean_up_children(prefix, made):
    """Deletes the child sessions and archives the child agents whose IDs the broker recorded, and nothing else.
    An agent with the run's prefix that the broker didn't record (a create whose answer it never got), or a
    session on a child agent that the broker didn't create (someone else's), is listed for you to check by hand."""
    for sid in made["sessions"]:
        try:
            client.beta.sessions.retrieve(sid)
        except anthropic.NotFoundError:
            continue  # deleted already
        say(f"safety net: deleting child session {sid}")
        try:
            clean_up(sid)
        except Exception:
            pass  # clean_up said LEFT BEHIND; go on with the rest
    for aid in made["agents"]:
        try:
            if not client.beta.agents.retrieve(aid).archived_at:
                once.beta.agents.archive(aid)
                say(f"safety net: archived child agent {aid}")
        except anthropic.APIError as error:
            say(f"LEFT BEHIND: agent {aid} ({error})")
    try:
        other = [f"agent {a.id} {a.name}" for a in client.beta.agents.list(include_archived=True, limit=100)
                 if a.name.startswith(prefix) and a.id not in made["agents"]]
        other += [f"session {s.id} on {aid}" for aid in made["agents"] for s in client.beta.sessions.list(
            agent_id=aid, include_archived=True, limit=100) if s.id not in made["sessions"]]
    except anthropic.APIError as error:
        other = [f"(the check failed: {type(error).__name__})"]
    if other:
        say("NOT TOUCHED, not in the broker's record: " + "; ".join(other))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="cma-tool-runner-builder", help="tool runner image with python3 and the SDK")
    parser.add_argument("--broker-profile", default=os.environ.get("BROKER_PROFILE"),
                        help="AWS profile for the broker, if you don't use BUILDER_ROLE_ARN")
    parser.add_argument("--max-usd", type=float, default=3.0,
                        help="best effort: kill the broker and interrupt every session when the parent and children "
                             "cost more")
    parser.add_argument("--task", help="replace the parent's task (for trying other builds)")
    args = parser.parse_args()
    for name in ("SESSION_ROLE_ARN", "RUNTIME_ARN", "SELF_HOSTED_ROLE_ARN"):
        need(name)
    prefix = f"cma-examples-skills-child-{secrets.token_hex(3)}-"
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, {client.aws_region}, parent {MODEL}, child "
          f"{CHILD_MODEL}, anthropic {anthropic.__version__}, self-hosted, child prefix {prefix}, "
          f"budget {args.max_usd} USD")

    agent = ensure_agent(AGENT_NAME, dict(model=MODEL, system=SYSTEM, tools=TOOLS,
                                          skills=[{"type": "sandbox_path", "path": SKILLS_PATH}]))
    project_arn = agent.resource_arn.rsplit("/", 2)[0]
    # The version whose settings were checked: an ID alone runs the latest version.
    session = once.beta.sessions.create(agent={"type": "agent", "id": agent.id, "version": agent.version},
                                        environment_id=f"{project_arn}/anthropic-self-hosted",
                                        title=AGENT_NAME)
    say(f"created session {session.id}")
    network, broker, runner, results = f"cma-examples-skills-{prefix[-7:-1]}", None, None, []
    made = {"agents": {}, "sessions": [], "snapshots": {}, "log": []}  # filled from the broker's log
    spent, stop = {"parent": 0.0, "children": {}, "stale": {}, "stopped": False}, threading.Event()

    def watch_cost(event):
        if event.type == "span.model_request_end":
            spent["parent"] += prices.request_cost(MODEL, event.model_usage)

    placeholder = tempfile.mkdtemp(prefix="cma-placeholder-aws-")
    pathlib.Path(placeholder, "credentials").write_text(
        "[default]\naws_access_key_id = PLACEHOLDER-THE-BROKER-SIGNS\naws_secret_access_key = PLACEHOLDER\n")
    os.chmod(placeholder, 0o755)
    os.chmod(pathlib.Path(placeholder, "credentials"), 0o644)
    try:
        try:
            subprocess.run(["docker", "network", "create", network], check=True, capture_output=True)
            say(f"created Docker network {network}")
            broker = start_broker(args, network, prefix, made)
            threading.Thread(target=watch_budget, args=(args, session, made, spent, broker, stop), daemon=True).start()
            runner = start_tool_runner(
                session, args.image,
                [(pathlib.Path(SKILLS_ON_HOST).resolve(), SKILLS_PATH), (placeholder, "/opt/placeholder-aws")],
                ["--network", network, "-e", f"ANTHROPIC_BEDROCK_BASE_URL=http://{BROKER_HOST_NAME}:8080/anthropic",
                 "-e", "AWS_SHARED_CREDENTIALS_FILE=/opt/placeholder-aws/credentials"])
            task = args.task or TASK.format(prefix=prefix, question=CHILD_QUESTION, model=CHILD_MODEL,
                                            role=need("SESSION_ROLE_ARN"), runtime=need("RUNTIME_ARN"))
            last = run_turn(session, task, timeout=1500, on_event=watch_cost)
        finally:
            stop.set()
            for container in (runner, broker):
                if container:
                    subprocess.run(["docker", "stop", container], capture_output=True)
                    say(f"stopped container {container}")
            subprocess.run(["docker", "network", "rm", network], capture_output=True)

        events = list(client.beta.sessions.events.list(session.id))
        answer = last_reply(events)
        print("\n--- parent's answer ---\n" + answer + "\n")
        got_skill = skill_calls(events, SKILLS_PATH)
        print("--- the parent's commands that ran Python, from the session's events ---")
        for e in events:
            if e.type == "agent.tool_use" and e.name == "bash" and "python" in e.input.get("command", ""):
                print(json.dumps({"id": e.id, "command": e.input["command"][:300]}))
        print("\n--- the broker's log: every CMA call the parent's commands made ---")
        print("\n".join(made["log"]))
        sid = made["sessions"][-1] if made["sessions"] else None
        record = child_record(sid, made) if sid else None
        print(f"\n--- the child session {sid}'s events, saved by the broker before the delete ---")
        for e in (record or {}).get("events", []):
            print(json.dumps({k: v for k, v in e.items() if k in ("type", "name", "input", "is_error", "text",
                                                                  "stop_reason", "stop_details") and v}))
        print("child usage: " + json.dumps((record or {}).get("usage")))
        refused = [line for line in made["log"] if "REFUSED" in line]
        reported = dict(re.findall(r"^(CHILD_AGENT|CHILD_SESSION|CHILD_ANSWER)=\s*`?([^`\s]+)", answer, re.M))
        print()
        failure = outcome(last)
        check(results, "parent's turn ended well (end_turn, no refusal)", failure is None, failure or "end_turn")
        if args.task:
            print("(custom task: only the turn is checked)")
        else:
            ended, child_refused, bash, proved, reply = child_outcome(record)
            check(results, "parent got the text of cma-build-agent/SKILL.md", bool(got_skill), ", ".join(got_skill))
            check(results, "the broker created a child agent with the run's prefix", bool(made["agents"]) and all(
                n.startswith(prefix) for n in made["agents"].values()),
                ", ".join(f"{i} {n}" for i, n in made["agents"].items()))
            check(results, "the broker created a child session, and saved its events before the delete",
                  bool(sid) and sid in made["snapshots"], ", ".join(made["sessions"]))
            check(results, "child's turn ended well (end_turn, no refusal)", ended == "end_turn" and not
                  child_refused, f"{ended}, refusal={child_refused}")
            check(results, f"child's bash call printed {CHILD_ANSWER} with no error", bool(proved),
                  f"{len(proved)} of {len(bash)} bash call(s): " + "; ".join(
                      str(e.get("input", {}).get("command"))[:60] for e in proved))
            check(results, f"child's last reply is {CHILD_ANSWER}", reply == CHILD_ANSWER, reply[:60])
            check(results, "the parent reported the broker's IDs and the child's answer",
                  reported.get("CHILD_AGENT") in made["agents"] and reported.get("CHILD_SESSION") == sid
                  and reported.get("CHILD_ANSWER") == CHILD_ANSWER, json.dumps(reported))
            archived = {aid: client.beta.agents.retrieve(aid).archived_at for aid in made["agents"]}
            check(results, "every agent the broker created is archived", bool(archived) and all(archived.values()),
                  ", ".join(f"{a} archived_at={t}" for a, t in archived.items()))
            left = []
            for s in made["sessions"]:
                try:
                    left.append(f"{s} {client.beta.sessions.retrieve(s).status}")
                except anthropic.NotFoundError:
                    pass
            check(results, "every session the broker created is deleted", not left, ", ".join(left) or "all 404")
        print(f"note  the broker refused {len(refused)} call(s)" + (": " + "; ".join(refused) if refused else ""))
        for s in made["sessions"]:  # the last poll may predate the snapshot
            if (made["snapshots"].get(s) or {}).get("usage"):
                spent["children"][s] = prices.session_cost(CHILD_MODEL, made["snapshots"][s]["usage"])
                spent["stale"].pop(s, None)
        total = spent["parent"] + sum(spent["children"].values())
        print(f"\n{sum(results)}/{len(results)} checks passed. parent {usage_line(session.id)}; about "
              f"{total:.2f} USD (parent {spent['parent']:.2f} by span events, children "
              f"{sum(spent['children'].values()):.4f} by usage)" + (
                  f"; stale usage: {', '.join(spent['stale'])}" if spent["stale"] else ""))
    finally:
        # A safety net with this script's own credentials, only on the IDs the broker recorded.
        clean_up_children(prefix, made)
        clean_up(session.id)
        subprocess.run(["rm", "-rf", placeholder])
    sys.exit(0 if results and all(results) else 1)


if __name__ == "__main__":
    main()
