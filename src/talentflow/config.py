"""Central configuration. Everything is environment-driven; no secrets in code."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _path(name: str, default: Path) -> Path:
    raw = os.getenv(name)
    return Path(raw) if raw else default


@dataclass
class Settings:
    # --- LLM ---------------------------------------------------------------
    groq_api_key: str = field(default_factory=lambda: os.getenv("GROQ_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "llama-3.3-70b-versatile"))
    llm_temperature: float = field(default_factory=lambda: float(os.getenv("LLM_TEMPERATURE", "0")))
    # Groq llama-3.3-70b list price at time of writing (USD per 1K tokens).
    usd_per_1k_prompt_tokens: float = field(
        default_factory=lambda: float(os.getenv("USD_PER_1K_PROMPT_TOKENS", "0.00059"))
    )
    usd_per_1k_completion_tokens: float = field(
        default_factory=lambda: float(os.getenv("USD_PER_1K_COMPLETION_TOKENS", "0.00079"))
    )
    llm_max_retries: int = field(default_factory=lambda: int(os.getenv("LLM_MAX_RETRIES", "2")))

    # --- Graph behaviour ---------------------------------------------------
    quality_threshold: int = field(default_factory=lambda: int(os.getenv("QUALITY_THRESHOLD", "7")))
    max_replans: int = field(default_factory=lambda: int(os.getenv("MAX_REPLANS", "2")))
    max_react_steps: int = field(default_factory=lambda: int(os.getenv("MAX_REACT_STEPS", "6")))
    max_provision_attempts: int = field(
        default_factory=lambda: int(os.getenv("MAX_PROVISION_ATTEMPTS", "3"))
    )
    injection_block_threshold: int = field(
        default_factory=lambda: int(os.getenv("INJECTION_BLOCK_THRESHOLD", "50"))
    )

    # --- Chaos / demo switches --------------------------------------------
    simulate_provisioning_failure: bool = field(
        default_factory=lambda: _bool("SIMULATE_PROVISIONING_FAILURE", True)
    )

    # --- Paths -------------------------------------------------------------
    data_dir: Path = field(default_factory=lambda: _path("DATA_DIR", PROJECT_ROOT / "data"))
    log_dir: Path = field(default_factory=lambda: _path("LOG_DIR", PROJECT_ROOT / "logs"))
    artifact_dir: Path = field(default_factory=lambda: _path("ARTIFACT_DIR", PROJECT_ROOT / "artifacts"))
    checkpoint_db: Path = field(
        default_factory=lambda: _path("CHECKPOINT_DB", PROJECT_ROOT / "data" / "checkpoints.sqlite")
    )
    it_system_db: Path = field(
        default_factory=lambda: _path("IT_SYSTEM_DB", PROJECT_ROOT / "data" / "it_system.sqlite")
    )

    console_logs: bool = field(default_factory=lambda: _bool("CONSOLE_LOGS", True))

    @property
    def llm_provider(self) -> str:
        """``groq`` when a key is configured, otherwise the deterministic local engine."""
        return "groq" if self.groq_api_key else "local-deterministic"


settings = Settings()
