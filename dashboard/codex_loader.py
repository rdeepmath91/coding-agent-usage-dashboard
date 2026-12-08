"""Bounded Codex snapshot loader.

Codex rollout parsing can be slow on large corpora. This module runs the full
Codex read path (metadata lookup + rollout parsing + aggregation) in a killable
worker process with a small budget so overview requests cannot hang.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import threading
import time
from typing import Any

from . import config as dashboard_config
from .codex import aggregate_codex_models, codex_overview, codex_records

logger = logging.getLogger(__name__)

DEFAULT_CODEX_BUDGET_SECONDS = 2.0
DEFAULT_CODEX_COOLDOWN_SECONDS = 30.0


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def codex_budget_seconds() -> float:
    return _float_env("DASHBOARD_CODEX_BUDGET_SECONDS", DEFAULT_CODEX_BUDGET_SECONDS)


def codex_cooldown_seconds() -> float:
    return _float_env("DASHBOARD_CODEX_COOLDOWN_SECONDS", DEFAULT_CODEX_COOLDOWN_SECONDS)


def _empty_result(*, status: str, reason: str) -> dict[str, Any]:
    return {
        "records": [],
        "overview": None,
        "models": [],
        "status": status,
        "status_label": "Unavailable" if status == "unavailable" else "Degraded",
        "reason": reason,
        "partial": True,
    }


def _compute_codex_payload(days: int | None, start_ms: int | None, end_ms: int | None) -> dict[str, Any]:
    records = codex_records(days, start_ms=start_ms, end_ms=end_ms)
    return {
        "records": records,
        "overview": codex_overview(days, records=records),
        "models": aggregate_codex_models(days, records=records),
        "status": "ok",
        "status_label": "Active source",
        "reason": None,
        "partial": False,
    }


def _worker(days: int | None, start_ms: int | None, end_ms: int | None, queue: mp.Queue) -> None:
    try:
        queue.put(("ok", _compute_codex_payload(days, start_ms, end_ms)))
    except Exception as exc:  # pragma: no cover - exercised via parent
        queue.put(("error", f"{exc.__class__.__name__}: {exc}"))


_CODEX_LOCK = threading.Lock()
_CODEX_INFLIGHT: dict[tuple, dict[str, Any]] = {}
_CODEX_LAST_TIMEOUT_AT: dict[tuple, float] = {}
_CODEX_CACHE: dict[tuple, dict[str, Any]] = {}


def _state_signature() -> tuple:
    path = dashboard_config.CODEX_STATE_PATH
    p = path
    try:
        import pathlib
        pp = pathlib.Path(p)
        st = pp.stat()
        sig = (str(pp), st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (str(p), None, None)
    wal = f"{p}-wal"
    try:
        import pathlib
        wp = pathlib.Path(wal)
        st = wp.stat()
        wsig = (str(wp), st.st_mtime_ns, st.st_size)
    except OSError:
        wsig = (str(wal), None, None)
    return (sig, wsig)


def _relative_bucket(days: int | None, start_ms: int | None, end_ms: int | None) -> int | None:
    if days is None or start_ms is not None or end_ms is not None:
        return None
    # Align with snapshot relative-range freshness; keeps "last N days" moving.
    return int(time.time() // 300)


def _job_key(days: int | None, start_ms: int | None, end_ms: int | None) -> tuple:
    # Include cheap state-db signatures so completed results don't go stale when
    # Codex state changes. Rollout content is handled by #56 (incremental parsing).
    return (days, start_ms, end_ms, _relative_bucket(days, start_ms, end_ms), _state_signature())


def _spawn_job(days: int | None, start_ms: int | None, end_ms: int | None) -> dict[str, Any]:
    ctx = mp.get_context("fork") if "fork" in mp.get_all_start_methods() else mp.get_context()
    queue: mp.Queue = ctx.Queue(maxsize=1)
    proc = ctx.Process(target=_worker, args=(days, start_ms, end_ms, queue), daemon=True)
    proc.start()
    return {"process": proc, "queue": queue, "started_at": time.monotonic()}


def _cleanup_job(job: dict[str, Any]) -> None:
    proc = job.get("process")
    queue = job.get("queue")
    if proc is not None and proc.is_alive():
        proc.terminate()
        proc.join(timeout=0.2)
        if proc.is_alive() and hasattr(proc, "kill"):
            proc.kill()
            proc.join(timeout=0.2)
    if queue is not None:
        try:
            queue.close()
            queue.join_thread()
        except Exception:
            pass


def clear_codex_loader_cache() -> None:
    with _CODEX_LOCK:
        jobs = list(_CODEX_INFLIGHT.values())
        _CODEX_INFLIGHT.clear()
        _CODEX_LAST_TIMEOUT_AT.clear()
        _CODEX_CACHE.clear()
    for job in jobs:
        _cleanup_job(job)


def load_codex_snapshot(days: int | None, start_ms: int | None = None, end_ms: int | None = None) -> dict[str, Any]:
    """Return Codex snapshot data, or an explicit degraded result on timeout/busy."""
    if not dashboard_config.codex_source_available():
        return {
            "records": [],
            "overview": None,
            "models": [],
            "status": "unavailable",
            "status_label": "No local state",
            "reason": "Codex CLI data is unavailable.",
            "partial": False,
        }

    key = _job_key(days, start_ms, end_ms)
    budget = codex_budget_seconds()
    cooldown = codex_cooldown_seconds()
    now = time.monotonic()

    with _CODEX_LOCK:
        cached = _CODEX_CACHE.get(key)
        if cached is not None:
            return dict(cached)

        last_timeout = _CODEX_LAST_TIMEOUT_AT.get(key)
        if last_timeout is not None and (now - last_timeout) < cooldown:
            return _empty_result(
                status="degraded",
                reason=f"Codex is cooling down after a timeout; retry in {int(max(1, cooldown - (now - last_timeout)))}s.",
            )

        job = _CODEX_INFLIGHT.get(key)
        if job is None:
            job = _spawn_job(days, start_ms, end_ms)
            _CODEX_INFLIGHT[key] = job
            owner = True
        else:
            owner = False
        proc = job["process"]
        queue = job["queue"]
        started_at = job["started_at"]

    remaining = budget - (time.monotonic() - started_at)
    if remaining <= 0:
        # Existing job exceeded budget.
        with _CODEX_LOCK:
            current = _CODEX_INFLIGHT.get(key)
            if current is job:
                _CODEX_INFLIGHT.pop(key, None)
                _CODEX_LAST_TIMEOUT_AT[key] = time.monotonic()
            else:
                job = None
        if job is not None:
            _cleanup_job(job)
        return _empty_result(status="degraded", reason="Codex timed out while reading local rollout data.")

    if not owner:
        # Another request is already loading this range; do not block indefinitely.
        proc.join(timeout=min(remaining, 0.05))
        if proc.is_alive():
            return _empty_result(status="degraded", reason="Codex is busy loading local rollout data.")
        # Completed: let owner collect; return cached/empty-safe fallback.
        with _CODEX_LOCK:
            cached = _CODEX_CACHE.get(key)
        if cached is not None:
            return dict(cached)
        return _empty_result(status="degraded", reason="Codex is busy loading local rollout data.")

    proc.join(timeout=max(0.0, remaining))
    if proc.is_alive():
        with _CODEX_LOCK:
            current = _CODEX_INFLIGHT.get(key)
            if current is job:
                _CODEX_INFLIGHT.pop(key, None)
                _CODEX_LAST_TIMEOUT_AT[key] = time.monotonic()
        _cleanup_job(job)
        logger.warning("Codex snapshot timed out after %.2fs (days=%s)", budget, days)
        return _empty_result(status="degraded", reason="Codex timed out while reading local rollout data.")

    payload = None
    error_reason = None
    try:
        if not queue.empty():
            kind, value = queue.get_nowait()
            if kind == "ok":
                payload = value
            else:
                error_reason = str(value)
        else:
            error_reason = f"Codex loader exited without result (exit={proc.exitcode})."
    except Exception as exc:
        error_reason = f"{exc.__class__.__name__}: {exc}"
    finally:
        with _CODEX_LOCK:
            current = _CODEX_INFLIGHT.get(key)
            if current is job:
                _CODEX_INFLIGHT.pop(key, None)
        try:
            queue.close()
            queue.join_thread()
        except Exception:
            pass

    if payload is None:
        logger.warning("Codex snapshot unavailable: %s", error_reason)
        return _empty_result(status="degraded", reason=f"Codex data could not be loaded: {error_reason}")

    with _CODEX_LOCK:
        # Cache only complete (non-partial) results.
        if not payload.get("partial"):
            _CODEX_CACHE[key] = dict(payload)
    return dict(payload)
