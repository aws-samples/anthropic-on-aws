#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.7 Session overrides: one session changes its copy of the agent, and the stored agent stays as it was.

    uv run 2_7_session_overrides/session_overrides.py

The stored agent uses MODEL, answers in English and has the built-in tools. Then:

1. Session A uses the agent as stored. It runs bash when asked.
2. Session B is created with "agent_with_overrides": another model, a system prompt that answers in
   French, and the built-in tools turned off. The session's copy shows all three, it answers in
   French, and it runs no tool when asked to.
3. The stored agent still has its own model, system prompt and tools.

Overriding the model is checked as bedrock:CreateAnthropicSession on that model's inference
profile; the main stack's caller role has it. It passes when every check does.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import AGENT_PREFIX, MODEL, TOOLSET, cma_client, outputs, session, session_role  # noqa: E402  (also puts common/ on the path)
from cma_helpers import Checks, delete_session, ensure_agent, log, run_turn  # noqa: E402

OVERRIDE_MODEL = "us.anthropic.claude-opus-5-5"
SYSTEM = "You are a concise assistant with a Linux workspace. Answer in English, in one sentence. Use your tools when asked."
FRENCH = "You are a concise assistant. Always answer in French, in one sentence."
PROMPT = "Run `date` with bash, then tell me what the capital of France is."

stack = outputs()
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(
    client, f"{AGENT_PREFIX}overrides",
    model=MODEL,
    execution_identity=session_role(stack),
    system=SYSTEM,
    tools=[TOOLSET],
)
checks = Checks()

print("\n1. Session A uses the agent as stored")
with session(client, agent, stack["RuntimeArn"], title="overrides: as stored") as a:
    turn = run_turn(client, a, PROMPT)
    copy = client.beta.sessions.retrieve(a).agent  # the session's own copy of the agent
checks.check("session A has the stored model", copy.model.id == MODEL, copy.model.id)
checks.check("session A ran bash", any(e.name == "bash" for e in turn.of_type("agent.tool_use")))

print("\n2. Session B overrides the model, the system prompt and the tools")
# Instead of the agent's ID, name the agent and the fields this session changes.
b = client.beta.sessions.create(
    agent={
        "type": "agent_with_overrides",
        "id": agent.id,
        "model": OVERRIDE_MODEL,
        "system": FRENCH,
        "tools": [{"type": "agent_toolset_20260401", "default_config": {"enabled": False}}],
    },
    environment_id=stack["RuntimeArn"],
    title="overrides: overridden",
).id
log(f"created session {b}")
try:
    copy = client.beta.sessions.retrieve(b).agent
    checks.check("session B's copy has the other model", copy.model.id == OVERRIDE_MODEL, copy.model.id)
    checks.check("session B's copy has the French system prompt", copy.system == FRENCH)
    turn = run_turn(client, b, PROMPT)
    reply = turn.last_message()
    checks.check("session B answered in French", "capitale" in reply.lower() or " est " in reply, reply[:120])
    checks.check("session B ran no tool: its tools are off", not turn.of_type("agent.tool_use"))
finally:
    delete_session(client, b)
    log(f"deleted session {b}")

print("\n3. The stored agent is unchanged")
stored = client.beta.agents.retrieve(agent.id)
checks.check("the agent still has its own model and system prompt",
             stored.model.id == MODEL and stored.system == SYSTEM, f"{stored.model.id}, version {stored.version}")
log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
