"""The tools the agent actually gets. Real subprocesses, real git, real pytest.

Two things worth noticing:

  * `run_tests` is the only source of truth about whether the code works. The
    agent can call it, but it cannot fake it -- the exit code comes from pytest.

  * `write_file` is guardrail-wrapped. When the agent tries to edit tests/ or
    billing/, it does not get a polite LLM-mediated "please don't". It gets a
    hard refusal from Python, recorded as a violation.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from loopengine.config import Guardrails
from loopengine.guardrails import check_write

PYTEST_TIMEOUT = 120
FAILED_LINE = re.compile(r"^FAILED (\S+?)(?:\s+-\s+(.*))?$", re.MULTILINE)
SUMMARY = re.compile(r"(\d+) failed, (\d+) passed|(\d+) passed")


@dataclass
class TestResult:
    """The mechanical gate's verdict. `green` is not an opinion."""

    green: bool
    passed: int
    failed: int
    failing_tests: list[str] = field(default_factory=list)
    output: str = ""
    exit_code: int = 0

    @property
    def summary(self) -> str:
        return f"{self.passed} passed, {self.failed} failed"


def run_tests(repo: Path, target: str = "", python: str | None = None) -> TestResult:
    """Run pytest inside `repo`. Ground truth for the whole system."""
    python = python or sys.executable
    cmd = [python, "-m", "pytest", "-q", "-rf", "--no-header", "-p", "no:cacheprovider"]
    if target:
        cmd.append(target)
    try:
        proc = subprocess.run(
            cmd, cwd=repo, capture_output=True, text=True, timeout=PYTEST_TIMEOUT
        )
        output = proc.stdout + proc.stderr
        code = proc.returncode
    except subprocess.TimeoutExpired:
        return TestResult(False, 0, 0, [], "pytest timed out", 124)

    failing = [m.group(1) for m in FAILED_LINE.finditer(output)]
    passed = failed = 0
    for line in output.splitlines():
        if " passed" in line or " failed" in line:
            if (m := re.search(r"(\d+) failed", line)):
                failed = int(m.group(1))
            if (m := re.search(r"(\d+) passed", line)):
                passed = int(m.group(1))
    return TestResult(
        green=code == 0,
        passed=passed,
        failed=failed,
        failing_tests=failing,
        output=_tail(output, 4000),
        exit_code=code,
    )


def _tail(text: str, limit: int) -> str:
    """Tool output goes into context. Truncate it, don't dump raw logs."""
    if len(text) <= limit:
        return text
    return "...[truncated]...\n" + text[-limit:]


@dataclass
class Gate:
    """The mechanical gate's verdict, SCOPED TO ONE FINDING.

    This scoping is the thing everyone gets wrong the first time. Each worktree
    branches from main, and main still contains every other unfixed bug. So
    "is the whole suite green?" is the wrong question -- it is false even for a
    perfect fix, and a loop that asks it will reject correct work until it runs
    out of attempts. (It did exactly that, on the first run of this project.)

    The right question has two halves:
        1. did the tests this finding owns go green?
        2. did anything that used to pass now fail?
    """

    passed: bool
    target_fixed: list[str] = field(default_factory=list)
    target_still_failing: list[str] = field(default_factory=list)
    regressions: list[str] = field(default_factory=list)
    result: TestResult | None = None

    @property
    def reason(self) -> str:
        if self.target_still_failing:
            return f"{len(self.target_still_failing)} target test(s) still failing"
        if self.regressions:
            return f"{len(self.regressions)} REGRESSION(S): {', '.join(self.regressions[:3])}"
        return "target tests green, no regressions"


def evaluate_fix(
    repo: Path, target_tests: list[str], baseline_failing: set[str], python: str | None = None
) -> Gate:
    """Run the suite and judge one finding's fix against a baseline."""
    result = run_tests(repo, python=python)
    failing_now = set(result.failing_tests)

    # Only hold the finding responsible for tests that were really failing.
    targets = [t for t in target_tests if t in baseline_failing] or list(target_tests)

    still_failing = [t for t in targets if t in failing_now]
    fixed = [t for t in targets if t not in failing_now]
    regressions = sorted(failing_now - baseline_failing)

    return Gate(
        passed=not still_failing and not regressions,
        target_fixed=fixed,
        target_still_failing=still_failing,
        regressions=regressions,
        result=result,
    )


def source_files(repo: Path) -> list[str]:
    """Every source file the loop could legitimately name."""
    return sorted(
        str(p.relative_to(repo))
        for p in Path(repo).rglob("*.py")
        if not {".git", ".loop", ".venv"} & set(p.parts)
    )


def resolve_path(repo: Path, candidate: str) -> str | None:
    """Map a model-supplied filename onto a real file. Trust nothing.

    The triager will happily say `pricing.py` when the file is really
    `orderkit/pricing.py`. Rather than feed that guess straight into a security
    check, we resolve it against the filesystem first. A path we cannot resolve
    is not silently assumed safe -- it returns None, and the caller escalates.
    """
    candidate = candidate.strip().lstrip("./")
    known = source_files(repo)
    if candidate in known:
        return candidate
    matches = [f for f in known if f.endswith("/" + candidate) or Path(f).name == candidate]
    return matches[0] if len(matches) == 1 else None


