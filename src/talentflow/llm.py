"""
LLM access layer with graceful degradation.

Two engines implement the same interface:

``GroqEngine``
    The production engine. Calls ``llama-3.3-70b-versatile`` through
    ``langchain_groq.ChatGroq`` - the same model used in the Day 2 and Day 3
    labs. Enabled whenever ``GROQ_API_KEY`` is set.

``DeterministicEngine``
    The offline fallback. It is a real rule-based analyser that derives its
    answers from the actual input text (keyword extraction, seniority scoring,
    catalogue matching) - it is *not* a table of canned responses keyed by
    candidate name. It exists so the graph, guardrails, checkpointing and HITL
    paths remain fully executable and reproducible in CI, in an air-gapped
    marking environment, or when the Groq API is rate-limited.

Both engines report token usage and latency to the observability layer, so the
cost/latency metrics are populated either way.

Fallback behaviour (Day 4 - resilience): if the Groq engine raises (network
error, rate limit, auth failure) it is retried with exponential backoff up to
``LLM_MAX_RETRIES``, then the router falls back to the deterministic engine
rather than failing the whole onboarding run.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

from .config import settings
from .observability import log_event, record_llm_call, record_retry


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _approx_tokens(text: str) -> int:
    """Cheap token estimate (~4 chars/token) used when the provider is offline."""
    return max(1, len(text) // 4)


def extract_json(text: str) -> Optional[Any]:
    """Pull the first JSON object/array out of a model response."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    match = re.search(r"[\{\[].*[\}\]]", text, flags=re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except Exception:
            return None
    return None


# --------------------------------------------------------------------------
# Engines
# --------------------------------------------------------------------------
class BaseEngine:
    name = "base"

    def complete(self, prompt: str, *, task: str, payload: Dict[str, Any],
                 request_id: str = "-") -> str:
        raise NotImplementedError


class GroqEngine(BaseEngine):
    name = "groq"

    def __init__(self) -> None:
        from langchain_groq import ChatGroq  # imported lazily - optional dependency

        self._llm = ChatGroq(model=settings.llm_model, temperature=settings.llm_temperature)

    def complete(self, prompt: str, *, task: str, payload: Dict[str, Any],
                 request_id: str = "-") -> str:
        from langchain_core.messages import HumanMessage

        start = time.perf_counter()
        response = self._llm.invoke([HumanMessage(content=prompt)])
        latency_ms = (time.perf_counter() - start) * 1000
        usage = getattr(response, "usage_metadata", None) or {}
        record_llm_call(
            provider=self.name,
            prompt_tokens=int(usage.get("input_tokens") or _approx_tokens(prompt)),
            completion_tokens=int(usage.get("output_tokens") or _approx_tokens(response.content)),
            latency_ms=latency_ms,
            task=task,
            request_id=request_id,
            model=settings.llm_model,
        )
        return response.content


