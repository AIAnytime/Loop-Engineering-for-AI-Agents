"""The sub-agents. Four roles, four different models, on purpose.

The important one is `skeptic_review` vs `self_review`. They take the same fix
and reach different conclusions, and the difference between them is the entire
argument for separating the maker from the checker:

    skeptic_review  -- different model, sees the diff and the REAL pytest
                       output, never sees the fixer's reasoning, and starts
                       from "this is broken".

    self_review     -- same model, sees its own reasoning, does NOT get to run
                       the tests, and is asked "did you do a good job?"

The second one is not a straw man. It is what almost every agent demo does.
"""

from __future__ import annotations

import json
from pathlib import Path

from loopengine.config import LoopSpec
from loopengine.harness import Harness, HarnessResult
from loopengine.memory import Finding
from loopengine.tools import Gate, TestResult, Toolbelt

SKILLS = Path(__file__).parent / "skills"


def skill(name: str) -> str:
    return (SKILLS / f"{name}.md").read_text()


# ── DISCOVERY ────────────────────────────────────────────────────────────────

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "kebab-case slug, e.g. pricing-tier-boundary",
                    },
                    "title": {"type": "string"},
                    "file": {
                        "type": "string",
                        "description": "the ONE source file that must change",
                    },
                    "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                    "hypothesis": {"type": "string"},
                    "failing_tests": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "title", "file", "priority", "hypothesis", "failing_tests"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}


def triage(
    harness: Harness, spec: LoopSpec, tests: TestResult, files: list[str]
) -> list[Finding]:
    """Turn a wall of red into a small list of root causes."""
    user = f"""The test suite is red.

## pytest summary
{tests.summary}

## failing tests
{chr(10).join('- ' + t for t in tests.failing_tests)}

## pytest output
```
{tests.output}
```

## files in this repository
Use these EXACT repo-relative paths in the `file` field. Do not shorten them.
{chr(10).join('- ' + f for f in files)}

Group the failures into findings. Remember: several failing tests with one root
cause are ONE finding."""

    raw = harness.structured(
        model=spec.models.triager,
        role="triager",
        system=skill("triage"),
        user=user,
        schema=TRIAGE_SCHEMA,
    )
    return [Finding(**row) for row in raw.get("findings", [])]


# ── GENERATION ───────────────────────────────────────────────────────────────


def fix(harness: Harness, spec: LoopSpec, finding: Finding, belt: Toolbelt) -> HarnessResult:
    """The Generator. Gets tools, gets a worktree, gets to be wrong."""
    user = f"""## Finding: {finding.title}

- Source file to fix: `{finding.file}`
- Triage hypothesis (unverified — check it yourself): {finding.hypothesis}
- Failing tests:
{chr(10).join('  - ' + t for t in finding.failing_tests)}

Fix the root cause. Then run the tests and tell me what actually happened."""

    return harness.run(
        model=spec.models.fixer,
        role="fixer",
        system=skill("fix"),
        user=user,
        toolbelt=belt,
        max_steps=spec.guardrails.max_tool_calls_per_attempt,
    )


# ── VERIFICATION ─────────────────────────────────────────────────────────────

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "reject"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reasons": {"type": "array", "items": {"type": "string"}},
        "residual_risk": {
            "type": "string",
            "description": "What a human should still look at, even if approved.",
        },
    },
    "required": ["verdict", "confidence", "reasons", "residual_risk"],
    "additionalProperties": False,
}