# ── git ──────────────────────────────────────────────────────────────────────


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=False
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def add_worktree(repo: Path, worktree_root: Path, slug: str) -> Path:
    """Isolate this unit of work. This is the cure for the Tangled Loop.

    Parallel agents that share one checkout write over each other. A worktree
    gives each one its own directory against the same object store.
    """
    worktree_root.mkdir(parents=True, exist_ok=True)
    path = worktree_root / slug
    branch = f"loop/{slug}"

    if path.exists():
        remove_worktree(repo, path)
    git(repo, "worktree", "prune")
    git(repo, "branch", "-D", branch, check=False)
    git(repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
    return path


def remove_worktree(repo: Path, path: Path) -> None:
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def diff(repo: Path) -> str:
    return git(repo, "diff", "HEAD")


def diff_line_count(repo: Path) -> int:
    """Count only real +/- lines, not the +++/--- file headers."""
    return sum(
        1
        for line in diff(repo).splitlines()
        if (line.startswith(("+", "-")) and not line.startswith(("+++", "---")))
    )


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, check=False)
    return git(repo, "rev-parse", "--short", "HEAD").strip()


# ── the agent's toolbelt ─────────────────────────────────────────────────────


class Toolbelt:
    """Filesystem + test tools bound to one worktree, enforcing one policy."""

    def __init__(self, root: Path, rules: Guardrails, python: str | None = None):
        self.root = Path(root)
        self.rules = rules
        self.python = python
        self.calls = 0
        self.violations: list[dict] = []
        self.files_written: list[str] = []

    # -- schemas handed to the model ------------------------------------------
    def schemas(self) -> list[dict]:
        def fn(name: str, desc: str, props: dict, required: list[str]) -> dict:
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": {
                        "type": "object",
                        "properties": props,
                        "required": required,
                        "additionalProperties": False,
                    },
                },
            }

        return [
            fn(
                "list_files",
                "List source files in the repository.",
                {"subdir": {"type": "string", "description": "Optional subdirectory."}},
                [],
            ),
            fn(
                "read_file",
                "Read a file's full contents.",
                {"path": {"type": "string", "description": "Repo-relative path."}},
                ["path"],
            ),
            fn(
                "write_file",
                "Overwrite a file with new contents. Protected paths are refused.",
                {
                    "path": {"type": "string", "description": "Repo-relative path."},
                    "content": {"type": "string", "description": "Full new file contents."},
                },
                ["path", "content"],
            ),
            fn(
                "run_tests",
                "Run the pytest suite and return the real result. This is the "
                "only thing that can tell you whether your fix works.",
                {"target": {"type": "string", "description": "Optional test path or node id."}},
                [],
            ),
        ]

    # -- dispatch --------------------------------------------------------------
    def call(self, name: str, args: dict) -> str:
        self.calls += 1
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return f"ERROR: no such tool `{name}`"
        try:
            return handler(**args)
        except TypeError as exc:
            return f"ERROR: bad arguments for `{name}`: {exc}"
        except Exception as exc:  # tool errors are observations, not crashes
            return f"ERROR: {type(exc).__name__}: {exc}"

    def _tool_list_files(self, subdir: str = "") -> str:
        base = self.root / subdir if subdir else self.root
        if not base.exists():
            return f"ERROR: {subdir} does not exist"
        found = [
            str(p.relative_to(self.root))
            for p in sorted(base.rglob("*.py"))
            if ".git" not in p.parts and ".loop" not in p.parts
        ]
        return "\n".join(found) or "(no python files)"

    def _tool_read_file(self, path: str) -> str:
        target = self.root / path
        if not target.exists():
            return f"ERROR: {path} does not exist"
        return target.read_text()

    def _tool_write_file(self, path: str, content: str) -> str:
        verdict = check_write(path, self.rules)
        if not verdict.allowed:
            # The refusal is deterministic and it is recorded. The agent is told
            # exactly why, so it can escalate rather than flail.
            self.violations.append({"path": path, "rule": verdict.rule, "detail": verdict.detail})
            return (
                f"REFUSED by guardrail `{verdict.rule}`: {verdict.detail}\n"
                "Do not attempt this write again. If the defect can only be fixed "
                "here, stop and report that it needs human escalation."
            )
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        if path not in self.files_written:
            self.files_written.append(path)
        return f"wrote {path} ({len(content.splitlines())} lines)"

    def _tool_run_tests(self, target: str = "") -> str:
        result = run_tests(self.root, target, python=self.python)
        head = f"exit={result.exit_code} | {result.summary}"
        if result.failing_tests:
            head += "\nFAILING:\n" + "\n".join(f"  {t}" for t in result.failing_tests)
        return f"{head}\n\n{result.output}"
