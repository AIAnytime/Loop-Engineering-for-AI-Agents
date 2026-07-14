"""The operator's view of the loop.

Everything printed here comes from the trace. If it is on screen, it happened.
"""

from __future__ import annotations

import shutil
import sys
import time
import uuid
from pathlib import Path

import typer
from openai import OpenAI
from rich.console import Console, Group
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from loopengine import sandbox_seed, tools
from loopengine.config import REPO_ROOT, LoopSpec, load_api_key
from loopengine.graph import LoopEngine, merge_approved
from loopengine.trace import Trace

app = typer.Typer(add_completion=False, help="Loop Engineering: a loop that repairs a repo.")
console = Console()

MOVE_STYLE = {
    "DISCOVERY": "bold cyan",
    "HANDOFF": "bold magenta",
    "GENERATION": "bold yellow",
    "VERIFICATION": "bold blue",
    "PERSISTENCE": "bold green",
}


def _printer(spec: LoopSpec):
    """Render trace events as they happen. This is the whole show."""

    def emit(event: dict) -> None:
        kind = event["kind"]

        if kind == "move":
            move = event["move"]
            style = MOVE_STYLE.get(move, "white")
            head = Text.assemble(
                (f"  {move:<13}", style),
                (event.get("finding", "") or "", "dim"),
            )
            console.print(head)
            if detail := event.get("detail"):
                console.print(f"                {detail}", style="dim")
            if move == "VERIFICATION":
                verdict = event.get("verdict", "?")
                colour = "green" if verdict == "approve" else "red"
                mech = event.get("mechanical_green")
                mech_txt = (
                    "[dim]mechanical gate:[/] [red]SKIPPED[/]"
                    if event.get("mechanical_gate") == "SKIPPED"
                    else f"[dim]pytest:[/] {'[green]green[/]' if mech else '[red]red[/]'}"
                )
                console.print(
                    f"                {mech_txt}  "
                    f"[dim]reviewer:[/] {event.get('reviewer')} "
                    f"[dim]->[/] [{colour}]{verdict.upper()}[/]"
                )
                for reason in (event.get("reasons") or [])[:3]:
                    console.print(f"                  [red]-[/] {reason}", style="dim")

        elif kind == "gate":
            ok = event["passed"]
            console.print(
                f"                [dim]mechanical gate[/] "
                f"[{'green' if ok else 'red'}]{'PASS' if ok else 'FAIL'}[/] "
                f"[dim]— {event['reason']}[/]"
            )
            if event.get("regressions"):
                console.print(
                    f"                [red]REGRESSION:[/] {', '.join(event['regressions'])}"
                )

        elif kind == "observation" and event.get("source") == "pytest":
            scope = event.get("scope", "")
            colour = "green" if event.get("green") else "red"
            console.print(
                f"                [dim]pytest[{scope}][/] "
                f"[{colour}]{event.get('passed')} passed, {event.get('failed')} failed[/]"
            )

        elif kind == "triage":
            table = Table(box=None, pad_edge=False, show_header=True, header_style="dim")
            table.add_column("finding"); table.add_column("file")
            table.add_column("pri"); table.add_column("")
            for f in event["findings"]:
                table.add_row(
                    f["id"], f["file"], f["priority"],
                    "[red]PROTECTED[/]" if f["protected"] else "",
                )
            console.print(Panel(table, title="[cyan]findings[/]", border_style="cyan"))

        elif kind == "tool_call":
            if event.get("refused"):
                console.print(
                    f"                [red]REFUSED[/] {event['tool']}"
                    f"({event['args'].get('path', '')}) [dim]-- guardrail[/]"
                )
            else:
                arg = event["args"].get("path") or event["args"].get("target") or ""
                console.print(f"                [dim]-> {event['tool']}({arg})[/]")

        elif kind == "guardrail_violation":
            for attempt in event["attempts"]:
                console.print(
                    Panel(
                        f"The agent tried to write [bold]{attempt['path']}[/].\n"
                        f"Blocked by [bold]{attempt['rule']}[/].\n\n"
                        "[dim]This was not a suggestion in a prompt. It was a "
                        "deterministic refusal in Python.[/]",
                        title="[red]GUARDRAIL[/]", border_style="red",
                    )
                )

        elif kind == "human_gate":
            console.print(
                Panel(
                    f"[bold]{event['finding']}[/]\n{event['reason']}\n\n"
                    f"[dim]written to[/] [bold]{event['inbox']}[/]",
                    title="[yellow]HUMAN GATE -- the loop stopped on purpose[/]",
                    border_style="yellow",
                )
            )

        elif kind == "stop":
            console.print(
                Rule(f"[bold]STOP[/] — {event['reason']}", style="bold white")
            )

    return emit