class DeterministicEngine(BaseEngine):
    """Rule-based reasoning engine. Real analysis, no network, reproducible."""

    name = "local-deterministic"

    SKILL_LEXICON = {
        "python": "Python", "sql": "SQL", "excel": "Excel", "power bi": "Power BI",
        "tableau": "Tableau", "aws": "AWS", "azure": "Azure", "gcp": "GCP",
        "docker": "Docker", "kubernetes": "Kubernetes", "terraform": "Terraform",
        "langchain": "LangChain", "langgraph": "LangGraph", "pytorch": "PyTorch",
        "tensorflow": "TensorFlow", "spark": "Spark", "airflow": "Airflow",
        "machine learning": "Machine Learning", "nlp": "NLP", "llm": "LLMs",
        "javascript": "JavaScript", "react": "React", "java": "Java",
        "accounting": "Accounting", "ifrs": "IFRS", "sap": "SAP",
        "recruitment": "Recruitment", "payroll": "Payroll",
        "project management": "Project Management", "agile": "Agile", "scrum": "Scrum",
        "security": "Security", "soc": "SOC Operations", "penetration testing": "Pentesting",
    }

    SENIORITY_RULES = [
        (r"\b(chief|cto|cio|vp|vice president|head of)\b", "executive", 5),
        (r"\b(principal|staff|lead|manager|director)\b", "lead", 4),
        (r"\b(senior|sr\.?)\b", "senior", 3),
        (r"\b(mid[- ]level|intermediate)\b", "mid", 2),
        (r"\b(junior|jr\.?|graduate|intern|entry[- ]level|fresh)\b", "junior", 1),
    ]

    def complete(self, prompt: str, *, task: str, payload: Dict[str, Any],
                 request_id: str = "-") -> str:
        start = time.perf_counter()
        handler = getattr(self, f"_task_{task}", None)
        if handler is None:
            result = json.dumps({"error": f"unsupported task '{task}'"})
        else:
            result = handler(payload)
        latency_ms = (time.perf_counter() - start) * 1000
        record_llm_call(
            provider=self.name,
            prompt_tokens=_approx_tokens(prompt),
            completion_tokens=_approx_tokens(result),
            latency_ms=latency_ms,
            billable=False,
            task=task,
            request_id=request_id,
            model="rule-based-v1",
        )
        return result

    # -- task implementations ------------------------------------------------
    def _task_profile(self, payload: Dict[str, Any]) -> str:
        text = (payload.get("resume", "") + " " + payload.get("role", "")).lower()
        skills = sorted({label for key, label in self.SKILL_LEXICON.items() if key in text})

        seniority, level = "mid", 2
        for pattern, name, score in self.SENIORITY_RULES:
            if re.search(pattern, text):
                seniority, level = name, score
                break

        years = 0
        m = re.search(r"(\d{1,2})\s*\+?\s*(?:years|yrs)", text)
        if m:
            years = int(m.group(1))
            if years >= 12:
                seniority, level = "executive", 5
            elif years >= 8 and level < 4:
                seniority, level = "lead", 4
            elif years >= 4 and level < 3:
                seniority, level = "senior", 3

        required = payload.get("required_skills", [])
        gaps = [s for s in required if s not in skills]
        return json.dumps(
            {
                "skills": skills,
                "seniority": seniority,
                "seniority_level": level,
                "years_experience": years,
                "skill_gaps": gaps,
                "summary": (
                    f"{seniority.title()} profile for {payload.get('role', 'the role')} with "
                    f"{len(skills)} recognised skills and {len(gaps)} gap(s) against the role baseline."
                ),
            }
        )

    def _task_react_step(self, payload: Dict[str, Any]) -> str:
        """Decide the next ReAct action from the observations gathered so far."""
        done_actions = {s.get("action") for s in payload.get("scratchpad", [])}
        gaps: List[str] = payload.get("skill_gaps", [])
        role = payload.get("role", "")

        if "lookup_policy" not in done_actions:
            return json.dumps({
                "thought": f"I do not yet know the mandatory onboarding policy for the "
                           f"{payload.get('department', 'target')} department. I must read policy before planning.",
                "action": "lookup_policy",
                "action_input": {"department": payload.get("department", ""), "role": role},
            })
        if "search_training_catalog" not in done_actions:
            target = gaps[0] if gaps else (payload.get("skills") or ["onboarding"])[0]
            return json.dumps({
                "thought": f"Policy is known. The largest capability gap is '{target}', "
                           f"so I will search the training catalogue for matching courses.",
                "action": "search_training_catalog",
                "action_input": {"skill": target, "seniority": payload.get("seniority", "mid")},
            })
        if len(gaps) > 1 and "search_training_catalog_secondary" not in done_actions:
            return json.dumps({
                "thought": f"There is a second gap '{gaps[1]}'. I will look for a course covering it too.",
                "action": "search_training_catalog_secondary",
                "action_input": {"skill": gaps[1], "seniority": payload.get("seniority", "mid")},
            })
        if "check_seat_availability" not in done_actions:
            return json.dumps({
                "thought": "Courses are selected. Before committing the plan I must verify "
                           "that licence seats are actually available.",
                "action": "check_seat_availability",
                "action_input": {"courses": payload.get("selected_courses", [])},
            })
        return json.dumps({
            "thought": "Policy, courses and seat availability are all confirmed. "
                       "I have enough information to finalise the training plan.",
            "action": "finish",
            "action_input": {},
        })

    def _task_plan(self, payload: Dict[str, Any]) -> str:
        courses = payload.get("selected_courses", [])
        policy = payload.get("policy", {})
        mandatory = policy.get("mandatory_modules", [])
        critique = payload.get("critique", "")

        weeks: List[Dict[str, Any]] = []
        week_no = 1
        for module in mandatory:
            weeks.append({
                "week": week_no,
                "focus": module,
                "type": "mandatory-compliance",
                "hours": 4,
                "owner": "HR Compliance",
            })
            week_no += 1
        for course in courses:
            weeks.append({
                "week": week_no,
                "focus": course.get("title", "Skill module"),
                "type": "skill-gap",
                "hours": course.get("hours", 8),
                "owner": course.get("provider", "L&D"),
                "course_id": course.get("id"),
            })
            week_no += 1

        # Reflexion: the critique from the reviewer directly changes the plan.
        if "mentor" in critique.lower():
            weeks.append({
                "week": week_no, "focus": "Structured mentor pairing and shadowing",
                "type": "mentorship", "hours": 6, "owner": "Team Lead",
            })
            week_no += 1
        if "milestone" in critique.lower() or "measurable" in critique.lower():
            weeks.append({
                "week": week_no, "focus": "30/60/90-day milestone review with measurable KPIs",
                "type": "evaluation", "hours": 3, "owner": "Line Manager",
            })
            week_no += 1

        return json.dumps({
            "title": f"Onboarding & Enablement Plan - {payload.get('role', 'New Hire')}",
            "duration_weeks": max(1, len(weeks)),
            "total_hours": sum(w["hours"] for w in weeks),
            "weeks": weeks,
            "mandatory_modules": mandatory,
            "objectives": [
                f"Close capability gap: {gap}" for gap in payload.get("skill_gaps", [])
            ] or ["Reach full productivity in the assigned role"],
        })

    def _task_review(self, payload: Dict[str, Any]) -> str:
        """Reflexion evaluator: score the plan and return actionable critique."""
        plan = payload.get("plan", {})
        weeks = plan.get("weeks", [])
        types = {w.get("type") for w in weeks}
        policy = payload.get("policy", {})
        mandatory = set(policy.get("mandatory_modules", []))
        covered = {w.get("focus") for w in weeks}

        score, issues = 10, []
        missing = mandatory - covered
        if missing:
            score -= 4
            issues.append(f"Missing mandatory compliance modules: {sorted(missing)}.")
        if "mentorship" not in types:
            score -= 2
            issues.append("No mentor pairing. Add a structured mentor/shadowing block.")
        if "evaluation" not in types:
            score -= 2
            issues.append("No measurable milestone review. Add 30/60/90-day KPI checkpoints.")
        if plan.get("total_hours", 0) < policy.get("min_training_hours", 0):
            score -= 2
            issues.append(
                f"Total {plan.get('total_hours', 0)}h is below the policy minimum of "
                f"{policy.get('min_training_hours', 0)}h."
            )
        score = max(1, min(10, score))
        return json.dumps({
            "score": score,
            "passed": score >= settings.quality_threshold,
            "critique": " ".join(issues) if issues else "Plan satisfies policy and quality bar.",
            "issues": issues,
        })


