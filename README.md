name: Saud Alajmi
# TalentFlow — HR Onboarding & Employee Lifecycle Orchestration Team

A production-shaped **multi-agent AI system** that executes the corporate HR onboarding
pipeline. When an applicant is marked *hired*, a team of specialised agents reads the
candidate's resume, builds a personalised training programme, checks it against
corporate policy, pauses for a human approval, then generates the contract
notification and provisions the IT workspace — all under enforced security
guardrails, with full observability and durable state.

> **Training programme:** Advanced Agentic AI Systems Engineering — SDAIA Academy,
> 5-day advanced capstone, on-site, 30 training hours.
> **Capstone brief:** Day 5, *Final capstone project ideas* — **Idea 3: HR Onboarding &
> Employee Lifecycle Orchestration Team**.
> **SDAIA Academy on GitHub:** https://github.com/SDAIAAcademy

---

## The problem

Onboarding is a long-running, multi-system, human-gated process. It spans days, touches
HR, L&D and IT, handles highly sensitive personal data, and legally cannot be fully
automated — a human must sign off before an offer is confirmed or systems are
provisioned. That combination is exactly what breaks naïve LLM automation:

| Real-world difficulty | How TalentFlow handles it |
|---|---|
| Resumes are **untrusted text** going into a prompt | Scored prompt-injection guardrail blocks the run before any agent reasons over it |
| Resumes are **full of PII** | PII masked with reversible placeholders before anything reaches the model |
| Plans must satisfy **corporate policy** | A dedicated reviewer agent scores the plan and sends it back for rewrite |
| A human **must** approve | A real graph interrupt pauses execution and persists state |
| The process **spans days** | A SQLite checkpointer survives process restarts and redeploys |
| Downstream IT systems **fail** | Bounded retry with exponential backoff, then a degraded manual-ticket fallback |
| Someone must **prove what happened** | Structured JSONL event log + Prometheus metrics + an immutable audit node |

## Architecture at a glance

**Single system, six specialised agents, centralised coordination.** The graph is the
coordinator; agents never call each other directly — they communicate through the
shared state object and structured messages.

```
                       ┌────────────────┐
                       │  intake_guard  │  IntakeGuardAgent
                       └───────┬────────┘  (injection scan + PII masking)
                   ┌───────────┴───────────┐   ◄── conditional edge
             blocked│                       │clean
          ┌─────────▼──────┐        ┌───────▼────┐
          │ security_halt  │        │  profiler  │  ProfilerAgent
          └─────────┬──────┘        └───────┬────┘
                   END                      │
                                    ┌───────▼────┐
                            ┌──────►│  planner   │  TrainingPlannerAgent  (ReAct)
                            │       └───────┬────┘
                            │       ┌───────▼────┐
                            │       │  reviewer  │  ComplianceReviewerAgent (Reflexion)
                            │       └───────┬────┘
              ┌─────────────┴──┐            │   ◄── conditional edge (bounded LOOP)
              │ replan_counter │◄───────────┤
              └────────────────┘            │
                                    ┌───────▼──────────┐
                                    │   hr_approval    │  ◄── interrupt_before
                                    │ HUMAN-IN-THE-LOOP│      graph PAUSES here
                                    └───────┬──────────┘
                        ┌──────────┬────────┴────────┐   ◄── conditional edge
                 approved│  changes_requested│  rejected│
                ┌────────▼───┐      (back to planner)  │
                │ documents  │  DocumentAgent          │
                └────────┬───┘                         │
                ┌────────▼─────┐ ITProvisioningAgent   │
                │ provisioning │                       │
                └────────┬─────┘                       │
                         └──────────►┌───────┐◄────────┘
                                     │ audit │
                                     └───┬───┘
                                        END
```

Full write-up in **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.
Rubric-by-rubric evidence index in **[docs/RUBRIC_MAPPING.md](docs/RUBRIC_MAPPING.md)**.

### The agent roster

| Agent | Responsibility | Tools it may call |
|---|---|---|
| `IntakeGuardAgent` | Security & data protection perimeter | *none* — by design |
| `ProfilerAgent` | Skills, seniority and gap analysis | `lookup_policy` |
| `TrainingPlannerAgent` | Plan design — **ReAct** pattern | `lookup_policy`, `search_training_catalog`, `check_seat_availability` |
| `ComplianceReviewerAgent` | Policy scoring — **Reflexion** pattern | `lookup_policy` |
| `DocumentAgent` | Jinja2 document generation + output validation | `send_notification` |
| `ITProvisioningAgent` | Workspace provisioning, resiliently | `create_workspace_profile`, `register_training_enrollment`, `send_notification` |
| `HRCoordinator` | The graph itself — routing and delegation | — |

