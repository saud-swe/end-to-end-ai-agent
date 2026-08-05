"""
Tool layer - the "hands" of the agents.

Every tool here does real work: it reads a real policy file, queries a real
SQLite catalogue, or writes a row to the simulated downstream IT system. None
of them returns a hardcoded answer.

The registry mirrors an MCP / OpenAI function-calling tool interface: each tool
publishes a name, a description and a JSON-Schema for its arguments, and is
dispatched by name through :func:`call_tool`. Agents choose the tool name; they
never import the Python function directly. Every dispatch is timed and counted
by the observability layer.
"""

from __future__ import annotations

import json
import random
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List

from .config import settings
from .observability import log_event, record_retry, track_tool

# --------------------------------------------------------------------------
# Simulated downstream IT system (stands in for Workday / Active Directory)
# --------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_profiles (
    id            TEXT PRIMARY KEY,
    employee_ref  TEXT NOT NULL,
    role          TEXT,
    department    TEXT,
    access_json   TEXT,
    status        TEXT,
    created_at    TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id           TEXT PRIMARY KEY,
    channel      TEXT,
    recipient    TEXT,
    subject      TEXT,
    body         TEXT,
    sent_at      TEXT
);
CREATE TABLE IF NOT EXISTS enrollments (
    id           TEXT PRIMARY KEY,
    employee_ref TEXT,
    course_id    TEXT,
    week         INTEGER,
    created_at   TEXT
);
"""


def _connect() -> sqlite3.Connection:
    settings.it_system_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.it_system_db, check_same_thread=False)
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _load_json(filename: str) -> Any:
    path = settings.data_dir / filename
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


# --------------------------------------------------------------------------
# Tool implementations
# --------------------------------------------------------------------------
def lookup_policy(department: str = "", role: str = "") -> Dict[str, Any]:
    """Read the corporate HR onboarding policy for a department."""
    policies = _load_json("hr_policies.json")
    key = (department or "").strip().lower()
    policy = policies.get(key) or policies["default"]
    return {
        "department": department or "default",
        "role": role,
        **policy,
    }


def search_training_catalog(skill: str = "", seniority: str = "mid", limit: int = 3) -> Dict[str, Any]:
    """Search the L&D catalogue for courses that close a given skill gap."""
    catalog: List[Dict[str, Any]] = _load_json("training_catalog.json")
    needle = (skill or "").strip().lower()

    def score(course: Dict[str, Any]) -> int:
        text = f"{course['title']} {' '.join(course['skills'])} {course.get('description', '')}".lower()
        s = 0
        if needle and needle in text:
            s += 10
        s += sum(2 for token in needle.split() if token and token in text)
        if course.get("level") == seniority:
            s += 3
        return s

    ranked = sorted(catalog, key=score, reverse=True)
    results = [c for c in ranked if score(c) > 0][:limit] or ranked[:1]
    return {"query": skill, "seniority": seniority, "count": len(results), "results": results}


def check_seat_availability(courses: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
    """Verify licence seats exist for the selected courses."""
    catalog = {c["id"]: c for c in _load_json("training_catalog.json")}
    report = []
    for course in courses or []:
        cid = course.get("id")
        record = catalog.get(cid, {})
        seats = int(record.get("seats_available", 0))
        report.append({"course_id": cid, "title": record.get("title", cid),
                       "seats_available": seats, "available": seats > 0})
    return {"all_available": all(r["available"] for r in report) if report else True,
            "detail": report}


def create_workspace_profile(employee_ref: str = "", role: str = "", department: str = "",
                             access: List[str] | None = None, attempt: int = 1) -> Dict[str, Any]:
    """Provision a workspace profile in the downstream IT system.

    Deliberately flaky on the first attempt when
    ``SIMULATE_PROVISIONING_FAILURE=true`` so that the retry/fallback path in
    the graph is demonstrably exercised rather than merely described.
    """
    if settings.simulate_provisioning_failure and attempt == 1:
        raise ConnectionError("IT directory service unreachable (simulated 503 from identity provider)")

    conn = _connect()
    profile_id = f"WS-{uuid.uuid4().hex[:8].upper()}"
    conn.execute(
        "INSERT INTO workspace_profiles (id, employee_ref, role, department, access_json, status, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (profile_id, employee_ref, role, department, json.dumps(access or []),
         "PROVISIONED", datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    return {"profile_id": profile_id, "status": "PROVISIONED", "access": access or [],
            "attempt": attempt}


def send_notification(channel: str = "email", recipient: str = "", subject: str = "",
                      body: str = "") -> Dict[str, Any]:
    """Queue an outbound notification in the simulated messaging outbox."""
    conn = _connect()
    message_id = f"MSG-{uuid.uuid4().hex[:8].upper()}"
    conn.execute(
        "INSERT INTO outbox (id, channel, recipient, subject, body, sent_at) VALUES (?,?,?,?,?,?)",
        (message_id, channel, recipient, subject, body, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    return {"message_id": message_id, "channel": channel, "recipient": recipient,
            "status": "QUEUED", "bytes": len(body)}


def register_training_enrollment(employee_ref: str = "",
                                 plan_weeks: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
    """Enrol the new hire onto every course in the approved plan."""
    conn = _connect()
    created = []
    for week in plan_weeks or []:
        course_id = week.get("course_id") or f"INT-{week.get('week', 0)}"
        row_id = f"ENR-{uuid.uuid4().hex[:8].upper()}"
        conn.execute(
            "INSERT INTO enrollments (id, employee_ref, course_id, week, created_at) VALUES (?,?,?,?,?)",
            (row_id, employee_ref, course_id, week.get("week", 0),
             datetime.now(timezone.utc).isoformat()),
        )
        created.append({"enrollment_id": row_id, "course_id": course_id})
    conn.commit()
    conn.close()
    return {"enrolled": len(created), "records": created}


# --------------------------------------------------------------------------
# MCP-style registry
# --------------------------------------------------------------------------
TOOL_REGISTRY: Dict[str, Dict[str, Any]] = {
    "lookup_policy": {
        "fn": lookup_policy,
        "description": "Read the corporate HR onboarding policy for a department and role.",
        "input_schema": {
            "type": "object",
            "properties": {"department": {"type": "string"}, "role": {"type": "string"}},
            "required": ["department"],
        },
    },
    "search_training_catalog": {
        "fn": search_training_catalog,
        "description": "Search the learning catalogue for courses that close a skill gap.",
        "input_schema": {
            "type": "object",
            "properties": {"skill": {"type": "string"}, "seniority": {"type": "string"},
                           "limit": {"type": "integer"}},
            "required": ["skill"],
        },
    },
    "check_seat_availability": {
        "fn": check_seat_availability,
        "description": "Check licence seat availability for a list of selected courses.",
        "input_schema": {
            "type": "object",
            "properties": {"courses": {"type": "array", "items": {"type": "object"}}},
            "required": ["courses"],
        },
    },
    "create_workspace_profile": {
        "fn": create_workspace_profile,
        "description": "Create an IT workspace profile (accounts, mailbox, group access).",
        "input_schema": {
            "type": "object",
            "properties": {"employee_ref": {"type": "string"}, "role": {"type": "string"},
                           "department": {"type": "string"},
                           "access": {"type": "array", "items": {"type": "string"}},
                           "attempt": {"type": "integer"}},
            "required": ["employee_ref", "role"],
        },
    },
    "send_notification": {
        "fn": send_notification,
        "description": "Queue an outbound email/Slack notification.",
        "input_schema": {
            "type": "object",
            "properties": {"channel": {"type": "string"}, "recipient": {"type": "string"},
                           "subject": {"type": "string"}, "body": {"type": "string"}},
            "required": ["recipient", "subject", "body"],
        },
    },
    "register_training_enrollment": {
        "fn": register_training_enrollment,
        "description": "Enrol an employee on every course in an approved training plan.",
        "input_schema": {
            "type": "object",
            "properties": {"employee_ref": {"type": "string"},
                           "plan_weeks": {"type": "array", "items": {"type": "object"}}},
            "required": ["employee_ref"],
        },
    },
}


def tool_specs() -> List[Dict[str, Any]]:
    """Publish the tool manifest (the shape an MCP server or LLM tool spec expects)."""
    return [
        {"name": name, "description": spec["description"], "input_schema": spec["input_schema"]}
        for name, spec in TOOL_REGISTRY.items()
    ]


def call_tool(name: str, arguments: Dict[str, Any], *, request_id: str = "-") -> Dict[str, Any]:
    """Dispatch a tool by name. Unknown tools are rejected, not guessed at."""
    if name not in TOOL_REGISTRY:
        log_event("tool.unknown", level="error", tool=name, request_id=request_id)
        return {"error": f"unknown tool '{name}'", "available": sorted(TOOL_REGISTRY)}

    fn: Callable[..., Dict[str, Any]] = TOOL_REGISTRY[name]["fn"]
    preview = {k: (str(v)[:80]) for k, v in (arguments or {}).items()}
    with track_tool(name, request_id, preview):
        return fn(**(arguments or {}))
