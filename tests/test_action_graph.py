"""Tests for build_action_graph/start_action — the propose -> approval ->
execute graph a caller (an external reasoning layer, standing in for a
future voice/LiveKit component) drives directly, with no fetch/reason
step and no reasoner/Anthropic dependency. Same non-negotiable rule as
build_graph (tests/test_agent_graph.py): a proposed write must not
execute until a human decision arrives via resume_process.
"""

from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver

from apm_connectors.graph import ActionInProgress, build_action_graph, resume_process, start_action
from apm_connectors.state.store import StateStore
from apm_connectors.tools.calendar_tool import CalendarTool
from apm_connectors.tools.gmail_tool import GmailTool
from tests.test_calendar_tool import FakeCalendarClient
from tests.test_gmail_tool import BrokenGmailClient, FakeGmailClient


def _build(tmp_path: Path):
    store = StateStore(tmp_path / "state.json")
    gmail_client = FakeGmailClient([])
    gmail_tool = GmailTool(store, gmail_client)
    calendar_client = FakeCalendarClient([])
    calendar_tool = CalendarTool(store, calendar_client)

    tools = {"gmail": gmail_tool, "google_calendar": calendar_tool}
    graph = build_action_graph(tools, store, checkpointer=MemorySaver())
    return graph, store, gmail_client, calendar_client


def test_start_action_always_pauses_for_approval(tmp_path: Path) -> None:
    graph, store, gmail_client, _ = _build(tmp_path)

    outcome = start_action(
        graph,
        "order-1",
        tool="gmail",
        method="send_email",
        description="Send a follow-up email",
        payload={"to": "customer@realcorp.io", "subject": "Update", "body": "Your order is delayed."},
    )

    assert outcome.final_result is None
    assert outcome.pending_action is not None
    assert outcome.pending_action["tool"] == "gmail"
    assert outcome.pending_action["method"] == "send_email"

    # Nothing has actually happened yet.
    assert gmail_client.sent == []
    assert len(store.list_pending_actions("order-1")) == 1


def test_approval_executes_the_action(tmp_path: Path) -> None:
    graph, store, gmail_client, _ = _build(tmp_path)
    start_action(
        graph,
        "order-1",
        tool="gmail",
        method="send_email",
        description="Send a follow-up email",
        payload={"to": "customer@realcorp.io", "subject": "Update", "body": "Your order is delayed."},
    )

    outcome = resume_process(graph, "order-1", approved=True)

    assert outcome.pending_action is None
    assert outcome.final_result is not None
    assert outcome.final_result["executed"] is True
    assert len(gmail_client.sent) == 1
    assert gmail_client.sent[0]["to"] == "customer@realcorp.io"
    assert store.list_pending_actions("order-1") == []


def test_rejection_does_not_execute(tmp_path: Path) -> None:
    graph, store, gmail_client, _ = _build(tmp_path)
    start_action(
        graph,
        "order-1",
        tool="gmail",
        method="send_email",
        description="Send a follow-up email",
        payload={"to": "customer@realcorp.io", "subject": "Update", "body": "Your order is delayed."},
    )

    outcome = resume_process(graph, "order-1", approved=False)

    assert outcome.final_result == {"executed": False, "reason": "rejected"}
    assert gmail_client.sent == []
    assert store.list_pending_actions("order-1") == []


def test_proposed_by_and_decided_by_flow_through_to_the_state_store(tmp_path: Path) -> None:
    """proposed_by/decided_by (None when the API's auth is off) travel
    from start_action/resume_process through GraphState into the state
    store's pending-action record and audit events -- see
    api/dependencies.require_caller for where they'd come from for real.
    """
    graph, store, gmail_client, _ = _build(tmp_path)

    outcome = start_action(
        graph,
        "order-3",
        tool="gmail",
        method="send_email",
        description="Send a follow-up email",
        payload={"to": "customer@realcorp.io", "subject": "Update", "body": "Your order is delayed."},
        proposed_by="orchestrator-service",
    )
    assert outcome.pending_action["proposed_by"] == "orchestrator-service"
    assert store.list_pending_actions("order-3")[0]["proposed_by"] == "orchestrator-service"

    resume_process(graph, "order-3", approved=True, decided_by="alice")

    events = store.list_events("order-3")
    proposed_event = next(e for e in events if e["event_type"] == "action_proposed")
    executed_event = next(e for e in events if e["event_type"] == "action_approved")
    assert proposed_event["caller"] == "orchestrator-service"
    assert executed_event["caller"] == "alice"
    assert len(gmail_client.sent) == 1


def test_calendar_action_via_the_same_graph(tmp_path: Path) -> None:
    """A second tool through the same graph instance, to confirm nothing
    about propose/approval/execute is Gmail-specific.
    """
    graph, store, _, calendar_client = _build(tmp_path)
    start_action(
        graph,
        "order-2",
        tool="google_calendar",
        method="create_event",
        description="Create a renewal reminder",
        payload={"title": "Renewal call", "start": "2026-09-10T15:00:00Z", "end": "2026-09-10T15:30:00Z"},
    )

    outcome = resume_process(graph, "order-2", approved=True)

    assert outcome.final_result["executed"] is True
    assert len(calendar_client.inserted) == 1


