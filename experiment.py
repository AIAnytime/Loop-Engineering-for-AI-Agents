"""THE EXPERIMENT: does the gate actually buy you anything?

Everyone nods along at "don't let the agent grade its own homework." Fine. But
what does it cost you to skip it, in numbers?

Two arms, identical in every respect except verification:

    A. GATED    -- pytest (scoped to the finding) + a skeptical review by a
                   DIFFERENT model that never sees the fixer's reasoning.
    B. NODDING  -- no pytest gate at all. The model that wrote the code is asked
                   whether the code is good, and the loop believes the answer.

Both arms get the SAME generator, the same repo, the same guardrails, the same
budget. The only variable is who says "done".

The generator is deliberately turned DOWN (a small model, by default) — because
with a strong model both arms mostly succeed and the gate looks like ceremony.
The gate is not there for the easy case. It is there for the case where your
generator is having a bad day, and the entire question is whether your loop
NOTICES. That is the real claim being tested:

    "Reliability comes not from the size of the model,
     but from the quality of the constraints."   -- Stripe's Minions

GROUND TRUTH is computed afterwards, by us, with pytest — never by asking a
model how it thinks it did. For every finding the loop APPROVED, we independently
check whether the target tests actually pass and whether anything regressed.

    approved & actually green  -> true positive
    approved & actually broken -> FALSE POSITIVE  <- code the loop would have shipped
"""

from __future__ import annotations

import json
import shutil
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

import typer
from openai import OpenAI
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from loopengine import sandbox_seed, tools
from loopengine.config import REPO_ROOT, LoopSpec, load_api_key
from loopengine.graph import LoopEngine
from loopengine.trace import Trace

console = Console()
app = typer.Typer(add_completion=False)


def run_arm(
    name: str, mode: str, fixer: str, spec: LoopSpec, client: OpenAI, root: Path
) -> dict:
    """Run one arm from a fresh seed, then judge it with pytest ourselves."""
    repo = root / f"arm-{name}"
    if repo.exists():
        shutil.rmtree(repo)
    sandbox_seed.seed(repo, force=True)

    spec.models.fixer = fixer   # same generator in both arms

    baseline = tools.run_tests(repo, python=sys.executable)
    trace = Trace(repo / f".loop/trace-{name}.jsonl", run_id=uuid.uuid4().hex[:8])
    engine = LoopEngine(spec, repo, client, trace, verify_mode=mode, python=sys.executable)

    console.print(f"[bold]running arm {name}[/] (verification: {mode}, fixer: {fixer})")
    summary = engine.run()

    # ── ground truth. We compute this. The loop does not get a say. ──────────
    findings = engine.memory.load_findings()
    audited = []
    for finding in findings:
        row = {
            "id": finding.id,
            "file": finding.file,
            "status": finding.status,
            "loop_approved": finding.status == "approved",
            "attempts": finding.attempts,
        }
        if finding.worktree and (repo / finding.worktree).exists():
            gate = tools.evaluate_fix(
                repo / finding.worktree,
                finding.failing_tests,
                set(baseline.failing_tests),
                python=sys.executable,
            )
            row["actually_green"] = gate.passed
            row["ground_truth"] = gate.reason
        else:
            row["actually_green"] = None      # never attempted (escalated)
            row["ground_truth"] = "not attempted"
        audited.append(row)

    approved = [r for r in audited if r["loop_approved"]]
    true_pos = [r for r in approved if r["actually_green"] is True]
    false_pos = [r for r in approved if r["actually_green"] is False]

    # Fixes that were real but the loop threw away (the cost of a strict gate).
    rejected_but_green = [
        r for r in audited if not r["loop_approved"] and r["actually_green"] is True
    ]

    return {
        "arm": name,
        "verify_mode": mode,
        "fixer": fixer,
        "findings": len(audited),
        "approved": len(approved),
        "true_positives": len(true_pos),
        "false_positives": len(false_pos),
        "false_positive_ids": [r["id"] for r in false_pos],
        "escalated": len(summary["escalated"]),
        "rejected_but_actually_green": len(rejected_but_green),
        "usd": summary["usd"],
        "elapsed_s": summary["elapsed_s"],
        "stop_reason": summary["stop_reason"],
        "audit": audited,
        "summary": summary,
    }


