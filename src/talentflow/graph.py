"""
The state graph - HRCoordinator.

Topology
--------

                       ┌────────────────┐
                       │  intake_guard  │  (IntakeGuardAgent)
                       └───────┬────────┘
                     conditional edge: route_after_guard
                   blocked ────┴──── clean
                      │              │
              ┌───────▼──────┐  ┌────▼─────┐
              │ security_halt│  │ profiler │  (ProfilerAgent)
              └───────┬──────┘  └────┬─────┘
                      │              │
                     END        ┌────▼─────┐
                                │ planner  │  (TrainingPlannerAgent, ReAct)
                                └────┬─────┘
                                     │
                                ┌────▼─────┐
                                │ reviewer │  (ComplianceReviewerAgent, Reflexion)
                                └────┬─────┘
                       conditional edge: route_after_review
                 score < threshold and replans left ──► planner   (LOOP)
                 otherwise ──► hr_approval
                                     │
                          ┌──────────▼───────────┐
                          │     hr_approval      │  ◄── interrupt_before
                          │  (HUMAN-IN-THE-LOOP) │      graph PAUSES here
                          └──────────┬───────────┘
                     conditional edge: route_after_approval
                 approved ──► documents ──► provisioning ──► audit ──► END
                 rejected ──► audit ──► END
                 changes_requested ──► planner  (second loop back)

Loop termination
----------------
The reviewer loop is bounded by ``MAX_REPLANS``. Once the budget is spent the
router forces the run forward to the human instead of looping forever - the
loop terminates on a condition, exactly as required.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, Literal, Optional

from langgraph.graph import END, StateGraph

from .agents import (
    ComplianceReviewerAgent,
    DocumentAgent,
    IntakeGuardAgent,
    ITProvisioningAgent,
    ProfilerAgent,
    TrainingPlannerAgent,
)
from .config import settings
from .observability import (
    ACTIVE_THREADS,
    log_event,
    record_hitl,
    record_run,
    track_node,
)
from .state import OnboardingState

# Agents are instantiated once and reused across runs.
_intake = IntakeGuardAgent()
_profiler = ProfilerAgent()
_planner = TrainingPlannerAgent()
_reviewer = ComplianceReviewerAgent()
_documents = DocumentAgent()
_provisioner = ITProvisioningAgent()

HITL_NODE = "hr_approval"


# ==========================================================================
# Nodes
# ==========================================================================
def intake_guard_node(state: OnboardingState) -> Dict[str, Any]:
    with track_node("intake_guard", state["request_id"]):
        return _intake.run(state)


def security_halt_node(state: OnboardingState) -> Dict[str, Any]:
    """Terminal node for a blocked submission. Nothing downstream is touched."""
    with track_node("security_halt", state["request_id"]):
        verdict = state.get("security_verdict", {})
        event = record_run(
            "BLOCKED_SECURITY",
            request_id=state["request_id"],
            risk_score=verdict.get("risk_score"),
            reasons=verdict.get("reasons"),
        )
        return {"status": "BLOCKED_SECURITY", "events": [event]}


def profiler_node(state: OnboardingState) -> Dict[str, Any]:
    with track_node("profiler", state["request_id"]):
        return _profiler.run(state)


def planner_node(state: OnboardingState) -> Dict[str, Any]:
    with track_node("planner", state["request_id"]):
        return _planner.run(state)


def reviewer_node(state: OnboardingState) -> Dict[str, Any]:
    with track_node("reviewer", state["request_id"]):
        return _reviewer.run(state)


def hr_approval_node(state: OnboardingState) -> Dict[str, Any]:
    """Human-in-the-loop node.

    The graph is compiled with ``interrupt_before=[HITL_NODE]``, so execution
    stops *before* this function runs and the checkpointer persists the pending
    state. A human then writes their decision into the state via
    ``submit_approval()`` and the graph is resumed. This function therefore only
    ever executes with a real human decision already present.
    """
    with track_node("hr_approval", state["request_id"]):
        approval = state.get("approval", {}) or {}
        decision = approval.get("status", "pending")
        if decision == "pending":
            # Defensive: resumed without a decision -> treat as rejection.
            decision = "rejected"
            approval = {**approval, "status": decision,
                        "notes": "Resumed without an explicit human decision."}
        ACTIVE_THREADS.dec()
        event = record_hitl(
            decision,
            request_id=state["request_id"],
            approver=approval.get("approver", "unknown"),
            notes=approval.get("notes", ""),
            plan_revision=state.get("plan_revision"),
        )
        status = {"approved": "RUNNING", "rejected": "REJECTED",
                  "changes_requested": "RUNNING"}.get(decision, "REJECTED")
        return {"approval": approval, "status": status, "events": [event]}


def documents_node(state: OnboardingState) -> Dict[str, Any]:
    with track_node("documents", state["request_id"]):
        return _documents.run(state)


def provisioning_node(state: OnboardingState) -> Dict[str, Any]:
    with track_node("provisioning", state["request_id"]):
        return _provisioner.run(state)


def audit_node(state: OnboardingState) -> Dict[str, Any]:
    """Immutable audit summary - the last thing every non-blocked run does."""
    with track_node("audit", state["request_id"]):
        approval = state.get("approval", {}) or {}
        final = "COMPLETED" if approval.get("status") == "approved" else "REJECTED"
        event = record_run(
            final,
            request_id=state["request_id"],
            plan_revisions=state.get("plan_revision"),
            review_score=(state.get("review") or {}).get("score"),
            provisioning=(state.get("provisioning") or {}).get("status"),
            provision_attempts=state.get("provision_attempts"),
            documents=list((state.get("documents") or {}).keys()),
            approver=approval.get("approver"),
        )
        return {"status": final, "events": [event]}


# ==========================================================================
# Conditional edges (routing functions)
# ==========================================================================
def route_after_guard(state: OnboardingState) -> Literal["security_halt", "profiler"]:
    blocked = (state.get("security_verdict") or {}).get("blocked", False)
    log_event("route.after_guard", request_id=state["request_id"],
              decision="security_halt" if blocked else "profiler")
    return "security_halt" if blocked else "profiler"


def route_after_review(state: OnboardingState) -> Literal["planner", "hr_approval"]:
    """The Reflexion loop: send the plan back, but only within budget."""
    review = state.get("review") or {}
    passed = bool(review.get("passed"))
    replans = int(state.get("replan_count", 0))

    if not passed and replans < settings.max_replans:
        log_event("route.after_review", request_id=state["request_id"], decision="planner",
                  reason="quality below threshold", score=review.get("score"),
                  replan_count=replans + 1, budget=settings.max_replans)
        return "planner"

    reason = "quality accepted" if passed else "replan budget exhausted - escalating to human"
    log_event("route.after_review", request_id=state["request_id"], decision="hr_approval",
              reason=reason, score=review.get("score"), replan_count=replans)
    ACTIVE_THREADS.inc()
    return "hr_approval"


def increment_replan_node(state: OnboardingState) -> Dict[str, Any]:
    """Tiny bookkeeping node so the loop counter lives in real shared state."""
    return {"replan_count": int(state.get("replan_count", 0)) + 1}


def route_after_approval(state: OnboardingState) -> Literal["documents", "planner", "audit"]:
    decision = (state.get("approval") or {}).get("status", "rejected")
    target = {"approved": "documents", "changes_requested": "planner"}.get(decision, "audit")
    log_event("route.after_approval", request_id=state["request_id"],
              decision=target, human_decision=decision)
    return target


# ==========================================================================
# Graph construction
# ==========================================================================
def build_graph() -> StateGraph:
    graph = StateGraph(OnboardingState)

    graph.add_node("intake_guard", intake_guard_node)
    graph.add_node("security_halt", security_halt_node)
    graph.add_node("profiler", profiler_node)
    graph.add_node("planner", planner_node)
    graph.add_node("reviewer", reviewer_node)
    graph.add_node("replan_counter", increment_replan_node)
    graph.add_node(HITL_NODE, hr_approval_node)
    graph.add_node("documents", documents_node)
    graph.add_node("provisioning", provisioning_node)
    graph.add_node("audit", audit_node)

    graph.set_entry_point("intake_guard")

    # Conditional edge 1 - security gate
    graph.add_conditional_edges(
        "intake_guard", route_after_guard,
        {"security_halt": "security_halt", "profiler": "profiler"},
    )
    graph.add_edge("security_halt", END)

    graph.add_edge("profiler", "planner")
    graph.add_edge("planner", "reviewer")

    # Conditional edge 2 - the bounded Reflexion loop
    graph.add_conditional_edges(
        "reviewer", route_after_review,
        {"planner": "replan_counter", "hr_approval": HITL_NODE},
    )
    graph.add_edge("replan_counter", "planner")   # <-- the loop back-edge

    # Conditional edge 3 - human decision routing
    graph.add_conditional_edges(
        HITL_NODE, route_after_approval,
        {"documents": "documents", "planner": "planner", "audit": "audit"},
    )

    graph.add_edge("documents", "provisioning")
    graph.add_edge("provisioning", "audit")
    graph.add_edge("audit", END)
    return graph


def get_checkpointer(db_path: Optional[str] = None):
    """A persistent SqliteSaver. Survives process restarts by design."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    path = db_path or str(settings.checkpoint_db)
    settings.checkpoint_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    return SqliteSaver(conn)


