"""The tool behind the gateway: check_inventory, with the data in inventory.json.

AgentCore Gateway invokes this function with the tool's arguments as the event, and names the tool
`<target>___<tool>` in the client context. The return value goes back to Claude as the tool result.
Swap the lookup for a call to your own system; the gateway, its roles and the agent stay the same.
"""
import json
import os

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "inventory.json")) as f:
    ITEMS = {item["sku"]: item for item in json.load(f)["items"]}


def check_inventory(sku):
    return ITEMS.get(sku, {"sku": sku, "error": "no such SKU"})


TOOLS = {"check_inventory": check_inventory}


def handler(event, context):
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    name = custom.get("bedrockAgentCoreToolName", "").split("___")[-1]
    print(json.dumps({"tool": name, "input": event}))
    if name not in TOOLS:
        return {"error": f"unknown tool {name!r}"}
    try:
        return TOOLS[name](**(event or {}))
    except TypeError as e:
        return {"error": f"bad arguments: {e}"}
