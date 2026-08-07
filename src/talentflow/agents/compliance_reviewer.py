"""
Compliance Reviewer Agent - the **Reflexion** / self-critique pattern.

Day 1 taught Reflexion as Actor -> Evaluator -> Reflector -> Actor rewrites.
Day 3 split those roles across separate agents. That is exactly what happens
here: ``TrainingPlannerAgent`` is the Actor, this agent is the
Evaluator + Reflector, and the conditional edge in the graph sends the plan
back to the Actor for a rewrite when the score is below threshold.

Critically, the critique is *actionable*: the planner reads
``state['review']['critique']`` on the next pass and changes the plan because
of it, so the loop converges instead of spinning.
"""

from __future__ import annotations

import json
from typing import Any, Dict

from ..config import settings
from .base import BaseAgent

REVIEW_PROMPT = """You are the Compliance Reviewer Agent. Evaluate the proposed
onboarding plan against corporate HR policy and quality standards.

Corporate policy:
{policy}

Proposed plan:
{plan}

Check for: every mandatory compliance module present as its own week; a mentor
or shadowing block; measurable 30/60/90-day milestones; total hours at or above
the policy minimum.

Return ONLY JSON with keys: score (1-10 integer), passed (boolean),
critique (a single actionable paragraph), issues (array of strings)."""


class ComplianceReviewerAgent(BaseAgent):
    """Responsibility: refuse to let a non-compliant plan reach a human."""

    name = "ComplianceReviewerAgent"
    role = "Policy Compliance & Quality Evaluation (Reflexion)"
    allowed_tools = ("lookup_policy",)

    def run(self, state) -> Dict[str, Any]:
        request_id = state["request_id"]
        plan = state.get("training_plan", {})
        policy = (state.get("profile", {}) or {}).get("policy", {})

        payload = {"plan": plan, "policy": policy}
        prompt = REVIEW_PROMPT.format(
            policy=json.dumps(policy, indent=2, default=str),
            plan=json.dumps(plan, indent=2, default=str),
        )
        review = self.llm.complete_json(prompt, task="review", payload=payload, request_id=request_id)

        score = int(review.get("score", 0) or 0)
        review["score"] = score
        review["passed"] = bool(review.get("passed", score >= settings.quality_threshold))
        review["threshold"] = settings.quality_threshold

        msg = self.message(
            to="HRCoordinator",
            intent="PLAN_REVIEW_RESULT",
            payload={"score": score, "passed": review["passed"],
                     "revision": plan.get("revision"),
                     "issues": review.get("issues", [])},
            request_id=request_id,
        )
        return {"review": review, "events": [msg]}