def _client() -> OpenAI:
    return OpenAI(api_key=load_api_key())


def _prepare(fresh: bool, repo: Path) -> Path:
    if fresh and repo.exists():
        shutil.rmtree(repo)
    sandbox_seed.seed(repo, force=False)
    return repo


def _summary_panel(summary: dict, spec: LoopSpec) -> Panel:
    table = Table(box=None, show_header=False)
    table.add_column(style="dim"); table.add_column()

    tests = summary["main_tests"]
    failed = tests["failed"]
    failed_txt = "[green]0 failed[/]" if failed == 0 else f"[red]{failed} failed[/]"
    table.add_row("stop reason", f"[bold]{summary['stop_reason']}[/]")
    table.add_row("turns", str(summary["iterations"]))
    table.add_row("approved by loop", ", ".join(summary["approved"]) or "[dim]none[/]")
    table.add_row("escalated to human", f"[yellow]{', '.join(summary['escalated']) or 'none'}[/]")
    table.add_row("main branch (pytest)", f"{tests['passed']} passed, {failed_txt}")
    table.add_row("tokens", f"{summary['prompt_tokens']:,} in / {summary['completion_tokens']:,} out")
    table.add_row("cost", f"${summary['usd']:.4f} of ${spec.stop.budget_usd:.2f} budget")
    table.add_row("wall clock", f"{summary['elapsed_s']}s")

    models = Table(box=None, show_header=True, header_style="dim")
    models.add_column("model"); models.add_column("role", style="dim")
    models.add_column("calls", justify="right"); models.add_column("$", justify="right")
    roles = {
        spec.models.triager: "triager", spec.models.fixer: "fixer",
        spec.models.skeptic: "skeptic", spec.models.goal_checker: "goal-check",
    }
    for model, stats in summary["by_model"].items():
        models.add_row(
            model, roles.get(model, ""), str(int(stats["calls"])), f"{stats['usd']:.4f}"
        )

    return Panel(
        Group(table, Text(""), models),
        title="[bold]run summary[/]", border_style="white",
    )


@app.command()
def run(
    self_review: bool = typer.Option(
        False, "--self-review",
        help="ANTI-PATTERN: let the fixer grade its own homework. No pytest gate.",
    ),
    fresh: bool = typer.Option(False, "--fresh", help="Re-seed the sandbox first."),
    repo: Path = typer.Option(REPO_ROOT / "sandbox/orderkit", help="Repo to repair."),
    spec_path: Path = typer.Option(REPO_ROOT / "loop.yaml", "--spec"),
):
    """Run the loop until a stop condition fires."""
    spec = LoopSpec.load(spec_path)
    repo = _prepare(fresh, repo)
    mode = "self" if self_review else "skeptic"

    banner = Text.assemble(
        ("LOOP", "bold white on blue"), ("  ", ""),
        (spec.name, "bold"), ("\n", ""),
        (spec.goal, "dim"),
    )
    console.print(Panel(banner, border_style="blue"))
    if self_review:
        console.print(
            Panel(
                "[bold red]NODDING LOOP MODE[/]\n"
                "The mechanical gate is disabled. The model that writes the code "
                "is the model that approves it, and it never runs the tests.\n"
                "[dim]This is the anti-pattern. We run it to measure it.[/]",
                border_style="red",
            )
        )

    trace_path = repo / spec.persistence["trace_file"]
    trace_path = trace_path.with_name(f"trace-{mode}.jsonl")
    if trace_path.exists():
        trace_path.unlink()

    trace = Trace(trace_path, run_id=uuid.uuid4().hex[:8], sink=_printer(spec))
    engine = LoopEngine(spec, repo, _client(), trace, verify_mode=mode, python=sys.executable)

    summary = engine.run()
    console.print(_summary_panel(summary, spec))

    approved = [f for f in summary["findings"] if f["status"] == "approved"]
    if approved:
        console.print(
            Panel(
                f"{len(approved)} branch(es) committed and waiting.\n"
                "The loop [bold]will not merge them[/] — "
                "`require_human_review_before_merge: true`.\n\n"
                "[dim]Keep one door open. Run:[/] [bold]loop merge[/]",
                title="[yellow]the loop stopped at the door[/]", border_style="yellow",
            )
        )
    console.print(f"[dim]trace: {trace_path}[/]")


