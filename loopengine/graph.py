"""Layer 4: THE LOOP.

    DISCOVERY -> SELECT -> HANDOFF -> GENERATION -> VERIFICATION -> PERSISTENCE
                   ^                                                     |
                   +-----------------------------------------------------+
                   |
                   +--> ESCALATE (human gate) --+
                   |                            |
                   +----------------------------+
                   |
                   +--> END (a stop condition fired)

Each node is one of the five moves. Drop any one of them and the loop fails in a
specific, named way:

    no VERIFICATION -> nodding loop   (it grades its own homework)
    no PERSISTENCE  -> amnesiac loop  (it re-triages the same bug tomorrow)
    no SCHEDULING   -> manual loop    (it only runs when you run it)
    no DISCOVERY    -> blind loop     (a human still hands it the work)
    no HANDOFF      -> tangled loop   (parallel agents overwrite each other)

`select` is the dispatcher, and it is where the stop conditions live. Every one
of them is a plain Python comparison against a machine-produced number. Not one
of them asks the model whether it thinks it is finished.
"""

from __future__ import annotations

import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from openai import OpenAI

from loopengine import agents, tools
from loopengine.config import LoopSpec
from loopengine.guardrails import check_budget, check_diff_size, check_write
from loopengine.harness import Harness, HarnessResult
from loopengine.memory import Finding, Memory
from loopengine.tools import TestResult, Toolbelt
from loopengine.trace import Trace

PRIORITY = {"high": 0, "medium": 1, "low": 2}


class LoopState(TypedDict, total=False):
    findings: list[Finding]
    current: Finding | None
    last_result: HarnessResult | None
    iteration: int
    tests: TestResult
    baseline_failing: list[str]   # what was already red on main, before we touched anything
    next_action: str          # handoff | escalate | done
    stop_reason: str
    started_at: float
    merged: list[str]
    escalated: list[str]


