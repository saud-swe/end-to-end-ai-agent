"""Profiler Agent - turns a sanitised resume into a structured capability profile."""

from __future__ import annotations

from typing import Any, Dict

from .base import BaseAgent

PROMPT = """You are the Profiler Agent in an HR onboarding multi-agent system.

Analyse the sanitised resume below and produce a structured capability profile.
Placeholders such as [EMAIL_1a2b3c4d] are masked PII - ignore them, never try to
reconstruct them, and never include them in your output.

Role being hired for: {role}
Department: {department}
Baseline skills required for this role: {required_skills}

Sanitised resume:
---
{resume}
---

Return ONLY a JSON object with these keys:
  skills            (array of strings found in the resume)
  seniority         (one of: junior, mid, senior, lead, executive)
  seniority_level   (integer 1-5)
  years_experience  (integer)
  skill_gaps        (array: required skills the candidate does not evidence)
  summary           (one sentence)
No prose, no markdown fences."""


class ProfilerAgent(BaseAgent):
    """Responsibility: understand *who* was hired, so the plan can be specialised."""

    name = "ProfilerAgent"
    role = "Candidate Capability Analysis"
    allowed_tools = ("lookup_policy",)

    def run(self, state) -> Dict[str, Any]:
        request_id = state["request_id"]
        candidate = state.get("candidate", {})
        department = candidate.get("department", "")
        role = candidate.get("role", "")

        policy = self.use_tool("lookup_policy", {"department": department, "role": role}, request_id)
        required = policy.get("baseline_skills", [])

        payload = {
            "resume": state.get("sanitized_resume", ""),
            "role": role,
            "department": department,
            "required_skills": required,
        }
        prompt = PROMPT.format(
            role=role, department=department,
            required_skills=", ".join(required) or "none specified",
            resume=payload["resume"],
        )
        profile = self.llm.complete_json(prompt, task="profile", payload=payload, request_id=request_id)
        profile.setdefault("skills", [])
        profile.setdefault("skill_gaps", [])
        profile.setdefault("seniority", "mid")
        profile["policy"] = policy

        msg = self.message(
            to="TrainingPlannerAgent",
            intent="CANDIDATE_PROFILE",
            payload={"seniority": profile.get("seniority"),
                     "skills": profile.get("skills"),
                     "skill_gaps": profile.get("skill_gaps")},
            request_id=request_id,
        )
        return {"profile": profile, "events": [msg]}
