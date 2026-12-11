#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.2 Native tools: the built-in toolset, and how to turn tools on and off.

    uv run 1_2_native_tools/native_tools.py              # all six tools: Claude writes, edits and searches files
    uv run 1_2_native_tools/native_tools.py --read-only  # only read, glob, grep: Claude can look but not change
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from local_runner import MODEL, SESSION_ROLE, cma_client, local_session  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, run_turn  # noqa: E402

ALLOW = {"permission_policy": {"type": "always_allow"}}  # run without asking (1.4 shows always_ask)
ALL_TOOLS = {"type": "agent_toolset_20260401", "default_config": ALLOW}  # every tool on
READ_ONLY = {
    "type": "agent_toolset_20260401",
    "default_config": {"enabled": False, **ALLOW},  # start with every tool off...
    "configs": [{"name": n, "enabled": True} for n in ("read", "glob", "grep")],  # ...then turn these on
}
PROMPT = ("1) write notes/todo.md with three lines: 'buy milk', 'call bob', 'ship release'. "
          "2) edit it so 'call bob' becomes 'call alice'. 3) find every .md file. 4) search them for 'alice'. "
          "5) read the file back. 6) count its lines with bash. Use the dedicated tool for each step, "
          "and say which steps you could not do.")

read_only = "--read-only" in sys.argv
client = cma_client()  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(
    client, "cma-first-agent-read-only" if read_only else "cma-first-agent-native-tools",
    model=MODEL,
    execution_identity=SESSION_ROLE,
    system="You are a concise assistant with a Linux workspace.",
    tools=[READ_ONLY if read_only else ALL_TOOLS],
)
with local_session(client, agent) as sid:
    run_turn(client, sid, PROMPT)
