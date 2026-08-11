# Architecture

TalentFlow — HR Onboarding & Employee Lifecycle Orchestration Team
Capstone, *Advanced Agentic AI Systems Engineering* (SDAIA Academy).

This document uses the course's own vocabulary throughout: **state**, **nodes**,
**edges**, **agents**, **tools**.

---

## 1. Why a state graph and not a chain

Onboarding is not a pipeline. Three properties rule out a linear chain:

1. **It branches.** A hostile submission must terminate immediately; a clean one
   continues. A rejected plan must go back to the planner, not forward.
2. **It loops.** A plan that fails policy review is rewritten and re-reviewed. The
   number of iterations is not known in advance.
3. **It pauses.** A human must approve before any irreversible side effect, and that
   pause can last days — longer than any process lifetime.

A `StateGraph` handles all three natively: conditional edges give branching, a back-edge
gives the loop, and `interrupt_before` plus a checkpointer gives the durable pause.

## 2. The state

`src/talentflow/state.py` defines `OnboardingState`, a `TypedDict` that is the single
shared object every node reads from and writes to. Nodes return **partial** updates and
LangGraph merges them — agents never pass data to each other as function arguments.

Two channels use `operator.add` reducers so nodes *append* rather than overwrite:

| Channel | Why it accumulates |
|---|---|
| `scratchpad` | The ReAct Thought/Action/Observation trace — this is the planner's short-term memory, and it must survive across loop iterations |
| `events` | The structured audit trail of every inter-agent message and decision |

Everything else — `profile`, `training_plan`, `review`, `approval`, `provisioning` — is
last-write-wins, which is correct: a rewritten plan replaces the old one.

### State carried across steps (short-term memory)

The planner's `scratchpad` is genuine working memory, not a log. On each ReAct
iteration the agent is handed every prior observation and decides its next action from
that accumulated context. Concretely, in a captured run:

- Step 1 observed the department policy → the agent then knew the mandatory modules
- Step 2 used the **skill gaps computed in step 0** to pick a catalogue query
- Step 4 called `check_seat_availability` **on the courses selected in steps 2–3**
- When a course came back with zero seats, the agent **dropped it from the selection**
  before finalising

Remove the scratchpad and none of those steps can be chosen.

## 3. Nodes

| Node | Agent | What it does |
|---|---|---|
| `intake_guard` | `IntakeGuardAgent` | Injection scan on raw text, then PII masking on the neutralised text |
| `security_halt` | — | Terminal node for a blocked submission. Records the audit event and ends |
| `profiler` | `ProfilerAgent` | Skills, seniority, years, gaps against the role baseline |
| `planner` | `TrainingPlannerAgent` | ReAct loop → the training plan |
| `reviewer` | `ComplianceReviewerAgent` | Reflexion: scores the plan, returns actionable critique |
| `replan_counter` | — | Increments the loop counter in shared state |
| `hr_approval` | — | The human-in-the-loop gate. `interrupt_before` stops execution here |
| `documents` | `DocumentAgent` | Renders three Jinja2 documents, validates each, releases or quarantines |
| `provisioning` | `ITProvisioningAgent` | Workspace creation with retry + degraded fallback; course enrolment |
| `audit` | — | Immutable run summary |

**Ordering detail that matters:** injection scanning runs *before* PII masking. Masking
first would hide payloads inside masked spans and defeat the detector.

## 4. Edges

Three conditional edges and one loop back-edge.

### `route_after_guard` — the security gate

```
intake_guard ──► security_halt   if security_verdict.blocked
             └─► profiler        otherwise
```

### `route_after_review` — the bounded Reflexion loop

```
reviewer ──► replan_counter ──► planner    if not passed AND replan_count < MAX_REPLANS
         └─► hr_approval                    otherwise
```

**Termination.** The loop is bounded by `MAX_REPLANS` (default 2). Once the budget is
spent the router forces the run forward to the human with the reason
`"replan budget exhausted - escalating to human"` rather than looping forever. This is
tested directly in `tests/test_talentflow.py::TestGraphTopology` — the routing function
is pure, so all three branches are asserted without running the graph.

In a captured run the loop did real work: revision 1 scored below threshold because it
lacked a mentor block and measurable milestones; the critique fed back into the planner;
revision 2 scored 10/10 and exited the loop.

### `route_after_approval` — the human decision

```
hr_approval ──► documents   if approved
            ├─► planner     if changes_requested   (a second path back into the loop)
            └─► audit       if rejected
```

## 5. Agents and the coordination strategy

**Centralised coordination.** The graph is the coordinator. Agents are stateless
executors with one named responsibility each; they never invoke each other. Handoffs
happen two ways:

