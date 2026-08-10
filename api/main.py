"""
FastAPI service - the cloud deployment surface for the TalentFlow graph.

Endpoints
---------
GET  /healthz                     liveness probe (used by Docker + Cloud Run)
GET  /readyz                      readiness: checkpoint DB reachable
POST /onboarding                  start a run; returns when the graph pauses at HITL
GET  /onboarding/{thread_id}      inspect the persisted state of a thread
GET  /approvals                   list threads currently awaiting a human
POST /onboarding/{id}/decision    submit the human decision and resume the graph
GET  /tools                       publish the tool manifest (MCP-style)
GET  /metrics                     Prometheus exposition format

Because state lives in the checkpointer and not in process memory, any replica
can serve any request for any thread - which is what makes horizontal scaling
and rolling redeploys safe.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from talentflow import __version__                                      # noqa: E402
from talentflow.config import settings                                  # noqa: E402
from talentflow.graph import (                                          # noqa: E402
    HITL_NODE, compile_app, get_checkpointer, pending_approval,
    start_run, submit_approval, thread_config,
)
from talentflow.observability import (                                  # noqa: E402
    CONTENT_TYPE_LATEST, langsmith_status, log_event, metrics_payload,
)
from talentflow.state import new_state                                  # noqa: E402
from talentflow.tools import tool_specs                                 # noqa: E402

app = FastAPI(
    title="TalentFlow - HR Onboarding Orchestration",
    version=__version__,
    description="Multi-agent onboarding pipeline with guardrails, checkpointing and HITL approval.",
)

_graph = compile_app(get_checkpointer())
_threads: List[str] = []   # in-process index; the durable record is the checkpoint DB


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------
class Candidate(BaseModel):
    full_name: str
    role: str
    department: str
    email: str = ""
    phone: str = ""
    manager: str = ""
    start_date: str = ""
    employee_ref: str = ""


class OnboardingRequest(BaseModel):
    candidate: Candidate
    resume: str = Field(..., description="Raw candidate-supplied text. Treated as untrusted.")


class Decision(BaseModel):
    decision: str = Field(..., pattern="^(approved|rejected|changes_requested)$")
    approver: str
    notes: str = ""


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.get("/healthz")
def healthz() -> Dict[str, Any]:
    return {"status": "ok", "version": __version__,
            "llm_provider": settings.llm_provider,
            "langsmith": langsmith_status()}


@app.get("/readyz")
def readyz() -> Dict[str, Any]:
    try:
        _graph.get_state(thread_config("__probe__"))
        return {"status": "ready", "checkpointer": str(settings.checkpoint_db)}
    except Exception as exc:  # pragma: no cover
        raise HTTPException(503, f"checkpointer unavailable: {exc!r}")


@app.get("/tools")
def tools() -> Dict[str, Any]:
    return {"tools": tool_specs()}


@app.post("/onboarding", status_code=202)
def create_onboarding(payload: OnboardingRequest) -> Dict[str, Any]:
    request_id = f"REQ-{uuid.uuid4().hex[:8].upper()}"
    state = new_state(request_id, payload.candidate.model_dump(), payload.resume)
    result = start_run(_graph, state)
    _threads.append(request_id)

    log_event("api.onboarding_started", request_id=request_id, status=result.get("status"))
    return {
        "thread_id": request_id,
        "status": result.get("status"),
        "awaiting_approval": pending_approval(_graph, request_id),
        "security_verdict": result.get("security_verdict", {}),
        "review": result.get("review", {}),
        "plan_revision": result.get("plan_revision"),
    }


@app.get("/onboarding/{thread_id}")
def get_onboarding(thread_id: str) -> Dict[str, Any]:
    snapshot = _graph.get_state(thread_config(thread_id))
    if not snapshot.values:
        raise HTTPException(404, f"unknown thread '{thread_id}'")
    values = snapshot.values
    return {
        "thread_id": thread_id,
        "status": values.get("status"),
        "next_node": list(snapshot.next or ()),
        "awaiting_approval": HITL_NODE in (snapshot.next or ()),
        "plan_revision": values.get("plan_revision"),
        "review": values.get("review"),
        "training_plan": values.get("training_plan"),
        "approval": values.get("approval"),
        "provisioning": values.get("provisioning"),
        "documents": list((values.get("documents") or {}).keys()),
    }


@app.get("/approvals")
def list_approvals() -> Dict[str, Any]:
    waiting = []
    for thread_id in _threads:
        try:
            if pending_approval(_graph, thread_id):
                snapshot = _graph.get_state(thread_config(thread_id))
                waiting.append({
                    "thread_id": thread_id,
                    "candidate": snapshot.values.get("candidate", {}).get("full_name"),
                    "role": snapshot.values.get("candidate", {}).get("role"),
                    "review_score": (snapshot.values.get("review") or {}).get("score"),
                })
        except Exception:  # pragma: no cover
            continue
    return {"count": len(waiting), "awaiting_approval": waiting}


@app.post("/onboarding/{thread_id}/decision")
def decide(thread_id: str, decision: Decision) -> Dict[str, Any]:
    try:
        result = submit_approval(_graph, thread_id, decision.decision,
                                 decision.approver, decision.notes)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))

    return {
        "thread_id": thread_id,
        "status": result.get("status"),
        "approval": result.get("approval"),
        "provisioning": result.get("provisioning"),
        "documents": list((result.get("documents") or {}).keys()),
    }


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=metrics_payload(), media_type=CONTENT_TYPE_LATEST)
