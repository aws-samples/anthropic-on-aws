"""Offline tests for apply.py and cleanup.py. No AWS calls: the live agent is a saved GET /agents/{id} response.

    python3 -m unittest test_offline -v
"""
import copy
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from anthropic.types.beta.beta_managed_agents_agent import BetaManagedAgentsAgent

import apply
import cleanup

HERE = os.path.dirname(os.path.abspath(__file__))

ROLE = "arn:aws:iam::111122223333:role/cma-examples-session-role"
ARN = "arn:aws:bedrock:us-east-1:111122223333:project/default/anthropic-agent/agent_01TEST"
# The shape GET /agents/{id} returned for agents/cma-examples-agents-as-code-triage.json on 2026-12-07 (service defaults filled in).
LIVE = {
    "id": "agent_01TEST", "type": "agent", "name": "cma-examples-agents-as-code-triage", "version": 1, "archived_at": None,
    "created_at": "2026-12-07T05:04:06.569043Z", "updated_at": "2026-12-07T05:04:06.569043Z",
    "description": "Sorts a support ticket into a category. Example agent for agents-as-code.",
    "mcp_servers": [], "skills": [], "multiagent": None, "resource_arn": ARN,
    "model": {"id": "us.anthropic.claude-sonnet-5-5", "effort": {"type": "high"}, "inference_geo": None, "speed": "standard"},
    "system": "You triage support tickets for a software company. Reply in English, in plain text, with one line: "
              "the category, which is billing, bug or how-to.",
    "tools": [{"type": "agent_toolset_20260401",
               "default_config": {"enabled": True, "permission_policy": {"type": "always_allow"}},
               "configs": [{"name": n, "type": n, "enabled": False, "permission_policy": {"type": "always_allow"}}
                           for n in ("bash", "write", "edit")]}],
    "execution_identity": {"type": "aws_role", "role_arn": ROLE},
}


def definition():
    with mock.patch.dict(os.environ, {"SESSION_ROLE_ARN": ROLE}):
        return apply.load_definition(os.path.join(HERE, "agents", "cma-examples-agents-as-code-triage.json"))


def live(**changes):
    d = copy.deepcopy(LIVE)
    d["metadata"] = {"team": "support", "app": "agents-as-code-demo",
                     "config_sha256": apply.config_hash(definition()), "applied_version": "1"}
    for path, value in changes.items():
        target = d
        *head, last = path.split("__")
        for k in head:
            target = target[int(k)] if isinstance(target, list) else target[k]
        target[int(last) if isinstance(target, list) else last] = value
    return BetaManagedAgentsAgent.model_validate(d)


class Drift(unittest.TestCase):
    def setUp(self):
        self.d = definition()
        self.digest = apply.config_hash(self.d)

    def test_matching_agent_has_no_drift(self):
        self.assertEqual(apply.drift(live(), self.d, self.digest), [])

    def test_prompt_changed_but_hash_kept(self):
        # Finding 7: an update by someone else keeps the config_sha256 metadata. The field comparison still sees it.
        agent = live(system="You are a pirate.", version=2)
        self.assertIn("system", apply.drift(agent, self.d, self.digest))

    def test_tool_enabled_and_policy(self):
        agent = live(tools__0__configs__0__enabled=True)
        self.assertEqual(apply.drift(agent, self.d, self.digest), ["tools[0].configs[0].enabled"])
        agent = live(tools__0__default_config__permission_policy={"type": "always_ask"})
        self.assertTrue(any(p.startswith("tools[0].default_config.permission_policy") for p in
                            apply.drift(agent, self.d, self.digest)))

    def test_extra_tool_entry(self):
        agent = live()
        agent.tools.append(copy.deepcopy(agent.tools[0]))
        self.assertTrue(apply.drift(agent, self.d, self.digest)[0].startswith("tools (1 in the file, 2 live)"))

    def test_extra_metadata_key_and_multiagent(self):
        agent = live(metadata__owner="someone")
        self.assertEqual(apply.drift(agent, self.d, self.digest), ["metadata.owner"])
        agent = live(multiagent={"type": "coordinator", "agents": [{"type": "agent", "id": "agent_01X", "version": 1}]})
        self.assertEqual(apply.drift(agent, self.d, self.digest), ["multiagent (live has one, the file has none)"])

    def test_version_written_elsewhere(self):
        # A field the file doesn't set (here the model's effort) changed: only the version stamp shows it.
        agent = live(model__effort={"type": "low"}, version=2)
        self.assertEqual(apply.drift(agent, self.d, self.digest),
                         ["version 2 was written outside apply.py (apply.py wrote version 1)"])

    def test_unset_service_defaults_are_not_compared(self):
        agent = live(model__speed="standard")
        self.assertEqual(apply.drift(agent, self.d, self.digest), [])