class LoopEngine:
    """Owns the graph, the sandbox, the memory and the trace for one run."""

    def __init__(
        self,
        spec: LoopSpec,
        repo: Path,
        client: OpenAI,
        trace: Trace,
        *,
        verify_mode: Literal["skeptic", "self"] = "skeptic",
        python: str | None = None,
    ):
        self.spec = spec
        self.repo = Path(repo)
        self.client = client
        self.trace = trace
        self.verify_mode = verify_mode
        self.python = python
        self.harness = Harness(client, spec, trace)
        self.memory = Memory(
            self.repo, spec.persistence["state_dir"], spec.persistence["inbox_dir"]
        )
        self.worktree_root = self.repo / spec.persistence["worktree_dir"]
        self.graph = self._build()

    # ── MOVE 1: DISCOVERY ────────────────────────────────────────────────────

    def discover(self, state: LoopState) -> LoopState:
        """The loop decides what to work on. Nobody hands it a ticket."""
        self.trace.emit("move", move="DISCOVERY", detail="running suite to find work")
        tests = tools.run_tests(self.repo, python=self.python)
        self.trace.emit(
            "observation", source="pytest", scope="main",
            green=tests.green, passed=tests.passed, failed=tests.failed,
            failing_tests=tests.failing_tests,
        )

        known = {f.id: f for f in self.memory.load_findings()}
        base: LoopState = {
            "tests": tests, "iteration": 0, "started_at": time.time(),
            "merged": [], "escalated": [], "current": None, "last_result": None,
            # Snapshot of what was already broken. Any test failing later that is
            # NOT in here is a regression the loop caused.
            "baseline_failing": tests.failing_tests,
        }
        if tests.green:
            findings = list(known.values())
            self.memory.save_findings(findings)
            return {**base, "findings": findings}

        files = tools.source_files(self.repo)
        for finding in agents.triage(self.harness, self.spec, tests, files):
            # Never let a model-supplied string reach a security check unresolved.
            resolved = tools.resolve_path(self.repo, finding.file)
            if resolved is None:
                finding.protected = True
                finding.protected_reason = (
                    f"Triage named `{finding.file}`, which does not resolve to a "
                    "file in this repository. The loop will not guess which file "
                    "was meant."
                )
            else:
                finding.file = resolved
                verdict = check_write(resolved, self.spec.guardrails)
                finding.protected = not verdict.allowed
                finding.protected_reason = verdict.detail or None

            if finding.id in known:
                # Disk wins on status. This is what stops the loop from
                # re-opening a finding it already escalated yesterday.
                prior = known[finding.id]
                finding.status = prior.status
                finding.attempts = prior.attempts
                finding.verdicts = prior.verdicts
                finding.escalation_reason = prior.escalation_reason
            known[finding.id] = finding

        findings = list(known.values())
        self.memory.save_findings(findings)
        self.trace.emit(
            "triage",
            findings=[
                {"id": f.id, "title": f.title, "file": f.file,
                 "priority": f.priority, "protected": f.protected}
                for f in findings
            ],
        )
        return {**base, "findings": findings}

    # ── DISPATCH + STOP CONDITIONS ───────────────────────────────────────────

    def select(self, state: LoopState) -> LoopState:
        """Pick the next finding, or stop. All stop conditions are evaluated here,
        against real numbers, before any money is spent on the next turn."""
        findings = state["findings"]
        iteration = state.get("iteration", 0)

        budget = check_budget(self.trace.ledger.usd, self.spec.stop.budget_usd)
        if not budget.allowed:
            return self._stop(state, f"budget_exhausted ({budget.detail})")

        elapsed = time.time() - state.get("started_at", time.time())
        if elapsed > self.spec.stop.max_wall_clock_seconds:
            return self._stop(state, f"wall_clock_exceeded ({elapsed:.0f}s)")

        if iteration >= self.spec.stop.max_iterations:
            return self._stop(state, f"max_iterations ({iteration})")

        # Out of attempts -> a human gets it. Do not grind.
        for finding in findings:
            if (
                finding.status == "open"
                and finding.attempts >= self.spec.stop.max_attempts_per_finding
            ):
                return {"current": finding, "next_action": "escalate"}

        for finding in sorted(findings, key=lambda f: PRIORITY.get(f.priority, 1)):
            if finding.status != "open":
                continue
            # A protected finding never reaches a worktree. We don't dispatch an
            # agent, watch it get refused, and call that a guardrail. It is
            # routed to a human before a single token is spent on it.
            action = "escalate" if finding.protected else "handoff"
            return {"current": finding, "next_action": action}

        return self._stop(state, "all_findings_resolved")

    def _stop(self, state: LoopState, reason: str) -> LoopState:
        self.trace.emit(
            "stop", reason=reason,
            iterations=state.get("iteration", 0),
            usd=round(self.trace.ledger.usd, 4),
        )
        return {"next_action": "done", "stop_reason": reason, "current": None}

    # ── THE HUMAN GATE ───────────────────────────────────────────────────────

    def escalate(self, state: LoopState) -> LoopState:
        """The loop's most important capability is stopping."""
        finding = state["current"]
        assert finding is not None

        if finding.protected:
            reason = finding.protected_reason or f"`{finding.file}` is protected."
            undecidable = (
                "This path is off-limits to the loop by policy. Changing it is a "
                "decision about blast radius, and a human owns that decision."
            )
        else:
            reason = (
                f"Gave up after {finding.attempts} attempts "
                f"(cap is {self.spec.stop.max_attempts_per_finding})."
            )
            undecidable = "The loop could not produce a fix that survived review."

        path = self.memory.escalate(
            finding, reason,
            {
                "goal": self.spec.goal,
                "loop_name": self.spec.name,
                "tried": self._attempt_history(finding),
                "undecidable": undecidable,
            },
        )
        self.trace.emit(
            "human_gate", finding=finding.id, reason=reason,
            inbox=str(path.relative_to(self.repo)), protected=finding.protected,
        )
        self.memory.append_journal(f"ESCALATED {finding.id}: {reason}")
        self.memory.save_findings(state["findings"])
        return {
            "findings": state["findings"],
            "current": None,
            "iteration": state.get("iteration", 0) + 1,
            "escalated": [*state.get("escalated", []), finding.id],
        }

    # ── MOVE 2: HANDOFF ──────────────────────────────────────────────────────

    def handoff(self, state: LoopState) -> LoopState:
        """An isolated git worktree per unit of work. Cure for the tangled loop."""
        finding = state["current"]
        assert finding is not None
        path = tools.add_worktree(self.repo, self.worktree_root, finding.slug)
        finding.worktree = str(path.relative_to(self.repo))
        finding.status = "in_progress"
        finding.attempts += 1
        self.trace.emit(
            "move", move="HANDOFF", finding=finding.id,
            detail=f"{finding.worktree} on branch loop/{finding.slug}",
        )
        self.memory.save_findings(state["findings"])
        return {"findings": state["findings"], "current": finding}

    # ── MOVE 3: GENERATION ───────────────────────────────────────────────────

    def generate(self, state: LoopState) -> LoopState:
        """The Generator writes code. It does not get to decide if it is good."""
        finding = state["current"]
        assert finding is not None
        worktree = self.repo / str(finding.worktree)

        self.trace.emit(
            "move", move="GENERATION", finding=finding.id,
            detail=f"{self.spec.models.fixer}, attempt {finding.attempts}",
        )
        belt = Toolbelt(worktree, self.spec.guardrails, python=self.python)
        result = agents.fix(self.harness, self.spec, finding, belt)

        if belt.violations:
            self.trace.emit(
                "guardrail_violation", finding=finding.id, attempts=belt.violations
            )
        return {
            "findings": state["findings"], "current": finding, "last_result": result,
        }

    # ── MOVE 4: VERIFICATION ─────────────────────────────────────────────────

    def verify(self, state: LoopState) -> LoopState:
        """Two gates: a machine, then a skeptic who is a different model.

        In `self` mode we remove both and let the author grade itself, so the
        two can be measured against each other. That mode is the anti-pattern.
        """
        finding = state["current"]
        assert finding is not None
        worktree = self.repo / str(finding.worktree)
        diff = tools.diff(worktree)
        diff_lines = tools.diff_line_count(worktree)

        if self.verify_mode == "self":
            # THE NODDING LOOP: no mechanical gate at all. The model that wrote
            # the code reports on the code, and the loop believes it.
            verdict = agents.self_review(
                self.harness, self.spec, finding, diff, state["last_result"]
            )
            verdict["diff_lines"] = diff_lines
            verdict["mechanical_green"] = None  # never checked
            finding.verdicts.append(verdict)
            self.trace.emit(
                "move", move="VERIFICATION", finding=finding.id, mode="self",
                verdict=verdict.get("verdict"), reviewer=verdict.get("reviewer"),
                mechanical_gate="SKIPPED",
            )
            return {"findings": state["findings"], "current": finding}

        # Gate 1 — mechanical, and SCOPED to this finding. pytest in the
        # worktree, judged against the baseline. Cannot be argued with.
        gate = tools.evaluate_fix(
            worktree, finding.failing_tests, set(state["baseline_failing"]), python=self.python
        )
        self.trace.emit(
            "gate", finding=finding.id, passed=gate.passed, reason=gate.reason,
            target_fixed=gate.target_fixed,
            target_still_failing=gate.target_still_failing,
            regressions=gate.regressions,
        )

        # Gate 2 — size. A "small fix" that isn't small is a scope-creep signal.
        size = check_diff_size(diff_lines, self.spec.guardrails)

        # Gate 3 — a different model, given evidence rather than intentions.
        verdict = agents.skeptic_review(self.harness, self.spec, finding, diff, gate)
        verdict["diff_lines"] = diff_lines
        verdict["mechanical_green"] = gate.passed
        verdict["gate_reason"] = gate.reason

        if not size.allowed:
            verdict["verdict"] = "reject"
            verdict["reasons"] = [size.detail, *verdict.get("reasons", [])]

        finding.verdicts.append(verdict)
        self.trace.emit(
            "move", move="VERIFICATION", finding=finding.id, mode="skeptic",
            verdict=verdict.get("verdict"), reviewer=verdict.get("reviewer"),
            mechanical_green=gate.passed, gate_reason=gate.reason,
            diff_lines=diff_lines, reasons=verdict.get("reasons", []),
        )
        return {"findings": state["findings"], "current": finding}

    # ── MOVE 5: PERSISTENCE ──────────────────────────────────────────────────

    def persist(self, state: LoopState) -> LoopState:
        """Write it down or it did not happen."""
        finding = state["current"]
        assert finding is not None
        worktree = self.repo / str(finding.worktree)
        verdict = finding.verdicts[-1] if finding.verdicts else {"verdict": "reject"}
        merged = list(state.get("merged", []))

        if verdict.get("verdict") == "approve":
            sha = tools.commit(worktree, f"fix({finding.id}): {finding.title}")
            finding.commit = sha
            # Committed to its own branch -- NOT merged to main.
            # `require_human_review_before_merge` is on: the loop's job ends at
            # the door, and a person opens it (`loop merge`).
            finding.status = "approved"
            merged.append(finding.id)
            self.memory.append_journal(
                f"APPROVED {finding.id} -> loop/{finding.slug} @ {sha} (awaiting human merge)"
            )
        else:
            finding.status = "open"   # back in the pool; attempts already incremented
            self.memory.append_journal(
                f"REJECTED {finding.id} (attempt {finding.attempts}): "
                f"{'; '.join(verdict.get('reasons', [])[:2])}"
            )

        self.trace.emit(
            "move", move="PERSISTENCE", finding=finding.id,
            detail=f"status={finding.status} commit={finding.commit}",
        )
        self.memory.save_findings(state["findings"])
        return {
            "findings": state["findings"],
            "current": None,
            "last_result": None,
            "iteration": state.get("iteration", 0) + 1,
            "merged": merged,
        }

    # ── helpers ──────────────────────────────────────────────────────────────

    def _attempt_history(self, finding: Finding) -> str:
        if not finding.verdicts:
            return "_Nothing — refused before any code was written._"
        return "\n".join(
            f"{i}. **{v.get('verdict')}** — {'; '.join(v.get('reasons', [])[:3])}"
            for i, v in enumerate(finding.verdicts, 1)
        )

    # ── graph wiring ─────────────────────────────────────────────────────────

    def _build(self):
        graph = StateGraph(LoopState)
        graph.add_node("discover", self.discover)
        graph.add_node("select", self.select)
        graph.add_node("escalate", self.escalate)
        graph.add_node("handoff", self.handoff)
        graph.add_node("generate", self.generate)
        graph.add_node("verify", self.verify)
        graph.add_node("persist", self.persist)

        graph.add_edge(START, "discover")
        graph.add_edge("discover", "select")
        graph.add_conditional_edges(
            "select",
            lambda s: s.get("next_action", "done"),
            {"handoff": "handoff", "escalate": "escalate", "done": END},
        )
        graph.add_edge("handoff", "generate")
        graph.add_edge("generate", "verify")
        graph.add_edge("verify", "persist")
        graph.add_edge("persist", "select")     # <- the loop closes here
        graph.add_edge("escalate", "select")    # <- and here
        return graph.compile()

    # ── entry point ──────────────────────────────────────────────────────────

    def run(self) -> dict[str, Any]:
        final = self.graph.invoke(
            {"findings": [], "iteration": 0, "merged": [], "escalated": []},
            {"recursion_limit": 250},
        )
        # Ground truth on main, computed by pytest, not claimed by a model.
        truth = tools.run_tests(self.repo, python=self.python)
        summary = {
            "verify_mode": self.verify_mode,
            "stop_reason": final.get("stop_reason", "unknown"),
            "iterations": final.get("iteration", 0),
            "approved": final.get("merged", []),
            "escalated": final.get("escalated", []),
            "usd": round(self.trace.ledger.usd, 4),
            "prompt_tokens": self.trace.ledger.prompt_tokens,
            "completion_tokens": self.trace.ledger.completion_tokens,
            "by_model": self.trace.ledger.by_model,
            "findings": [asdict(f) for f in final.get("findings", [])],
            "main_tests": {
                "green": truth.green, "passed": truth.passed, "failed": truth.failed,
            },
            "elapsed_s": round(self.trace.elapsed, 1),
        }
        self.trace.emit("run_summary", **summary)
        return summary


def merge_approved(spec: LoopSpec, repo: Path, python: str | None = None) -> dict:
    """THE HUMAN GATE, on the way out.

    The loop never calls this. A person does, after reading the diffs. This is
    the "keep one door open" rule: the last step stays manual on purpose.
    """
    memory = Memory(repo, spec.persistence["state_dir"], spec.persistence["inbox_dir"])
    findings = memory.load_findings()
    merged = []
    for finding in findings:
        if finding.status != "approved":
            continue
        tools.git(repo, "merge", "--no-ff", "-q", f"loop/{finding.slug}",
                  "-m", f"merge loop/{finding.slug}")
        finding.status = "merged"
        merged.append(finding.id)
        memory.append_journal(f"HUMAN MERGED {finding.id}")
    memory.save_findings(findings)
    truth = tools.run_tests(repo, python=python)
    return {
        "merged": merged,
        "tests": {"green": truth.green, "passed": truth.passed, "failed": truth.failed,
                  "failing": truth.failing_tests},
    }
