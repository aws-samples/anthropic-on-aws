#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.5 Skills: give the agent a skill folder. Claude finds the skill and follows it without the
steps being in your prompt.

    uv run 1_5_skills/skills.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from local_runner import MODEL, SESSION_ROLE, cma_client, local_session  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, run_turn  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
# A skill runs with the built-in tools: read for SKILL.md, bash for its script.
TOOLS = [{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}]
SKILLS = [{"type": "sandbox_path", "path": "/opt/skills"}]  # on the agent: where to look, one subfolder per skill
MOUNTS = {os.path.join(HERE, "skills"): "/opt/skills"}  # on the container: put the local skills/ folder there

client = cma_client()  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(
    client, "cma-first-agent-skills",
    model=MODEL,
    execution_identity=SESSION_ROLE,
    system="You are a concise assistant for the ACME order desk.",
    tools=TOOLS,
    skills=SKILLS,
)
with local_session(client, agent, MOUNTS) as sid:
    run_turn(client, sid, "Give me the order report for A-1042.")
