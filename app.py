#!/usr/bin/env python3
"""Coding Agent Usage Dashboard — Flask entrypoint and route layer."""

import datetime
import os
import subprocess
import time
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request, send_file

from dashboard import config as dashboard_config
from dashboard.config import (
    KNOWN_TOOL_IDS,
    tool_source_label,
)
from dashboard.daily import OTHER_CHART_COLOR, build_daily_from_model_records, calendar_daily_dates
from dashboard.breakdown import build_harness_model_breakdown, build_snapshot_harness_model_breakdown, enrich_model_row
from dashboard.intervals import IntervalError, parse_days_value, parse_interval
from dashboard.pricing import QUALITATIVE_COLORS, chart_color
from dashboard.simulation import build_simulated_dataset
from dashboard.snapshot import SnapshotBuildTimeoutError, load_dashboard_snapshot
from dashboard.source_payloads import (
    CONNECTED_TOOL_IDS,
    build_history_payload,
    build_models_payload,
    build_overview_payload,
    daily_source_coverage_complete,
    daily_records_for_tool,
    empty_daily_payload,
)
from dashboard.sources import get_db

app = Flask(__name__)

REPO_ROOT = Path(__file__).resolve().parent
UPDATE_REMOTE = "origin"
UPDATE_BRANCH = "main"
UPDATE_TARGET_REF = f"{UPDATE_REMOTE}/{UPDATE_BRANCH}"
UPDATE_FALLBACK_COMMAND = f"git pull --ff-only {UPDATE_REMOTE} {UPDATE_BRANCH} && uv sync"
UPDATE_HEADER_NAME = "X-Dashboard-Update"
UPDATE_HEADER_VALUE = "1"
APP_COMMAND_TIMEOUT_SECONDS = 120


def run_app_command(args: list[str], *, timeout: int = APP_COMMAND_TIMEOUT_SECONDS) -> subprocess.CompletedProcess:
    """Run a fixed app-maintenance command from the repository root."""
    return subprocess.run(
        args,
        cwd=REPO_ROOT,
        timeout=timeout,
        capture_output=True,
        text=True,
    )


def command_text(result: subprocess.CompletedProcess | None) -> str:
    if result is None:
        return ""
    output = "\n".join(part.strip() for part in [result.stdout, result.stderr] if part and part.strip())
    return output[-1200:]


def git_value(args: list[str]) -> str | None:
    result = run_app_command(["git", *args], timeout=20)
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def fetch_update_target() -> subprocess.CompletedProcess:
    return run_app_command(
        ["git", "fetch", UPDATE_REMOTE, f"{UPDATE_BRANCH}:refs/remotes/{UPDATE_TARGET_REF}", "--quiet"],
        timeout=60,
    )


def is_git_ancestor(base_ref: str, tip_ref: str) -> bool:
    result = run_app_command(["git", "merge-base", "--is-ancestor", base_ref, tip_ref], timeout=20)
    return result.returncode == 0


def app_dirty_state() -> tuple[bool, str]:
    result = run_app_command(["git", "status", "--porcelain"], timeout=20)
    if result.returncode != 0:
        return True, command_text(result) or "Unable to inspect local changes."
    details = result.stdout.strip()
    return bool(details), details


def app_version_payload() -> dict:
    fetch = fetch_update_target()
    branch = git_value(["rev-parse", "--abbrev-ref", "HEAD"]) or "unknown"
    sha = git_value(["rev-parse", "--short", "HEAD"]) or "unknown"
    full_sha = git_value(["rev-parse", "HEAD"])
    target_sha = git_value(["rev-parse", "--short", UPDATE_TARGET_REF])
    target_full_sha = git_value(["rev-parse", UPDATE_TARGET_REF])
    dirty, dirty_details = app_dirty_state()
    update_available = False
    status = "check_failed"
    message = f"Could not check latest {UPDATE_BRANCH}."
    if fetch.returncode != 0:
        message = command_text(fetch) or message
    elif full_sha and target_full_sha:
        if full_sha == target_full_sha or is_git_ancestor(UPDATE_TARGET_REF, "HEAD"):
            status = "current"
            message = f"Current version · {target_sha or sha}"
        elif is_git_ancestor("HEAD", UPDATE_TARGET_REF):
            update_available = True
            status = "blocked_dirty" if dirty else "update_available"
            message = (
                f"New version available · {target_sha} blocked by local changes"
                if dirty
                else f"New version available · {target_sha}"
            )
        else:
            status = "manual_required"
            message = f"Manual update required · {UPDATE_TARGET_REF}"
    return {
        "branch": branch,
        "sha": sha,
        "target_branch": UPDATE_BRANCH,
        "target_ref": UPDATE_TARGET_REF,
        "target_sha": target_sha,
        "update_available": update_available,
        "status": status,
        "message": message,
        "dirty": dirty,
        "dirty_details": dirty_details,
        "fallback_command": UPDATE_FALLBACK_COMMAND,
    }


