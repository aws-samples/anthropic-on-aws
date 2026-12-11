#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.4 Approvals: you allow or deny each bash call before it runs.

    uv run 1_4_approvals/approvals.py          # answer y/n at the prompt
    uv run 1_4_approvals/approvals.py --auto   # no prompt: allow the first call, deny the rest
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from local_runner import MODEL, SESSION_ROLE, cma_client, local_session  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, run_turn  # noqa: E402

TOOLS = [{"type": "agent_toolset_20260401",
          "default_config": {"permission_policy": {"type": "always_allow"}},             # other tools run freely
          "configs": [{"name": "bash", "permission_policy": {"type": "always_ask"}}]}]  # bash waits for you
PROMPT = ("Run these two bash commands, one bash call each, in order: `echo approved > step1.txt && cat step1.txt`, "
          "then `echo denied > step2.txt && cat step2.txt`. Say what each printed. If one is denied, don't retry it.")
AUTO = "--auto" in sys.argv
answered = []


def approve(event):
    """The session paused on a bash call. True allows it; a string denies it, and Claude reads the string.
    run_turn sends the answer as user.tool_confirmation."""
    command = event.input.get("command")  # an SDK event object; input is the dict Claude sent
    if AUTO:
        allow = not answered
        print(f"  allow {command}? {'y' if allow else 'n'} (--auto)")
    else:
        allow = input(f"  allow {command}? [y/N] ").strip().lower() == "y"
    answered.append(allow)
    return True if allow else "The user denied this command. Do not run it or a substitute."


client = cma_client()  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(
    client, "cma-first-agent-approvals",
    model=MODEL,
    execution_identity=SESSION_ROLE,
    system="You are a concise assistant. Run exactly what the user asks.",
    tools=TOOLS,
)
with local_session(client, agent) as sid:
    run_turn(client, sid, PROMPT, on_confirm=approve)