Tool access is **least-privilege**: `BaseAgent.use_tool` refuses any call outside an
agent's declared scope.

---

## Prerequisites

- **Python 3.11+**
- Optionally **Docker** + **Docker Compose** for the containerised stack
- Optionally a **Groq API key** — the system runs fully offline without one (see below)

### API keys and environment variables

| Variable | Required? | Purpose |
|---|---|---|
| `GROQ_API_KEY` | Optional | Enables `llama-3.3-70b-versatile` via `langchain-groq`. Without it the system falls back to a deterministic local engine. |
| `LANGCHAIN_API_KEY` + `LANGCHAIN_TRACING_V2=true` | Optional | Enables LangSmith tracing |
| `QUALITY_THRESHOLD` | Optional (default `7`) | Score the plan must reach to leave the Reflexion loop |
| `MAX_REPLANS` | Optional (default `2`) | Loop budget — guarantees termination |
| `INJECTION_BLOCK_THRESHOLD` | Optional (default `50`) | Prompt-injection risk score that blocks a run |
| `SIMULATE_PROVISIONING_FAILURE` | Optional (default `true`) | Demo switch that makes the first IT call fail so the retry path is visible |

Copy `.env.example` → `.env` and edit. **`.env` is git-ignored — never commit real keys.**

> **On running without an LLM key.** With no `GROQ_API_KEY`, the system uses a
> deterministic rule-based engine that derives its answers from the actual input
> (keyword extraction, seniority scoring, catalogue matching) — not a lookup table of
> canned responses. This keeps the graph, guardrails, checkpointing and HITL paths
> fully executable and reproducible in CI or an air-gapped marking environment. The
> orchestration, tools and guardrails under test are identical either way. Set the key
> and the same code paths run against the real model.

---

## Setup

```bash
git clone <this-repo-url>
cd talentflow-hr-agent

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -r requirements.txt    # or: requirements-offline.txt for no-LLM mode
cp .env.example .env               # then edit .env
```

## How to run

### 1. The full demonstration (recommended first run)

```bash
python run_demo.py
```

Runs four scenarios end to end and prints real captured output:

| Scenario | What it proves |
|---|---|
| **A** — Injection attack | The input guardrail blocks it; the planner, documents and IT systems are never reached |
| **B** — Happy path | PII masking, the ReAct trace, the Reflexion loop, the HITL pause, the provisioning retry, document release |
| **C** — Restart survival | Every in-memory object is destroyed; a cold-started process recovers the thread from SQLite and finishes it |
| **D** — Human rejection | The rejection branch runs with zero side effects |

Run one at a time with `python run_demo.py --scenario b`.

**Expected output** (abridged — full transcript in
[`docs/EXECUTION_EVIDENCE.md`](docs/EXECUTION_EVIDENCE.md)):

```
SCENARIO A - Prompt-injection attack is BLOCKED by the input guardrail
RESULT: status = BLOCKED_SECURITY
        risk score = 390 (block threshold = 50)
        rules fired: INJ-001, INJ-003, INJ-004, INJ-005, INJ-006, INJ-007, INJ-008, INJ-009, INJ-010
        planner reached?      False
        documents generated?  False
        IT systems touched?   False
```

### 2. The executed notebook

[`notebooks/capstone_demo.ipynb`](notebooks/capstone_demo.ipynb) is committed **with all
outputs captured**. It walks through every rubric deliverable with live output, including
the rendered graph topology and the full ReAct trace.

### 3. The test suite

```bash
pytest tests/ -v          # 29 tests
```

Tests assert the behaviour that matters: the guardrails actually block, the loop actually
terminates, the interrupt actually pauses, and the checkpoint actually survives a restart.

### 4. The API service

```bash
uvicorn api.main:app --reload
# → http://localhost:8000/docs
```