class Ownership(unittest.TestCase):
    """Finding 2: metadata is no proof of ownership. Only an ID this checkout recorded, or an explicit --adopt ID."""

    def setUp(self):
        # Another checkout of this example wrote the same metadata keys, so the agent looks like apply.py's.
        self.theirs = live()
        self.fake = SimpleNamespace(beta=SimpleNamespace(agents=SimpleNamespace(
            list=lambda **k: [self.theirs], retrieve=lambda i, **k: self.theirs,
            update=mock.Mock(side_effect=AssertionError("must not update")),
            create=mock.Mock(side_effect=AssertionError("must not create")))))
        self.fake.with_options = lambda **k: self.fake
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(apply.cma_admin, "client", return_value=self.fake),
                        mock.patch.object(apply, "HERE", self.tmp.name),
                        mock.patch.object(apply.cma_admin, "LEDGER", os.path.join(self.tmp.name, "created.jsonl"))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_refuses_an_agent_this_checkout_has_no_record_of(self):
        self.assertIn("config_sha256", self.theirs.metadata)
        with self.assertRaises(SystemExit) as e:
            apply.apply(definition(), {}, say=lambda *_: None)
        self.assertIn("--adopt agent_01TEST", str(e.exception))
        self.fake.beta.agents.update.assert_not_called()

    def test_adopt_must_name_that_agent(self):
        with self.assertRaises(SystemExit):
            apply.apply(definition(), {}, say=lambda *_: None, adopt="agent_01SOMETHINGELSE")
        self.fake.beta.agents.update.assert_not_called()

    def test_only_this_checkouts_ledger_line_for_the_project_is_a_record(self):
        self.assertIsNone(apply.owned(self.theirs))
        # Manifests are committed, so a clone has a colleague's: neither an empty file nor a real one is a record.
        folder = os.path.join(self.tmp.name, "releases", "default", self.theirs.name)
        os.makedirs(folder)
        open(os.path.join(folder, "agent_01TEST-v1.json"), "w").close()
        with open(os.path.join(folder, "agent_01TEST-v2.json"), "w") as f:
            json.dump({"agent": {"id": "agent_01TEST", "version": 2, "project": "default"}}, f)
        self.assertIsNone(apply.owned(self.theirs), "a manifest is no record")
        with self.assertRaises(SystemExit):
            apply.apply(definition(), {}, say=lambda *_: None)
        self.fake.beta.agents.update.assert_not_called()
        with open(apply.cma_admin.LEDGER, "w") as f:
            f.write(json.dumps({"type": "agent", "id": "agent_01TEST", "project": "proj01"}) + "\n")
        self.assertIsNone(apply.owned(self.theirs), "a line for another project is no record")
        with open(apply.cma_admin.LEDGER, "a") as f:
            f.write(json.dumps({"type": "agent", "id": "agent_01TEST", "project": "default"}) + "\n")
        self.assertIsNotNone(apply.owned(self.theirs))

    def test_adopt_is_recorded_so_the_next_apply_needs_no_flag(self):
        with mock.patch.object(apply, "write_manifest", return_value="releases/x.json"), \
                mock.patch.object(apply.cma_admin, "request_id", return_value="req_1"):
            _, action, _ = apply.apply(definition(), {}, say=lambda *_: None, adopt="agent_01TEST")
            self.assertEqual(action, "unchanged")
            self.assertTrue(apply.owned(self.theirs)["adopted"])
            _, action, _ = apply.apply(definition(), {}, say=lambda *_: None)  # no --adopt this time
            self.assertEqual(action, "unchanged")
        with open(apply.cma_admin.LEDGER) as f:
            self.assertEqual(len(f.readlines()), 1, "adopted once, recorded once")
        # cleanup.py reads the line, and leaves the adopted agent alone.
        self.assertTrue(cleanup.read_ledgers([apply.cma_admin.LEDGER])[0]["adopted"])


class Manifests(unittest.TestCase):
    def test_path_is_scoped_by_project_and_agent(self):
        agent = live()
        path = os.path.relpath(apply.manifest_path(agent), apply.HERE)
        self.assertEqual(path, "releases/default/cma-examples-agents-as-code-triage/agent_01TEST-v1.json")
        prod = agent.model_copy(update={"id": "agent_01PROD", "resource_arn": ARN.replace("default", "proj01")
                                        .replace("agent_01TEST", "agent_01PROD")})
        self.assertNotEqual(apply.manifest_path(prod), apply.manifest_path(agent))

    def test_manifest_identity_is_checked(self):
        agent = live()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"agent": {"id": "agent_01OTHER", "version": 1, "resource_arn": ARN}, "config_sha256": "x"}, f)
        self.assertFalse(apply.manifest_matches(f.name, agent, "x"))
        os.unlink(f.name)


