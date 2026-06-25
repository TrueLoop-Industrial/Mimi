"""
Unit tests for static_analysis.py

Covers:
  - ruff JSON parsing (incl. absolute → workspace-relative path)
  - mypy text parsing (with/without column, with/without code, note skipped)
  - mypy exclude filtering driven by pyproject.toml
  - changed_python_files filters to existing .py files
  - scan() short-circuits with no changed files and folds tool errors
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import static_analysis as sa


# ── ruff parsing ─────────────────────────────────────────────

def test_parse_ruff_relativises_path(tmp_path: Path) -> None:
    payload = json.dumps([
        {
            "code": "F401",
            "message": "`os` imported but unused",
            "filename": str(tmp_path / "backend" / "x.py"),
            "location": {"row": 1, "column": 8},
        }
    ])
    out = sa._parse_ruff(payload, tmp_path)
    assert len(out) == 1
    v = out[0]
    assert v["tool"] == "ruff"
    assert v["file"] == "backend/x.py"
    assert v["line"] == 1
    assert v["column"] == 8
    assert v["code"] == "F401"


def test_parse_ruff_empty_and_garbage() -> None:
    assert sa._parse_ruff("", Path("/w")) == []
    assert sa._parse_ruff("[]", Path("/w")) == []
    assert sa._parse_ruff("not json", Path("/w")) == []


def test_parse_ruff_null_code(tmp_path: Path) -> None:
    payload = json.dumps([{
        "code": None, "message": "syntax error",
        "filename": str(tmp_path / "a.py"), "location": {"row": 3, "column": 1},
    }])
    out = sa._parse_ruff(payload, tmp_path)
    assert out[0]["code"] == ""


# ── mypy parsing ─────────────────────────────────────────────

def test_parse_mypy_with_column_and_code() -> None:
    line = "backend/pipeline/x.py:12:5: error: Incompatible return value type (got \"int\", expected \"str\")  [return-value]"
    out = sa._parse_mypy(line)
    assert len(out) == 1
    v = out[0]
    assert v["tool"] == "mypy"
    assert v["file"] == "backend/pipeline/x.py"
    assert v["line"] == 12
    assert v["column"] == 5
    assert v["code"] == "return-value"
    assert "Incompatible return value type" in v["message"]


def test_parse_mypy_without_column() -> None:
    out = sa._parse_mypy("a.py:2: error: Name \"foo\" is not defined  [name-defined]")
    assert out[0]["line"] == 2
    assert out[0]["column"] is None
    assert out[0]["code"] == "name-defined"


def test_parse_mypy_skips_notes_and_blank() -> None:
    text = "\n".join([
        "a.py:1: error: bad thing  [misc]",
        "a.py:1: note: see here",
        "",
        "Found 1 error in 1 file (checked 1 source file)",
    ])
    out = sa._parse_mypy(text)
    assert len(out) == 1
    assert out[0]["code"] == "misc"


# ── mypy exclude filtering ───────────────────────────────────

def test_mypy_excludes_from_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.mypy]\nexclude = ["backend/pipeline/lib/uk_ingestor\\\\.py", "packages/"]\n'
    )
    excludes = sa._mypy_excludes(tmp_path)
    files = [
        "backend/pipeline/lib/uk_ingestor.py",
        "backend/pipeline/lib/country_pipeline.py",
        "packages/perpetua-sdk/foo.py",
    ]
    kept = sa._filter_mypy_files(files, excludes)
    assert kept == ["backend/pipeline/lib/country_pipeline.py"]


def test_mypy_excludes_missing_pyproject(tmp_path: Path) -> None:
    assert sa._mypy_excludes(tmp_path) == []


def test_mypy_scope_restricts_to_pipeline_tree() -> None:
    files = [
        "backend/pipeline/lib/country_pipeline.py",
        "api/api/services/company_service.py",
        "webhook/scheduler.py",
        "tests/test_x.py",
    ]
    # No excludes — scope alone should drop everything outside backend/pipeline/
    assert sa._filter_mypy_files(files, []) == ["backend/pipeline/lib/country_pipeline.py"]


# ── changed-file discovery ───────────────────────────────────

def test_changed_python_files_filters(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "kept.py").write_text("x = 1\n")
    # gone.py intentionally not created — simulates a deleted file
    monkeypatch.setattr(
        sa, "_git",
        lambda ws, args: "kept.py\ngone.py\nnotes.md" if args[0] == "diff" else "",
    )
    out = sa.changed_python_files(tmp_path, "main")
    assert out == ["kept.py"]


# ── scan orchestration ───────────────────────────────────────

def test_scan_no_changed_files(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sa, "changed_python_files", lambda ws, bb: [])
    result = sa.scan(tmp_path, "main")
    assert result["ran"] is False
    assert result["violations"] == []
    assert result["error"] is None


def test_scan_folds_tool_error(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sa, "changed_python_files", lambda ws, bb: ["a.py"])
    monkeypatch.setattr(sa, "_run_ruff", lambda ws, f: ([], False, "ruff boom"))
    monkeypatch.setattr(sa, "_run_mypy", lambda ws, f: ([], True, None))
    monkeypatch.setattr(sa, "_mypy_excludes", lambda ws: [])
    result = sa.scan(tmp_path, "main")
    assert result["ran"] is True
    assert result["ruff_ok"] is False
    assert result["error"] == "ruff boom"


def test_scan_aggregates_violations(monkeypatch, tmp_path: Path) -> None:
    rv = [sa.Violation(tool="ruff", file="a.py", line=1, column=1, code="F401", message="m")]
    mv = [sa.Violation(tool="mypy", file="a.py", line=2, column=None, code="misc", message="m")]
    monkeypatch.setattr(sa, "changed_python_files", lambda ws, bb: ["a.py"])
    monkeypatch.setattr(sa, "_run_ruff", lambda ws, f: (rv, True, None))
    monkeypatch.setattr(sa, "_run_mypy", lambda ws, f: (mv, True, None))
    monkeypatch.setattr(sa, "_mypy_excludes", lambda ws: [])
    result = sa.scan(tmp_path, "main")
    assert len(result["violations"]) == 2
    assert {v["tool"] for v in result["violations"]} == {"ruff", "mypy"}
