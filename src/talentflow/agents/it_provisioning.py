"""
IT Provisioning Agent - executes the downstream side effects.

This agent owns the resilience story. ``create_workspace_profile`` fails on its
first attempt by design (simulated 503 from the identity provider) so the retry
path is genuinely exercised in every run, not merely documented. If every retry
is exhausted the agent degrades to a manual-ticket fallback instead of failing
the whole onboarding.
"""

from __future__ import annotations

import time
from typing import Any, Dict

from ..config import settings
from ..observability import log_event, record_retry
from .base import BaseAgent


class ITProvisioningAgent(BaseAgent):
    """Responsibility: create the workspace and enrol the hire, resiliently."""

    name = "ITProvisioningAgent"
    role = "Workspace Provisioning & Enrolment"
    allowed_tools = ("create_workspace_profile", "register_training_enrollment", "send_notification")

    def run(self, state) -> Dict[str, Any]:
        request_id = state["request_id"]
        candidate = state.get("candidate", {})
        profile = state.get("profile", {})
        policy = profile.get("policy", {})
        plan = state.get("training_plan", {})

        employee_ref = candidate.get("employee_ref") or f"EMP-{request_id[-6:]}"
        access = policy.get("default_access", ["email", "vpn", "hr-portal"])

        result: Dict[str, Any] = {}
        attempts = 0
        last_error = None

        for attempt in range(1, settings.max_provision_attempts + 1):
            attempts = attempt
            try:
                result = self.use_tool(
                    "create_workspace_profile",
                    {
                        "employee_ref": employee_ref,
                        "role": candidate.get("role", ""),
                        "department": candidate.get("department", ""),
                        "access": access,
                        "attempt": attempt,
                    },
                    request_id,
                )
                if "error" in result:
                    raise RuntimeError(result["error"])
                break
            except Exception as exc:
                last_error = exc
                record_retry("it_provisioning", "retry", request_id=request_id,
                             attempt=attempt, error=repr(exc))
                time.sleep(min(0.2 * (2 ** attempt), 1.0))
        else:
            # Fallback: never lose the hire because a downstream system is down.
            record_retry("it_provisioning", "degraded_fallback", request_id=request_id,
                         error=repr(last_error))
            ticket = self.use_tool(
                "send_notification",
                {
                    "channel": "servicedesk",
                    "recipient": "it-servicedesk@corp.example",
                    "subject": f"MANUAL PROVISIONING REQUIRED - {employee_ref}",
                    "body": f"Automated provisioning failed after {attempts} attempts: {last_error!r}",
                },
                request_id,
            )
            result = {"status": "DEGRADED_MANUAL_TICKET", "ticket": ticket.get("message_id")}

        enrollment = self.use_tool(
            "register_training_enrollment",
            {"employee_ref": employee_ref, "plan_weeks": plan.get("weeks", [])},
            request_id,
        )

        provisioning = {
            **result,
            "employee_ref": employee_ref,
            "attempts": attempts,
            "enrollments": enrollment.get("enrolled", 0),
        }
        log_event("provisioning.complete", request_id=request_id, **provisioning)

        msg = self.message(
            to="HRCoordinator",
            intent="PROVISIONING_COMPLETE",
            payload=provisioning,
            request_id=request_id,
        )
        return {"provisioning": provisioning, "provision_attempts": attempts, "events": [msg]}
