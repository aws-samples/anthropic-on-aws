"""Offline tests: no AWS calls, no Docker.

- HostFiles: what the agent can put in outputs/ (a read-write mount) must not make the host read or
  write anything else (runner.copy_output and runner.save).
- TurnOutcomes: after_bedrock.stream_until_end_turn fails on every stop but a clean end_turn, and on a
  quiet stream at the turn deadline. The functions are taken from the script with ast, because importing the
  script would create an agent.

    python3 -m unittest test_offline -v
"""
import ast
import os
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from runner import copy_output, save

HERE = Path(__file__).parent


class HostFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.outputs, self.runs = root / "outputs", root / "runs"
        self.outputs.mkdir()
        self.runs.mkdir()
        self.script = root / "after_bedrock.py"  # stands in for a host file the agent should not reach
        self.script.write_text("# host script\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_regular_file_is_copied(self):
        (self.outputs / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        copy = copy_output(self.outputs, "calc.py", self.runs)
        self.assertEqual(copy, self.runs / "calc.py")
        self.assertEqual(copy.read_text(), "def add(a, b):\n    return a + b\n")

    def test_symlink_out_of_outputs_is_refused(self):
        (self.outputs / "calc.py").symlink_to("../after_bedrock.py")
        with self.assertRaisesRegex(ValueError, "symlink"):
            copy_output(self.outputs, "calc.py", self.runs)

    def test_symlink_inside_outputs_is_refused(self):
        (self.outputs / "real.py").write_text("x = 1\n")
        (self.outputs / "calc.py").symlink_to("real.py")
        with self.assertRaisesRegex(ValueError, "symlink"):
            copy_output(self.outputs, "calc.py", self.runs)

    def test_name_that_leaves_outputs_is_refused(self):
        with self.assertRaisesRegex(ValueError, "not a file directly in"):
            copy_output(self.outputs, "../after_bedrock.py", self.runs)

    def test_fifo_is_refused_without_hanging(self):
        os.mkfifo(self.outputs / "calc.py")
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            copy_output(self.outputs, "calc.py", self.runs)

    def test_directory_is_refused(self):
        (self.outputs / "calc.py").mkdir()
        with self.assertRaises(ValueError):
            copy_output(self.outputs, "calc.py", self.runs)

    def test_missing_file(self):
        with self.assertRaisesRegex(ValueError, "wrote no such file"):
            copy_output(self.outputs, "calc.py", self.runs)

    def test_save_never_follows_a_symlink(self):
        # The attack in the review: events.json -> the host script. save() must not write through it.
        (self.runs / "events.json").symlink_to(self.script)
        with self.assertRaises(OSError):
            save(self.runs, "events.json", "[]")
        self.assertEqual(self.script.read_text(), "# host script\n")

    def test_save_never_overwrites(self):
        save(self.runs, "usage.json", "{}")
        with self.assertRaises(FileExistsError):
            save(self.runs, "usage.json", "{}")


def load_turn_helpers():
    """stream_until_end_turn, events_until and wait_for_idle_status from after_bedrock.py, for a fake client."""
    tree = ast.parse((HERE / "after_bedrock.py").read_text())
    wanted = [n for n in tree.body if isinstance(n, ast.FunctionDef)
              and n.name in ("stream_until_end_turn", "events_until", "wait_for_idle_status")]
    namespace = {"time": time, "queue": queue, "threading": threading, "TURN_TIMEOUT": 60,
                 "print": lambda *a, **k: None}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), "after_bedrock.py", "exec"), namespace)
    return namespace


class FakeStream:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self.events)


class QuietStream(FakeStream):
    """A live stream that carries only keepalives: its read blocks and never yields an event."""
    def __iter__(self):
        threading.Event().wait()
        yield


def fake_client(events, sent, stream=FakeStream):
    sessions = NS(retrieve=lambda session_id: NS(status="idle"),
                  events=NS(stream=lambda session_id: stream(events),
                            send=lambda session_id, events: sent.append(events)))
    return NS(beta=NS(sessions=sessions))


def idle(reason, details=None):
    return NS(type="session.status_idle", stop_reason=NS(type=reason), stop_details=details)


class TurnOutcomes(unittest.TestCase):
    def run_turn(self, events, stream=FakeStream, turn_timeout=60):
        ns, sent = load_turn_helpers(), []
        client = fake_client(events, sent, stream)
        ns["once"], ns["TURN_TIMEOUT"] = client, turn_timeout
        ns["stream_until_end_turn"](client, "sesn_test", events=[{"type": "user.message"}])
        self.assertEqual(len(sent), 1)

    def fails(self, events, message, **options):
        with self.assertRaises(SystemExit) as e:
            self.run_turn(events, **options)
        self.assertIn(message, str(e.exception.code))

    def test_end_turn_succeeds(self):
        self.run_turn([NS(type="agent.tool_use", name="bash"), idle("end_turn")])

    def test_refusal_fails(self):
        self.fails([idle("end_turn", NS(type="refusal", category="cyber"))], "refusal (cyber)")

    def test_retries_exhausted_fails(self):
        error = NS(type="session.error", error=NS(type="model_request_failed_error", message="x",
                                                  retry_status=NS(type="exhausted")))
        self.fails([error, idle("retries_exhausted")], "retries_exhausted")

    def test_requires_action_fails(self):
        self.fails([idle("requires_action")], "requires_action")

    def test_terminated_fails(self):
        self.fails([NS(type="session.status_terminated")], "terminated")

    def test_terminal_error_fails(self):
        error = NS(type="session.error", error=NS(type="unknown_error", message="x", retry_status=NS(type="terminal")))
        self.fails([error], "terminal")

    def test_retrying_error_then_end_turn_succeeds(self):
        error = NS(type="session.error", error=NS(type="model_overloaded_error", message="x",
                                                  retry_status=NS(type="retrying")))
        self.run_turn([error, idle("end_turn")])

    def test_stream_closes_before_idle_fails(self):
        self.fails([NS(type="agent.tool_use", name="bash")], "closed before the turn ended")

    def test_quiet_stream_fails_at_the_deadline(self):
        started = time.monotonic()
        self.fails([], "did not end within 0.5 s", stream=QuietStream, turn_timeout=0.5)
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