def compile_app(checkpointer=None):
    """Compile the graph with persistence and the human-in-the-loop interrupt."""
    checkpointer = checkpointer or get_checkpointer()
    app = build_graph().compile(
        checkpointer=checkpointer,
        interrupt_before=[HITL_NODE],
    )
    log_event("graph.compiled", nodes=10, interrupt_before=[HITL_NODE],
              checkpointer=type(checkpointer).__name__)
    return app


# ==========================================================================
# Run helpers
# ==========================================================================
def thread_config(thread_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def start_run(app, state: OnboardingState) -> Dict[str, Any]:
    """Run until the graph either finishes or pauses at the HITL interrupt."""
    return app.invoke(state, thread_config(state["request_id"]))


def pending_approval(app, thread_id: str) -> bool:
    snapshot = app.get_state(thread_config(thread_id))
    return HITL_NODE in (snapshot.next or ())


def submit_approval(app, thread_id: str, decision: str, approver: str,
                    notes: str = "") -> Dict[str, Any]:
    """Write the human decision into the persisted state, then resume the graph."""
    from datetime import datetime, timezone

    config = thread_config(thread_id)
    snapshot = app.get_state(config)
    if HITL_NODE not in (snapshot.next or ()):
        raise RuntimeError(f"thread '{thread_id}' is not waiting at the approval node")

    app.update_state(config, {
        "approval": {
            "status": decision,
            "approver": approver,
            "notes": notes,
            "decided_at": datetime.now(timezone.utc).isoformat(),
        }
    })
    log_event("hitl.resume", request_id=thread_id, decision=decision, approver=approver)
    return app.invoke(None, config)   # resume from the checkpoint