def is_local_request() -> bool:
    return (request.remote_addr or "") in {"127.0.0.1", "::1", "localhost"}


def has_update_header() -> bool:
    return request.headers.get(UPDATE_HEADER_NAME) == UPDATE_HEADER_VALUE


def parse_days(default: int | None = 30) -> int | None:
    """Parse a days=N query param. 0/all means all time."""
    return parse_days_value(request.args.get("days"), default)

def since_clause(days: int | None) -> tuple[str, tuple]:
    if days is None:
        return "", ()
    since = (
        datetime.datetime.now() - datetime.timedelta(days=days)
    ).timestamp() * 1000
    return "WHERE time_created >= ?", (since,)

def parse_top_n(default: int = 8) -> int:
    """Top N visible chart models; remaining models are folded into Other."""
    raw = request.args.get("top_n", default, type=int)
    return max(3, min(raw or default, len(QUALITATIVE_COLORS)))


def requested_interval(default_days: int | None):
    return parse_interval(request.args, default_days=default_days)


def interval_error_response(error: IntervalError):
    return jsonify({"error": str(error), "interval": None}), 400


def empty_daily_response(
    top_n: int,
    selected_tool_id: str | None,
    error_message: str | None = None,
    interval: dict | None = None,
):
    return jsonify(empty_daily_payload(top_n, selected_tool_id, error_message, interval))

SIMULATE_TRUTHY_VALUES = {"1", "true", "yes", "on"}
SIMULATE_FALSEY_VALUES = {"0", "false", "no", "off", ""}


class SimulateModeError(ValueError):
    pass


def _parse_simulate_flag(raw: object | None) -> bool | None:
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value in SIMULATE_TRUTHY_VALUES:
        return True
    if value in SIMULATE_FALSEY_VALUES:
        return False
    raise SimulateModeError(f"Invalid simulate value: {raw!r}. Use one of 1,true,yes,on,0,false,no,off.")


def simulate_enabled() -> bool:
    # Environment default is only used when no request flag is present.
    query_value = request.args.get("simulate")
    if query_value is None:
        query_value = request.args.get("demo")
    if query_value is not None:
        return bool(_parse_simulate_flag(query_value))
    return bool(_parse_simulate_flag(os.environ.get("DASHBOARD_SIMULATE")))


def simulate_error_response(exc: SimulateModeError):
    return jsonify({"error": str(exc), "simulate": None}), 400


def profile_endpoint(name: str, start: float) -> None:
    if str(os.environ.get("DASHBOARD_PROFILE", "")).strip().lower() in {"1", "true", "yes", "on"}:
        app.logger.info("%s total %.1fms", name, (time.perf_counter() - start) * 1000)


# ── API Routes ──────────────────────────────────────────────────────────────

@app.errorhandler(SnapshotBuildTimeoutError)
def snapshot_timeout_error(exc):
    return jsonify({"error": str(exc), "retryable": True}), 503



@app.route("/api/overview")
def api_overview():
    """Aggregate totals for a selected range; days=0/all means all time."""
    started = time.perf_counter()
    try:
        interval = requested_interval(default_days=None)
    except IntervalError as exc:
        return interval_error_response(exc)
    try:
        simulated = simulate_enabled()
    except SimulateModeError as exc:
        return simulate_error_response(exc)
    interval_metadata = interval.metadata()
    if simulated:
        sim_start = interval.start_date if interval.explicit else None
        sim_end = interval.end_date if interval.explicit else None
        overview = build_simulated_dataset(
            interval.days,
            start_date=sim_start,
            end_date=sim_end,
        )["overview"]
        overview["interval"] = interval_metadata
        return jsonify(overview)
    try:
        snapshot = load_dashboard_snapshot(interval.days, interval.start_ms, interval.end_ms)
    except SnapshotBuildTimeoutError as exc:
        return jsonify({"error": str(exc), "retryable": True, "interval": interval_metadata}), 503
    profile_endpoint("api_overview", started)
    payload = build_overview_payload(snapshot, interval.days)
    payload["interval"] = interval_metadata
    return jsonify(payload)


