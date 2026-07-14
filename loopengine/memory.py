"""The memory layer. "The agent forgets. The repo doesn't."

Nothing important is allowed to live only in a conversation. Findings, attempts,
verdicts and escalations are all written to disk, so that turn N+1 can be run by
a completely fresh process -- or tomorrow, by a different model -- and still know
what happened.

This is the cure for the Amnesiac Loop (triaging the same bug again every
morning). It is also what makes the loop restartable after a crash.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

Status = str  # open | in_progress | merged | escalated | abandoned


@dataclass
class Finding:
    """One root cause. The unit of work that crosses turn boundaries."""

    id: str
    title: str
    file: str
    priority: str
    hypothesis: str
    failing_tests: list[str] = field(default_factory=list)
    status: Status = "open"
    attempts: int = 0
    protected: bool = False
    protected_reason: str | None = None
    worktree: str | None = None
    commit: str | None = None
    verdicts: list[dict] = field(default_factory=list)
    escalation_reason: str | None = None

    @property
    def slug(self) -> str:
        return self.id


class Memory:
    """Disk-backed state for the loop. Plain files on purpose -- they are
    readable by a human, diffable in git, and survive the process."""

    def __init__(self, root: Path, state_dir: str, inbox_dir: str):
        self.root = Path(root)
        self.state_dir = self.root / state_dir
        self.inbox_dir = self.root / inbox_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.findings_path = self.state_dir / "findings.json"
        self.triage_path = self.state_dir / "triage.md"

    # -- findings --------------------------------------------------------------

    def load_findings(self) -> list[Finding]:
        if not self.findings_path.exists():
            return []
        return [Finding(**row) for row in json.loads(self.findings_path.read_text())]

    def save_findings(self, findings: list[Finding]) -> None:
        self.findings_path.write_text(
            json.dumps([asdict(f) for f in findings], indent=2)
        )
        self._write_triage_board(findings)

    def _write_triage_board(self, findings: list[Finding]) -> None:
        """The human-readable board. This is what you actually read with coffee."""
        icon = {
            "open": "( )",
            "in_progress": "(~)",
            "merged": "(x)",
            "escalated": "(!)",
            "abandoned": "(-)",
        }
        lines = [
            "# Triage board",
            "",
            f"_updated {datetime.now(timezone.utc).isoformat(timespec='seconds')}_",
            "",
            "| | finding | file | priority | status | attempts |",
            "|---|---|---|---|---|---|",
        ]
        for f in findings:
            lines.append(
                f"| {icon.get(f.status, '?')} | {f.title} | `{f.file}` | "
                f"{f.priority} | **{f.status}** | {f.attempts} |"
            )
        escalated = [f for f in findings if f.status == "escalated"]
        if escalated:
            lines += ["", "## Waiting on a human", ""]
            for f in escalated:
                lines.append(f"- **{f.title}** — {f.escalation_reason}")
        self.triage_path.write_text("\n".join(lines) + "\n")

    # -- the human gate --------------------------------------------------------

    def escalate(self, finding: Finding, reason: str, context: dict) -> Path:
        """Hand this back to a person, in a form they can act on in 30 seconds.

        A loop that escalates by saying "failed" has just moved the work, not
        done any. The template below is the one thing that makes a human gate
        cheap enough to actually keep.
        """
        finding.status = "escalated"
        finding.escalation_reason = reason

        body = f"""# Human review required: {finding.title}

**Why this stopped here:** {reason}

## Goal
{context.get('goal', '')}

## Current state
- File: `{finding.file}`
- Priority: {finding.priority}
- Failing tests:
{chr(10).join(f'  - `{t}`' for t in finding.failing_tests) or '  - (none recorded)'}
- Attempts made by the loop: {finding.attempts}

## What the loop tried
{context.get('tried', '_Nothing — this was refused before any code was written._')}

## What the loop could NOT decide
{context.get('undecidable', 'Requires a judgement the loop is not authorised to make.')}

## Options
{context.get('options', '''A. Apply the fix by hand, in a reviewed PR.
B. Widen the guardrail to let the loop touch this path (think hard about this).
C. Accept the defect and record why.''')}

## Recommendation
{context.get('recommendation', 'A — a human should own changes in this path.')}

---
_Raised by `{context.get('loop_name', 'loop')}` at {datetime.now(timezone.utc).isoformat(timespec='seconds')}. The loop did not modify this file._
"""
        path = self.inbox_dir / f"{finding.id}.md"
        path.write_text(body)
        return path

    # -- episodic log ----------------------------------------------------------

    def append_journal(self, entry: str) -> None:
        with (self.state_dir / "journal.md").open("a") as handle:
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            handle.write(f"- `{stamp}` {entry}\n")
