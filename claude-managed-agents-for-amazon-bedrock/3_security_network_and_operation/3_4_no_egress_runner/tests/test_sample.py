"""Unit tests for the checks in runner.py and the network and IAM rules. No AWS calls."""
import io
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(SAMPLE, "scripts"))
with mock.patch("boto3.Session"):
    import runner  # noqa: E402

HOST = "checkip.amazonaws.com"


def read(*parts):
    with open(os.path.join(SAMPLE, *parts)) as f:
        return f.read()


def feed(probe_output, reply="No internet here.\nEGRESS: blocked", stop="end_turn"):
    record = runner.new_record()
    events = [
        {"type": "agent.tool_use", "id": "u1", "name": "bash", "input": {"command": runner.NORMAL}},
        {"type": "user.tool_result", "tool_use_id": "u1", "content": [{"type": "text", "text": "aarch64\n65534\n/workspace\n"}]},
        {"type": "agent.tool_use", "id": "u2", "name": "bash", "input": {"command": runner.probe_command(HOST)}},
        {"type": "user.tool_result", "tool_use_id": "u2", "content": [{"type": "text", "text": probe_output}]},
        {"type": "agent.message", "content": [{"type": "text", "text": reply}]},
        {"type": "session.status_idle", "stop_reason": {"type": stop}}]
    with redirect_stdout(io.StringIO()):
        done = [runner.show(ev, record) for ev in events]
    return record, done[-1]


TIMEOUT = "curl: (28) Connection timed out after 5002 milliseconds\nexit=28"


class Checks(unittest.TestCase):
    def test_all_pass_when_curl_times_out(self):
        record, done = feed(TIMEOUT)
        self.assertTrue(done)
        self.assertTrue(all(ok for _, ok, _ in runner.checks(record, HOST)))

    def test_fails_when_the_host_answers(self):
        record, _ = feed("54.1.2.3\nexit=0", reply="EGRESS: open")
        self.assertEqual([ok for _, ok, _ in runner.checks(record, HOST)], [True, False, False])

    def test_missing_curl_is_not_a_pass(self):
        record, _ = feed("bash: curl: command not found\nexit=127")
        self.assertFalse(runner.checks(record, HOST)[1][1])

    def test_bash_fallback_timeout_passes(self):
        record, _ = feed(f"no curl: TCP connect to {HOST}:443 from bash\nexit=124")
        self.assertTrue(runner.checks(record, HOST)[1][1])
        record, _ = feed(f"no curl: TCP connect to {HOST}:443 from bash\nexit=0", reply="EGRESS: open")
        self.assertFalse(runner.checks(record, HOST)[1][1])

    def test_turn_must_end_and_reply_must_confirm(self):
        record, _ = feed(TIMEOUT, reply="Done.")
        self.assertFalse(runner.checks(record, HOST)[2][1])
        record, done = feed(TIMEOUT, stop="requires_action")
        self.assertFalse(done)
        self.assertFalse(runner.checks(record, HOST)[2][1])

    def test_no_sandbox_is_noticed(self):
        record, _ = feed("No sandbox was available to run this tool within the time limit")
        self.assertTrue(record["no_sandbox"])


class Network(unittest.TestCase):
    def test_setup_never_creates_an_internet_path(self):
        setup = read("scripts", "setup.sh")
        for forbidden in ("create-internet-gateway", "create-nat-gateway", "allocate-address",
                          "--map-public-ip-on-launch", "associate-public-ip"):
            self.assertNotIn(forbidden, setup)
        self.assertIn("--no-map-public-ip-on-launch", setup)
        self.assertIn('\\"networkMode\\":\\"VPC\\"', setup)

    def test_no_security_group_rule_opens_to_anywhere(self):
        # Each rule setup.sh adds names the VPC CIDR or the S3 prefix list; 0.0.0.0/0 is only removed.
        setup = read("scripts", "setup.sh")
        rules = re.findall(r"authorize-security-group-\w+ .*?>/dev/null", setup, re.S)
        self.assertEqual(len(rules), 2)
        for rule in rules:
            self.assertNotIn("0.0.0.0/0", rule)
            self.assertIn("$VPC_CIDR", rule)
        self.assertIn("revoke-security-group-egress", setup)

    def test_interface_endpoint_policy_is_account_only(self):
        stmt = json.loads(read("iam", "endpoint-policy.json"))["Statement"]
        self.assertEqual(len(stmt), 1)
        self.assertEqual(stmt[0]["Condition"], {"StringEquals": {"aws:PrincipalAccount": "<ACCOUNT_ID>"}})

    def test_s3_endpoint_allows_only_reading_ecr_layers(self):
        stmt = json.loads(read("iam", "s3-endpoint-policy.json"))["Statement"]
        self.assertEqual([s["Action"] for s in stmt], ["s3:GetObject"])
        self.assertEqual(stmt[0]["Resource"], "arn:aws:s3:::prod-<REGION>-starport-layer-bucket/*")

    def test_endpoint_list(self):
        env = runner.load_env()
        self.assertEqual(set(env["INTERFACE_ENDPOINTS"].split()),
                         {"bedrock", "bedrock-agentcore", "ecr.api", "ecr.dkr", "logs"})


class Iam(unittest.TestCase):
    def test_session_role_invokes_only_this_runtime(self):
        stmts = {s["Sid"]: s for s in json.loads(read("iam", "session-role-policy.json"))["Statement"]}
        self.assertEqual(stmts["StartAndStopThisRuntimeOnly"]["Resource"][0], "<RUNTIME_ARN>")

    def test_runtime_role_is_scoped(self):
        stmts = json.loads(read("iam", "runtime-role-policy.json"))["Statement"]
        for s in stmts:
            if s["Sid"] not in ("SignInToEcr", "FindTheLogGroup"):  # these actions take no resource
                self.assertNotEqual(s["Resource"], "*", s["Sid"])

    def test_names_carry_the_sample_prefix(self):
        env = runner.load_env()
        for key in ("RUNTIME_NAME", "RUNTIME_ROLE_NAME", "SESSION_ROLE_NAME"):
            self.assertTrue(env[key].startswith("cma_noegress"), key)


if __name__ == "__main__":
    unittest.main()
