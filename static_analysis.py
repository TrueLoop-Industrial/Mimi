"""
Static-analysis pass for Mimi — ruff + mypy on changed Python files.

Surfaces code-level violations (lint + type errors) on the files changed in
the Perpetua workspace, so Mimi flags them alongside pipeline-health
observations rather than only catching stage failures after they happen.

The scan invokes the workspace's own `.venv` ruff/mypy from the workspace
root, so the project's `pyproject.toml` config (rule selection, per-file
ignores, mypy exclude list) applies exactly as it does in CI and pre-commit.
mypy's `exclude` only governs recursive discovery, not files passed
explicitly, so the excluded paths are filtered out here before invocation.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path
from typing import TypedDict


class Violation(TypedDict):
    tool: str            # "ruff" | "mypy"
    file: str            # path relative to the workspace
    line: int | None
    column: int | None
    code: str            # rule code, e.g. "F401" / "return-value"; "" if unknown
    message: str


class StaticAnalysisResult(TypedDict):
    ran: bool
    base_branch: str
    changed_files: list[str]
    violations: list[Violation]
    ruff_ok: bool
    mypy_ok: bool
    error: str | None


# Per-tool subprocess timeout. Changed-file sets are small, but a cold mypy
# cache on a large file can be slow — give it room without hanging the cycle.
_TOOL_TIMEOUT = 120

# mypy is only run over the tree the repo actually type-checks (the pre-commit
# hook and CI scope mypy to `backend/pipeline/` only). Checking files outside
# this tree reports errors on never-annotated code and can fatally abort mypy
# when it follows imports into third-party stubs. ruff, by contrast, applies
# repo-wide, so it is not scoped here.
_MYPY_SCOPE_PREFIXES = ("backend/pipeline/",)

# mypy text line: `path:line: error: message  [code]` (column optional, code optional)
_MYPY_LINE = re.compile(
    r"^(?P<file>[^:]+):(?P<line>\d+):(?:(?P<col>\d+):)?\s*"
    r"error:\s*(?P<msg>.*?)(?:\s+\[(?P<code>[\w-]+)\])?$"
)


# ── git: changed-file discovery ──────────────────────────────────────────

def _git(workspace: Path, args: list[str]) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def changed_python_files(workspace: Path, base_branch: str = "main") -> list[str]:
    """Python files changed on the current branch plus uncommitted/untracked.

    Diffs against the merge-base with ``base_branch`` so only files actually
    touched on this branch are flagged — not everything that differs because
    ``base_branch`` moved on. Deleted files are dropped (nothing to lint).
    """
    files: set[str] = set()

    merge_base = _git(workspace, ["merge-base", "HEAD", base_branch])
    diff_target = merge_base or base_branch

    for spec in (
        ["diff", "--name-only", diff_target],   # committed on this branch
        ["diff", "--name-only"],                # unstaged working-tree edits
        ["diff", "--name-only", "--cached"],    # staged edits
    ):
        out = _git(workspace, spec)
        if out:
            files.update(out.splitlines())

    untracked = _git(workspace, ["ls-files", "--others", "--exclude-standard"])
    if untracked:
        files.update(untracked.splitlines())

    return [
        f for f in sorted(files)
        if f.endswith(".py") and (workspace / f).exists()
    ]


# ── tool resolution + mypy exclude parsing ───────────────────────────────

def _venv_bin(workspace: Path, name: str) -> str:
    """Prefer the workspace venv's tool; fall back to PATH."""
    candidate = workspace / ".venv" / "bin" / name
    return str(candidate) if candidate.exists() else name


