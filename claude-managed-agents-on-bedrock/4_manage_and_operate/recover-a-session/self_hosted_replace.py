"""A self-hosted tool runner dies mid-command. Attach a new one, and see what the session's history records.

Self-hosted runners stop: a laptop sleeps, CI kills the job, the runner's 1-hour credentials expire. You
replace one by asking for a new activation (`POST /sessions/{id}/bedrock/attachment`), which makes the old
one stale, and starting a new runner with it. This script kills the runner's container while a 40-second
command runs, waits, attaches a new runner, and lets the turn finish. Both runners' logs are kept, so you can
compare what each one ran with what the session's events say.

    export SELF_HOSTED_ROLE_ARN=<stack output SelfHostedRoleArn>
    python self_hosted_replace.py [--image cma-tool-runner-local]
"""
import argparse
import json
import os
import re
import subprocess
import threading
import time

import boto3

from common import (AGENT_NAME, check_turn, client, delete_session, ensure_agent, header, limiter, line, once,
                    say, send_message, turn_ended, usage_line)

BETA = {"anthropic-beta": "managed-agents-2026-04-01"}
COMMAND = ("echo \"start $(date +%s) on $(hostname)\" >> /mnt/workspace/runs.log; sleep 40; "
           "echo \"finished on $(hostname)\"; cat /mnt/workspace/runs.log")
TASK = f"Run exactly this one bash command, as a single tool call, then reply with its output:\n{COMMAND}"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def ran_tool_calls(log_path):
    """The tool_use_id of each call a runner's log says it ran. Logs are JSON lines when not on a terminal."""
    ids = []
    for raw in open(log_path):
        try:
            fields = json.loads(raw).get("fields", {})
        except json.JSONDecodeError:
            match = re.search(r"running tool call.*tool_use_id=(\S+)", raw)
            ids += [match.group(1)] if match else []
            continue
        if fields.get("message") == "running tool call":
            ids.append(fields.get("tool_use_id"))
    return ids


def start_runner(session, image, name, log_path):
    """New activation, credentials that may only connect to this session, and a runner in Docker."""
    activation = limiter.call(once.post, f"/v1/sessions/{session.id}/bedrock/attachment",
                              body={"workspace_directory": "/mnt/workspace"}, cast_to=object,
                              options={"headers": BETA, "qualifiers": {"bedrock": "true"}})
    scope = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Resource": session.resource_arn,
             "Action": "bedrock:CreateAnthropicSessionConnection"}]}
    creds = boto3.client("sts").assume_role(RoleArn=os.environ["SELF_HOSTED_ROLE_ARN"], RoleSessionName=name,
                                            Policy=json.dumps(scope))["Credentials"]
    env = {**os.environ, "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
           "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"], "AWS_SESSION_TOKEN": creds["SessionToken"]}
    proc = subprocess.Popen(
        ["docker", "run", "-i", "--rm", "--name", name, "-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY",
         "-e", "AWS_SESSION_TOKEN", "-e", f"AWS_REGION={client.aws_region}",
         "--entrypoint", "/opt/cma/bin/cma-tool-runner", image, "self-hosted"],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    proc.stdin.write(json.dumps(activation))  # the token stays in memory
    proc.stdin.close()
    connected = threading.Event()

    def keep_log():
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)  # output/ is git-ignored, so not in a fresh clone
        with open(log_path, "w") as log:
            for raw in proc.stdout:
                text = ANSI.sub("", raw.rstrip())
                log.write(re.sub(r"cmat_[A-Za-z0-9_-]+", "cmat_REDACTED", text) + "\n")
                log.flush()
                if "connected to the relay" in text:
                    connected.set()
        connected.set()

    threading.Thread(target=keep_log, daemon=True).start()
    if not connected.wait(60) or proc.poll() is not None:
        raise SystemExit(f"runner {name} did not connect; see {log_path}")
    say(f"runner {name} connected (attachment_generation {activation['attachment_generation']})")
    return proc


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--image", default="cma-tool-runner-local")
    args = p.parse_args()

    header("self_hosted_replace.py")
    agent = ensure_agent()
    project_arn = agent.resource_arn.rsplit("/", 2)[0]
    session = limiter.call(once.beta.sessions.create, agent=agent.id,
                           environment_id=f"{project_arn}/anthropic-self-hosted",
                           title=f"{AGENT_NAME} self-hosted", metadata={"part": "self-hosted"})
    say(f"session {session.id}")
    suffix = session.id[-8:].lower()
    names = [f"{AGENT_NAME}-runner-a-{suffix}", f"{AGENT_NAME}-runner-b-{suffix}"]
    try:
        start_runner(session, args.image, names[0], "output/self-hosted-runner-a.log")
        stream = client.beta.sessions.events.stream(session.id)
        send_message(session.id, TASK)
        killed = False
        tool_use_id = end = None
        for event in stream:
            say(line(event))
            if event.type == "agent.tool_use" and not killed:
                tool_use_id = event.id
                time.sleep(8)
                subprocess.run(["docker", "kill", names[0]], capture_output=True)
                killed = True
                say(f"--- killed runner A ({names[0]}) 8 s into the command; waiting 20 s")
                time.sleep(20)
                say(f"session status: {client.beta.sessions.retrieve(session.id).status}")
                start_runner(session, args.image, names[1], "output/self-hosted-runner-b.log")
            if turn_ended(event):
                end = event
                break
        stream.close()
        check_turn(end)  # exits 1 on a refusal, retries_exhausted or a terminated session

        results = [e for e in client.beta.sessions.events.list(session.id)
                   if e.type in ("user.tool_result", "agent.tool_result")]
        say(f"--- history: {len(results)} tool result(s) for tool call {tool_use_id}")
        for r in results:
            say(f"  {line(r)}")
        for label in ("a", "b"):
            say(f"runner {label.upper()} log: ran tool calls {ran_tool_calls(f'output/self-hosted-runner-{label}.log')}")
        say(f"summary: {usage_line(session.id)}")
    finally:
        try:
            delete_session(session.id)  # interrupts first if the session is still running
        finally:
            for name in names:  # stop the runners even if the delete failed
                subprocess.run(["docker", "stop", name], capture_output=True)


if __name__ == "__main__":
    main()