@app.route("/api/models")
def api_models():
    """Session and token totals per model, attributed per assistant message."""
    started = time.perf_counter()
    try:
        interval = requested_interval(default_days=30)
    except IntervalError as exc:
        return interval_error_response(exc)
    try:
        is_sim = simulate_enabled()
    except SimulateModeError as exc:
        return simulate_error_response(exc)
    if is_sim:
        sim_start = interval.start_date if interval.explicit else None
        sim_end = interval.end_date if interval.explicit else None
        simulated = build_simulated_dataset(
            interval.days,
            start_date=sim_start,
            end_date=sim_end,
        )
        models = [enrich_model_row(model) for model in simulated["models"]]
        for model in models:
            model.pop("session_ids", None)
        return jsonify(models)
    snapshot = load_dashboard_snapshot(interval.days, interval.start_ms, interval.end_ms)
    profile_endpoint("api_models", started)
    return jsonify(build_models_payload(snapshot))


@app.route("/api/breakdown")
def api_breakdown():
    """Per-harness, per-model token breakdown for the selected interval."""
    started = time.perf_counter()
    try:
        interval = requested_interval(default_days=30)
    except IntervalError as exc:
        return interval_error_response(exc)
    try:
        is_sim = simulate_enabled()
    except SimulateModeError as exc:
        return simulate_error_response(exc)
    if is_sim:
        sim_start = interval.start_date if interval.explicit else None
        sim_end = interval.end_date if interval.explicit else None
        simulated = build_simulated_dataset(
            interval.days,
            start_date=sim_start,
            end_date=sim_end,
        )
        payload = build_harness_model_breakdown(simulated["models"], interval.days)
    else:
        snapshot = load_dashboard_snapshot(interval.days, interval.start_ms, interval.end_ms)
        payload = build_snapshot_harness_model_breakdown(snapshot, interval.days)
    payload["interval"] = interval.metadata()
    profile_endpoint("api_breakdown", started)
    return jsonify(payload)