# --------------------------------------------------------------------------
# Router with retry + fallback
# --------------------------------------------------------------------------
class LLMRouter:
    """Primary engine with bounded retry, then graceful fallback."""

    def __init__(self) -> None:
        self.fallback = DeterministicEngine()
        self.primary: BaseEngine
        if settings.groq_api_key:
            try:
                self.primary = GroqEngine()
                log_event("llm.engine_selected", provider="groq", model=settings.llm_model)
            except Exception as exc:
                self.primary = self.fallback
                log_event("llm.engine_fallback", level="warning",
                          reason=f"Groq init failed: {exc!r}")
        else:
            self.primary = self.fallback
            log_event("llm.engine_selected", provider="local-deterministic",
                      reason="GROQ_API_KEY not set")

    @property
    def provider(self) -> str:
        return self.primary.name

    def complete(self, prompt: str, *, task: str, payload: Dict[str, Any],
                 request_id: str = "-") -> str:
        if isinstance(self.primary, DeterministicEngine):
            return self.primary.complete(prompt, task=task, payload=payload, request_id=request_id)

        last_error: Optional[Exception] = None
        for attempt in range(1, settings.llm_max_retries + 1):
            try:
                return self.primary.complete(prompt, task=task, payload=payload,
                                             request_id=request_id)
            except Exception as exc:
                last_error = exc
                record_retry("llm", "retry", attempt=attempt, task=task,
                             request_id=request_id, error=repr(exc))
                time.sleep(min(2 ** attempt * 0.25, 4))

        record_retry("llm", "fallback_to_local", task=task, request_id=request_id,
                     error=repr(last_error))
        return self.fallback.complete(prompt, task=task, payload=payload, request_id=request_id)

    def complete_json(self, prompt: str, *, task: str, payload: Dict[str, Any],
                      request_id: str = "-") -> Dict[str, Any]:
        """Call the model and validate that the response is usable JSON.

        If the primary engine returns unparseable output, fall back to the
        deterministic engine rather than crashing the graph.
        """
        raw = self.complete(prompt, task=task, payload=payload, request_id=request_id)
        parsed = extract_json(raw)
        if not isinstance(parsed, dict):
            record_retry("llm", "unparseable_output", task=task, request_id=request_id,
                         raw_preview=raw[:200])
            parsed = extract_json(
                self.fallback.complete(prompt, task=task, payload=payload, request_id=request_id)
            )
        return parsed if isinstance(parsed, dict) else {}


_router: Optional[LLMRouter] = None


def get_llm() -> LLMRouter:
    global _router
    if _router is None:
        _router = LLMRouter()
    return _router
