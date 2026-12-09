"""Offline tests for budget.py's attach paths. Fake client, no AWS calls.

    python3 -m unittest test_budget -v
"""
import os
import unittest
from types import SimpleNamespace as NS
from unittest import mock

os.environ.setdefault("AWS_REGION", "us-east-1")
import budget  # noqa: E402

SONNET, HAIKU = "us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-haiku-5-5"


def span(i, tokens=100_000):
    """A model request that cost about $0.011 at Sonnet's cache-read price."""
    usage = NS(input_tokens=0, output_tokens=0, cache_read_input_tokens=tokens, cache_creation_input_tokens=0)
    return NS(id=f"evt_{i}", type="span.model_request_end", model_usage=usage)


def idle(i, reason="end_turn"):
    return NS(id=f"evt_{i}", type="session.status_idle", stop_reason=NS(type=reason), stop_details=None)


class Stream:
    def __init__(self, events):
        self.events = events

    def __iter__(self):
        return iter(self.events)

    def close(self):
        pass


class Fake:
    """Just enough of the SDK client: a session with a status sequence, its events, threads and sends."""

    def __init__(self, statuses, history, live=(), threads=(), multiagent=None):
        self.statuses, self.history, self.live, self.sent = list(statuses), list(history), list(live), []
        agent = NS(model=NS(id=SONNET), multiagent=multiagent)
        usage = NS(input_tokens=0, output_tokens=0, cache_read_input_tokens=0,
                   cache_creation=NS(ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=0))

        def retrieve(_id):
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return NS(id=_id, status=status, agent=agent, usage=usage)

        def list_events(_id, types=None, **k):
            events = self.history + (self.live if self.sent else [])
            return [e for e in events if not types or e.type in types]

        self.beta = NS(sessions=NS(
            retrieve=retrieve,
            events=NS(list=list_events, stream=lambda _id: Stream(self.live if self.sent else []),
                      send=lambda _id, events: self.sent.append(events[0]["type"])),
            threads=NS(list=lambda _id: list(threads))))


def attach(fake, message, cap=0.02, coordinator=False):
    guard = budget.Guard(SONNET, max_usd=cap)
    with mock.patch.object(budget, "client", fake), mock.patch.object(budget, "once", fake), \
            mock.patch.object(budget.time, "sleep"), mock.patch.object(budget, "say"):
        result = budget.follow("sesn_1", message, guard, coordinator=coordinator)
    return result, guard


class AttachWithMessage(unittest.TestCase):
    def test_running_turn_past_the_cap_is_interrupted_and_the_message_not_sent(self):
        # Finding 16: before, this returned "not sent" at once, left the turn running and exited 0.
        fake = Fake(["running", "running", "idle"], [span(1), span(2)])
        result, guard = attach(fake, "Continue.")
        self.assertEqual(fake.sent, ["user.interrupt"])
        self.assertEqual(result["stop_reason"], "interrupted at attach, now idle")
        self.assertTrue(result["message"].startswith("not sent"))
        self.assertEqual(budget.exit_code(result), 3)

    def test_an_interrupt_that_doesnt_stop_the_turn_is_a_failure(self):
        fake = Fake(["running"], [span(1), span(2)])
        result, _ = attach(fake, "Continue.")
        self.assertEqual(result["monitor_failed"], "the interrupted turn was still running after 90 s")
        self.assertEqual(budget.exit_code(result), 1)

    def test_idle_session_past_the_cap_gets_no_message(self):
        fake = Fake(["idle"], [span(1), span(2), idle(3)])
        result, _ = attach(fake, "Continue.")
        self.assertEqual(fake.sent, [])
        self.assertEqual(budget.exit_code(result), 3)

    def test_under_the_cap_the_message_is_sent_and_followed(self):
        fake = Fake(["idle"], [span(1), idle(2)], live=[span(3), idle(4)])
        result, guard = attach(fake, "Continue.", cap=1.0)
        self.assertEqual(fake.sent, ["user.message"])
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(guard.requests, 2)
        self.assertEqual(budget.exit_code(result), 0)


class Coordinator(unittest.TestCase):
    def test_a_coordinator_session_is_refused_with_nothing_sent(self):
        # Finding 17: the guard can't follow subagent threads live, so it doesn't pretend to cap them.
        fake = Fake(["idle"], [span(1)])
        result, _ = attach(fake, "Continue.", cap=1.0, coordinator=True)
        self.assertEqual(fake.sent, [])
        self.assertIn("coordinator", result["refused"])
        self.assertEqual(budget.exit_code(result), 2)

    def test_a_running_coordinator_past_the_cap_is_still_interrupted(self):
        fake = Fake(["running", "idle"], [span(1), span(2)])
        result, _ = attach(fake, None, coordinator=True)
        self.assertEqual(fake.sent, ["user.interrupt"])
        self.assertEqual(budget.exit_code(result), 0)

    def test_subagent_usage_is_priced_at_its_own_model(self):
        guard = budget.Guard(SONNET, max_usd=1.0)
        usage = NS(input_tokens=1000, output_tokens=1000, cache_read_input_tokens=0,
                   cache_creation=NS(ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=0))
        cost = guard.add_thread(HAIKU, usage)
        self.assertAlmostEqual(cost, (1000 * 0.11 + 1000 * 0.55) / 1e6)
        self.assertEqual(guard.total_tokens, 2000)


if __name__ == "__main__":
    unittest.main()
