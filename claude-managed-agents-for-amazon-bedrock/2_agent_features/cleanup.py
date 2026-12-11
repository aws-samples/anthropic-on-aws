#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""Archive the agents the section 2 samples made. Agents can't be deleted, only archived.

The samples reuse an agent while its configuration stays the same, so run this when you are done
with the section, before `npx cdk destroy --all` in infra/. It signs in as the main stack's caller
role. The samples delete their own sessions and memory stores.

    uv run cleanup.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from features import AGENT_PREFIX, cma_client, outputs  # noqa: E402  (also puts common/ on the path)

client = cma_client(outputs())
for agent in client.beta.agents.list(limit=100):  # the SDK fetches every page
    if agent.name.startswith(AGENT_PREFIX) and not agent.archived_at:
        client.beta.agents.archive(agent.id)
        print(f"  archived {agent.name}: {agent.id}")
