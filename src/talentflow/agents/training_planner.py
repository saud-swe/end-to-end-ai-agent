"""
Training Planner Agent - explicit **ReAct** reasoning pattern.

ReAct = Thought -> Action -> Observation, repeated until the agent decides it
has enough information to answer. Here that loop is real:

    Thought:      "I don't know the department's mandatory modules yet."
    Action:       lookup_policy(department="Data & AI")
    Observation:  {"mandatory_modules": [...], "min_training_hours": 20, ...}
    Thought:      "Now I need courses for the biggest skill gap."
    Action:       search_training_catalog(skill="LangGraph")
    Observation:  {...}
    ...
    Action:       finish   -> the agent synthesises the plan

The whole trace is written into ``state['scratchpad']`` - this is the agent's
**short-term memory**: each iteration reads every prior observation, so the
agent's next decision is conditioned on what it has already learned rather
than being a fixed sequence of calls.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from ..config import settings
from ..observability import log_event
from .base import BaseAgent

REACT_PROMPT = """You are the Training Planner Agent using the ReAct pattern
(Thought -> Action -> Observation).

Goal: design an onboarding and enablement plan for a newly hired employee.

Candidate profile:
  role:        {role}
  department:  {department}
  seniority:   {seniority}
  skills:      {skills}
  skill gaps:  {skill_gaps}

Tools you may call:
{tool_manifest}

Scratchpad so far (your previous Thought/Action/Observation steps):
{scratchpad}

Decide the single next step. Return ONLY JSON:
  {{"thought": "...", "action": "<tool name or 'finish'>", "action_input": {{...}}}}"""

PLAN_PROMPT = """You are the Training Planner Agent. Using ONLY the observations
you gathered, produce the final onboarding plan.

Role: {role}
Skill gaps: {skill_gaps}
Policy: {policy}
Selected courses: {courses}
Reviewer critique from the previous revision (empty on the first attempt):
{critique}

Return ONLY JSON with keys: title, duration_weeks, total_hours, weeks
(array of {{week, focus, type, hours, owner, course_id?}}), mandatory_modules,
objectives. Every mandatory module in the policy must appear as its own week."""


class TrainingPlannerAgent(BaseAgent):
    """Responsibility: build the personalised plan. Reasoning pattern: ReAct."""

    name = "TrainingPlannerAgent"
    role = "Learning Plan Design (ReAct)"
    allowed_tools = ("lookup_policy", "search_training_catalog", "check_seat_availability")

    # Map the planner's semantic action names onto registry tool names.
    ACTION_TO_TOOL = {
        "lookup_policy": "lookup_policy",
        "search_training_catalog": "search_training_catalog",
        "search_training_catalog_secondary": "search_training_catalog",
        "check_seat_availability": "check_seat_availability",
    }

    def _manifest(self) -> List[Dict[str, Any]]:
        """The subset of the tool registry this agent is authorised to call."""
        from ..tools import tool_specs

        return [spec for spec in tool_specs() if spec["name"] in self.allowed_tools]

    def run(self, state) -> Dict[str, Any]:
        request_id = state["request_id"]
        profile = state.get("profile", {})
        candidate = state.get("candidate", {})
        critique = (state.get("review") or {}).get("critique", "")
        revision = int(state.get("plan_revision", 0)) + 1

        scratch: List[Dict[str, Any]] = []
        policy: Dict[str, Any] = profile.get("policy", {})
        selected: List[Dict[str, Any]] = []

        base_payload = {
            "role": candidate.get("role", ""),
            "department": candidate.get("department", ""),
            "seniority": profile.get("seniority", "mid"),
            "skills": profile.get("skills", []),
            "skill_gaps": profile.get("skill_gaps", []),
        }

        # ---------------- ReAct loop ----------------
        for step in range(1, settings.max_react_steps + 1):
            payload = {**base_payload, "scratchpad": scratch, "selected_courses": selected}
            prompt = REACT_PROMPT.format(
                tool_manifest=json.dumps(self._manifest(), indent=2, default=str),
                scratchpad=json.dumps(scratch, indent=2, default=str) or "(empty)",
                **base_payload,
            )
            decision = self.llm.complete_json(prompt, task="react_step", payload=payload,
                                              request_id=request_id)
            thought = decision.get("thought", "")
            action = decision.get("action", "finish")
            action_input = decision.get("action_input", {}) or {}

            if action == "finish" or not action:
                scratch.append({"step": step, "thought": thought, "action": "finish",
                                "observation": "Sufficient information gathered."})
                log_event("react.finish", agent=self.name, request_id=request_id,
                          steps=step, revision=revision)
                break

            tool_name = self.ACTION_TO_TOOL.get(action)
            if tool_name is None:
                observation = {"error": f"unsupported action '{action}'"}
            else:
                observation = self.use_tool(tool_name, action_input, request_id)

            # -- fold the observation back into working memory --------------
            if action == "lookup_policy" and "mandatory_modules" in observation:
                policy = observation
            if action.startswith("search_training_catalog"):
                for course in observation.get("results", [])[:1]:
                    if course not in selected:
                        selected.append(course)
            if action == "check_seat_availability" and not observation.get("all_available", True):
                unavailable = {d["course_id"] for d in observation.get("detail", []) if not d["available"]}
                selected = [c for c in selected if c.get("id") not in unavailable]

            scratch.append({
                "step": step,
                "thought": thought,
                "action": action,
                "action_input": action_input,
                "observation": observation,
            })
            log_event("react.step", agent=self.name, request_id=request_id, step=step,
                      action=action, revision=revision)

        # ---------------- Synthesise the plan ----------------
        plan_payload = {
            "role": candidate.get("role", ""),
            "skill_gaps": profile.get("skill_gaps", []),
            "policy": policy,
            "selected_courses": selected,
            "critique": critique,
        }
        plan_prompt = PLAN_PROMPT.format(
            role=candidate.get("role", ""),
            skill_gaps=", ".join(profile.get("skill_gaps", [])) or "none",
            policy=json.dumps(policy, default=str),
            courses=json.dumps(selected, default=str),
            critique=critique or "(none - first attempt)",
        )
        plan = self.llm.complete_json(plan_prompt, task="plan", payload=plan_payload,
                                      request_id=request_id)
        plan["revision"] = revision
        plan["react_steps"] = len(scratch)

        msg = self.message(
            to="ComplianceReviewerAgent",
            intent="PLAN_FOR_REVIEW",
            payload={"revision": revision, "weeks": len(plan.get("weeks", [])),
                     "total_hours": plan.get("total_hours")},
            request_id=request_id,
        )
        return {
            "training_plan": plan,
            "plan_revision": revision,
            "scratchpad": [{"revision": revision, **s} for s in scratch],
            "events": [msg],
        }
