"""The tools behind the gateway: get_order_status and refund_order, with canned data.

AgentCore Gateway invokes this function with the tool's arguments as the event, and passes the tool's
name as `<target>___<tool>` in the client context. The return value goes back to Claude as the result.
Every call prints one JSON log line, so the log shows which tools actually ran.
"""
import json

ORDERS = {"A-1042": {"status": "delivered", "total": 250, "currency": "USD", "delivered_on": "2026-11-12"}}


def get_order_status(order_id):
    """Swap this for a call to your own order system."""
    order = ORDERS.get(order_id)
    return {"order_id": order_id, **order} if order else {"order_id": order_id, "error": "no such order"}


def refund_order(order_id, amount):
    """Swap this for a call to your payment system. The gateway's Cedar policies decide if it runs."""
    if order_id not in ORDERS:
        return {"order_id": order_id, "error": "no such order"}
    return {"order_id": order_id, "refunded": amount, "currency": "USD", "refund_id": f"R-{order_id}"}


TOOLS = {"get_order_status": get_order_status, "refund_order": refund_order}


def tool_name(context):
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    return custom.get("bedrockAgentCoreToolName", "").split("___")[-1]


def handler(event, context):
    name = tool_name(context)
    print(json.dumps({"tool": name, "input": event}))
    if name not in TOOLS:
        return {"error": f"unknown tool {name!r}"}
    try:
        return TOOLS[name](**(event or {}))
    except TypeError as e:
        return {"error": f"bad arguments: {e}"}