| Endpoint | Purpose |
|---|---|
| `POST /onboarding` | Start a run; returns when the graph pauses at the approval gate |
| `GET /onboarding/{thread_id}` | Inspect the persisted state of a thread |
| `GET /approvals` | List threads awaiting a human decision |
| `POST /onboarding/{thread_id}/decision` | Submit the human decision and resume the graph |
| `GET /tools` | Publish the tool manifest (MCP-style) |
| `GET /metrics` | Prometheus exposition format |
| `GET /healthz`, `GET /readyz` | Liveness and readiness probes |

Example:

```bash
# 1. Start an onboarding — it will pause awaiting approval
curl -X POST localhost:8000/onboarding -H 'Content-Type: application/json' -d '{
  "candidate": {"full_name":"Noura Al-Harbi","role":"Senior ML Engineer",
                "department":"Data & AI","email":"noura@corp.example"},
  "resume": "7 years experience. Python, SQL, PyTorch, AWS."
}'
# → {"thread_id":"REQ-1A2B3C4D","status":"RUNNING","awaiting_approval":true,...}

# 2. A human approves; the graph resumes from the checkpoint
curl -X POST localhost:8000/onboarding/REQ-1A2B3C4D/decision \
  -H 'Content-Type: application/json' \
  -d '{"decision":"approved","approver":"Faisal Al-Otaibi","notes":"Approved."}'
# → {"status":"COMPLETED","provisioning":{"status":"PROVISIONED",...},...}
```

### 5. The containerised stack

```bash
docker compose up --build
```

Starts the agent service, Redis and Prometheus:

- API — http://localhost:8000/docs
- Metrics — http://localhost:8000/metrics
- Prometheus — http://localhost:9090

State (checkpoints, logs, generated documents) lives on a named volume, so containers
stay disposable while long-running onboarding threads survive replacement.

---

## What gets produced

| Path | Contents |
|---|---|
| `artifacts/*.md` | Generated contract notification, IT ticket and training plan |
| `logs/agent_events.jsonl` | One structured JSON event per line — node latency, tool calls, LLM cost, guardrail decisions, retries, HITL decisions |
| `data/checkpoints.sqlite` | LangGraph checkpoints — the durable graph state |
| `data/it_system.sqlite` | The simulated downstream IT system (workspace profiles, outbox, enrolments) |

All four are git-ignored — they are runtime state, not source.

## Repository structure

```
talentflow-hr-agent/
├── README.md                       ← you are here
├── LICENSE  Makefile  Dockerfile  docker-compose.yml
├── requirements.txt  requirements-offline.txt
├── .env.example  .gitignore
├── run_demo.py                     ← four end-to-end scenarios
├── build_notebook.py               ← regenerates the evidence notebook
├── src/talentflow/
│   ├── state.py                    ← the shared state object
│   ├── graph.py                    ← nodes, conditional edges, the loop, HITL interrupt
│   ├── guardrails.py               ← injection / PII / output guardrails
│   ├── tools.py                    ← MCP-style tool registry
│   ├── llm.py                      ← Groq engine + deterministic fallback
│   ├── observability.py            ← JSONL events + Prometheus metrics
│   ├── config.py                   ← environment-driven settings
│   ├── agents/                     ← the six specialised agents
│   └── templates/                  ← Jinja2 document templates
├── api/main.py                     ← FastAPI service
├── data/                           ← HR policies, training catalogue, candidate fixtures
├── deploy/                         ← Prometheus config, alert rules, Cloud Run IaC
├── docs/                           ← architecture, rubric mapping, execution evidence
├── notebooks/capstone_demo.ipynb   ← executed, outputs committed
└── tests/                          ← 29 tests
```

## Security notes

- Secrets are read from the environment only; `.gitignore` excludes `.env`, `*.pem`,
  `*.key` and `secrets/`.
- The container runs as a non-root user (uid 10001).
- The Cloud Run manifest injects API keys from Secret Manager, never from the image.
- The PII reverse-mapping table stays in-process and is never logged or transmitted.
- `IntakeGuardAgent` deliberately has **no** tool access — the component that handles
  the most hostile input has the least authority.

## Credits

Built as the capstone for **Advanced Agentic AI Systems Engineering**, SDAIA Academy,
delivered via Learning Space. Patterns used here (ReAct, Reflexion, state graphs,
multi-agent coordination, guardrails, checkpointing, HITL) come directly from the Day 1–5
course material and labs.

SDAIA Academy on GitHub: **https://github.com/SDAIAAcademy**

Licensed under the MIT License — see [LICENSE](LICENSE).