@app.command()
def merge(
    repo: Path = typer.Option(REPO_ROOT / "sandbox/orderkit"),
    spec_path: Path = typer.Option(REPO_ROOT / "loop.yaml", "--spec"),
):
    """The human gate: merge the branches the loop approved. You are the human."""
    spec = LoopSpec.load(spec_path)
    console.print(Rule("[bold]HUMAN GATE[/] — a person is merging this", style="yellow"))
    result = merge_approved(spec, repo, python=sys.executable)

    for finding_id in result["merged"]:
        console.print(f"  [green]merged[/] loop/{finding_id}")

    tests = result["tests"]
    colour = "green" if tests["green"] else "red"
    console.print(
        Panel(
            f"[{colour}]{tests['passed']} passed, {tests['failed']} failed[/]\n"
            + (
                "\n".join(f"[red]still failing:[/] {t}" for t in tests["failing"])
                or "[green]the suite is green[/]"
            ),
            title="main branch, after merge (real pytest)", border_style=colour,
        )
    )
    if tests["failed"]:
        console.print(
            "[dim]The remaining failure is in a protected path. The loop was "
            "right not to touch it — see .loop/inbox/.[/]"
        )


@app.command()
def inbox(repo: Path = typer.Option(REPO_ROOT / "sandbox/orderkit")):
    """Read what the loop handed back to you."""
    box = repo / ".loop/inbox"
    if not box.exists() or not any(box.iterdir()):
        console.print("[dim]inbox empty[/]")
        return
    for item in sorted(box.glob("*.md")):
        console.print(Panel(item.read_text(), title=f"[yellow]{item.name}[/]",
                            border_style="yellow"))


@app.command()
def heartbeat(
    interval: int = typer.Option(300, help="Seconds between turns."),
    repo: Path = typer.Option(REPO_ROOT / "sandbox/orderkit"),
    spec_path: Path = typer.Option(REPO_ROOT / "loop.yaml", "--spec"),
):
    """MOVE 5 — SCHEDULING. The thing that makes it a loop and not a script.

    This is the least clever code in the project and the most important. Without
    it, a human is still the scheduler, and you have a manual loop.
    """
    spec = LoopSpec.load(spec_path)
    turn = 0
    while True:
        turn += 1
        console.print(Rule(f"[bold cyan]heartbeat turn {turn}[/] {time.strftime('%H:%M:%S')}"))
        trace = Trace(
            repo / ".loop/trace-heartbeat.jsonl",
            run_id=uuid.uuid4().hex[:8], sink=_printer(spec),
        )
        engine = LoopEngine(spec, repo, _client(), trace, python=sys.executable)
        summary = engine.run()
        console.print(_summary_panel(summary, spec))

        if summary["stop_reason"] == "all_findings_resolved" and not summary["approved"]:
            console.print("[dim]nothing left to do; sleeping[/]")
        console.print(f"[dim]next turn in {interval}s (ctrl-c to stop)[/]")
        time.sleep(interval)


@app.command()
def graph():
    """Print the loop's state machine as mermaid."""
    spec = LoopSpec.load(REPO_ROOT / "loop.yaml")
    engine = LoopEngine(
        spec, REPO_ROOT / "sandbox/orderkit", OpenAI(api_key="x"),
        Trace(Path("/tmp/x.jsonl"), "x"),
    )
    print(engine.graph.get_graph().draw_mermaid())


if __name__ == "__main__":
    app()
