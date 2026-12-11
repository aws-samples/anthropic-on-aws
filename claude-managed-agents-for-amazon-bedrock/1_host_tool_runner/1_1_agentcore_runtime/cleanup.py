#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""Archive the agents the section 1.1 samples made. Agents can't be deleted, only archived.

The samples reuse an agent while its configuration stays the same, so run this when you are done,
before `npx cdk destroy` in infra/. It signs in as the caller role of whichever stack is deployed.

    uv run cleanup.py
"""
import os
import sys

from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # 1_host_tool_runner/, with runner.py
import runner  # noqa: E402  (also puts common/ on the path)
from cma_helpers import stack_outputs  # noqa: E402

runner.load_settings(HERE)
for name in (os.environ["DEFAULT_RUNNER_STACK"], os.environ["CUSTOM_IMAGE_STACK"]):
    try:
        stack = stack_outputs(name, os.environ["AWS_REGION"])
        break
    except ClientError:
        continue
else:
    sys.exit("neither stack is deployed; nothing to sign in as")

client, _ = runner.caller(stack)
runner.archive_agents(client, "cma-agentcore-")
