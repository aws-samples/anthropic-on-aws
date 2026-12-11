"""Unit tests for the matrix checks and the IAM templates. No AWS calls."""
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(SAMPLE, "scripts"))
with mock.patch("boto3.Session"):
    import matrix  # noqa: E402

ACCOUNT, REGION = "111122223333", "us-west-2"


def policy(name):
    with open(os.path.join(SAMPLE, "iam", name)) as f:
        return json.load(f)


def actions(doc):
    out = []
    for s in doc["Statement"]:
        out += s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
    return out


class Verdicts(unittest.TestCase):
    def test_allow_needs_success_and_deny_needs_a_permission_refusal(self):
        self.assertTrue(matrix.verdict("allow", 200))
        self.assertFalse(matrix.verdict("allow", 403, "not authorized"))
        self.assertTrue(matrix.verdict("deny", 403, "User: x is not authorized to perform: iam:PassRole"))
        self.assertFalse(matrix.verdict("deny", 400, "not authorized"))  # a bad request is not a denial
        self.assertFalse(matrix.verdict("deny", 403, "throttled"))
        self.assertFalse(matrix.verdict("deny", 200))

    def test_simulator_decisions(self):
        self.assertTrue(matrix.decision_ok("allow", "allowed"))
        self.assertFalse(matrix.decision_ok("allow", "implicitDeny"))
        self.assertTrue(matrix.decision_ok("deny", "implicitDeny"))
        self.assertTrue(matrix.decision_ok("deny", "explicitDeny"))
        self.assertFalse(matrix.decision_ok("deny", "allowed"))


class SessionRoleTrust(unittest.TestCase):
    def trust(self, **override):
        doc = json.loads(json.dumps(policy("session-role-trust.json")).replace("<ACCOUNT_ID>", ACCOUNT)
                         .replace("<REGION>", REGION))
        doc["Statement"][0].update(override)
        return doc

    def test_the_template_passes(self):
        self.assertEqual(matrix.trust_problems(self.trust(), ACCOUNT, REGION), [])

    def test_loose_trust_is_reported(self):
        self.assertTrue(matrix.trust_problems(self.trust(Principal={"AWS": "*"}), ACCOUNT, REGION))
        self.assertTrue(matrix.trust_problems(self.trust(Condition={}), ACCOUNT, REGION))
        self.assertTrue(matrix.trust_problems({"Statement": []}, ACCOUNT, REGION))
        other = self.trust(Condition={"StringEquals": {"aws:SourceAccount": "999999999999"},
                                      "ArnLike": {"aws:SourceArn": "arn:aws:bedrock:*:*:*"}})
        self.assertEqual(len(matrix.trust_problems(other, ACCOUNT, REGION)), 2)


class Templates(unittest.TestCase):
    def test_test_roles_trust_one_named_role_and_nothing_wider(self):
        (stmt,) = policy("test-role-trust.json")["Statement"]
        self.assertEqual(stmt["Principal"], {"AWS": "<CALLER_ROLE_ARN>"})
        self.assertEqual(stmt["Action"], "sts:AssumeRole")
        self.assertNotIn("Condition", stmt)

    def test_no_policy_has_a_wildcard_action_or_a_bare_resource_wildcard(self):
        for name in ("operator-policy.json", "auditor-policy.json", "runner-role-policy.json", "old-names-policy.json"):
            for s in policy(name)["Statement"]:
                self.assertNotEqual(s["Resource"], "*", name)
                for a in s["Action"] if isinstance(s["Action"], list) else [s["Action"]]:
                    self.assertNotIn("*", a, name)

    def test_auditor_only_reads(self):
        for a in actions(policy("auditor-policy.json")):
            self.assertRegex(a, r"^bedrock:(AnthropicAgents(Get|List)|(Get|List)Anthropic)")
            self.assertNotIn("Stream", a)

    def test_runner_can_only_connect(self):
        self.assertEqual(actions(policy("runner-role-policy.json")),
                         ["bedrock:CreateAnthropicSessionConnection", "bedrock:AnthropicAgentsConnectSession"])

    def test_every_new_action_name_is_listed_next_to_its_old_one(self):
        # During the preview both names are listed; IAM accepts the unknown one.
        for name in ("operator-policy.json", "auditor-policy.json", "runner-role-policy.json"):
            acts = actions(policy(name))
            old = [a for a in acts if a.startswith("bedrock:AnthropicAgents")]
            new = [a for a in acts if "Anthropic" in a and a not in old]
            self.assertTrue(old and len(new) >= len(old), name)

    def test_old_names_role_has_only_old_names(self):
        for a in actions(policy("old-names-policy.json")):
            self.assertTrue(a.startswith("bedrock:AnthropicAgents"), a)

    def test_operator_opens_sessions_only_on_its_runtime_and_agents(self):
        (stmt,) = [s for s in policy("operator-policy.json")["Statement"] if s["Action"] == "bedrock:CreateAnthropicSession"]
        self.assertIn("<RUNTIME_ARN>", stmt["Resource"])
        self.assertTrue(all("project/default" in r or r == "<RUNTIME_ARN>" for r in stmt["Resource"]))

    def test_operator_cannot_connect_and_passes_only_the_session_role_to_bedrock(self):
        doc = policy("operator-policy.json")
        self.assertNotIn("bedrock:AnthropicAgentsConnectSession", actions(doc))
        self.assertNotIn("bedrock:CreateAnthropicSessionConnection", actions(doc))
        passrole = [s for s in doc["Statement"] if s["Action"] == "iam:PassRole"]
        self.assertEqual(len(passrole), 1)
        self.assertEqual(passrole[0]["Resource"], "<SESSION_ROLE_ARN>")
        self.assertEqual(passrole[0]["Condition"]["StringEquals"], {"iam:PassedToService": "bedrock.amazonaws.com"})
        self.assertEqual([a for a in actions(doc) if "Anthropic" not in a], ["iam:PassRole"])

    def test_session_role_calls_the_model_and_one_runtime(self):
        doc = policy("session-role-policy.json")
        self.assertEqual(sorted(actions(doc)), sorted([
            "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream",
            "bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:StopRuntimeSession"]))
        runtime = [s for s in doc["Statement"] if "agentcore" in json.dumps(s["Action"])][0]["Resource"]
        self.assertTrue(all(r.startswith("<RUNTIME_ARN>") for r in runtime))

    def test_setup_makes_only_the_four_test_roles_and_never_a_public_thing(self):
        with open(os.path.join(SAMPLE, "scripts", "setup.sh")) as f:
            setup = f.read()
        self.assertEqual(setup.count("make_role \""), 4)
        for word in ("0.0.0.0", "public-read", "function-url", "--principal \"*\""):
            self.assertNotIn(word, setup)


if __name__ == "__main__":
    unittest.main()