@app.route("/api/daily")
def api_daily():
    """Daily token breakdown by model, attributed per assistant message."""
    started = time.perf_counter()
    try:
        interval = requested_interval(default_days=31)
    except IntervalError as exc:
        return interval_error_response(exc)
    interval_metadata = interval.metadata()
    top_n = parse_top_n(default=8)
    selected_model_id = request.args.get("model_id") or None
    selected_tool_id = request.args.get("tool_id") or None
    if selected_tool_id and selected_tool_id not in CONNECTED_TOOL_IDS:
        if selected_tool_id in KNOWN_TOOL_IDS:
            source_label = tool_source_label(selected_tool_id) or selected_tool_id
            return empty_daily_response(
                top_n,
                selected_tool_id,
                error_message=f"{source_label} is planned and not connected yet.",
                interval=interval_metadata,
            )
        return (
            jsonify({
                "error": f"Unsupported tool_id: {selected_tool_id}.",
                "dates": [],
                "models": [],
                "data": {},
                "top_n": top_n,
                "other_count": 0,
                "selected_model_id": None,
                "selected_tool_id": None,
                "selected_tool_label": None,
                "date_axis": "observed",
                "interval": interval_metadata,
            }),
            400,
        )
    try:
        is_sim = simulate_enabled()
    except SimulateModeError as exc:
        return simulate_error_response(exc)
    if is_sim:
        sim_start = interval.start_date if interval.explicit else None
        sim_end = interval.end_date if interval.explicit else None
        simulated = build_simulated_dataset(
            interval.days,
            start_date=sim_start,
            end_date=sim_end,
        )
        daily_data = simulated["daily"]
        dates = simulated["dates"]
        simulated_models = [
            item for item in simulated["models"]
            if selected_tool_id is None or item.get("tool_id") == selected_tool_id
        ]
        all_models_ordered = [
            item["chart_model_id"]
            for item in sorted(
                simulated_models,
                key=lambda item: item.get("tokens_effective_total") or item.get("tokens_total") or 0,
                reverse=True,
            )
        ]
        model_map = {
            item["chart_model_id"]: {
                "label": item["label"],
                "model_id": item["model_id"],
                "provider": item["provider"],
                "color": item["color"],
            }
            for item in simulated_models
        }
        model_totals = {
            item["chart_model_id"]: item.get("tokens_effective_total") or item.get("tokens_total") or 0
            for item in simulated_models
        }
        model_total_display = {
            item["chart_model_id"]: item.get("tokens_total", 0)
            for item in simulated_models
        }
        active_models = [m for m in all_models_ordered if model_totals.get(m, 0) > 0]
        top_models = [selected_model_id] if selected_model_id in active_models else active_models[:top_n]
        other_models = [m for m in all_models_ordered if m not in top_models]
        chart_data = {}
        for dt in dates:
            chart_data[dt] = {
                mid: daily_data[dt].get(mid, {
                    "sessions": 0,
                    "messages": 0,
                    "tokens_input": 0,
                    "tokens_output": 0,
                    "tokens_total": 0,
                    "tokens_effective_total": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                })
                for mid in top_models
            }
            other = {
                "sessions": 0,
                "messages": 0,
                "tokens_input": 0,
                "tokens_output": 0,
                "tokens_total": 0,
                "tokens_effective_total": 0,
                "cache_read": 0,
                "cache_write": 0,
            }
            for mid in other_models:
                row = daily_data[dt].get(mid)
                if not row:
                    continue
                for key in other:
                    other[key] += row.get(key, 0)
            if not selected_model_id and (other["tokens_total"] > 0 or other["sessions"] > 0):
                chart_data[dt]["other"] = other

        chart_models = []
        for index, mid in enumerate(top_models):
            rank = active_models.index(mid) if mid in active_models else index
            meta = model_map[mid]
            chart_models.append({
                "id": mid,
                "label": meta["label"],
                "color": chart_color(rank, meta["model_id"], meta["provider"]),
                "tokens_total": model_total_display.get(mid, 0),
                "tokens_effective_total": model_totals.get(mid, 0),
                "rank": rank + 1,
            })
        if not selected_model_id and any("other" in chart_data[dt] for dt in dates):
            chart_models.append({
                "id": "other",
                "label": f"Other ({len(other_models)} models)",
                "color": OTHER_CHART_COLOR,
                "tokens_total": sum(model_total_display.get(mid, 0) for mid in other_models),
                "tokens_effective_total": sum(model_totals.get(mid, 0) for mid in other_models),
                "rank": None,
            })
            for dt in dates:
                chart_data[dt].setdefault(
                    "other",
                    {
                        "sessions": 0,
                        "messages": 0,
                        "tokens_input": 0,
                        "tokens_output": 0,
                        "tokens_total": 0,
                        "tokens_effective_total": 0,
                        "cache_read": 0,
                        "cache_write": 0,
                    },
                )

        return jsonify({
            "dates": dates,
            "models": chart_models,
            "data": chart_data,
            "top_n": top_n,
            "other_count": 0 if selected_model_id else len(other_models),
            "selected_model_id": selected_model_id if selected_model_id in active_models else None,
            "selected_tool_id": selected_tool_id,
            "selected_tool_label": tool_source_label(selected_tool_id),
            "date_axis": "calendar",
            "interval": interval_metadata,
        })
    snapshot = load_dashboard_snapshot(interval.days, interval.start_ms, interval.end_ms)
    records, error_message = daily_records_for_tool(snapshot, selected_tool_id)
    if error_message:
        return empty_daily_response(
            top_n,
            selected_tool_id,
            error_message=error_message,
            interval=interval_metadata,
        )
    profile_endpoint("api_daily", started)
    source_coverage_complete = daily_source_coverage_complete(snapshot, selected_tool_id)
    start_date = interval.start_date
    end_date = interval.end_date
    if start_date is None or end_date is None:
        observed_dates = [datetime.date.fromisoformat(row["date"]) for row in records]
        if observed_dates:
            start_date = min(observed_dates)
            end_date = max(observed_dates)
    date_axis = calendar_daily_dates(start_date, end_date)
    payload = build_daily_from_model_records(
        records,
        top_n,
        selected_model_id,
        selected_tool_id,
        date_axis=date_axis,
        fill_missing_models=source_coverage_complete,
    )
    payload["date_axis"] = (
        "observed" if date_axis is None
        else "calendar" if source_coverage_complete
        else "calendar_partial"
    )
    payload["interval"] = interval_metadata
    return jsonify(payload)


