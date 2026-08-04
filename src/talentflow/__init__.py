"""
TalentFlow - HR Onboarding & Employee Lifecycle Orchestration Team.

Capstone project for *Advanced Agentic AI Systems Engineering* (SDAIA Academy).
Implements Day-5 capstone Idea 3 as a LangGraph multi-agent system with
guardrails, structured observability, SQLite checkpointing, a human-in-the-loop
approval interrupt, and a containerised deployment.
"""

__version__ = "1.0.0"

from .config import settings
from .state import OnboardingState, new_state

__all__ = ["settings", "OnboardingState", "new_state", "__version__"]
