"""
Shared graph state for the TalentFlow HR onboarding system.

Course vocabulary
-----------------
This module defines the **state**: a single shared object that every **node**
in the **state graph** reads from and writes to. It is NOT passed around as
function arguments between agents - LangGraph merges each node's partial
return value into this object.

Two channels use reducers so that nodes *append* instead of *overwrite*:
  * ``scratchpad`` - the ReAct Thought/Action/Observation trace
  * ``events``     - structured observability events
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Dict, List, TypedDict


class OnboardingState(TypedDict, total=False):
    """The shared state object flowing through the onboarding graph."""

    # ---- Request identity -------------------------------------------------
    request_id: str
    thread_id: str
    candidate: Dict[str, Any]      # raw HR record (contains PII before masking)
    raw_resume: str                # untrusted free text supplied by the candidate

    # ---- Intake Guard Agent (security) -----------------------------------
    sanitized_resume: str          # PII-masked + injection-neutralised text
    pii_findings: List[Dict[str, Any]]
    security_verdict: Dict[str, Any]   # {blocked, risk_score, reasons[]}

    # ---- Profiler Agent ---------------------------------------------------
    profile: Dict[str, Any]        # skills, seniority, department, skill_gaps

    # ---- Training Planner Agent (ReAct) -----------------------------------
    scratchpad: Annotated[List[Dict[str, Any]], operator.add]
    training_plan: Dict[str, Any]
    plan_revision: int

    # ---- Compliance Reviewer Agent (Reflexion) ---------------------------
    review: Dict[str, Any]         # {score, passed, critique}
    replan_count: int

    # ---- Human-in-the-loop ------------------------------------------------
    approval: Dict[str, Any]       # {status, approver, notes, decided_at}

    # ---- Document + IT Provisioning Agents --------------------------------
    documents: Dict[str, str]
    provisioning: Dict[str, Any]
    provision_attempts: int

    # ---- Observability / audit -------------------------------------------
    events: Annotated[List[Dict[str, Any]], operator.add]
    status: str                    # RUNNING | BLOCKED_SECURITY | AWAITING_APPROVAL |
                                   # REJECTED | COMPLETED | FAILED


def new_state(request_id: str, candidate: Dict[str, Any], raw_resume: str) -> OnboardingState:
    """Build a fresh, fully-initialised state object."""
    return OnboardingState(
        request_id=request_id,
        thread_id=request_id,
        candidate=candidate,
        raw_resume=raw_resume,
        sanitized_resume="",
        pii_findings=[],
        security_verdict={},
        profile={},
        scratchpad=[],
        training_plan={},
        plan_revision=0,
        review={},
        replan_count=0,
        approval={"status": "pending"},
        documents={},
        provisioning={},
        provision_attempts=0,
        events=[],
        status="RUNNING",
    )
