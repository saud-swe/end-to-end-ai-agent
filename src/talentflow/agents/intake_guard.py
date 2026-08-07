"""Intake Guard Agent - the security perimeter of the onboarding pipeline."""

from __future__ import annotations

from typing import Any, Dict

from ..guardrails import injection_guard, pii_guard
from ..observability import log_event
from .base import BaseAgent


class IntakeGuardAgent(BaseAgent):
    """Responsibility: nothing untrusted reaches the reasoning agents unchecked.

    Order matters. Injection scanning runs on the *raw* text (masking first
    would hide payloads inside masked spans), then PII masking runs on the
    neutralised text so that whatever continues downstream is both
    instruction-safe and privacy-safe.
    """

    name = "IntakeGuardAgent"
    role = "Security & Data Protection"
    allowed_tools = ()  # this agent must not touch downstream systems

    def run(self, state) -> Dict[str, Any]:
        request_id = state["request_id"]
        raw = state.get("raw_resume", "")

        verdict = injection_guard.scan(raw, request_id=request_id, source="candidate_resume")

        if verdict.blocked:
            msg = self.message(
                to="HRCoordinator",
                intent="SECURITY_BLOCK",
                payload={"risk_score": verdict.risk_score, "rules": [m["rule_id"] for m in verdict.matches]},
                request_id=request_id,
            )
            return {
                "security_verdict": {
                    "blocked": True,
                    "risk_score": verdict.risk_score,
                    "reasons": verdict.reasons,
                    "matches": verdict.matches,
                },
                "sanitized_resume": "",
                "status": "BLOCKED_SECURITY",
                "events": [msg],
            }

        masked, findings, _reverse = pii_guard.mask(verdict.neutralised_text, request_id=request_id)

        msg = self.message(
            to="ProfilerAgent",
            intent="SANITISED_RESUME",
            payload={"pii_masked": len(findings), "injection_risk_score": verdict.risk_score},
            request_id=request_id,
        )
        return {
            "security_verdict": {
                "blocked": False,
                "risk_score": verdict.risk_score,
                "reasons": verdict.reasons,
                "matches": verdict.matches,
            },
            "sanitized_resume": masked,
            "pii_findings": findings,
            "events": [msg],
        }
