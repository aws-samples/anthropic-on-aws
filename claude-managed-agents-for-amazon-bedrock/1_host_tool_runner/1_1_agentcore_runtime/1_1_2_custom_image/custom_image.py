#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.1.2 Custom runner image: Claude's tools run in your own image on your AgentCore Runtime. Claude
runs jq and order-lookup, a company CLI that exists only in the image, and quotes its output. The
script passes when Claude quotes a tracking number that is only in the image's data file.

    uv run 1_1_2_custom_image/custom_image.py
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.dirname(HERE)  # 1_1_agentcore_runtime/, with sample.env
sys.path.insert(0, os.path.dirname(SAMPLE_DIR))  # 1_host_tool_runner/, with runner.py
import runner  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, log, run_turn, text_of  # noqa: E402

runner.load_settings(SAMPLE_DIR)

ORDER_ID = "A-1042"
PROMPT = ("Do these steps in order with bash, then reply in two sentences. "
          "1. Run `jq --version; command -v order-lookup`. "
          f"2. Run `order-lookup {ORDER_ID}`. "
          "Quote the order's status and tracking number exactly as the tool printed them.")

# The tracking number is in image/orders.json, baked into the image, and nowhere in the prompt.
with open(os.path.join(HERE, "image", "orders.json")) as f:
    TRACKING = next(o["tracking"] for o in json.load(f)["orders"] if o["id"] == ORDER_ID)

stack = runner.outputs(os.environ["CUSTOM_IMAGE_STACK"])  # RuntimeArn, CallerRoleArn, SessionRoleArn, ...
client, _ = runner.caller(stack)  # every CMA call signs as the caller role
agent = ensure_agent(
    client, "cma-agentcore-custom-image",
    model=os.environ["MODEL"],
    execution_identity=runner.session_role(stack),
    system="You are an order support assistant. Your Linux workspace has the ACME order-lookup CLI.",
    tools=[{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}],
)
with runner.session(client, agent, runtime_arn=stack["RuntimeArn"]) as (sid, _):
    log(f"the first tool call waits for AgentCore to start a container (logs: {stack['RuntimeLogGroup']})")
    turn = run_turn(client, sid, PROMPT)

# The check: order-lookup printed the tracking number, and Claude quoted it.
from_tool = any(TRACKING in text_of(e.content) for e in turn.events if e.type.endswith("tool_result"))
quoted = TRACKING in turn.last_message()
log(f"PASS: order-lookup ran in your image and Claude quoted {TRACKING}" if turn.ok and from_tool and quoted
    else f"FAIL: {TRACKING} was not both printed by order-lookup and quoted by Claude (turn ended with {turn.stop})")
sys.exit(0 if turn.ok and from_tool and quoted else 1)