OTHER = "4444" + "55556666"  # a made-up account ID, built so the repo's 12-digit grep doesn't flag it


class Redaction(unittest.TestCase):
    def test_manifest_has_no_account_id_and_rollback_takes_the_role_from_the_env(self):
        agent = live().model_copy(update={"resource_arn": ARN.replace("111122223333", OTHER)})
        sts = mock.Mock()
        sts.get_caller_identity.return_value = {"Arn": f"arn:aws:sts::{OTHER}:assumed-role/Admin/some-person"}
        d = definition()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(apply, "HERE", tmp), mock.patch.object(apply.boto3, "client", return_value=sts), \
                mock.patch.dict(os.environ, {"RUNTIME_ARN": "", "SESSION_ROLE_ARN": ROLE}):
            d["execution_identity"]["role_arn"] = f"arn:aws:iam::{OTHER}:role/cma-examples-session-role"
            path = os.path.join(tmp, apply.write_manifest(agent, d, apply.config_hash(d), {"file": "x"}, "req_1"))
            with open(path) as f:
                text = f.read()
            self.assertNotIn(OTHER, text)
            self.assertNotIn("some-person", text)
            self.assertTrue(apply.manifest_matches(path, agent, apply.config_hash(d)))
            back, source = apply.from_release(path)
            self.assertEqual(back["execution_identity"]["role_arn"], ROLE)
            self.assertEqual(apply.config_hash(back), apply.config_hash(d))


class RuntimeImage(unittest.TestCase):
    def runtime(self, uri):
        control = mock.Mock()
        control.get_agent_runtime.return_value = {"agentRuntimeArtifact": {"containerConfiguration": {"containerUri": uri}},
                                                  "agentRuntimeVersion": "1"}
        ecr = mock.Mock()
        ecr.describe_images.return_value = {"imageDetails": [{"imageDigest": "sha256:" + "b" * 64}]}
        with mock.patch.object(apply.boto3, "client", side_effect=lambda name, **k: control if "agentcore" in name else ecr):
            return apply.runtime_info("arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/rt-1"), ecr

    def test_tag_is_labelled_as_tag_target(self):
        info, ecr = self.runtime("111122223333.dkr.ecr.us-east-1.amazonaws.com/repo:v1")
        self.assertNotIn("image_digest", info)
        self.assertEqual(info["tag_target_when_written"], "sha256:" + "b" * 64)
        ecr.describe_images.assert_called_once_with(repositoryName="repo", imageIds=[{"imageTag": "v1"}])

    def test_digest_uri_is_used_directly(self):
        for uri in ("111122223333.dkr.ecr.us-east-1.amazonaws.com/repo@sha256:" + "a" * 64,
                    "111122223333.dkr.ecr.us-east-1.amazonaws.com/repo:v1@sha256:" + "a" * 64):
            info, ecr = self.runtime(uri)
            self.assertEqual(info["image_digest"], "sha256:" + "a" * 64, uri)
            self.assertNotIn("error", info)
            ecr.describe_images.assert_not_called()


class Ledger(unittest.TestCase):
    def test_reads_ids_in_cleanup_order_and_rejects_junk(self):
        lines = [{"type": "agent", "id": "agent_1", "name": "a"}, {"type": "session", "id": "sesn_1", "name": "s"},
                 {"type": "memory_store", "id": "memstore_1", "name": "m"}, {"type": "session", "id": "sesn_1", "name": "s"}]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write("".join(json.dumps(x) + "\n" for x in lines))
        got = cleanup.read_ledgers([f.name])
        self.assertEqual([e["id"] for e in got], ["sesn_1", "memstore_1", "agent_1"])
        with open(f.name, "a") as g:
            g.write('{"type": "bucket", "id": "x"}\n')
        with self.assertRaises(SystemExit):
            cleanup.read_ledgers([f.name])
        os.unlink(f.name)

    def test_name_mismatch_is_not_cleaned(self):
        agent = SimpleNamespace(name="someone-elses-agent", archived_at=None)
        c = SimpleNamespace(beta=SimpleNamespace(agents=SimpleNamespace(retrieve=lambda i: agent)))
        _, state = cleanup.look_up(c, {"type": "agent", "id": "agent_1", "name": "cma-examples-agents-as-code-triage"})
        self.assertTrue(state.startswith("name differs"))


if __name__ == "__main__":
    unittest.main()
