"""Document Agent - renders HR artefacts from Jinja2 templates and validates them."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Dict

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from ..config import settings
from ..guardrails import output_guard
from ..observability import log_event
from .base import BaseAgent

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"


class DocumentAgent(BaseAgent):
    """Responsibility: produce the paperwork, then prove it is safe to release.

    Every rendered document passes through ``OutputPolicyGuard`` before it is
    written to disk or queued for sending. A document that fails validation is
    quarantined, not shipped.
    """

    name = "DocumentAgent"
    role = "HR Document Generation"
    allowed_tools = ("send_notification",)

    def __init__(self, llm=None) -> None:
        super().__init__(llm)
        self.env = Environment(
            loader=FileSystemLoader(str(TEMPLATE_DIR)),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def run(self, state) -> Dict[str, Any]:
        request_id = state["request_id"]
        candidate = state.get("candidate", {})
        plan = state.get("training_plan", {})
        approval = state.get("approval", {})
        policy = (state.get("profile", {}) or {}).get("policy", {})

        context = {
            "candidate": candidate,
            "plan": plan,
            "policy": policy,
            "approval": approval,
            "profile": state.get("profile", {}),
            "today": date.today().isoformat(),
            "request_id": request_id,
        }

        documents: Dict[str, str] = {}
        quarantined: Dict[str, Any] = {}
        settings.artifact_dir.mkdir(parents=True, exist_ok=True)

        specs = [
            ("training_plan", "training_plan.md.j2", False),
            ("it_ticket", "it_ticket.md.j2", False),
            # The offer letter legitimately contains the employee's own contact
            # details, so PII is permitted here - but the schema and banned
            # instruction checks still apply.
            ("contract_notification", "contract_notification.md.j2", True),
        ]

        for doc_name, template_name, allow_pii in specs:
            rendered = self.env.get_template(template_name).render(**context)
            verdict = output_guard.validate(doc_name, rendered, request_id=request_id,
                                            allow_pii=allow_pii)
            if verdict.allowed:
                documents[doc_name] = rendered
                out_path = settings.artifact_dir / f"{request_id}_{doc_name}.md"
                out_path.write_text(rendered, encoding="utf-8")
                log_event("document.released", document=doc_name, request_id=request_id,
                          path=str(out_path), chars=len(rendered))
            else:
                quarantined[doc_name] = verdict.violations
                documents[doc_name] = verdict.sanitised
                log_event("document.quarantined", level="warning", document=doc_name,
                          request_id=request_id, violations=verdict.violations)

        notify = self.use_tool(
            "send_notification",
            {
                "channel": "email",
                "recipient": candidate.get("email", "unknown@example.com"),
                "subject": f"Welcome to {candidate.get('department', 'the team')} - your onboarding plan",
                "body": documents.get("contract_notification", ""),
            },
            request_id,
        )

        msg = self.message(
            to="ITProvisioningAgent",
            intent="DOCUMENTS_READY",
            payload={"documents": list(documents), "quarantined": list(quarantined),
                     "notification": notify.get("message_id")},
            request_id=request_id,
        )
        return {"documents": documents, "events": [msg]}
