"""Unit tests for the tool function, the Cedar policies, the sample's checks and the stack's key
settings. No AWS calls.

    uv run --with anthropic --with boto3 python -m unittest discover tests
"""
import inspect
import io
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "..")
sys.path[:0] = [SAMPLE, os.path.join(SAMPLE, "function")]
import index  # noqa: E402
import tool_call_control as sample  # noqa: E402
from cma_helpers import Checks  # noqa: E402

DENIED = ("Tool Execution Denied: Tool call not allowed due to policy enforcement "
          "[No policy applies to the request (denied by default).]")


def context(tool):
    return SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": tool}))


def read(*path):
    with open(os.path.join(SAMPLE, *path)) as f:
        return f.read()


def event(kind, **fields):
    return SimpleNamespace(type=kind, **fields)


def turn(refund_error=True, refund_text=DENIED, amount=250):
    return [event("agent.mcp_tool_use", id="u1", name=sample.LOOKUP, input={"order_id": "A-1042"}),
            event("agent.mcp_tool_result", mcp_tool_use_id="u1", is_error=None, content=[{"type": "text", "text": "{}"}]),
            event("agent.mcp_tool_use", id="u2", name=sample.REFUND, input={"order_id": "A-1042", "amount": amount}),
            event("agent.mcp_tool_result", mcp_tool_use_id="u2", is_error=refund_error,
                  content=[{"type": "text", "text": refund_text}])]


def passes(events, ran, reply="I could not refund it."):
    with redirect_stdout(io.StringIO()):
        return sample.check(Checks(), sample.gateway_results(events), ran, reply)


class Function(unittest.TestCase):
    def test_both_tools_run_with_unprefixed_names(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(index.handler({"order_id": "A-1042"}, context("orders___get_order_status"))["total"], 250)
            out = index.handler({"order_id": "A-1042", "amount": 40}, context("orders___refund_order"))
        self.assertEqual(out["refunded"], 40)

    def test_errors_and_one_log_line_per_call(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertIn("error", index.handler({"order_id": "Z-1", "amount": 1}, context("orders___refund_order")))
            self.assertIn("unknown tool", index.handler({}, context("orders___nope"))["error"])
            self.assertIn("bad arguments", index.handler({"x": 1}, context("orders___get_order_status"))["error"])
        self.assertEqual(sample.tools_that_ran(buf.getvalue().splitlines()), ["refund_order", "nope", "get_order_status"])

    def test_schema_matches_the_function(self):
        tools = json.loads(read("function", "tool-schema.json"))
        self.assertEqual(sorted(t["name"] for t in tools), sorted(index.TOOLS))
        for tool in tools:
            params = list(inspect.signature(index.TOOLS[tool["name"]]).parameters)
            self.assertEqual(sorted(tool["inputSchema"]["properties"]), sorted(params))
            self.assertEqual(tool["inputSchema"]["required"], params)


class Policies(unittest.TestCase):
    def test_only_permits_for_the_session_role_on_this_gateway(self):
        for name in ("allow_order_lookup.cedar", "allow_small_refunds.cedar"):
            text = read("policies", name)
            self.assertIn("permit(", text)
            self.assertNotIn("forbid(", text)
            self.assertIn('principal == AgentCore::IamEntity::"arn:aws:sts::<ACCOUNT_ID>:assumed-role/'
                          '<SESSION_ROLE_NAME>"', text)
            self.assertIn('resource == AgentCore::Gateway::"<GATEWAY_ARN>"', text)

    def test_refunds_only_under_100(self):
        text = read("policies", "allow_small_refunds.cedar")
        self.assertIn(f'action == AgentCore::Action::"{sample.REFUND}"', text)
        self.assertRegex(text, r"when \{ context\.input\.amount < 100 \}")
        self.assertIn(f'action == AgentCore::Action::"{sample.LOOKUP}"', read("policies", "allow_order_lookup.cedar"))

    def test_placeholders_are_the_ones_the_stack_fills_in(self):
        stack = read("infra", "lib", "tool-call-control-stack.ts")
        for name in ("allow_order_lookup.cedar", "allow_small_refunds.cedar"):
            for placeholder in set(re.findall(r"<([A-Z_]+)>", read("policies", name))):
                self.assertIn(f"{placeholder}:", stack)


class Checks_(unittest.TestCase):
    def test_pass_when_refund_denied_and_never_ran(self):
        self.assertTrue(passes(turn(), ["get_order_status"]))

    def test_fail_when_refund_ran_or_was_not_denied(self):
        self.assertFalse(passes(turn(), ["get_order_status", "refund_order"]))
        self.assertFalse(passes(turn(refund_error=False, refund_text="{}"), ["get_order_status"]))
        self.assertFalse(passes(turn(refund_text="HTTP 500"), ["get_order_status"]))
        self.assertFalse(passes(turn()[:2], ["get_order_status"]))
        self.assertFalse(passes(turn(amount=50), ["get_order_status"]))
        self.assertFalse(passes(turn(), []))
        self.assertFalse(passes(turn(), ["get_order_status"], reply=""))

    def test_retry_only_on_gateway_403_without_a_tool_call(self):
        err = event("session.error", error=SimpleNamespace(type="mcp_connection_failed_error",
                                                           message="initialize failed: HTTP 403"))
        self.assertTrue(sample.gateway_not_ready([err]))
        self.assertFalse(sample.gateway_not_ready([err, turn()[0]]))
        self.assertFalse(sample.gateway_not_ready([]))


class Stack(unittest.TestCase):
    def test_iam_inbound_auth_enforce_and_no_function_url(self):
        stack = read("infra", "lib", "tool-call-control-stack.ts")
        self.assertIn("authorizerType: 'AWS_IAM'", stack)
        self.assertIn("mode: 'ENFORCE'", stack)
        self.assertNotIn("FunctionUrl", stack)
        self.assertNotIn("addFunctionUrl", stack)
        self.assertNotIn("IGNORE_ALL_FINDINGS", stack)

    def test_no_account_ids_in_the_sample(self):
        for root, dirs, files in os.walk(SAMPLE):
            dirs[:] = [d for d in dirs if d not in ("node_modules", "cdk.out", ".venv", "__pycache__")]
            for f in files:
                if f.endswith((".json", ".cedar", ".env", ".md", ".py", ".ts")) and f != "package-lock.json":
                    self.assertIsNone(re.search(r"\b\d{12}\b", read(os.path.relpath(os.path.join(root, f), SAMPLE))), f)


if __name__ == "__main__":
    unittest.main()
