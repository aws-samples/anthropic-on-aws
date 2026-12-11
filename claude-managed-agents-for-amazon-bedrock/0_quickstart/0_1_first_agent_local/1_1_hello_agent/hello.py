#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.1 Hello agent: create an agent and a session, chat with it, watch it run tools on your laptop.

    uv run 1_1_hello_agent/hello.py "Run uname -m and pwd, then write hello to note.txt"
    uv run 1_1_hello_agent/hello.py          # interactive; empty line or Ctrl-D to quit
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from local_runner import MODEL, SESSION_ROLE, cma_client, local_session  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, run_turn  # noqa: E402

SYSTEM = "You are a concise assistant with a Linux workspace. Use bash and file tools when they help."
# The built-in tools: bash, read, write, edit, glob, grep. Name a permission policy: always_allow runs them without asking.
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]

client = cma_client()  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(  # client.beta.agents.create(...), reused while the configuration stays the same
    client, "cma-first-agent-hello",
    model=MODEL,
    execution_identity=SESSION_ROLE,  # CMA assumes this role to call Claude; sessions inherit it
    system=SYSTEM,
    tools=TOOLS,
)
with local_session(client, agent) as sid:  # client.beta.sessions.create(...), plus the local tool runner
    if len(sys.argv) > 1:
        run_turn(client, sid, sys.argv[1])
    else:
        while True:
            try:
                question = input("\nyou> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not question:
                break
            run_turn(client, sid, question)