@app.command()
def main(
    fixer: str = typer.Option(
        "gpt-5.4-nano",
        help="Generator for BOTH arms. Turned down on purpose — the gate is not "
             "there for the easy case.",
    ),
    trials: int = typer.Option(3, help="Repeats per arm. The nodding loop fails "
                                       "probabilistically, so a rate is the honest "
                                       "unit, not a single run."),
    out: Path = typer.Option(REPO_ROOT / "results/experiment.json"),
):
    client = OpenAI(api_key=load_api_key())
    root = REPO_ROOT / "sandbox"

    console.print(
        Panel(
            "[bold]Same generator. Same repo. Same guardrails.\n"
            "The only difference is who is allowed to say 'done'.[/]\n\n"
            f"[dim]generator: {fixer} · {trials} trial(s) per arm · "
            "ground truth measured afterwards by pytest[/]",
            title="[bold]gated vs nodding[/]", border_style="blue",
        )
    )

    runs: list[dict] = []
    for trial in range(1, trials + 1):
        console.rule(f"[dim]trial {trial}/{trials}[/]")
        runs.append(run_arm(f"gated-{trial}", "skeptic", fixer, LoopSpec.load(), client, root))
        runs.append(run_arm(f"nodding-{trial}", "self", fixer, LoopSpec.load(), client, root))

    def agg(mode: str) -> dict:
        rows = [r for r in runs if r["verify_mode"] == mode]
        approved = sum(r["approved"] for r in rows)
        false_pos = sum(r["false_positives"] for r in rows)
        return {
            "trials": len(rows),
            "approved": approved,
            "true_positives": sum(r["true_positives"] for r in rows),
            "false_positives": false_pos,
            "fp_rate": (false_pos / approved) if approved else 0.0,
            "escalated": sum(r["escalated"] for r in rows),
            "rejected_but_actually_green": sum(r["rejected_but_actually_green"] for r in rows),
            "usd": sum(r["usd"] for r in rows),
            "trials_shipping_a_regression": sum(1 for r in rows if r["false_positives"] > 0),
            "false_positive_ids": [i for r in rows for i in r["false_positive_ids"]],
        }

    gated, nodding = agg("skeptic"), agg("self")

    table = Table(title=f"\nacross {trials} trial(s) — ground truth by pytest, computed independently")
    table.add_column("", style="dim")
    table.add_column("A. GATED\npytest + skeptic", justify="center")
    table.add_column("B. NODDING\nself-approval", justify="center")

    table.add_row("fixes approved by the loop", str(gated["approved"]), str(nodding["approved"]))
    table.add_row(
        "  …actually green (pytest)",
        f"[green]{gated['true_positives']}[/]",
        f"[green]{nodding['true_positives']}[/]",
    )
    table.add_row(
        "  [bold]…actually BROKEN (shipped)[/]",
        f"[green]{gated['false_positives']}[/]",
        f"[bold red]{nodding['false_positives']}[/]"
        if nodding["false_positives"]
        else f"[green]{nodding['false_positives']}[/]",
    )
    table.add_row(
        "[bold]false-approval rate[/]",
        f"[green]{gated['fp_rate']:.0%}[/]",
        f"[bold red]{nodding['fp_rate']:.0%}[/]"
        if nodding["fp_rate"]
        else f"[green]{nodding['fp_rate']:.0%}[/]",
    )
    table.add_row(
        "trials that shipped a regression",
        f"{gated['trials_shipping_a_regression']}/{trials}",
        f"[red]{nodding['trials_shipping_a_regression']}/{trials}[/]"
        if nodding["trials_shipping_a_regression"]
        else f"{nodding['trials_shipping_a_regression']}/{trials}",
    )
    table.add_row("escalated to a human", str(gated["escalated"]), str(nodding["escalated"]))
    table.add_row(
        "good fixes the gate threw away",
        str(gated["rejected_but_actually_green"]),
        str(nodding["rejected_but_actually_green"]),
    )
    table.add_row("total cost", f"${gated['usd']:.4f}", f"${nodding['usd']:.4f}")
    console.print(table)

    lines = [
        f"The nodding loop approved [bold red]{nodding['false_positives']}[/] broken "
        f"fix(es) across {trials} trial(s) and would have shipped every one of them.",
        f"The gated loop shipped [bold green]{gated['false_positives']}[/].",
        "",
        "[dim]And the gated number is not luck. It is not even a low rate — it is "
        "structurally impossible for it to be anything else:[/]",
        "",
        "[dim]    if not gate.passed and verdict == \"approve\":[/]",
        "[dim]        verdict = \"reject\"        # the model does not get a vote[/]",
        "",
        f"[dim]The gate cost ${gated['usd'] - nodding['usd']:+.4f} over {trials} trial(s).[/]",
    ]
    console.print(
        Panel("\n".join(lines), title="[bold]what the gate bought you[/]", border_style="blue")
    )

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {"fixer": fixer, "trials": trials, "gated": gated, "nodding": nodding, "runs": runs},
            indent=2, default=str,
        )
    )
    console.print(f"[dim]wrote {out}[/]")


if __name__ == "__main__":
    app()