1. **Through shared state** — the planner reads `state['profile']` written by the profiler.
2. **Through structured messages** — every agent emits a typed message
   (`from_agent`, `to_agent`, `intent`, `payload`) into `state['events']`.

A captured message log from one run:

```
IntakeGuardAgent        -> ProfilerAgent            SANITISED_RESUME
ProfilerAgent           -> TrainingPlannerAgent     CANDIDATE_PROFILE
TrainingPlannerAgent    -> ComplianceReviewerAgent  PLAN_FOR_REVIEW
ComplianceReviewerAgent -> HRCoordinator            PLAN_REVIEW_RESULT
TrainingPlannerAgent    -> ComplianceReviewerAgent  PLAN_FOR_REVIEW      ← after the loop
ComplianceReviewerAgent -> HRCoordinator            PLAN_REVIEW_RESULT
```

### Least-privilege tool scoping

Each agent declares `allowed_tools`; `BaseAgent.use_tool` refuses anything outside that
scope and logs a `tool.denied` event. `IntakeGuardAgent` — the component handling the
most hostile input — has **no** tool access at all.

## 6. Reasoning patterns

### ReAct — `TrainingPlannerAgent`

Thought → Action → Observation, repeated until the agent decides it has enough
information. Bounded by `MAX_REACT_STEPS`. Each iteration receives the full scratchpad.

```
Thought     : I do not yet know the mandatory onboarding policy for the Data & AI
              department. I must read policy before planning.
Action      : lookup_policy({"department": "Data & AI"})
Observation : {"mandatory_modules": [...4 modules...], "min_training_hours": 32, ...}

Thought     : Policy is known. The largest capability gap is 'Docker', so I will
              search the training catalogue for matching courses.
Action      : search_training_catalog({"skill": "Docker", "seniority": "lead"})
Observation : {"count": 2, "results": [{"id": "LD-204", ...}]}
...
Action      : finish
```

### Reflexion — `ComplianceReviewerAgent` + `TrainingPlannerAgent`

Day 1 taught Reflexion as Actor → Evaluator → Reflector → Actor rewrites. Day 3 split
those roles across agents. That split is what is implemented here: the planner is the
Actor, the reviewer is Evaluator + Reflector, and the conditional edge is the rewrite
trigger. The critique is **actionable and consumed** — `state['review']['critique']` is
injected into the planner's prompt on the next pass, which is why the loop converges
instead of spinning.

### Hierarchical delegation

The coordinator delegates to specialised agents that own their own sub-decisions. The
planner in turn delegates fact-finding to tools rather than guessing.

## 7. Tools

`src/talentflow/tools.py` implements an MCP-style registry: every tool publishes a
name, a description and a JSON-Schema, and is dispatched **by name** through
`call_tool()`. Agents never import a tool function directly, and unknown tool names are
rejected rather than guessed at.

| Tool | Backed by |
|---|---|
| `lookup_policy` | `data/hr_policies.json` — four department policies |
| `search_training_catalog` | `data/training_catalog.json` — relevance-ranked search |
| `check_seat_availability` | The same catalogue — one course deliberately has zero seats |
| `create_workspace_profile` | Writes a row to `data/it_system.sqlite` |
| `register_training_enrollment` | Writes enrolment rows |
| `send_notification` | Writes to a simulated outbox table |

Every dispatch is timed and counted by the observability layer.

## 8. Guardrails

### Input — prompt-injection detection

Twelve weighted rules across six attack families (instruction override, role hijack,
system-prompt exfiltration, privilege escalation, delimiter smuggling, data
exfiltration). Scored, not binary — a single weak signal does not block a legitimate
resume, but a coordinated attack accumulates well past the threshold.

Captured result on the attack fixture: **risk score 390 against a threshold of 50, nine
rules fired**, run terminated at `security_halt`. The legitimate resume scored 0.

Sub-threshold matches are **neutralised** (`[REDACTED:INJ-001]`) rather than passed
through, so partial signals degrade safely.

### Data protection — PII masking

Email, Saudi IBAN, National ID / Iqama, phone, salary and labelled date-of-birth are
replaced with stable SHA-256-derived placeholders **before** any text reaches the model.
The reverse map stays in-process and is never logged or transmitted.

Ordering matters here too: IBAN is scanned before National ID, so a ten-digit run inside
an IBAN is not mis-classified. The DOB rule requires a label (`date of birth`, `DOB`,
`born`) — a bare ISO date is a start date, not PII, and treating it as PII made every
generated document a false positive.

### Output — policy validation

Every rendered document is schema-checked (required sections present), scanned for
banned instruction/secret patterns, and scanned for leaked PII. A failing document is
**quarantined and sanitised**, not shipped. The contract notification is the one
document permitted to carry the employee's own contact details — an explicit,
documented exception rather than a hole.

