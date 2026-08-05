"""
Structured observability for the TalentFlow agent system.

This is deliberately NOT print statements. Every meaningful thing that happens
emits a structured JSON event to ``logs/agent_events.jsonl`` and updates a
Prometheus metric. The FastAPI service exposes ``/metrics`` in the standard
Prometheus text exposition format, so this plugs straight into a real
Prometheus/Grafana stack.

What is captured
----------------
* every node entry/exit with latency
* every tool call, its arguments (PII-masked), latency and success/failure
* every LLM call: latency, prompt/completion tokens, estimated USD cost
* every guardrail decision (blocked / allowed) with the rule that fired
* every retry, fallback and human-approval decision

Optional LangSmith tracing is enabled automatically when LANGCHAIN_API_KEY and
LANGCHAIN_TRACING_V2=true are present in the environment (see config.py).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

from .config import settings

# --------------------------------------------------------------------------
# Prometheus metrics (with a graceful in-process fallback)
# --------------------------------------------------------------------------
try:  # pragma: no cover - exercised implicitly
    from prometheus_client import Counter, Histogram, Gauge, generate_latest, CONTENT_TYPE_LATEST

    PROMETHEUS_AVAILABLE = True
except Exception:  # pragma: no cover
    PROMETHEUS_AVAILABLE = False
    CONTENT_TYPE_LATEST = "text/plain"

if PROMETHEUS_AVAILABLE:
    NODE_LATENCY = Histogram(
        "talentflow_node_latency_seconds",
        "Wall-clock latency of each graph node",
        ["node"],
        buckets=(0.005, 0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30),
    )
    TOOL_CALLS = Counter(
        "talentflow_tool_calls_total",
        "Tool invocations by tool name and outcome",
        ["tool", "outcome"],
    )
    TOOL_LATENCY = Histogram(
        "talentflow_tool_latency_seconds", "Tool call latency", ["tool"]
    )
    LLM_CALLS = Counter(
        "talentflow_llm_calls_total", "LLM invocations", ["provider", "outcome"]
    )
    LLM_TOKENS = Counter(
        "talentflow_llm_tokens_total", "Tokens consumed", ["provider", "kind"]
    )
    LLM_COST = Counter(
        "talentflow_llm_cost_usd_total", "Estimated LLM spend in USD", ["provider"]
    )
    GUARDRAIL_EVENTS = Counter(
        "talentflow_guardrail_events_total",
        "Guardrail decisions",
        ["guardrail", "decision", "rule"],
    )
    RETRIES = Counter(
        "talentflow_retries_total", "Retries and fallbacks fired", ["component", "kind"]
    )
    HITL_DECISIONS = Counter(
        "talentflow_hitl_decisions_total", "Human-in-the-loop outcomes", ["decision"]
    )
    RUNS = Counter("talentflow_runs_total", "Onboarding runs by final status", ["status"])
    ACTIVE_THREADS = Gauge(
        "talentflow_threads_awaiting_approval", "Graph threads paused at the HITL node"
    )
else:  # pragma: no cover - only when prometheus_client is missing

    class _Noop:
        def labels(self, *a, **k):
            return self

        def observe(self, *a, **k):
            pass

        def inc(self, *a, **k):
            pass

        def dec(self, *a, **k):
            pass

        def set(self, *a, **k):
            pass

    NODE_LATENCY = TOOL_CALLS = TOOL_LATENCY = LLM_CALLS = _Noop()
    LLM_TOKENS = LLM_COST = GUARDRAIL_EVENTS = RETRIES = _Noop()
    HITL_DECISIONS = RUNS = ACTIVE_THREADS = _Noop()

    def generate_latest():  # type: ignore
        return b"prometheus_client not installed\n"


# --------------------------------------------------------------------------
# Structured JSON logging
# --------------------------------------------------------------------------
class JsonFormatter(logging.Formatter):
    """Emit one JSON object per line - the format log shippers expect."""

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "context", None)
        if isinstance(extra, dict):
            payload.update(extra)
        return json.dumps(payload, ensure_ascii=False, default=str)


def _build_logger() -> logging.Logger:
    logger = logging.getLogger("talentflow")
    if logger.handlers:  # already configured
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False

    settings.log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(settings.log_dir / "agent_events.jsonl", encoding="utf-8")
    file_handler.setFormatter(JsonFormatter())
    logger.addHandler(file_handler)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S"))
    console.setLevel(logging.INFO if settings.console_logs else logging.CRITICAL)
    logger.addHandler(console)
    return logger


LOGGER = _build_logger()


def log_event(event: str, level: str = "info", **context: Any) -> Dict[str, Any]:
    """Emit a structured event and return it so nodes can append it to state."""
    record = {
        "event_id": uuid.uuid4().hex[:12],
        "event": event,
        "ts": datetime.now(timezone.utc).isoformat(),
        **context,
    }
    getattr(LOGGER, level)(event, extra={"context": record})
    return record


@contextmanager
def track_node(node: str, request_id: str) -> Iterator[Dict[str, Any]]:
    """Time a graph node and emit start/finish events."""
    start = time.perf_counter()
    log_event("node.start", node=node, request_id=request_id)
    holder: Dict[str, Any] = {}
    try:
        yield holder
    except Exception as exc:  # pragma: no cover - defensive
        elapsed = time.perf_counter() - start
        NODE_LATENCY.labels(node=node).observe(elapsed)
        log_event(
            "node.error",
            level="error",
            node=node,
            request_id=request_id,
            latency_ms=round(elapsed * 1000, 2),
            error=repr(exc),
        )
        raise
    else:
        elapsed = time.perf_counter() - start
        NODE_LATENCY.labels(node=node).observe(elapsed)
        holder["event"] = log_event(
            "node.finish",
            node=node,
            request_id=request_id,
            latency_ms=round(elapsed * 1000, 2),
            **holder.get("extra", {}),
        )


@contextmanager
def track_tool(tool: str, request_id: str, args_preview: Optional[Dict[str, Any]] = None) -> Iterator[None]:
    """Time a tool call and record success/failure counters."""
    start = time.perf_counter()
    try:
        yield
    except Exception as exc:
        elapsed = time.perf_counter() - start
        TOOL_CALLS.labels(tool=tool, outcome="error").inc()
        TOOL_LATENCY.labels(tool=tool).observe(elapsed)
        log_event(
            "tool.error",
            level="warning",
            tool=tool,
            request_id=request_id,
            latency_ms=round(elapsed * 1000, 2),
            args=args_preview or {},
            error=repr(exc),
        )
        raise
    else:
        elapsed = time.perf_counter() - start
        TOOL_CALLS.labels(tool=tool, outcome="success").inc()
        TOOL_LATENCY.labels(tool=tool).observe(elapsed)
        log_event(
            "tool.call",
            tool=tool,
            request_id=request_id,
            latency_ms=round(elapsed * 1000, 2),
            args=args_preview or {},
        )


def record_llm_call(provider: str, prompt_tokens: int, completion_tokens: int,
                    latency_ms: float, outcome: str = "success",
                    billable: bool = True, **ctx: Any) -> None:
    """Record token usage, latency and estimated cost for one LLM invocation.

    ``billable=False`` is used by the offline deterministic engine: tokens and
    latency are still tracked so the dashboards stay populated, but no spend is
    attributed, because no spend occurred.
    """
    LLM_CALLS.labels(provider=provider, outcome=outcome).inc()
    LLM_TOKENS.labels(provider=provider, kind="prompt").inc(prompt_tokens)
    LLM_TOKENS.labels(provider=provider, kind="completion").inc(completion_tokens)
    cost = 0.0
    if billable:
        cost = (prompt_tokens * settings.usd_per_1k_prompt_tokens
                + completion_tokens * settings.usd_per_1k_completion_tokens) / 1000.0
    LLM_COST.labels(provider=provider).inc(cost)
    log_event(
        "llm.call",
        provider=provider,
        outcome=outcome,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        estimated_cost_usd=round(cost, 6),
        latency_ms=round(latency_ms, 2),
        **ctx,
    )


def record_guardrail(guardrail: str, decision: str, rule: str, **ctx: Any) -> Dict[str, Any]:
    GUARDRAIL_EVENTS.labels(guardrail=guardrail, decision=decision, rule=rule).inc()
    return log_event(
        "guardrail.decision",
        level="warning" if decision == "blocked" else "info",
        guardrail=guardrail,
        decision=decision,
        rule=rule,
        **ctx,
    )


def record_retry(component: str, kind: str, **ctx: Any) -> Dict[str, Any]:
    RETRIES.labels(component=component, kind=kind).inc()
    return log_event("retry", level="warning", component=component, kind=kind, **ctx)


def record_hitl(decision: str, **ctx: Any) -> Dict[str, Any]:
    HITL_DECISIONS.labels(decision=decision).inc()
    return log_event("hitl.decision", decision=decision, **ctx)


def record_run(status: str, **ctx: Any) -> Dict[str, Any]:
    RUNS.labels(status=status).inc()
    return log_event("run.finish", status=status, **ctx)


def metrics_payload() -> bytes:
    """Prometheus text exposition format, served by GET /metrics."""
    return generate_latest()


def langsmith_status() -> str:
    if os.getenv("LANGCHAIN_TRACING_V2", "").lower() == "true" and os.getenv("LANGCHAIN_API_KEY"):
        return f"enabled (project={os.getenv('LANGCHAIN_PROJECT', 'default')})"
    return "disabled"