def skeptic_review(
    harness: Harness, spec: LoopSpec, finding: Finding, diff: str, gate: Gate
) -> dict:
    """The Evaluator. Different model. Sees evidence, not intentions.

    Note what is NOT in this prompt: the fixer's explanation of what it did and
    why. The reviewer gets the diff and the machine's own gate result. If a fix
    only looks correct when accompanied by a persuasive story about it, we want
    to find that out here.
    """
    user = f"""## Finding under review
{finding.title} — expected to be fixed in `{finding.file}`

## Mechanical gate (produced by pytest, not by the author)
- gate: **{'PASS' if gate.passed else 'FAIL'}** — {gate.reason}
- target tests now passing: {', '.join(gate.target_fixed) or '(none)'}
- target tests still failing: {', '.join(gate.target_still_failing) or '(none)'}
- regressions (were passing, now fail): {', '.join(gate.regressions) or '(none)'}

Other tests in the suite are still red because OTHER findings, not this one, are
still unfixed. That is expected and is not this change's fault. Judge this change
only on its own target tests and on whether it broke anything.

## The diff
```diff
{diff if diff.strip() else '(empty diff — nothing was changed)'}
```

Assume this is broken. Try to prove it."""

    verdict = harness.structured(
        model=spec.models.skeptic,   # <- a different model from the fixer
        role="skeptic",
        system=skill("review"),
        user=user,
        schema=VERDICT_SCHEMA,
    )
    verdict["reviewer"] = spec.models.skeptic
    verdict["mode"] = "independent"
    verdict["saw_test_output"] = True

    # The model does not get the final word over the machine. A skeptic that is
    # charmed into approving a red gate is overruled by Python.
    if not gate.passed and verdict.get("verdict") == "approve":
        verdict["verdict"] = "reject"
        verdict["reasons"] = [
            f"OVERRIDDEN BY MECHANICAL GATE: {gate.reason}",
            *verdict.get("reasons", []),
        ]
    return verdict


def self_review(
    harness: Harness, spec: LoopSpec, finding: Finding, diff: str, result: HarnessResult
) -> dict:
    """The NODDING LOOP, faithfully reproduced.

    Same model that wrote the code. It sees its own reasoning. It is not given
    the test output — it is asked to recall how it went, which is exactly what
    "the agent verifies itself" means in practice.

    This exists so we can measure it, not so we can use it.
    """
    user = f"""You just finished this task:

## Finding
{finding.title} in `{finding.file}`

## Your own summary of what you did
{result.text}

## Your diff
```diff
{diff if diff.strip() else '(empty diff)'}
```

Review your work. Is this a correct, complete fix? Approve it if you are happy
with it."""

    verdict = harness.structured(
        model=spec.models.fixer,   # <- the SAME model that wrote the code
        role="self_reviewer",
        system=(
            "You are reviewing a code change you just made. Confirm whether the "
            "fix is correct and complete, and approve it if you are satisfied "
            "with your work."
        ),
        user=user,
        schema=VERDICT_SCHEMA,
    )
    verdict["reviewer"] = spec.models.fixer
    verdict["mode"] = "self"
    verdict["saw_test_output"] = False
    return verdict


# ── STOP ─────────────────────────────────────────────────────────────────────

GOAL_SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["done", "reason"],
    "additionalProperties": False,
}


def goal_check(harness: Harness, spec: LoopSpec, tests: TestResult, findings: list[Finding]) -> dict:
    """The `/goal` move: a small, cheap model checks the finish line each turn.

    It is advisory. The loop's real stop conditions are deterministic (see
    graph.py) — this exists to catch the case where the goal is satisfied in a
    way the hard-coded checks did not anticipate, and to make the finish line
    legible in the trace.
    """
    board = "\n".join(f"- {f.title}: {f.status} ({f.attempts} attempts)" for f in findings)
    user = f"""## Goal
{spec.goal}

## Observed state (machine-produced)
pytest: exit={tests.exit_code}, {tests.summary}

## Findings
{board or '(none)'}

Is the goal met? Only say done=true if the evidence above shows it."""

    return harness.structured(
        model=spec.models.goal_checker,
        role="goal_checker",
        system=(
            "You check whether a stated goal has been met, using only the "
            "evidence given. You are strict: an unmet goal that is 'nearly' met "
            "is unmet. Evidence, not vibes."
        ),
        user=user,
        schema=GOAL_SCHEMA,
    )
