"""Observability. "Loops that cannot be observed cannot be improved."

Every LLM call, every tool call, every decision and every dollar lands in a
JSONL trace. The dashboard and the notebook both read this file -- no numbers
anywhere in this project are typed in by hand.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass
class Ledger:
    """Running token/cost accounting. The budget guardrail reads this."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    usd: float = 0.0
    by_model: dict[str, dict[str, float]] = field(default_factory=dict)

    def add(self, model: str, prompt: int, completion: int, usd: float) -> None:
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.usd += usd
        slot = self.by_model.setdefault(
            model, {"prompt_tokens": 0, "completion_tokens": 0, "usd": 0.0, "calls": 0}
        )
        slot["prompt_tokens"] += prompt
        slot["completion_tokens"] += completion
        slot["usd"] += usd
        slot["calls"] += 1


class Trace:
    """Append-only JSONL event log, plus an optional live subscriber (the TUI)."""

    def __init__(self, path: Path, run_id: str, sink: Callable[[dict], None] | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.ledger = Ledger()
        self.sink = sink
        self._lock = threading.Lock()
        self._t0 = time.time()

    def emit(self, kind: str, **fields: Any) -> dict:
        event = {
            "run_id": self.run_id,
            "ts": round(time.time() - self._t0, 3),
            "kind": kind,
            **fields,
        }
        with self._lock:
            with self.path.open("a") as handle:
                handle.write(json.dumps(event, default=str) + "\n")
        if self.sink:
            self.sink(event)
        return event

    def record_llm(
        self, model: str, role: str, prompt_tokens: int, completion_tokens: int, usd: float, **extra
    ) -> None:
        self.ledger.add(model, prompt_tokens, completion_tokens, usd)
        self.emit(
            "llm_call",
            model=model,
            role=role,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            usd=round(usd, 6),
            cumulative_usd=round(self.ledger.usd, 6),
            **extra,
        )

    @property
    def elapsed(self) -> float:
        return time.time() - self._t0


def read_trace(path: Path | str) -> list[dict]:
    """Load a trace back. Used by the dashboard and the notebook."""
    lines = Path(path).read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]
