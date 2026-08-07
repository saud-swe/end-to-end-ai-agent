"""Specialised agents. Each has one named responsibility and its own tool scope."""

from .base import BaseAgent
from .compliance_reviewer import ComplianceReviewerAgent
from .document_agent import DocumentAgent
from .intake_guard import IntakeGuardAgent
from .it_provisioning import ITProvisioningAgent
from .profiler import ProfilerAgent
from .training_planner import TrainingPlannerAgent

__all__ = [
    "BaseAgent",
    "IntakeGuardAgent",
    "ProfilerAgent",
    "TrainingPlannerAgent",
    "ComplianceReviewerAgent",
    "DocumentAgent",
    "ITProvisioningAgent",
]

AGENT_ROSTER = {
    "IntakeGuardAgent": "Security & Data Protection",
    "ProfilerAgent": "Candidate Capability Analysis",
    "TrainingPlannerAgent": "Learning Plan Design (ReAct)",
    "ComplianceReviewerAgent": "Policy Compliance & Quality Evaluation (Reflexion)",
    "DocumentAgent": "HR Document Generation",
    "ITProvisioningAgent": "Workspace Provisioning & Enrolment",
    "HRCoordinator": "Central coordinator (the graph itself + routing functions)",
}