def _mypy_excludes(workspace: Path) -> list[re.Pattern[str]]:
    """Compiled regexes from ``[tool.mypy].exclude`` in pyproject.toml."""
    try:
        data = tomllib.loads((workspace / "pyproject.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return []
    raw = data.get("tool", {}).get("mypy", {}).get("exclude", [])
    if isinstance(raw, str):
        raw = [raw]
    patterns: list[re.Pattern[str]] = []
    for entry in raw:
        try:
            patterns.append(re.compile(entry))
        except re.error:
            continue
    return patterns


def _filter_mypy_files(files: list[str], excludes: list[re.Pattern[str]]) -> list[str]:
    return [
        f for f in files
        if f.startswith(_MYPY_SCOPE_PREFIXES) and not any(p.search(f) for p in excludes)
    ]


# ── output parsers (pure — unit-tested directly) ─────────────────────────

def _parse_ruff(stdout: str, workspace: Path) -> list[Violation]:
    try:
        items = json.loads(stdout or "[]")
    except json.JSONDecodeError:
        return []
    violations: list[Violation] = []
    for item in items:
        loc = item.get("location") or {}
        filename = item.get("filename", "")
        try:
            rel = str(Path(filename).resolve().relative_to(workspace.resolve()))
        except (ValueError, OSError):
            rel = filename
        violations.append(Violation(
            tool="ruff",
            file=rel,
            line=loc.get("row"),
            column=loc.get("column"),
            code=item.get("code") or "",
            message=item.get("message", ""),
        ))
    return violations


def _parse_mypy(stdout: str) -> list[Violation]:
    violations: list[Violation] = []
    for line in stdout.splitlines():
        match = _MYPY_LINE.match(line.strip())
        if not match:
            continue
        violations.append(Violation(
            tool="mypy",
            file=match.group("file"),
            line=int(match.group("line")),
            column=int(match.group("col")) if match.group("col") else None,
            code=match.group("code") or "",
            message=match.group("msg").strip(),
        ))
    return violations


# ── tool runners ──────────────────────────────────────────────────────────

def _run_ruff(workspace: Path, files: list[str]) -> tuple[list[Violation], bool, str | None]:
    if not files:
        return [], True, None
    ruff = _venv_bin(workspace, "ruff")
    try:
        result = subprocess.run(
            [ruff, "check", "--force-exclude", "--output-format", "json", *files],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=_TOOL_TIMEOUT,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return [], False, f"ruff invocation failed: {exc}"
    # 0 = clean, 1 = lint findings (expected); 2 = internal/config error
    if result.returncode >= 2:
        return [], False, f"ruff error (exit {result.returncode}): {result.stderr.strip()[:200]}"
    return _parse_ruff(result.stdout, workspace), True, None


def _run_mypy(workspace: Path, files: list[str]) -> tuple[list[Violation], bool, str | None]:
    if not files:
        return [], True, None
    mypy = _venv_bin(workspace, "mypy")
    try:
        result = subprocess.run(
            [mypy, "--no-error-summary", "--no-color-output", *files],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=_TOOL_TIMEOUT,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return [], False, f"mypy invocation failed: {exc}"
    # 0 = clean, 1 = type errors (expected); 2 = fatal/config error
    if result.returncode >= 2:
        return [], False, f"mypy error (exit {result.returncode}): {result.stderr.strip()[:200]}"
    return _parse_mypy(result.stdout), True, None


# ── public entry point ─────────────────────────────────────────────────────

def scan(workspace: Path, base_branch: str = "main") -> StaticAnalysisResult:
    """Run ruff + mypy over the changed Python files in ``workspace``.

    Never raises — tool failures are folded into ``error`` so a broken scan
    degrades the watcher cycle gracefully instead of crashing it.
    """
    result: StaticAnalysisResult = {
        "ran": False,
        "base_branch": base_branch,
        "changed_files": [],
        "violations": [],
        "ruff_ok": True,
        "mypy_ok": True,
        "error": None,
    }

    files = changed_python_files(workspace, base_branch)
    result["changed_files"] = files
    if not files:
        return result

    result["ran"] = True
    errors: list[str] = []

    ruff_v, ruff_ok, ruff_err = _run_ruff(workspace, files)
    result["ruff_ok"] = ruff_ok
    if ruff_err:
        errors.append(ruff_err)

    mypy_files = _filter_mypy_files(files, _mypy_excludes(workspace))
    mypy_v, mypy_ok, mypy_err = _run_mypy(workspace, mypy_files)
    result["mypy_ok"] = mypy_ok
    if mypy_err:
        errors.append(mypy_err)

    result["violations"] = ruff_v + mypy_v
    if errors:
        result["error"] = "; ".join(errors)
    return result
