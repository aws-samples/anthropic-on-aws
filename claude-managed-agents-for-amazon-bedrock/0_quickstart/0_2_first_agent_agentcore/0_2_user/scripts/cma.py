#!/usr/bin/env python3
"""Claude Managed Agents on Amazon Bedrock: a small client for the quickstart, built on the Anthropic SDK.

Runs as the app caller role (APP_PROFILE in quickstart.env). Subcommands:
    ping                 lists agents; prints the HTTP status (200 = the account can call CMA)
    create-agent         creates the quickstart agent, once
    chat [--once TEXT]   opens a session on your runtime and takes questions; deletes it on exit
    cleanup              deletes this quickstart's sessions and archives its agent

Every call goes through `anthropic.AnthropicBedrock`, which signs it with SigV4. The turn loop is
common/cma_helpers.py, shared with the other samples.
"""
import argparse
import json
import os
import sys

import anthropic

QS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(QS_DIR, "..", "..", "..", "common"))
from cma_helpers import delete_session, run_turn  # noqa: E402

STATE = os.path.join(QS_DIR, ".state.json")


def load_env():
    env = {}
    with open(os.path.join(QS_DIR, "quickstart.env")) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = load_env()
REGION = ENV.get("AWS_REGION", "us-west-2")
# The suffix keeps two quickstarts in one account (different NAME_SUFFIX) from sharing an agent.
AGENT_NAME = "cma-quickstart-agent" + ENV.get("NAME_SUFFIX", "")
SYSTEM_PROMPT = (
    "You are a helpful assistant running as a Claude Managed Agent on Amazon Bedrock. "
    "You have a Linux workspace with bash and file tools. Answer questions directly. "
    "When a question is easier to answer by running code or a command, do it in the workspace "
    "and show the result. Keep answers short unless asked for detail."
)


def state():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def save_state(**kv):
    d = state()
    d.update(kv)
    json.dump(d, open(STATE, "w"), indent=2)


def client():
    """An Anthropic SDK client that signs every CMA call as the app caller role."""
    # The SDK retries throttling and dropped connections by itself. A create whose first answer was
    # lost can make a second agent or session, so create-agent looks for an existing agent first.
    return anthropic.AnthropicBedrock(aws_region=REGION, aws_profile=ENV.get("APP_PROFILE", "cma-app"))


def session_role_arn():
    import boto3
    sts = boto3.Session(profile_name=ENV.get("APP_PROFILE", "cma-app"), region_name=REGION).client("sts")
    account = sts.get_caller_identity()["Account"]
    return f"arn:aws:iam::{account}:role/ClaudeManagedAgentsPreviewInferenceServiceRole{ENV.get('NAME_SUFFIX', '')}"


def cmd_ping(_):
    try:
        client().beta.agents.list(limit=1)
        print(200)
    except anthropic.APIStatusError as e:
        print(e.status_code)
    except Exception as e:  # credentials or network
        print(f"error: {e}")


def cmd_create_agent(_):
    cma = client()
    st = state()
    if st.get("agent_id"):
        print(f"agent already created: {st['agent_id']}")
        return
    for agent in cma.beta.agents.list(limit=100):  # the SDK fetches every page
        if agent.name == AGENT_NAME and not agent.archived_at:
            save_state(agent_id=agent.id)
            print(f"reusing existing agent: {agent.id}")
            return
    agent = cma.beta.agents.create(
        name=AGENT_NAME,
        model=ENV.get("MODEL", "us.anthropic.claude-sonnet-5-5"),
        system=SYSTEM_PROMPT,
        tools=[{"type": "agent_toolset_20260401"}],
        # Sessions inherit this role.
        execution_identity={"type": "aws_role", "role_arn": session_role_arn()},
    )
    save_state(agent_id=agent.id)
    print(f"created agent: {agent.id} (version {agent.version})")


def confirm(event):
    """Ask before a tool runs. True allows it; a string denies it with that message."""
    ans = input(f"  allow {getattr(event, 'name', 'tool')}? [y/N] ").strip().lower()
    return True if ans == "y" else "The user denied this tool call."


def cmd_chat(args):
    cma = client()
    st = state()
    if not st.get("agent_id") or not st.get("runtime_arn"):
        sys.exit("missing agent_id or runtime_arn in .state.json; finish the setup steps first")
    sid = cma.beta.sessions.create(agent=st["agent_id"], environment_id=st["runtime_arn"]).id
    save_state(sessions=sorted(set(st.get("sessions", []) + [sid])))
    print(f"session {sid}. The first answer takes longer while your tool runner container starts.")
    try:
        if args.once:
            print(f"\nyou> {args.once}")
            run_turn(cma, sid, args.once, on_confirm=confirm)
            return
        print("Ask anything. Empty line or Ctrl-D to quit.")
        while True:
            try:
                q = input("\nyou> ").strip()
            except EOFError:
                break
            if not q:
                break
            run_turn(cma, sid, q, on_confirm=confirm)
    except KeyboardInterrupt:
        print("\ninterrupted")
    finally:
        delete_session(cma, sid)
        print(f"deleted session {sid}")
        save_state(sessions=[s for s in state().get("sessions", []) if s != sid])


def cmd_cleanup(_):
    cma = client()
    st = state()
    sessions = st.get("sessions", [])
    if not sessions:
        print("  OK   no open sessions")
    for sid in sessions:
        delete_session(cma, sid)
        print(f"  OK   deleted session {sid}")
        save_state(sessions=[s for s in state().get("sessions", []) if s != sid])
    if st.get("agent_id"):
        try:
            cma.beta.agents.archive(st["agent_id"])
            print(f"  OK   archived agent {st['agent_id']} (agents can only be archived, not deleted)")
        except anthropic.NotFoundError:
            pass
        save_state(agent_id="")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ping").set_defaults(fn=cmd_ping)
    sub.add_parser("create-agent").set_defaults(fn=cmd_create_agent)
    c = sub.add_parser("chat")
    c.add_argument("--once", help="ask one question, print the answer, and exit")
    c.set_defaults(fn=cmd_chat)
    sub.add_parser("cleanup").set_defaults(fn=cmd_cleanup)
    a = p.parse_args()
    a.fn(a)
