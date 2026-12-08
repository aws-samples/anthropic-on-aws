#!/usr/bin/env python3
"""Start a session that stops and waits for a person, then exit.

Creates a small agent whose bash tool is set to always_ask, starts a session on your AgentCore
Runtime, sends one message that needs bash, and returns. The session then sits idle until someone
answers with approvals.py. Use it to try the approval path end to end:

    python3 start_waiting_session.py --stack claude-managed-agents
    python3 approvals.py
    python3 approvals.py allow SESSION_ID EVENT_ID
    python3 start_waiting_session.py --cleanup SESSION_ID AGENT_ID

--stack reads SessionRoleArn and RuntimeArn from the outputs of the stack that the tool runner
bundle's cma-account.yaml creates. Or pass --session-role-arn and --runtime-arn yourself.
"""
import argparse
import time

import boto3

from approvals import Api, ApiError, last_status

AGENT = {
    "name": "approval-demo-agent",
    "system": "You are a careful operations assistant. Use bash for anything you need to check, "
              "one command at a time, and report what you found in two sentences.",
    "tools": [{
        "type": "agent_toolset_20260401",
        "default_config": {"permission_policy": {"type": "always_allow"}},
        "configs": [{"name": "bash", "permission_policy": {"type": "always_ask"}}],
    }],
}
MESSAGE = "Check how much disk space is free in the workspace with one bash command, and tell me."


def stack_outputs(stack, region):
    outputs = boto3.Session(region_name=region).client("cloudformation").describe_stacks(StackName=stack)
    return {o["OutputKey"]: o["OutputValue"] for o in outputs["Stacks"][0]["Outputs"]}


def start(api, model, role_arn, runtime_arn):
    agent = api.call("POST", "agents", {**AGENT, "model": model,
                                        "execution_identity": {"type": "aws_role", "role_arn": role_arn}})
    session = api.call("POST", "sessions", {"agent": agent["id"], "environment_id": runtime_arn,
                                            "title": "approval demo"})
    sid = session["id"]
    print(f"agent {agent['id']}\nsession {sid}")
    try:
        api.call("POST", f"sessions/{sid}/events",
                 {"events": [{"type": "user.message", "content": [{"type": "text", "text": MESSAGE}]}]})
    except ApiError as error:
        if error.status != 504:
            raise
        print("(504 while the tool runner container starts; the turn runs anyway)")
    print("waiting for the agent to ask", end="", flush=True)
    for _ in range(60):
        time.sleep(5)
        print(".", end="", flush=True)
        newest = api.call("GET", f"sessions/{sid}/events?order=desc&limit=50").get("data", [])
        status = last_status(newest)
        if status and status.get("type") == "session.status_idle":
            reason = (status.get("stop_reason") or {}).get("type")
            print(f"\nidle, stop reason: {reason}")
            if reason == "requires_action":
                print("The session now waits for a person. Nothing is holding it open. Run approvals.py.")
            return
        if status and status.get("type") == "session.status_terminated":
            raise SystemExit("\nthe session terminated; read its events for the error")
    raise SystemExit("\nthe session did not go idle within 5 minutes")


def cleanup(api, session_id, agent_id):
    api.call("DELETE", f"sessions/{session_id}")
    api.call("POST", f"agents/{agent_id}/archive")
    print(f"deleted {session_id}, archived {agent_id}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--region")
    parser.add_argument("--stack", help="stack made from the tool runner bundle's cma-account.yaml")
    parser.add_argument("--session-role-arn")
    parser.add_argument("--runtime-arn")
    parser.add_argument("--model", default="global.anthropic.claude-sonnet-5-5", help="an inference profile ID")
    parser.add_argument("--cleanup", nargs=2, metavar=("SESSION_ID", "AGENT_ID"))
    args = parser.parse_args()
    api = Api(args.region)
    try:
        if args.cleanup:
            return cleanup(api, *args.cleanup)
        role, runtime = args.session_role_arn, args.runtime_arn
        if args.stack:
            outputs = stack_outputs(args.stack, api.region)
            role, runtime = role or outputs["SessionRoleArn"], runtime or outputs["RuntimeArn"]
        if not (role and runtime):
            parser.error("pass --stack, or both --session-role-arn and --runtime-arn")
        start(api, args.model, role, runtime)
    except ApiError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
