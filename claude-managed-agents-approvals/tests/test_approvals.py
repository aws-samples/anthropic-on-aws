"""Unit tests for the part of approvals.py that decides what is waiting. No AWS calls."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lightweight"))

import approvals  # noqa: E402


def idle(*event_ids, reason="requires_action"):
    return {"id": "sevt_idle", "type": "session.status_idle",
            "stop_reason": {"type": reason, "event_ids": list(event_ids)}}


def tool(event_id, permission="ask", kind="agent.tool_use"):
    return {"id": event_id, "type": kind, "name": "bash", "input": {"command": "df -h"},
            "evaluated_permission": permission}


def test_a_call_that_asks_is_pending():
    calls = approvals.pending_calls(idle("sevt_1"), [tool("sevt_1")])
    assert [c["id"] for c in calls] == ["sevt_1"]


def test_mcp_calls_count_too():
    calls = approvals.pending_calls(idle("sevt_1"), [tool("sevt_1", kind="agent.mcp_tool_use")])
    assert len(calls) == 1


def test_a_call_the_service_already_allowed_is_not_pending():
    # A coordinator session goes idle with requires_action while a called agent's allowed tool runs.
    assert approvals.pending_calls(idle("sevt_1"), [tool("sevt_1", permission="allow")]) == []


def test_an_answered_call_is_not_pending():
    events = [tool("sevt_1"), tool("sevt_2"),
              {"id": "sevt_3", "type": "user.tool_confirmation", "tool_use_id": "sevt_1", "result": "allow"}]
    assert [c["id"] for c in approvals.pending_calls(idle("sevt_1", "sevt_2"), events)] == ["sevt_2"]


def test_a_custom_tool_call_is_left_to_the_application():
    events = [{"id": "sevt_1", "type": "agent.custom_tool_use", "name": "approve_invoice", "input": {}}]
    assert approvals.pending_calls(idle("sevt_1"), events) == []


def test_a_finished_turn_has_nothing_pending():
    assert approvals.pending_calls(idle(reason="end_turn"), [tool("sevt_1")]) == []


def test_a_running_session_has_nothing_pending():
    running = {"id": "sevt_r", "type": "session.status_running"}
    assert approvals.pending_calls(running, [tool("sevt_1")]) == []
    assert approvals.pending_calls(None, []) == []


def test_last_status_takes_the_newest_status_event():
    newest_first = [{"type": "agent.message"}, {"type": "session.status_running", "id": "b"},
                    {"type": "session.status_idle", "id": "a"}]
    assert approvals.last_status(newest_first)["id"] == "b"
    assert approvals.last_status([{"type": "agent.message"}]) is None


def test_show_input_shortens_and_unwraps_a_command():
    assert approvals.show_input({"input": {"command": "df  -h\n/workspace"}}) == "df -h /workspace"
    assert approvals.show_input({"input": {"a": "x" * 400}}).endswith(" ...")