@app.route("/api/history")
@app.route("/api/usage-history")
def api_usage_history():
    """Recent sessions feed."""
    started = time.perf_counter()
    limit = request.args.get("limit", "50", type=int)
    offset = request.args.get("offset", "0", type=int)
    try:
        interval = requested_interval(default_days=None)
    except IntervalError as exc:
        return interval_error_response(exc)
    try:
        is_sim = simulate_enabled()
    except SimulateModeError as exc:
        return simulate_error_response(exc)

    if is_sim:
        sim_start = interval.start_date if interval.explicit else None
        sim_end = interval.end_date if interval.explicit else None
        history = build_simulated_dataset(
            interval.days,
            start_date=sim_start,
            end_date=sim_end,
        )["history"]
        start = int(offset or 0)
        count = int(limit or 50)
        return jsonify(history[start: start + count])
    if interval.kind == "all" and not interval.explicit:
        history_snapshot = load_dashboard_snapshot(None)
        recent_snapshot = load_dashboard_snapshot(30)
    else:
        history_snapshot = load_dashboard_snapshot(interval.days, interval.start_ms, interval.end_ms)
        recent_snapshot = history_snapshot
    start = int(offset or 0)
    count = int(limit or 50)
    profile_endpoint("api_usage_history", started)
    return jsonify(build_history_payload(history_snapshot, recent_snapshot, offset=start, limit=count))


@app.route("/api/refresh")
def api_refresh():
    """Return the last session timestamp so the UI can poll for updates."""
    try:
        is_sim = simulate_enabled()
    except SimulateModeError as exc:
        return simulate_error_response(exc)
    if is_sim:
        return jsonify({"last_updated": int(time.time() * 1000)})
    schema = dashboard_config.opencode_source_status()
    if schema["status"] != "active":
        return jsonify({
            "last_updated": 0,
            "status": schema["status"],
            "status_label": schema["status_label"],
            "reason": schema.get("reason"),
        })
    conn = get_db()
    cur = conn.execute(
        "SELECT MAX(time_updated) as max_ts FROM session"
    )
    row = cur.fetchone()
    conn.close()
    return jsonify({"last_updated": row["max_ts"] or 0})


@app.route("/api/app-version")
def api_app_version():
    """Return local dashboard version metadata for the update control."""
    if not is_local_request():
        return (
            jsonify({
                "status": "forbidden",
                "error": "App version is only available from localhost.",
            }),
            403,
        )
    if not has_update_header():
        return (
            jsonify({
                "status": "forbidden",
                "error": "App version requires a dashboard UI request.",
            }),
            403,
        )
    return jsonify(app_version_payload())


