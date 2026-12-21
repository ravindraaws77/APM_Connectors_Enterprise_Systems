"""A small LangGraph process (propose -> human-approval interrupt ->
execute -> persist) that gates every write this package's connectors
make, and the audit trail alongside it. This is *not* a reasoning
engine or an orchestrator/supervisor — it accepts a tool/method/payload
a caller has already decided on and does exactly two things: (1) makes
that write physically impossible to execute without an explicit human
decision, and (2) records the read/proposed/approved/rejected/executed/
failed trail for it. Reasoning, intent parsing, and routing between
multiple specialized agents are a separate layer's job, deployed
separately, calling this package's API (see docs/api-contract.md).

Usage (see scripts/api_smoke_test.py / tests/test_action_graph.py):

    graph = build_action_graph(tools, state_store, checkpointer)
    result = start_action(graph, process_id, tool="gmail", method="send_email",
                           description="...", payload={...})
    if result.pending_action:
        ...show it to a human, get a decision...
        result = resume_process(graph, process_id, approved=True)
    print(result.final_result)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from apm_connectors.state.store import StateStore
from apm_connectors.tools.base import BaseTool


class GraphState(TypedDict, total=False):
    process_id: str
    category: str
    proposed_action: dict[str, Any] | None
    proposed_by: str | None
    pending_action_id: str | None
    decision: bool | None
    decided_by: str | None
    result: dict[str, Any] | None


@dataclass(frozen=True)
class RunOutcome:
    """What start_action/resume_process hand back to the caller: either
    the graph is paused waiting for a human decision (pending_action
    set), or it has finished (final_result set).
    """

    process_id: str
    summary: str | None
    pending_action: dict[str, Any] | None
    final_result: dict[str, Any] | None


class ActionInProgress(RuntimeError):
    """start_action was called for a process_id whose previous write is
    still waiting for a decision. Proposing another one would move the
    paused thread on to the new write, so a decision a human makes about
    the first would land on the second. The API answers 409."""


def _config(process_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": process_id}}


def _propose_node(state_store: StateStore):
    def propose_node(state: GraphState) -> dict[str, Any]:
        """Records the pending action exactly once. Deliberately kept
        separate from approval_node: this node runs to completion
        without ever calling interrupt(), so — unlike approval_node — it
        is never replayed, and add_pending_action never double-fires.
        """
        process_id = state["process_id"]
        proposed = state.get("proposed_action")
        if not proposed:
            return {"pending_action_id": None}

        # A caller may reuse one process_id for several writes in turn
        # (docs/api-contract.md suggests it, to group a business case's
        # audit trail). The status row still holds the previous write's
        # outcome; left there, `GET /processes/{id}/status` would report
        # this new, undecided write as already executed. Status is only
        # ever set once a write resolves, so clearing it here restores
        # "no status = still waiting" for the new one.
        state_store.clear_status(process_id)
        action_record = state_store.add_pending_action(
            process_id=process_id,
            tool=proposed["tool"],
            description=proposed["description"],
            payload=proposed,
            category=state.get("category", "other"),
            proposed_by=state.get("proposed_by"),
        )
        return {"pending_action_id": action_record["id"]}

    return propose_node


def _approval_node(state_store: StateStore):
    def approval_node(state: GraphState) -> dict[str, Any]:
        """The non-negotiable gate: execution physically cannot continue
        past interrupt() without a human decision arriving via
        Command(resume=...) — see resume_process below.

        On resume, LangGraph re-runs this node function from the top;
        interrupt() is the first (and only) side-effecting statement here
        so that replay is harmless — everything above it is a plain read
        of already-checkpointed state, and everything below it (recording
        the decision) executes exactly once, on the resume pass.
        """
        proposed = state.get("proposed_action")
        action_id = state.get("pending_action_id")
        if not proposed or not action_id:
            return {"decision": None}

        decision = interrupt(
            {
                "type": "approval_request",
                "action_id": action_id,
                "tool": proposed["tool"],
                "method": proposed["method"],
                "description": proposed["description"],
                "payload": proposed["payload"],
                "category": state.get("category", "other"),
                "proposed_by": state.get("proposed_by"),
            }
        )
        approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
        decided_by = decision.get("decided_by") if isinstance(decision, dict) else None
        state_store.resolve_pending_action(action_id, approved=approved, decided_by=decided_by)
        return {"decision": approved, "decided_by": decided_by}

    return approval_node


def _execute_node(tools: dict[str, BaseTool], state_store: StateStore):
    def execute_node(state: GraphState) -> dict[str, Any]:
        process_id = state["process_id"]
        proposed = state.get("proposed_action")
        decision = state.get("decision")

        if not proposed or not decision:
            outcome = {"executed": False, "reason": "no_action_proposed" if not proposed else "rejected"}
            state_store.set_status(process_id, stage="done", result=outcome)
            return {"result": outcome}

        tool = tools[proposed["tool"]]
        method = getattr(tool, proposed["method"])
        try:
            action_result = method(process_id, dry_run=False, **proposed["payload"])
        except Exception as exc:
            # Finish the graph with a "failed" outcome instead of
            # re-raising. A node that raises leaves the thread checkpointed
            # *before* execute, still holding the approved decision, so
            # any later Command(resume=...) on this id -- even a
            # rejection -- would run the write again. It also never set a
            # status, so a caller polling GET /processes/{id}/status saw
            # "still waiting" forever. The decision route turns this
            # outcome back into a 502 for whoever just decided.
            tool.record_failure(
                process_id,
                f"{proposed['description']} failed: {exc}",
                {"method": proposed["method"], "payload": proposed["payload"]},
            )
            outcome = {
                "executed": False,
                "reason": "failed",
                "description": proposed["description"],
                "error": str(exc),
            }
            state_store.set_status(process_id, stage="failed", result=outcome)
            return {"result": outcome}
        outcome = {
            "executed": action_result.executed,
            "description": action_result.description,
            "details": action_result.details,
        }
        state_store.set_status(process_id, stage="done", result=outcome)
        return {"result": outcome}

    return execute_node


def build_action_graph(tools: dict[str, BaseTool], state_store: StateStore, checkpointer: Any):
    """`tools` keys are tool names ("gmail", "google_calendar",
    "excel_file"); execute_node looks up whichever one a proposed action
    names. `checkpointer` is required explicitly (rather than defaulting
    to a particular saver here) so callers decide the persistence story
    -- see api/dependencies.py's get_action_graph for the Postgres-only
    checkpointer this package's own API server always uses.
    """
    graph = StateGraph(GraphState)
    graph.add_node("propose", _propose_node(state_store))
    graph.add_node("approval", _approval_node(state_store))
    graph.add_node("execute", _execute_node(tools, state_store))

    graph.set_entry_point("propose")
    graph.add_edge("propose", "approval")
    graph.add_edge("approval", "execute")
    graph.add_edge("execute", END)

    return graph.compile(checkpointer=checkpointer)


def start_action(
    graph: Any,
    process_id: str,
    tool: str,
    method: str,
    description: str,
    payload: dict[str, Any],
    category: str = "manual",
    proposed_by: str | None = None,
) -> RunOutcome:
    """Run the propose -> approval -> execute graph for a tool action a
    caller (a reasoning/orchestration layer, a script, a test) has
    already decided on. Always returns a paused RunOutcome
    (pending_action set) — the caller only calls this when it does want
    an action taken. Resume with resume_process(graph, process_id,
    approved=...), passing this same graph.

    `proposed_by` is the authenticated caller proposing this action
    (None when the API's auth is off, see api/dependencies.require_caller)
    — carried onto the pending action record and its audit event, and
    into the pending_action a human reviews, so they see who's asking.
    """
    if graph.get_state(_config(process_id)).next:
        raise ActionInProgress(
            f"process {process_id!r} already has a write waiting for a decision; "
            "decide it first, or propose this one under a different process_id"
        )
    proposed_action = {"tool": tool, "method": method, "description": description, "payload": payload}
    initial_state: GraphState = {
        "process_id": process_id,
        "proposed_action": proposed_action,
        "category": category,
        "proposed_by": proposed_by,
    }
    result = graph.invoke(initial_state, config=_config(process_id))
    return _to_outcome(process_id, result)


def resume_process(graph: Any, process_id: str, approved: bool, decided_by: str | None = None) -> RunOutcome:
    """Resume a paused graph with a human's Approve/Reject decision.
    `decided_by` is the authenticated human making that decision (None
    when auth is off) -- carried onto the resolved action record and its
    audit event.
    """
    result = graph.invoke(
        Command(resume={"approved": approved, "decided_by": decided_by}), config=_config(process_id)
    )
    return _to_outcome(process_id, result)


def _to_outcome(process_id: str, result: dict[str, Any]) -> RunOutcome:
    if "__interrupt__" in result:
        return RunOutcome(
            process_id=process_id,
            summary=result.get("summary"),
            pending_action=result["__interrupt__"][0].value,
            final_result=None,
        )
    return RunOutcome(
        process_id=process_id,
        summary=result.get("summary"),
        pending_action=None,
        final_result=result.get("result"),
    )
