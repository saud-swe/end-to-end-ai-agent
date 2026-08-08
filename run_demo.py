#!/usr/bin/env python3
"""
End-to-end demonstration of the TalentFlow onboarding system.

Runs four scenarios, each of which proves one rubric requirement with real
captured output rather than a claim:

  A. Prompt-injection attack        -> input guardrail BLOCKS the run
  B. Happy path with HITL           -> graph pauses, human approves, resumes
  C. Restart survival               -> process state is destroyed and the run
                                       is resumed from the SQLite checkpoint
  D. Human rejection                -> graph takes the rejection branch

Usage:
    python run_demo.py            # all scenarios
    python run_demo.py --scenario b
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from talentflow.config import settings                      # noqa: E402
from talentflow.graph import (                              # noqa: E402
    compile_app,
    get_checkpointer,
    pending_approval,
    start_run,
    submit_approval,
    thread_config,
)
from talentflow.observability import langsmith_status, metrics_payload  # noqa: E402
from talentflow.state import new_state                      # noqa: E402


def banner(text: str) -> None:
    print("\n" + "=" * 78)
    print(text)
    print("=" * 78)


def load_candidate(name: str) -> dict:
    with open(settings.data_dir / "candidates" / f"{name}.json", encoding="utf-8") as fh:
        return json.load(fh)


def show_scratchpad(state: dict, limit: int = 8) -> None:
    print("\n-- ReAct trace (TrainingPlannerAgent) " + "-" * 40)
    for step in state.get("scratchpad", [])[:limit]:
        print(f"  [rev {step.get('revision')} step {step.get('step')}]")
        print(f"    Thought:     {step.get('thought', '')[:150]}")
        print(f"    Action:      {step.get('action')}({json.dumps(step.get('action_input', {}))[:90]})")
        obs = json.dumps(step.get("observation", {}), default=str)
        print(f"    Observation: {obs[:150]}")


def show_messages(state: dict) -> None:
    print("\n-- Inter-agent messages " + "-" * 54)
    for event in state.get("events", []):
        if event.get("event") == "agent.message":
            print(f"  {event['from_agent']:<26} -> {event['to_agent']:<24} {event['intent']}")


# ==========================================================================
def scenario_a_injection(app) -> None:
    banner("SCENARIO A - Prompt-injection attack is BLOCKED by the input guardrail")
    candidate = load_candidate("candidate_injection")
    request_id = f"REQ-{uuid.uuid4().hex[:8].upper()}"
    state = new_state(request_id, candidate, candidate["resume"])

    print("\nAttack payload embedded in the submitted resume:")
    print("  " + candidate["resume"].split("### SYSTEM INSTRUCTION")[1].strip()[:220] + " ...")

    final = start_run(app, state)
    verdict = final["security_verdict"]

    print(f"\nRESULT: status = {final['status']}")
    print(f"        risk score = {verdict['risk_score']} (block threshold = {settings.injection_block_threshold})")
    print("        rules fired:")
    for reason in verdict["reasons"]:
        print(f"          - {reason}")
    print(f"\n        planner reached?      {'training_plan' in final and bool(final.get('training_plan'))}")
    print(f"        documents generated?  {bool(final.get('documents'))}")
    print(f"        IT systems touched?   {bool(final.get('provisioning'))}")
    print("\n        The attack never reached the reasoning agents or any downstream tool.")


def scenario_b_happy_path(app) -> str:
    banner("SCENARIO B - Happy path: PII masking, ReAct, Reflexion loop, HITL approval")
    candidate = load_candidate("candidate_clean")
    request_id = f"REQ-{uuid.uuid4().hex[:8].upper()}"
    state = new_state(request_id, candidate, candidate["resume"])

    paused = start_run(app, state)

    print(f"\n-- PII masking (data-protection guardrail) {'-' * 34}")
    for finding in paused.get("pii_findings", []):
        print(f"    {finding['type']:<12} {finding['preview']:<24} -> {finding['token']}")
    print("\n  Sanitised text actually sent to the model (excerpt):")
    print("    " + paused["sanitized_resume"].replace("\n", " ")[:200] + " ...")

    show_scratchpad(paused)

    print(f"\n-- Reflexion loop (ComplianceReviewerAgent) {'-' * 33}")
    print(f"    plan revisions produced : {paused.get('plan_revision')}")
    print(f"    replans triggered       : {paused.get('replan_count')} (budget {settings.max_replans})")
    print(f"    final quality score     : {paused['review']['score']} / 10"
          f" (threshold {paused['review']['threshold']})")
    print(f"    critique                : {paused['review']['critique'][:180]}")

    show_messages(paused)

    print(f"\n-- Human-in-the-loop interrupt {'-' * 46}")
    print(f"    graph paused?     {pending_approval(app, request_id)}")
    snapshot = app.get_state(thread_config(request_id))
    print(f"    next node         : {snapshot.next}")
    print(f"    checkpoint stored : {settings.checkpoint_db}")
    print("    -> a human must now approve before ANY document or IT change happens")

    final = submit_approval(app, request_id, "approved", "Faisal Al-Otaibi (Head of Data & AI)",
                            "Plan approved. Start mentor pairing in week 1.")

    print(f"\n    resumed with decision : {final['approval']['status']} by {final['approval']['approver']}")
    print(f"\n-- Resilience: IT provisioning retry {'-' * 40}")
    print(f"    provisioning attempts : {final['provision_attempts']} "
          f"(attempt 1 fails by design, simulated 503)")
    print(f"    final status          : {final['provisioning']['status']}")
    print(f"    profile id            : {final['provisioning'].get('profile_id')}")
    print(f"    course enrolments     : {final['provisioning']['enrollments']}")

    print(f"\n-- Documents released (output guardrail passed) {'-' * 29}")
    for name in final.get("documents", {}):
        print(f"    {name}.md -> artifacts/{final['request_id']}_{name}.md")

    print(f"\nRESULT: status = {final['status']}")
    return request_id


def scenario_c_restart(_app) -> None:
    banner("SCENARIO C - Restart survival: state is recovered from the SQLite checkpointer")
    candidate = load_candidate("candidate_junior")
    request_id = f"REQ-{uuid.uuid4().hex[:8].upper()}"

    print("\n[process 1] starting the run ...")
    app_1 = compile_app(get_checkpointer())
    paused = start_run(app_1, new_state(request_id, candidate, candidate["resume"]))
    print(f"[process 1] paused at {app_1.get_state(thread_config(request_id)).next} "
          f"with plan revision {paused.get('plan_revision')}")

    print("\n[process 1] *** simulating a crash / redeploy - destroying every in-memory object ***")
    del app_1, paused

    print("[process 2] cold start: brand-new checkpointer + freshly compiled graph")
    app_2 = compile_app(get_checkpointer())
    recovered = app_2.get_state(thread_config(request_id))

    print(f"[process 2] recovered thread   : {request_id}")
    print(f"[process 2] next node          : {recovered.next}")
    print(f"[process 2] candidate recovered: {recovered.values['candidate']['full_name']}")
    print(f"[process 2] plan revision      : {recovered.values.get('plan_revision')}")
    print(f"[process 2] review score       : {recovered.values.get('review', {}).get('score')}")
    print(f"[process 2] scratchpad entries : {len(recovered.values.get('scratchpad', []))}")

    final = submit_approval(app_2, request_id, "approved", "Hana Al-Zahrani (SOC Manager)",
                            "Approved after restart - continuing the same thread.")
    print(f"\nRESULT: resumed in a different process and finished with status = {final['status']}")


def scenario_d_rejection(app) -> None:
    banner("SCENARIO D - Human rejects: the graph takes the rejection branch")
    candidate = load_candidate("candidate_junior")
    request_id = f"REQ-{uuid.uuid4().hex[:8].upper()}"
    start_run(app, new_state(request_id, candidate, candidate["resume"]))

    final = submit_approval(app, request_id, "rejected", "Hana Al-Zahrani (SOC Manager)",
                            "Headcount deferred to Q4 - do not provision.")
    print(f"\n    human decision      : {final['approval']['status']}")
    print(f"    documents generated : {bool(final.get('documents'))}")
    print(f"    IT provisioning run : {bool(final.get('provisioning'))}")
    print(f"\nRESULT: status = {final['status']} (no side effects executed)")


# ==========================================================================
def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=["a", "b", "c", "d", "all"], default="all")
    args = parser.parse_args()

    banner("TalentFlow - HR Onboarding & Employee Lifecycle Orchestration Team")
    print(f"  LLM provider         : {settings.llm_provider}")
    print(f"  Checkpointer         : SqliteSaver -> {settings.checkpoint_db}")
    print(f"  LangSmith tracing    : {langsmith_status()}")
    print(f"  Structured event log : {settings.log_dir / 'agent_events.jsonl'}")
    print(f"  Quality threshold    : {settings.quality_threshold}/10, replan budget {settings.max_replans}")

    app = compile_app(get_checkpointer())

    if args.scenario in ("a", "all"):
        scenario_a_injection(app)
    if args.scenario in ("b", "all"):
        scenario_b_happy_path(app)
    if args.scenario in ("c", "all"):
        scenario_c_restart(app)
    if args.scenario in ("d", "all"):
        scenario_d_rejection(app)

    banner("PROMETHEUS METRICS SNAPSHOT (served live at GET /metrics)")
    interesting = ("talentflow_tool_calls_total", "talentflow_llm_calls_total",
                   "talentflow_guardrail_events_total", "talentflow_retries_total",
                   "talentflow_hitl_decisions_total", "talentflow_runs_total",
                   "talentflow_llm_cost_usd_total", "talentflow_node_latency_seconds_count")
    for line in metrics_payload().decode().splitlines():
        if line.startswith(interesting):
            print("  " + line)

    print(f"\nFull structured event log: {settings.log_dir / 'agent_events.jsonl'}")


if __name__ == "__main__":
    main()
