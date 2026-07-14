"""Load the loop spec. The spec is the artifact; the code just enforces it."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_api_key() -> str:
    """Resolve the OpenAI key from env, then .env, then interactive prompt.

    The .env in this project is written as `OPENAI_API_KEY = "sk-..."` (spaces,
    quotes), which python-dotenv handles but a naive split does not.
    """
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        try:
            from dotenv import dotenv_values

            key = dotenv_values(REPO_ROOT / ".env").get("OPENAI_API_KEY")
        except ImportError:
            pass
    if not key:
        from getpass import getpass

        key = getpass("OPENAI_API_KEY: ")
    return key.strip().strip('"').strip("'")


@dataclass
class StopConditions:
    all_findings_resolved: bool = True
    max_iterations: int = 12
    max_attempts_per_finding: int = 3
    budget_usd: float = 2.00
    max_wall_clock_seconds: int = 900


@dataclass
class Guardrails:
    denied_write_paths: list[str] = field(default_factory=list)
    allowed_write_paths: list[str] = field(default_factory=list)
    max_diff_lines: int = 120
    max_tool_calls_per_attempt: int = 24
    require_human_review_before_merge: bool = True


@dataclass
class Models:
    triager: str = "gpt-5.4-nano"
    fixer: str = "gpt-5.5"
    skeptic: str = "gpt-5.4"
    goal_checker: str = "gpt-5.4-mini"


@dataclass
class LoopSpec:
    name: str
    goal: str
    stop: StopConditions
    guardrails: Guardrails
    models: Models
    pricing: dict[str, dict[str, float]]
    verification: dict[str, Any]
    persistence: dict[str, str]
    schedule: dict[str, Any]
    raw: dict[str, Any]

    @classmethod
    def load(cls, path: Path | str = REPO_ROOT / "loop.yaml") -> "LoopSpec":
        raw = yaml.safe_load(Path(path).read_text())
        return cls(
            name=raw["name"],
            goal=raw["goal"].strip(),
            stop=StopConditions(**raw["stop_conditions"]),
            guardrails=Guardrails(**raw["guardrails"]),
            models=Models(**raw["models"]),
            pricing=raw["pricing"],
            verification=raw["verification"],
            persistence=raw["persistence"],
            schedule=raw["schedule"],
            raw=raw,
        )

    def cost_of(self, model: str, prompt_tokens: int, completion_tokens: int) -> float:
        rate = self.pricing.get(model)
        if not rate:
            return 0.0
        return (
            prompt_tokens * rate["input"] + completion_tokens * rate["output"]
        ) / 1_000_000
