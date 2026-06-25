"""
Mimi Pipeline Watcher — reactive pipeline health agent.

Polls the Perpetua admin/status endpoint on a schedule, classifies issues
using Claude (NEW / REGRESSION / ONGOING), and takes action:
  - auto-fix    → calls admin API endpoints directly (run-stage, cancel-stage)
  - pr-required → dispatches a task to Mimi's orchestrator (creates branch + PR)
  - suppress    → records observation, no action
  - monitor     → records observation, waits for next cycle

Usage:
    python pipeline_watcher.py              # run continuously (default 15 min interval)
    python pipeline_watcher.py --once       # single check and exit
    python pipeline_watcher.py --status     # print current observations and exit
    python pipeline_watcher.py --interval 300  # override interval (seconds)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict

import httpx
import yaml

# ── Paths ──────────────────────────────────────────────────────────────

MIMI_DIR = Path(__file__).parent
OBSERVATIONS_FILE = MIMI_DIR / "pipeline_observations.json"
CONFIG_FILE = MIMI_DIR / "config.yaml"

# Load .env so ADMIN_STATUS_SECRET (and other vars) are available
# even when the script isn't launched from a shell that sourced .env.
_env_file = MIMI_DIR / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#"):
            _line = _line.removeprefix("export ").strip()
            _key, _, _val = _line.partition("=")
            if _key and _val:
                os.environ.setdefault(_key.strip(), _val.strip().strip('"'))


def _configured_workspace() -> Path:
    try:
        config = yaml.safe_load(CONFIG_FILE.read_text()) or {}
    except FileNotFoundError:
        return Path.cwd()
    workspace = config.get("workspace")
    return Path(workspace).expanduser() if workspace else Path.cwd()


WORKSPACE = _configured_workspace()

# ── Logging ────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [mimi] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("mimi.watcher")


# ── Skill return types ─────────────────────────────────────────────────

class AutoRetryResult(TypedDict):
    success: bool
    outcome: str
    escalated: bool


class DraftFixResult(TypedDict):
    branch: str
    success: bool
    error: str | None


class PrOutcome(TypedDict):
    stage: str
    pr_branch: str
    opened_at: str
    merged: bool | None
    required_edits: bool | None
    closed_at: str | None
    notes: str | None


# ── Observations state ─────────────────────────────────────────────────

# Resolved stage entries older than this are pruned on load
_RESOLVED_TTL_DAYS = 30

# Sentinel used for the batch-resolved timestamp that got written during
# the March 2026 schema incident — any resolved_at matching this exact
# second should be treated as a corrupt timestamp and re-derived.
_CORRUPT_RESOLVED_TS = "2026-03-26T09:15:00.000000+00:00"

# Stages where a zero-company success is a meaningful success signal.
# Most work stages should process rows; treating zero-work successes as
# self-heals hides real failures.
_ZERO_WORK_SUCCESS_OK = {"webhook-coverage_snapshot", "coverage_snapshot"}


def _base_stage_name(stage: str) -> str:
    """Return the actual pipeline stage name without Mimi/webhook decoration."""
    return stage.removeprefix("webhook-")


def _stage_file_prefix(stage: str) -> str:
    return _base_stage_name(stage).split("_")[0]


def _is_meaningful_success(run: dict) -> bool:
    if run.get("execution_status") != "success":
        return False
    if (run.get("total_errors") or 0) > 0:
        return False

    stage = run.get("workflow_name", "")
    processed = run.get("total_companies_processed") or 0
    return processed > 0 or stage in _ZERO_WORK_SUCCESS_OK


def _sanitise_observations(obs: dict) -> dict:
    """
    In-place cleanup of known corruption and TTL pruning.
    Called on every load so the state stays healthy over time.
    """
    now = datetime.now(timezone.utc)
    ttl_cutoff = now.timestamp() - (_RESOLVED_TTL_DAYS * 86_400)

    stages = obs.get("stages", {})
    to_delete: list[str] = []

    for stage, data in stages.items():
        resolved = data.get("resolved_at")

        # Fix corrupt batch-resolved timestamp — derive from last_action_at instead
        if resolved == _CORRUPT_RESOLVED_TS:
            fallback = data.get("last_action_at") or data.get("last_seen_at")
            if fallback:
                data["resolved_at"] = fallback
                resolved = fallback
                log.debug(f"  sanitise: fixed corrupt resolved_at for {stage} → {resolved}")
            else:
                data["resolved_at"] = None
                resolved = None

        # Prune resolved entries past TTL
        if resolved:
            try:
                resolved_ts = datetime.fromisoformat(resolved).timestamp()
                if resolved_ts < ttl_cutoff:
                    to_delete.append(stage)
            except (ValueError, TypeError):
                # Unparseable timestamp — null it out so it doesn't block action
                data["resolved_at"] = None

    for stage in to_delete:
        del stages[stage]
        log.debug(f"  sanitise: pruned stale resolved stage {stage} (>{_RESOLVED_TTL_DAYS}d old)")

    obs["stages"] = stages
    return obs


def load_observations() -> dict:
    if OBSERVATIONS_FILE.exists():
        obs = json.loads(OBSERVATIONS_FILE.read_text())
        if "pr_outcomes" not in obs:
            obs["pr_outcomes"] = []
        return _sanitise_observations(obs)
    return {"version": 1, "last_check": None, "stages": {}, "actions_log": [], "pr_outcomes": []}


def save_observations(obs: dict) -> None:
    OBSERVATIONS_FILE.write_text(json.dumps(obs, indent=2, default=str))


def update_observation(
    obs: dict,
    stage: str,
    classification: str,
    action: str,
    reason: str,
    pr_branch: str | None = None,
    outcome: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    stage_obs = obs["stages"].get(stage, {})

    was_resolved = bool(stage_obs.get("resolved_at"))
    is_first = not stage_obs or was_resolved

    stage_obs["status"] = classification
    stage_obs["last_seen_at"] = now
    stage_obs["last_action"] = action
    stage_obs["last_action_at"] = now
    stage_obs["consecutive_failures"] = (
        1 if is_first else stage_obs.get("consecutive_failures", 0) + 1
    )
    stage_obs["total_failures"] = stage_obs.get("total_failures", 0) + 1

    if is_first:
        stage_obs["first_seen_at"] = now
        stage_obs["resolved_at"] = None
        stage_obs["pr_branch"] = None

    if pr_branch:
        stage_obs["pr_branch"] = pr_branch
        stage_obs["resolved_at"] = None

    obs["stages"][stage] = stage_obs

    # Prepend to action log, keep last 100 entries
    obs["actions_log"] = (
        [{
            "ts": now,
            "stage": stage,
            "action": action,
            "classification": classification,
            "reason": reason,
            "outcome": outcome,
        }]
        + obs.get("actions_log", [])
    )[:100]


def mark_resolved(obs: dict, stage: str) -> None:
    if stage in obs["stages"]:
        obs["stages"][stage]["resolved_at"] = datetime.now(timezone.utc).isoformat()
        obs["stages"][stage]["consecutive_failures"] = 0
        obs["stages"][stage]["auto_retried_count"] = 0
        obs["stages"][stage]["pr_branch"] = None


def record_pr_outcome(
    obs: dict,
    stage: str,
    pr_branch: str,
    merged: bool | None = None,
    required_edits: bool | None = None,
    notes: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    outcomes: list = obs.setdefault("pr_outcomes", [])

    for entry in outcomes:
        if entry["pr_branch"] == pr_branch:
            entry["merged"] = merged
            entry["required_edits"] = required_edits
            entry["notes"] = notes
            if merged is not None:
                entry["closed_at"] = now
            return

    outcomes.append({
        "stage": stage,
        "pr_branch": pr_branch,
        "opened_at": now,
        "merged": merged,
        "required_edits": required_edits,
        "closed_at": None,
        "notes": notes,
    })

    if len(outcomes) > 50:
        obs["pr_outcomes"] = outcomes[-50:]


# ── PR outcome polling (V1↔V2 feedback loop) ──────────────────────────

def poll_pr_outcomes(obs: dict) -> int:
    """
    Check open Mimi-dispatched branches against GitHub and update
    pr_outcomes + stage observations accordingly.

    Uses `gh pr view <branch>` — requires `gh` CLI to be authenticated.
    Returns the number of outcomes updated.
    """
    import subprocess as _sp

    outcomes: list[dict] = obs.get("pr_outcomes", [])
    open_prs = [p for p in outcomes if p.get("merged") is None and not p.get("closed_at")]
    if not open_prs:
        return 0

    updated = 0
    now = datetime.now(timezone.utc).isoformat()

    for pr in open_prs:
        branch = pr.get("pr_branch", "")
        stage = pr.get("stage", "")
        if not branch:
            continue

        try:
            result = _sp.run(
                ["gh", "pr", "view", branch, "--json", "state,mergedAt,title"],
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode != 0:
                # Branch has no PR yet (or gh couldn't find it) — skip silently
                continue

            import json as _json
            data = _json.loads(result.stdout)
            state = data.get("state", "")  # OPEN | MERGED | CLOSED
            merged_at = data.get("mergedAt")

            if state == "MERGED":
                pr["merged"] = True
                pr["closed_at"] = merged_at or now
                pr["notes"] = (pr.get("notes") or "") + " [auto-polled: merged]"
                mark_resolved(obs, stage)
                log.info(f"  poll_pr_outcomes: {branch} merged → resolved {stage}")
                updated += 1

            elif state == "CLOSED":
                pr["merged"] = False
                pr["closed_at"] = now
                pr["notes"] = (pr.get("notes") or "") + " [auto-polled: closed without merge]"
                # Clear pr_branch on stage so a fresh dispatch can happen if needed
                if stage in obs.get("stages", {}):
                    obs["stages"][stage]["pr_branch"] = None
                log.info(f"  poll_pr_outcomes: {branch} closed (no merge) for {stage}")
                updated += 1

        except Exception as exc:
            log.debug(f"  poll_pr_outcomes: could not check {branch}: {exc}")

    return updated


# ── Status fetch ───────────────────────────────────────────────────────

_FETCH_MAX_RETRIES = 3
_FETCH_BACKOFF_BASE = 5  # seconds; doubles each retry (5 → 10 → 20)


def fetch_status(base_url: str, secret: str, health_path: str = "/api/admin/status") -> dict:
    """
    Fetch the admin status snapshot with exponential backoff retry.
    Raises on final failure so callers can log and skip the cycle.
    """
    import time as _time

    path = health_path if health_path.startswith("/") else f"/{health_path}"
    url = f"{base_url.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {secret}"}
    last_exc: Exception | None = None

    for attempt in range(1, _FETCH_MAX_RETRIES + 1):
        try:
            resp = httpx.get(url, headers=headers, timeout=30.0, follow_redirects=True)
            resp.raise_for_status()
            return resp.json()
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            last_exc = exc
            wait = _FETCH_BACKOFF_BASE * (2 ** (attempt - 1))
            if attempt < _FETCH_MAX_RETRIES:
                log.warning(
                    f"Status fetch failed (attempt {attempt}/{_FETCH_MAX_RETRIES}): {exc} "
                    f"— retrying in {wait}s"
                )
                _time.sleep(wait)
            else:
                log.error(
                    f"Status fetch failed after {_FETCH_MAX_RETRIES} attempts: {exc}"
                )
        except httpx.HTTPStatusError as exc:
            # 4xx/5xx are not retried — they indicate a real problem
            raise

    raise last_exc  # type: ignore[misc]


# ── Admin API actions ──────────────────────────────────────────────────

def _post(base_url: str, secret: str, path: str, body: dict, timeout: int = 30) -> bool:
    url = f"{base_url.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {secret}"}
    try:
        resp = httpx.post(url, json=body, headers=headers, timeout=float(timeout), follow_redirects=True)
        return resp.is_success
    except httpx.HTTPError as exc:
        log.warning(f"POST {path} failed: {exc}")
        return False


def action_run_stage(base_url: str, secret: str, stage: str) -> bool:
    base_stage = _base_stage_name(stage)
    return _post(
        base_url, secret,
        "/api/admin/run-stage",
        {"stage_name": base_stage, "batch_size": 500, "country": "GB"},
    )


def action_cancel_stage(base_url: str, secret: str, stage: str) -> bool:
    return _post(
        base_url, secret,
        "/api/admin/cancel-stage",
        {"stage_name": stage},
    )


def action_pause_jobs(base_url: str, secret: str, job_ids: list[str]) -> bool:
    return all(
        _post(base_url, secret, "/api/admin/scheduler",
              {"action": "pause", "job_id": jid})
        for jid in job_ids
    )


# ── Skill functions ────────────────────────────────────────────────────

def auto_retry_stage(stage: str, config: dict, observations: dict) -> AutoRetryResult:
    """
    Re-run a failed pipeline stage via the admin API.
    Checks auto_retried_count against max_auto_retries before triggering.
    If max retries reached, returns escalated=True for pr-required handling.
    """
    watcher_cfg = config["watcher"]
    base_url: str = watcher_cfg["base_url"]
    secret: str = watcher_cfg["admin_secret"]
    max_auto_retries: int = watcher_cfg.get("auto_fix_max_retries", 2)

    stage_obs = observations["stages"].get(stage, {})
    retries = stage_obs.get("auto_retried_count", 0)

    if retries >= max_auto_retries:
        log.warning(f"    Max auto-retries ({max_auto_retries}) reached for {stage} — escalating to pr-required")
        return {"success": False, "outcome": "max_retries_reached", "escalated": True}

    ok = action_run_stage(base_url, secret, stage)
    if ok:
        observations["stages"].setdefault(stage, {})
        observations["stages"][stage]["auto_retried_count"] = retries + 1
        log.info(f"    run-stage → triggered")
        return {"success": True, "outcome": "triggered", "escalated": False}

    log.warning(f"    run-stage → failed")
    return {"success": False, "outcome": "failed", "escalated": False}


# ── Mimi orchestrator dispatch ─────────────────────────────────────────

def draft_fix(issue: dict, config: dict) -> DraftFixResult:
    """
    Dispatch a pr-required issue to Mimi's TaskOrchestrator with a
    self-contained task description. Retries once on failure.
    Returns DraftFixResult with branch, success, and error.
    """
    mimi_dir = str(MIMI_DIR)
    if mimi_dir not in sys.path:
        sys.path.insert(0, mimi_dir)

    try:
        spec = importlib.util.spec_from_file_location(
            "orchestrator", MIMI_DIR / "orchestrator.py"
        )
        mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        TaskOrchestrator = mod.TaskOrchestrator
    except Exception as exc:
        log.error(f"Could not load orchestrator: {exc}")
        return {"branch": "", "success": False, "error": str(exc)}

    stage = issue["stage"]
    safe = stage.replace("_", "-")
    ts = datetime.now(timezone.utc).strftime("%m%d%H%M")
    task_id = f"mimi-fix-{safe}-{ts}"

    base_stage = _base_stage_name(stage)
    description = (
        f"Pipeline stage {stage} has been classified as requiring a code fix.\n"
        f"Underlying stage: {base_stage}\n"
        f"Reason: {issue.get('reason', 'No classifier reason supplied.')}\n\n"
        "Diagnose the root cause and apply the smallest safe fix. Read the "
        "stage script first, check recent git history for that script, and run "
        "the relevant backend tests before calling task_complete."
    )

    task = {
        "id": task_id,
        "description": description,
        "stage": base_stage,
        "provider": "claude",
        "scope": "backend/pipeline/",
        "context": [
            f"backend/pipeline/{_stage_file_prefix(stage)}*.py",
            "backend/pipeline/lib/uk_ingestor.py",
        ],
    }

    max_attempts = 2
    last_error: str | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            orch = TaskOrchestrator(str(CONFIG_FILE))
            task_result = orch.run_task(task)
            branch = task_result.get("branch", "")
            status = task_result.get("status", "unknown")
            if branch and status == "complete":
                log.info(f"    Orchestrator finished — branch: {branch}")
                return {"branch": branch, "success": True, "error": None}
            last_error = task_result.get("error") or f"orchestrator status: {status}"
            log.warning(
                f"    Attempt {attempt}: {last_error} — "
                f"{'retrying' if attempt < max_attempts else 'giving up'}"
            )
        except Exception as exc:
            last_error = str(exc)
            log.warning(
                f"    Attempt {attempt}: orchestrator error: {exc} — "
                f"{'retrying' if attempt < max_attempts else 'giving up'}"
            )

    log.error(f"Orchestrator dispatch failed after {max_attempts} attempts: {last_error}")
    return {"branch": "", "success": False, "error": last_error}


def dispatch_to_mimi(result: dict) -> str:
    """Thin alias for backward compatibility. Calls draft_fix() and returns branch string."""
    with open(CONFIG_FILE) as f:
        cfg = yaml.safe_load(f)
    fix_result = draft_fix(result, cfg)
    return fix_result["branch"]


# ── Self-heal detection ─────────────────────────────────────────────────

def _resolve_self_healed(status: dict, observations: dict) -> list[str]:
    """Auto-resolve stages whose most recent run succeeded after prior failures.

    Runs before Claude classification so self-healed stages never reach the
    classifier — avoids false ONGOING alerts after a fix lands.

    The admin/status endpoint returns recent_runs ordered desc by start_time,
    so runs[0] is always the latest.
    """
    recent_runs: list[dict] = status.get("recent_runs", [])
    by_stage: dict[str, list[dict]] = {}
    for run in recent_runs:
        stage = run.get("workflow_name", "")
        by_stage.setdefault(stage, []).append(run)

    resolved: list[str] = []
    for stage, obs_data in list(observations.get("stages", {}).items()):
        if obs_data.get("resolved_at"):
            continue  # Already resolved
        runs = by_stage.get(stage, [])
        if not runs:
            continue
        latest = runs[0]  # Most recent run (desc order)
        if _is_meaningful_success(latest):
            mark_resolved(observations, stage)
            resolved.append(stage)
            log.info(
                f"  {stage}: self-healed — latest run succeeded "
                f"({latest.get('total_companies_processed', 0):,} processed, "
                f"0 errors) — auto-resolved"
            )
    return resolved


# ── Static-analysis pass ─────────────────────────────────────────────────

def _run_static_analysis(config: dict, observations: dict) -> None:
    """Run ruff + mypy over changed files and record findings in observations.

    Stores the result under the top-level ``static_analysis`` key so it is
    surfaced alongside pipeline-health observations (briefing + --status).
    Enabled by default; disable with ``watcher.static_analysis_enabled: false``.
    """
    if not config.get("watcher", {}).get("static_analysis_enabled", True):
        return

    try:
        from static_analysis import scan  # stdlib-only module; local import keeps --status light
    except Exception as exc:
        log.warning(f"Static analysis unavailable: {exc}")
        return

    base_branch = config.get("base_branch", "main")
    log.info("Running static analysis (ruff + mypy) on changed files...")
    try:
        result = scan(WORKSPACE, base_branch)
    except Exception as exc:
        log.warning(f"Static analysis failed: {exc}")
        return

    result["checked_at"] = datetime.now(timezone.utc).isoformat()
    observations["static_analysis"] = result

    violations = result.get("violations", [])
    if not result.get("ran"):
        log.info("  no changed Python files — static analysis skipped")
    elif not violations:
        log.info(
            f"  static analysis clean — {len(result.get('changed_files', []))} "
            f"changed file(s), 0 violations"
        )
    else:
        n_files = len({v["file"] for v in violations})
        n_ruff = sum(1 for v in violations if v["tool"] == "ruff")
        n_mypy = sum(1 for v in violations if v["tool"] == "mypy")
        log.info(
            f"  ⚠ {len(violations)} violation(s) across {n_files} file(s) "
            f"(ruff: {n_ruff}, mypy: {n_mypy}) — flagged in observations"
        )
    if result.get("error"):
        log.warning(f"  static analysis tool error: {result['error']}")


# ── Main check ─────────────────────────────────────────────────────────

def run_check(config: dict) -> None:
    # Import here so the watcher can still show --status without anthropic installed
    from pipeline_classifier import classify_issues, enrich_issues  # type: ignore

    watcher_cfg = config["watcher"]
    base_url: str = watcher_cfg["base_url"]
    secret: str = watcher_cfg["admin_secret"]
    health_path: str = watcher_cfg.get("health_path", "/api/admin/status")
    actions_enabled: bool = watcher_cfg.get("actions_enabled", False)

    log.info("Fetching status snapshot...")
    try:
        status = fetch_status(base_url, secret, health_path)
    except Exception as exc:
        log.error(f"Status fetch failed: {exc}")
        return

    observations = load_observations()
    observations["last_check"] = datetime.now(timezone.utc).isoformat()

    # PR feedback pass: update any open Mimi branches from GitHub
    pr_updates = poll_pr_outcomes(observations)
    if pr_updates:
        log.info(f"PR outcomes updated: {pr_updates} branch(es) resolved")

    # Self-heal pass: resolve stages whose latest run succeeded without calling Claude
    healed = _resolve_self_healed(status, observations)
    if healed:
        log.info(f"Self-healed: {', '.join(healed)}")

    # Static-analysis pass: flag new ruff/mypy violations on changed files
    _run_static_analysis(config, observations)

    log.info("Enriching issues...")
    issues = enrich_issues(status, observations)

    if not issues:
        log.info("No issues detected — pipeline healthy. Resolving any stale observations...")
        for obs_stage, obs_data in observations.get("stages", {}).items():
            if not obs_data.get("resolved_at"):
                log.info(f"  {obs_stage}: resolved (no longer flagged)")
                mark_resolved(observations, obs_stage)
        save_observations(observations)
        return

    log.info(f"Found {len(issues)} issue(s). Classifying with Claude...")
    try:
        classified = classify_issues(issues, status, observations)
    except Exception as exc:
        log.error(f"Classification failed: {exc}")
        save_observations(observations)
        return

    for result in classified:
        stage = result["stage"]
        action = result["action"]
        classification = result["classification"]
        reason = result["reason"]
        pr_branch: str | None = None
        outcome: str | None = None

        log.info(f"  {stage}: {classification} → {action}")
        log.info(f"    reason: {reason}")

        if action == "auto-fix":
            if actions_enabled:
                retry_result = auto_retry_stage(stage, config, observations)
                outcome = retry_result["outcome"]
                if retry_result["escalated"]:
                    action = "pr-required"
            else:
                outcome = "auto_fix_disabled"
                log.info("    auto-fix disabled by watcher config")

        if action == "auto-cancel":
            if actions_enabled:
                base_stage = _base_stage_name(stage)
                ok = action_cancel_stage(base_url, secret, base_stage)
                outcome = "cancelled" if ok else "failed"
                log.info(f"    cancel-stage → {outcome}")
            else:
                outcome = "auto_cancel_disabled"
                log.info("    auto-cancel disabled by watcher config")

        if action == "pr-required":
            existing_branch = observations.get("stages", {}).get(stage, {}).get("pr_branch")
            if existing_branch:
                log.info(f"    PR already open: {existing_branch} — suppressing")
                action = "suppress"
                outcome = f"existing_pr:{existing_branch}"
            elif not actions_enabled:
                outcome = "dispatch_disabled"
                log.info("    dispatch disabled by watcher config")
            else:
                log.info(f"    Dispatching to Mimi orchestrator...")
                fix_result = draft_fix(result, config)
                pr_branch = fix_result["branch"] if fix_result["success"] else None
                outcome = f"branch:{fix_result['branch']}" if fix_result["success"] else f"dispatch_failed:{fix_result['error']}"
                if fix_result["success"]:
                    record_pr_outcome(observations, stage, fix_result["branch"])

        if action in ("suppress", "monitor"):
            log.info(f"    No action taken ({action})")

        update_observation(
            observations, stage, classification, action, reason, pr_branch, outcome
        )

    # Resolution pass: any previously-active stage not in this cycle's issues is healthy
    flagged_stages = {r["stage"] for r in classified}
    for obs_stage, obs_data in observations.get("stages", {}).items():
        if obs_data.get("resolved_at"):
            continue  # Already resolved
        if obs_stage not in flagged_stages:
            log.info(f"  {obs_stage}: no longer flagged — marking resolved")
            mark_resolved(observations, obs_stage)

    save_observations(observations)
    log.info("Check complete.")


# ── Status display ─────────────────────────────────────────────────────

def show_status() -> None:
    if not OBSERVATIONS_FILE.exists():
        print("No observations file found. Run the watcher first.")
        return

    obs = json.loads(OBSERVATIONS_FILE.read_text())
    last = obs.get("last_check") or "never"
    print(f"Last check : {last}")
    print()

    stages = obs.get("stages", {})
    if not stages:
        print("No issues tracked.")
    else:
        print(f"{'Stage':<35} {'Status':<12} {'Fails':<7} {'Action':<14} {'PR'}")
        print("-" * 85)
        for stage, data in stages.items():
            pr = data.get("pr_branch") or ""
            print(
                f"{stage:<35} "
                f"{data.get('status','?'):<12} "
                f"{data.get('consecutive_failures', 0):<7} "
                f"{data.get('last_action','?'):<14} "
                f"{pr}"
            )

    sa = obs.get("static_analysis")
    if sa:
        print()
        checked = (sa.get("checked_at") or "")[:16]
        violations = sa.get("violations", [])
        if not sa.get("ran"):
            print(f"Static analysis ({checked}): no changed Python files")
        elif not violations:
            n_changed = len(sa.get("changed_files", []))
            print(f"Static analysis ({checked}): clean — {n_changed} changed file(s), 0 violations")
        else:
            n_ruff = sum(1 for v in violations if v["tool"] == "ruff")
            n_mypy = sum(1 for v in violations if v["tool"] == "mypy")
            print(
                f"Static analysis ({checked}): {len(violations)} violation(s) "
                f"(ruff: {n_ruff}, mypy: {n_mypy})"
            )
            for v in violations[:15]:
                loc = f":{v['line']}" if v.get("line") else ""
                code = f" {v['code']}" if v.get("code") else ""
                print(f"  [{v['tool']}]{code} {v['file']}{loc} — {v['message']}")
            if len(violations) > 15:
                print(f"  ... and {len(violations) - 15} more")
        if sa.get("error"):
            print(f"  ⚠ tool error: {sa['error']}")

    recent = obs.get("actions_log", [])[:8]
    if recent:
        print()
        print("Recent actions:")
        for entry in recent:
            ts = entry["ts"][:16]
            print(
                f"  {ts}  {entry['stage']:<30}  "
                f"{entry['action']:<12}  {entry.get('reason','')}"
            )


# ── Entry point ────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Mimi Pipeline Watcher")
    parser.add_argument("--once", action="store_true", help="Single check then exit")
    parser.add_argument("--status", action="store_true", help="Show observations then exit")
    parser.add_argument(
        "--interval", type=int, default=None,
        help="Poll interval in seconds (overrides config)"
    )
    parser.add_argument("--pr-outcome", metavar="STAGE", help="Record a PR outcome for a stage")
    parser.add_argument("--branch", help="PR branch name (required with --pr-outcome)")
    parser.add_argument("--merged", action="store_true", help="Mark PR as merged")
    parser.add_argument("--closed", action="store_true", help="Mark PR as closed without merge")
    parser.add_argument("--edits-required", action="store_true", help="Mark that edits were required")
    parser.add_argument("--notes", help="Optional notes about the PR outcome")
    args = parser.parse_args()

    if args.status:
        show_status()
        return

    if args.pr_outcome:
        if not args.branch:
            parser.error("--branch is required when using --pr-outcome")
        obs = load_observations()
        merged: bool | None = True if args.merged else (False if args.closed else None)
        record_pr_outcome(obs, args.pr_outcome, args.branch, merged, args.edits_required or None, args.notes)
        save_observations(obs)
        status_str = "merged" if args.merged else ("closed" if args.closed else "pending")
        print(f"Recorded outcome for {args.pr_outcome} / {args.branch}: {status_str}")
        return

    with open(CONFIG_FILE) as f:
        config = yaml.safe_load(f)

    # Allow env var to override the YAML value (YAML can't interpolate env vars)
    env_secret = os.environ.get("ADMIN_STATUS_SECRET")
    if env_secret and "watcher" in config:
        config["watcher"]["admin_secret"] = env_secret

    if "watcher" not in config:
        log.error(
            "No 'watcher' section in config.yaml.\n"
            "Add:\n  watcher:\n    base_url: http://localhost:3000\n"
            "    admin_secret: <your secret>"
        )
        sys.exit(1)

    interval = args.interval or config["watcher"].get(
        "check_interval_seconds",
        config["watcher"].get("interval_seconds", 900),
    )

    if args.once:
        run_check(config)
        return

    log.info(f"Starting — interval {interval}s — workspace: {WORKSPACE}")
    while True:
        try:
            run_check(config)
        except Exception as exc:
            log.error(f"Unhandled error in check: {exc}", exc_info=True)
        log.info(f"Next check in {interval}s...")
        time.sleep(interval)


if __name__ == "__main__":
    main()
