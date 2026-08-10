# syntax=docker/dockerfile:1
# ---------------------------------------------------------------------------
# TalentFlow - HR Onboarding & Employee Lifecycle Orchestration Team
# Multi-stage build. Runs as a non-root user, ships a healthcheck, and keeps
# all mutable state on a mounted volume so the container itself is disposable.
# ---------------------------------------------------------------------------
FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
COPY requirements.txt .
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install -r requirements.txt


# ---------------------------------------------------------------------------
FROM python:3.11-slim AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app/src" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CHECKPOINT_DB=/app/state/checkpoints.sqlite \
    IT_SYSTEM_DB=/app/state/it_system.sqlite \
    LOG_DIR=/app/state/logs \
    ARTIFACT_DIR=/app/state/artifacts \
    CONSOLE_LOGS=true

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY src/ ./src/
COPY api/ ./api/
COPY data/ ./data/
COPY tests/ ./tests/
COPY run_demo.py ./

# Non-root: the agent has no business running as root.
RUN useradd --create-home --uid 10001 agent \
 && mkdir -p /app/state/logs /app/state/artifacts \
 && chown -R agent:agent /app
USER agent

VOLUME ["/app/state"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz', timeout=4).status==200 else 1)"

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
