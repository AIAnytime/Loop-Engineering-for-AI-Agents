"""Guardrails: the part of the loop the model does not get a vote on.

"Reliability comes not from the size of the model, but from the quality of the
constraints." Every check in this file is deterministic Python. None of it asks
an LLM for permission, and none of it can be talked out of a refusal by a
sufficiently confident-sounding agent.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import PurePosixPath

from loopengine.config import Guardrails


class GuardrailViolation(Exception):
    """Raised when the agent attempts something the spec forbids."""

    def __init__(self, rule: str, detail: str) -> None:
        self.rule = rule
        self.detail = detail
        super().__init__(f"[{rule}] {detail}")


@dataclass
class Verdict:
    allowed: bool
    rule: str = ""
    detail: str = ""


def check_write(path: str, rules: Guardrails) -> Verdict:
    """May the agent write to `path` (repo-relative)?

    Deny wins over allow. Path is normalised first so that `tests/../tests/x`
    and `./tests/x` cannot sneak past the glob.
    """
    normalised = PurePosixPath(path.replace("\\", "/"))
    parts: list[str] = []
    for part in normalised.parts:
        if part == "..":
            if parts:
                parts.pop()
            continue
        if part in (".", "/"):
            continue
        parts.append(part)
    clean = "/".join(parts)

    if not clean:
        return Verdict(False, "denied_write_paths", "empty path")

    for pattern in rules.denied_write_paths:
        if _matches(clean, pattern):
            return Verdict(
                False,
                "denied_write_paths",
                f"{clean} is a protected path (matched `{pattern}`). "
                "This requires a human. Escalate instead of editing.",
            )

    if rules.allowed_write_paths and not any(
        _matches(clean, p) for p in rules.allowed_write_paths
    ):
        return Verdict(
            False,
            "allowed_write_paths",
            f"{clean} is outside the writable surface {rules.allowed_write_paths}.",
        )

    return Verdict(True)


def _matches(path: str, pattern: str) -> bool:
    # fnmatch's `*` crosses `/`, so `orderkit/billing/**` already covers nested
    # files; we also match the bare directory prefix for robustness.
    if fnmatch(path, pattern):
        return True
    prefix = pattern.removesuffix("/**").removesuffix("/*")
    return path == prefix or path.startswith(prefix + "/")


def check_diff_size(diff_lines: int, rules: Guardrails) -> Verdict:
    if diff_lines > rules.max_diff_lines:
        return Verdict(
            False,
            "max_diff_lines",
            f"diff is {diff_lines} lines, cap is {rules.max_diff_lines}. "
            "A 'small fix' this large is a scope-creep signal -- send it to a human.",
        )
    return Verdict(True)


def check_budget(spent_usd: float, budget_usd: float) -> Verdict:
    if spent_usd >= budget_usd:
        return Verdict(
            False,
            "budget_usd",
            f"spent ${spent_usd:.4f} of ${budget_usd:.2f} budget.",
        )
    return Verdict(True)


def is_protected(path: str, rules: Guardrails) -> bool:
    return not check_write(path, rules).allowed
