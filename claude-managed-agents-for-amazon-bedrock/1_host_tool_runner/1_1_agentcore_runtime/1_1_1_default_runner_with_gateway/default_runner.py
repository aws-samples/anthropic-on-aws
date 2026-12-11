#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.1.1 Default tool runner, with a gateway: Claude's built-in tools run in the stock tool runner
image on your own AgentCore Runtime, and one more tool, check_inventory, is a Lambda function behind
an AgentCore Gateway. In one session Claude runs bash, writes a file and reads it back (in the
container), and looks up a SKU (through the gateway).

The script passes when the token it made up comes back from the read, and the warehouse that only
the function knows comes back from the gateway and into Claude's reply.

    uv run 1_1_1_default_runner_with_gateway/default_runner.py
"""
import json
import os
import sys
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.dirname(HERE)  # 1_1_agentcore_runtime/, with sample.env
sys.path.insert(0, os.path.dirname(SAMPLE_DIR))  # 1_host_tool_runner/, with runner.py
import runner  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, log, run_turn, text_of  # noqa: E402

runner.load_settings(SAMPLE_DIR)

SKU = "WIDGET-7"
TOKEN = f"cma-{uuid.uuid4().hex[:12]}"  # appears only in the prompt, so it must come back from the file
PROMPT = ("Do these steps in order with your tools, then reply in three sentences. "
          "1. Run `uname -m; id -u; pwd` in bash. "
          f"2. Use the write tool to create notes/token.txt in your working directory with exactly this content: {TOKEN} "
          "3. Use the read tool to read notes/token.txt back. "
          f"4. Use the inventory tool to check SKU {SKU}. "
          "Say where you ran, whether the file you read back matched what you wrote, "
          "and how many units are in stock and in which warehouse.")

# The warehouse is in function/inventory.json, deployed with the function, and nowhere in the prompt.
with open(os.path.join(HERE, "function", "inventory.json")) as f:
    WAREHOUSE = next(i["warehouse"] for i in json.load(f)["items"] if i["sku"] == SKU)

stack = runner.outputs(os.environ["DEFAULT_RUNNER_STACK"])  # RuntimeArn, GatewayArn, CallerRoleArn, ...
client, _ = runner.caller(stack)  # every CMA call signs as the caller role
agent = ensure_agent(
    client, "cma-agentcore-default-runner",
    model=os.environ["MODEL"],
    execution_identity=runner.session_role(stack),
    system="You are a concise assistant with a Linux workspace and an inventory tool. Use your tools when asked.",
    # The gateway is an MCP server. CMA calls it as the session role; its tools don't run in the container.
    mcp_servers=[{"type": "aws_agentcore_gateway", "name": "inventory", "gateway_arn": stack["GatewayArn"]}],
    tools=[
        {"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}},
        {"type": "mcp_toolset", "mcp_server_name": "inventory",
         "default_config": {"permission_policy": {"type": "always_allow"}}},
    ],
)
with runner.session(client, agent, runtime_arn=stack["RuntimeArn"]) as (sid, _):
    log(f"the first tool call waits for AgentCore to start a container (logs: {stack['RuntimeLogGroup']})")
    turn = run_turn(client, sid, PROMPT)

# The checks: the token went into a write call and came back from the container, and the
# warehouse came back from the gateway and into Claude's reply.
container_results = " ".join(text_of(e.content) for e in turn.of_type("user.tool_result"))
gateway_results = " ".join(text_of(e.content) for e in turn.of_type("agent.mcp_tool_result"))
ok = runner.checks({
    "the turn ended normally": turn.ok,
    "the container wrote the token and read it back": TOKEN in container_results,
    "the gateway's Lambda function returned the warehouse": WAREHOUSE in gateway_results,
    "Claude quoted the warehouse": WAREHOUSE in turn.last_message(),
})
log(f"PASS: built-in tools ran in your runtime, and {SKU} came from the gateway" if ok
    else f"FAIL: see the checks above (turn ended with {turn.stop})")
sys.exit(0 if ok else 1)