def test_execute_failure_is_logged_and_recorded_as_a_failed_outcome(tmp_path: Path) -> None:
    """A real write failure inside execute_node (a live Salesforce/Jira-
    style network error or 5xx, simulated here via BrokenGmailClient)
    leaves an "action_failed" audit row and finishes the graph with a
    "failed" outcome and status -- not an exception that leaves no
    status behind, which a poller reads as "still waiting" forever.
    """
    store = StateStore(tmp_path / "state.json")
    tools = {"gmail": GmailTool(store, BrokenGmailClient())}
    graph = build_action_graph(tools, store, checkpointer=MemorySaver())

    start_action(
        graph,
        "order-4",
        tool="gmail",
        method="send_email",
        description="Send a follow-up email",
        payload={"to": "customer@realcorp.io", "subject": "Update", "body": "Your order is delayed."},
    )

    outcome = resume_process(graph, "order-4", approved=True)

    assert outcome.final_result["executed"] is False
    assert outcome.final_result["reason"] == "failed"
    assert "simulated API failure" in outcome.final_result["error"]
    status = store.get_status("order-4")
    assert status["stage"] == "failed"
    assert status["result"]["reason"] == "failed"
    events = store.list_events("order-4")
    failed_event = next(e for e in events if e["event_type"] == "action_failed")
    assert "simulated API failure" in failed_event["summary"]
    assert graph.get_state({"configurable": {"thread_id": "order-4"}}).next == ()


class FlakyGmailClient:
    """Fails the first send, succeeds after that."""

    def __init__(self) -> None:
        self.attempts = 0
        self.sent: list[dict] = []

    def send_message(self, to: str, subject: str, body: str) -> dict:
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("simulated outage")
        self.sent.append({"to": to, "subject": subject, "body": body})
        return {"id": f"sent-{len(self.sent)}"}


def test_a_later_decision_on_a_failed_write_never_sends_it(tmp_path: Path) -> None:
    """Regression: when execute_node used to re-raise, the thread stayed
    checkpointed just before execute with the approval still in state,
    so a second decision call -- even approved=False -- ran the write
    again and sent the email."""
    store = StateStore(tmp_path / "state.json")
    gmail_client = FlakyGmailClient()
    graph = build_action_graph({"gmail": GmailTool(store, gmail_client)}, store, checkpointer=MemorySaver())
    start_action(
        graph,
        "order-6",
        tool="gmail",
        method="send_email",
        description="Send a follow-up email",
        payload={"to": "customer@realcorp.io", "subject": "Update", "body": "Hi."},
    )

    first = resume_process(graph, "order-6", approved=True)
    assert first.final_result["reason"] == "failed"

    second = resume_process(graph, "order-6", approved=False)
    assert gmail_client.attempts == 1
    assert gmail_client.sent == []
    assert second.final_result["reason"] == "failed"


def test_reusing_a_process_id_clears_the_previous_writes_status(tmp_path: Path) -> None:
    """Regression: a caller that reuses one process_id for a case's
    writes in turn (as docs/api-contract.md suggests) saw the previous
    write's executed=true in GET /processes/{id}/status while the next
    write was still waiting, so a poller resumed it as approved."""
    graph, store, gmail_client, calendar_client = _build(tmp_path)

    start_action(
        graph,
        "case-1",
        tool="google_calendar",
        method="create_event",
        description="Renewal call",
        payload={"title": "Renewal call", "start": "2027-01-04T10:00:00+00:00", "end": "2027-01-04T10:30:00+00:00"},
    )
    resume_process(graph, "case-1", approved=True)
    assert store.get_status("case-1")["result"]["executed"] is True

    outcome = start_action(
        graph,
        "case-1",
        tool="gmail",
        method="send_email",
        description="Renewal notice",
        payload={"to": "customer@realcorp.io", "subject": "Renewal", "body": "See you on the call."},
    )

    assert outcome.pending_action is not None
    assert store.get_status("case-1") is None
    assert gmail_client.sent == []

    resume_process(graph, "case-1", approved=True)
    assert store.get_status("case-1")["result"]["description"].startswith("Send email")
    assert len(gmail_client.sent) == 1
    assert len(calendar_client.inserted) == 1


def test_proposing_under_a_process_id_with_a_waiting_write_is_refused(tmp_path: Path) -> None:
    """A second proposal under a process_id whose first write is still
    waiting would move the paused thread on to the second write, so a
    decision meant for the first would apply to the second."""
    graph, store, gmail_client, _ = _build(tmp_path)
    payload = {"to": "customer@realcorp.io", "subject": "Update", "body": "Hi."}
    start_action(graph, "case-2", tool="gmail", method="send_email", description="first", payload=payload)

    with pytest.raises(ActionInProgress):
        start_action(graph, "case-2", tool="gmail", method="send_email", description="second", payload=payload)

    resume_process(graph, "case-2", approved=True)
    assert [p for p in store.list_events("case-2") if p["event_type"] == "action_proposed"][0]["summary"] == "first"
    assert len(gmail_client.sent) == 1
