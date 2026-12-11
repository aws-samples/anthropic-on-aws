#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.3 Custom tools: a tool that this script runs. Claude calls it, the session pauses, the
script answers with the result, and Claude continues.

    uv run 1_3_custom_tools/custom_tools.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from local_runner import MODEL, SESSION_ROLE, cma_client, local_session  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, run_turn  # noqa: E402

ORDER_TOOL = {
    "type": "custom",
    "name": "get_order_status",
    "description": "Look up an order by its ID. Returns status, carrier, tracking number and delivery date.",
    "input_schema": {"type": "object", "required": ["order_id"],
                     "properties": {"order_id": {"type": "string", "description": "for example A-1042"}}},
}

ORDERS = {"A-1042": {"status": "shipped", "carrier": "UPS", "tracking": "1Z999AA10123456784",
                     "estimated_delivery": "2026-11-28"}}

def get_order_status(event):
    """The session paused on agent.custom_tool_use. Your code runs here, with your own credentials,
    and CMA never sees them. run_turn sends what this returns as user.custom_tool_result."""
    order_id = event.input["order_id"]  # an SDK event object; input is the dict Claude sent
    return json.dumps(ORDERS.get(order_id, {"error": f"no order {order_id}"}))


client = cma_client()  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agent = ensure_agent(
    client, "cma-first-agent-custom-tools",
    model=MODEL,
    execution_identity=SESSION_ROLE,
    system="You are an order support assistant. Use get_order_status for any order question; never guess.",
    tools=[ORDER_TOOL],
)
with local_session(client, agent) as sid:
    run_turn(client, sid, "Where is my order A-1042, and when will it arrive?", on_custom_tool=get_order_status)