@app.route("/api/update", methods=["POST"])
def api_update():
    """Fast-forward this local dashboard checkout, then sync dependencies."""
    if not is_local_request():
        return (
            jsonify({
                "status": "forbidden",
                "error": "Update is only available from localhost.",
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            403,
        )

    if not has_update_header():
        return (
            jsonify({
                "status": "forbidden",
                "error": "Update requires a dashboard UI request.",
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            403,
        )

    fetch = fetch_update_target()
    old_sha = git_value(["rev-parse", "--short", "HEAD"]) or "unknown"
    old_full_sha = git_value(["rev-parse", "HEAD"])
    target_sha = git_value(["rev-parse", "--short", UPDATE_TARGET_REF])
    target_full_sha = git_value(["rev-parse", UPDATE_TARGET_REF])
    if fetch.returncode != 0 or not old_full_sha or not target_full_sha:
        return (
            jsonify({
                "status": "failure",
                "old_sha": old_sha,
                "new_sha": old_sha,
                "error": f"Could not check latest {UPDATE_BRANCH}.",
                "output": command_text(fetch),
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            500,
        )

    if old_full_sha == target_full_sha or is_git_ancestor(UPDATE_TARGET_REF, "HEAD"):
        return jsonify({
            "status": "already_current",
            "old_sha": old_sha,
            "new_sha": old_sha,
            "target_sha": target_sha,
            "restart_required": False,
            "output": f"Already up to date with {UPDATE_TARGET_REF}.",
            "fallback_command": UPDATE_FALLBACK_COMMAND,
        })

    dirty, dirty_details = app_dirty_state()
    if dirty:
        return (
            jsonify({
                "status": "local_changes",
                "old_sha": old_sha,
                "new_sha": old_sha,
                "target_sha": target_sha,
                "error": "Local changes detected. Update manually to avoid overwriting work.",
                "output": dirty_details,
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            409,
        )

    if not is_git_ancestor("HEAD", UPDATE_TARGET_REF):
        return (
            jsonify({
                "status": "manual_required",
                "old_sha": old_sha,
                "new_sha": old_sha,
                "target_sha": target_sha,
                "error": f"This checkout cannot fast-forward to {UPDATE_TARGET_REF}.",
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            409,
        )

    try:
        pull = run_app_command(["git", "pull", "--ff-only", UPDATE_REMOTE, UPDATE_BRANCH], timeout=120)
    except subprocess.TimeoutExpired:
        return (
            jsonify({
                "status": "failure",
                "old_sha": old_sha,
                "new_sha": old_sha,
                "target_sha": target_sha,
                "error": f"Update failed. git pull --ff-only {UPDATE_REMOTE} {UPDATE_BRANCH} timed out.",
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            500,
        )
    if pull.returncode != 0:
        return (
            jsonify({
                "status": "failure",
                "old_sha": old_sha,
                "new_sha": old_sha,
                "target_sha": target_sha,
                "error": f"Update failed during git pull --ff-only {UPDATE_REMOTE} {UPDATE_BRANCH}.",
                "output": command_text(pull),
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            500,
        )

    try:
        sync = run_app_command(["uv", "sync"], timeout=180)
    except subprocess.TimeoutExpired:
        new_sha = git_value(["rev-parse", "--short", "HEAD"]) or old_sha
        return (
            jsonify({
                "status": "failure",
                "old_sha": old_sha,
                "new_sha": new_sha,
                "target_sha": target_sha,
                "error": "Update failed. uv sync timed out.",
                "output": command_text(pull),
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            500,
        )
    new_sha = git_value(["rev-parse", "--short", "HEAD"]) or old_sha
    if sync.returncode != 0:
        return (
            jsonify({
                "status": "failure",
                "old_sha": old_sha,
                "new_sha": new_sha,
                "target_sha": target_sha,
                "error": "Update failed during uv sync.",
                "output": command_text(sync),
                "fallback_command": UPDATE_FALLBACK_COMMAND,
            }),
            500,
        )

    status = "already_current" if old_sha == new_sha else "updated"
    return jsonify({
        "status": status,
        "old_sha": old_sha,
        "new_sha": new_sha,
        "target_sha": target_sha,
        "restart_required": status == "updated",
        "output": "\n".join(part for part in [command_text(pull), command_text(sync)] if part),
        "fallback_command": UPDATE_FALLBACK_COMMAND,
    })


# ── Page Routes ──────────────────────────────────────────────────────────────


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/settings")
def settings():
    sources = dashboard_config.current_tool_sources()
    return render_template(
        "settings.html",
        sources=sources,
        opencode_db_path=dashboard_config.display_path(dashboard_config.DB_PATH),
        opencode_env="OPENCODE_DB_PATH",
        codex_env="(uses CODEX_STATE_PATH default; no env override)",
        hermes_env="(uses HERMES_STATE_PATH default; no env override)",
        cursor_env="DASHBOARD_CURSOR_STATE_PATH",
    )


@app.route("/favicon.ico")
def favicon():
    return Response(
        Path(app.root_path, "static", "favicon.svg").read_text(),
        mimetype="image/svg+xml",
    )


# ── Main ────────────────────────────────────────────────────────────────────


def main(env: dict | None = None) -> None:
    host, port, debug = dashboard_config.server_settings(env)
    display_host = "localhost" if host in dashboard_config.LOOPBACK_HOSTS else host
    print(f"◆ Coding Agent Usage Dashboard → http://{display_host}:{port}")
    print(f"◆ Database: {dashboard_config.DB_PATH}")
    if host not in dashboard_config.LOOPBACK_HOSTS:
        print(
            f"◆ Warning: bound to {host}, so local usage metadata is reachable "
            "beyond this machine. Only do this on a trusted network."
        )
    app.run(host=host, port=port, debug=debug)


if __name__ == "__main__":
    main()
