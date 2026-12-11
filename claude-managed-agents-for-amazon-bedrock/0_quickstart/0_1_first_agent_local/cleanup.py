#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""Archive the agents the section's samples made. Agents can't be deleted, only archived.

The samples reuse an agent while its configuration stays the same, so run this when you are done,
before `npx cdk destroy` in infra/.

    uv run cleanup.py
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from local_runner import cma_client  # noqa: E402

client = cma_client()
for agent in client.beta.agents.list(limit=100):  # the SDK fetches every page
    if agent.name.startswith("cma-first-agent-") and not agent.archived_at:
        client.beta.agents.archive(agent.id)
        print(f"  archived {agent.name}: {agent.id}")

# Containers a killed run left behind.
tool = os.environ["CONTAINER_TOOL"]
left = subprocess.run([tool, "ps", "-aq", "--filter", "name=^cma-sesn_"], capture_output=True, text=True).stdout.split()
if left:
    subprocess.run([tool, "rm", "-f", *left], capture_output=True)
    print(f"  removed {len(left)} leftover tool runner container(s)")