## 9. Observability

**Structured events.** One JSON object per line to `logs/agent_events.jsonl` — the
format a log shipper expects. Event types include `node.start`/`node.finish` with
latency, `tool.call`/`tool.error`, `llm.call` with token counts and estimated cost,
`guardrail.decision`, `retry`, `hitl.decision`, `agent.message` and `run.finish`.

**Metrics.** Eleven Prometheus metric families, served at `GET /metrics`:

| Metric | Type | Captures |
|---|---|---|
| `talentflow_node_latency_seconds` | Histogram | Per-node latency |
| `talentflow_tool_calls_total` | Counter | Tool calls by name and outcome |
| `talentflow_tool_latency_seconds` | Histogram | Tool latency |
| `talentflow_llm_calls_total` | Counter | LLM invocations |
| `talentflow_llm_tokens_total` | Counter | Prompt and completion tokens |
| `talentflow_llm_cost_usd_total` | Counter | Estimated spend |
| `talentflow_guardrail_events_total` | Counter | Decisions by guardrail, decision and rule |
| `talentflow_retries_total` | Counter | Retries and fallbacks by component |
| `talentflow_hitl_decisions_total` | Counter | Approve / reject / changes-requested |
| `talentflow_runs_total` | Counter | Final status per run |
| `talentflow_threads_awaiting_approval` | Gauge | Live approval queue depth |

`deploy/alerts.yml` turns these into five alert rules: injection spikes, tool failure
rate above 25%, hourly spend burn, approval backlog, and p95 node latency.

Optional LangSmith tracing activates automatically when `LANGCHAIN_TRACING_V2=true` and
`LANGCHAIN_API_KEY` are set.

## 10. Persistence and human-in-the-loop

`SqliteSaver` checkpoints after every node. The graph is compiled with
`interrupt_before=["hr_approval"]`, so execution stops *before* the approval node runs
and the pending state is written to disk.

Resumption is a three-step sequence in `submit_approval()`:

1. `app.get_state(config)` — confirm the thread really is parked at the gate
2. `app.update_state(config, {"approval": {...}})` — write the human decision into state
3. `app.invoke(None, config)` — resume from the checkpoint

**Restart survival is demonstrated, not asserted.** Scenario C starts a run, deletes
every in-memory object, constructs a brand-new checkpointer and a freshly compiled
graph, recovers the thread from SQLite (candidate, plan revision, review score,
scratchpad all intact), and completes it. This is also a test:
`test_checkpoint_survives_a_process_restart`.

## 11. Resilience

| Failure | Response |
|---|---|
| LLM API error / rate limit | Bounded retry with exponential backoff, then fallback to the local deterministic engine — the run continues rather than dying |
| LLM returns unparseable JSON | Detected, counted as `unparseable_output`, retried on the fallback engine |
| IT directory unreachable | Up to `MAX_PROVISION_ATTEMPTS` retries with backoff, then a degraded manual service-desk ticket |
| Unknown tool requested | Rejected with an error and the list of valid tools — never guessed at |
| Course has no seats | The planner drops it from the selection during the ReAct loop |
| Resumed without a human decision | Treated as a rejection — fail closed, never fail open |

The provisioning failure is switched **on by default** (`SIMULATE_PROVISIONING_FAILURE`)
so the retry path fires in every demo run and appears in the metrics. It is switched off
in the Cloud Run manifest.

## 12. Deployment

State lives in the checkpointer, not process memory, so the service is horizontally
scalable and any replica can serve any thread. A revision can be replaced while an
onboarding sits paused waiting for approval.

| Artefact | Provides |
|---|---|
| `Dockerfile` | Multi-stage build, non-root uid 10001, healthcheck, state on a volume |
| `docker-compose.yml` | Agent + Redis + Prometheus in one command |
| `deploy/prometheus.yml` | Scrape configuration |
| `deploy/alerts.yml` | Five alerting rules |
| `deploy/cloud_run_service.yaml` | Cloud Run IaC — Secret Manager injection, probes, min-scale 1, GCS-backed state |
| `api/main.py` | FastAPI service with the approval queue and `/metrics` |

## 13. Known limitations

Stated plainly rather than papered over:

- The downstream IT system is a local SQLite stand-in for Workday / Active Directory.
  The tool interface is real; the system behind it is simulated.
- The injection guardrail is rule-based. Production would layer a classifier model on
  top; the scored architecture is designed for that addition.
- Redis is wired into the compose stack as a checkpoint backend option but the default
  checkpointer is SQLite, which is single-writer. A multi-replica production deployment
  should switch to `PostgresSaver`.
- Offline mode uses a deterministic engine. It exercises identical orchestration, tools
  and guardrails, but the *quality* of the plan text differs from the real model.
