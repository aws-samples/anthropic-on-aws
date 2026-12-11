#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.44"]
# ///
"""1.2 Lambda MicroVM: chat with an agent whose tools run in a Lambda MicroVM, one MicroVM per session.

    uv run run.py "Run uname -a and hostname, then tell me where you are running"
    uv run run.py            # interactive; empty line to quit
    uv run run.py cleanup    # archive this sample's agents

Needs the CDK stack (infra/) deployed. Settings come from sample.env.
"""
import json
import os
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import runner  # noqa: E402  (section 1's helper, ../runner.py; also puts common/ on the path)
from cma_helpers import ensure_agent, log, run_turn  # noqa: E402

runner.load_settings(HERE)
AGENT_PREFIX = "cma-self-hosted-microvm"
CONNECTOR = f"arn:aws:lambda:{os.environ['AWS_REGION']}:aws:network-connector:aws-network-connector:"

stack = runner.outputs(os.environ["STACK_NAME"])  # ImageArn, RunnerRoleArn, LogGroupName, CallerRoleArn, ...
client, aws = runner.caller(stack)  # CMA calls and MicroVM calls both sign as the caller role
microvms, logs = aws.client("lambda-microvms"), aws.client("logs")


def runner_log(vm_id):
    """The MicroVM's log lines. Each MicroVM writes one stream whose name ends with its ID."""
    streams = logs.describe_log_streams(logGroupName=stack["LogGroupName"], orderBy="LastEventTime",
                                        descending=True, limit=20)["logStreams"]
    name = next((s["logStreamName"] for s in streams if s["logStreamName"].endswith(vm_id)), None)
    if not name:
        return []
    return [e["message"] for e in logs.get_log_events(logGroupName=stack["LogGroupName"], logStreamName=name,
                                                       startFromHead=True)["events"]]


def start(session, activation):
    """Start one MicroVM for the session. Its run hook gets the activation and starts the tool runner."""
    vm_id = microvms.run_microvm(
        imageIdentifier=stack["ImageArn"], executionRoleArn=stack["RunnerRoleArn"],
        ingressNetworkConnectors=[CONNECTOR + "NO_INGRESS"],      # nothing can connect in
        egressNetworkConnectors=[CONNECTOR + "INTERNET_EGRESS"],  # the runner dials out to CMA
        maximumDurationInSeconds=int(os.environ["MAX_DURATION_SECONDS"]),
        runHookPayload=json.dumps({"activation": activation}),  # holds the one-time attachment_token
        clientToken=str(uuid.uuid4()))["microvmId"]
    log(f"started microvm {vm_id}")
    while microvms.get_microvm(microvmIdentifier=vm_id)["state"] != "RUNNING":
        time.sleep(2)
    for _ in range(30):  # no idle policy: with NO_INGRESS there's no inbound traffic to measure
        if any("connected to the relay" in line for line in runner_log(vm_id)):
            log("tool runner connected (outbound only)")
            return vm_id
        time.sleep(3)
    stop(vm_id)
    sys.exit(f"the tool runner did not connect; see log group {stack['LogGroupName']}")


def stop(vm_id):
    """The tool runner doesn't exit when its session ends, so end the MicroVM."""
    microvms.terminate_microvm(microvmIdentifier=vm_id)
    log(f"terminated microvm {vm_id}")


if sys.argv[1:] == ["cleanup"]:
    runner.archive_agents(client, AGENT_PREFIX)
    sys.exit(0)

agent = ensure_agent(
    client, AGENT_PREFIX,
    model=os.environ["MODEL"],
    execution_identity=runner.session_role(stack),  # CMA assumes this role to call Claude
    system="You are a concise assistant with a Linux workspace. Use bash and file tools when they help.",
    tools=[{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}],
)
with runner.session(client, agent, start=start, stop=stop) as (sid, vm_id):
    if len(sys.argv) > 1:
        turn = run_turn(client, sid, sys.argv[1])
        ok = runner.checks({"the turn ended normally": turn.ok,
                            "a tool ran in the MicroVM": bool(turn.of_type("agent.tool_result")
                                                             or turn.of_type("user.tool_result"))})
    else:
        ok = True
        while (question := input("\nyou> ").strip()):
            run_turn(client, sid, question)
sys.exit(0 if ok else 1)
