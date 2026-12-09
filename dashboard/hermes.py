"""Hermes source adapter.

Trust boundary: ~/.hermes/state.db `sessions` is the authoritative source for
session metadata and token metrics. Hermes stores non-cache input, output,
cache read, and cache write counts as separate session columns, so dashboard
totals stay `input_tokens + output_tokens` with cache surfaced separately.
Message text is never parsed to infer unavailable metrics.
"""

from __future__ import annotations

import datetime
import json
import sqlite3

from . import config
from .config import display_path
from .intervals import resolve_bounds
from .pricing import estimate_cost, normalize_model, openrouter_model_url, pricing_model_resolution
from .source_utils import safe_int, sum_available
from .token_metrics import effective_token_total


def hermes_records(
    days: int | None = None,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[dict]:
    """Normalize Hermes session rows into dashboard records."""
    if not config.hermes_source_available():
        return []

    start_ms, end_ms = resolve_bounds(days, start_ms, end_ms)
    clauses = []
    params = []
    if start_ms is not None:
        clauses.append("started_at >= ?")
        params.append(start_ms / 1000)
    if end_ms is not None:
        clauses.append("started_at < ?")
        params.append(end_ms / 1000)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params = tuple(params)
    conn = sqlite3.connect(f"file:{config.HERMES_STATE_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(f"""
            SELECT
                id,
                source,
                title,
                started_at,
                ended_at,
                message_count,
                tool_call_count,
                model,
                billing_provider,
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cache_write_tokens,
                estimated_cost_usd,
                actual_cost_usd,
                cost_status,
                cost_source
            FROM sessions
            {where}
            ORDER BY started_at DESC
        """, params).fetchall()
    finally:
        conn.close()

    records = []
    for row in rows:
        model_id = row["model"] or "unknown"
        provider = row["billing_provider"] or "unknown"
        started = float(row["started_at"] or 0)
        ended = float(row["ended_at"] or 0) if row["ended_at"] is not None else None
        started_dt = datetime.datetime.fromtimestamp(started) if started else None
        ended_dt = datetime.datetime.fromtimestamp(ended) if ended else None
        input_tokens = safe_int(row["input_tokens"], None)
        output_tokens = safe_int(row["output_tokens"], None)
        cache_read = safe_int(row["cache_read_tokens"], None)
        cache_write = safe_int(row["cache_write_tokens"], None)
        records.append({
            "tool": "Hermes",
            "tool_id": "hermes",
            "tool_color": config.TOOL_COLOR_MAP.get("hermes", "#EAB308"),
            "source_path": display_path(config.HERMES_STATE_PATH),
            "id": row["id"],
            "session_id": row["id"],
            "timestamp": int(started * 1000) if started else 0,
            "created": started_dt.strftime("%Y-%m-%d %H:%M:%S") if started_dt else None,
            "created_at": started_dt.strftime("%Y-%m-%d %H:%M:%S") if started_dt else None,
            "updated": ended_dt.strftime("%Y-%m-%d %H:%M:%S") if ended_dt else None,
            "date": started_dt.date().isoformat() if started_dt else None,
            "title": row["title"] or row["id"],
            "directory": row["source"],
            "provider": provider,
            "model_id": model_id,
            "model": f"{provider}/{model_id}",
            "chart_model_id": f"{provider}/{model_id}",
            "label": normalize_model(json.dumps({"id": model_id, "providerID": provider}))["label"],
            "sessions": 1,
            "messages": safe_int(row["message_count"], 0) or 0,
            "tool_calls": safe_int(row["tool_call_count"], 0) or 0,
            "tokens_input": input_tokens,
            "raw_tokens_input": input_tokens,
            "tokens_output": output_tokens,
            "tokens_total": (input_tokens or 0) + (output_tokens or 0) if input_tokens is not None and output_tokens is not None else None,
            "tokens_effective_total": effective_token_total(
                (input_tokens or 0) + (output_tokens or 0) if input_tokens is not None and output_tokens is not None else None,
                cache_read,
                cache_write,
            ),
            "cache_read": cache_read,
            "cache_write": cache_write,
            "cache_write_available": cache_write is not None,
            "metrics_note": "Hermes session totals come from ~/.hermes/state.db sessions columns; total tokens are input_tokens + output_tokens with cache read/write tracked separately.",
            "estimated_cost": row["estimated_cost_usd"],
            "actual_cost": row["actual_cost_usd"],
            "cost_status": row["cost_status"],
            "cost_source": row["cost_source"],
            "files_changed": None,
            "additions": None,
            "deletions": None,
        })
    return records


def hermes_overview(days: int | None = None, *, records: list[dict] | None = None) -> dict | None:
    records = records if records is not None else hermes_records(days)
    if not records:
        return None
    dates = sorted({r["date"] for r in records if r.get("date")})
    total_input = sum_available(records, "tokens_input") or 0
    total_output = sum_available(records, "tokens_output") or 0
    return {
        "total_sessions": len({r["session_id"] for r in records}),
        "total_input": total_input,
        "total_output": total_output,
        "total_tokens": total_input + total_output,
        "cache_read": sum_available(records, "cache_read") or 0,
        "cache_write": sum_available(records, "cache_write") or 0,
        "first_session": dates[0] if dates else None,
        "last_session": dates[-1] if dates else None,
    }


def _trusted_hermes_accounting_cost(record: dict) -> float | None:
    """Return Hermes session-accounting cost only when the row says it was actually costed."""
    status = (record.get("cost_status") or "").strip().lower()
    source = (record.get("cost_source") or "").strip().lower()
    if status in {"", "unknown"} or source in {"", "none", "unknown"}:
        return None
    accounted_cost = record.get("actual_cost")
    if accounted_cost is None:
        accounted_cost = record.get("estimated_cost")
    return accounted_cost


def _hermes_pricing_url(provider: str, model_id: str) -> str | None:
    """Return a public model reference URL when Hermes accounting names a known model."""
    if "/" in (model_id or ""):
        return openrouter_model_url(model_id)
    return openrouter_model_url(pricing_model_resolution(provider, model_id).model_id)


def aggregate_hermes_models(days: int | None = 30, *, records: list[dict] | None = None) -> list[dict]:
    grouped = {}
    for record in (records if records is not None else hermes_records(days)):
        key = (record["provider"], record["model_id"])
        agg = grouped.setdefault(key, {
            "tool": "Hermes",
            "tool_id": "hermes",
            "tool_color": config.TOOL_COLOR_MAP.get("hermes", "#EAB308"),
            "source_path": display_path(config.HERMES_STATE_PATH),
            "provider": record["provider"],
            "model_id": record["model_id"],
            "label": normalize_model(json.dumps({"id": record["model_id"], "providerID": record["provider"]}))["label"],
            "chart_model_id": record["chart_model_id"],
            "sessions": 0,
            "_session_ids": set(),
            "messages": 0,
            "tokens_input": 0,
            "tokens_output": 0,
            "tokens_total": 0,
            "tokens_effective_total": 0,
            "cache_read": 0,
            "cache_write": 0,
            "cache_write_available": True,
            "accounted_cost": 0.0,
            "accounted_sessions": 0,
            "accounted_tokens_total": 0,
            "unaccounted_sessions": 0,
            "unaccounted_tokens_total": 0,
        })
        agg["sessions"] += 1
        agg["_session_ids"].add(record["session_id"])
        agg["messages"] += record.get("messages") or 0
        agg["tokens_input"] += record.get("tokens_input") or 0
        agg["tokens_output"] += record.get("tokens_output") or 0
        agg["tokens_total"] += record.get("tokens_total") or 0
        agg["tokens_effective_total"] += effective_token_total(
            record.get("tokens_total"),
            record.get("cache_read"),
            record.get("cache_write"),
        )
        agg["cache_read"] += record.get("cache_read") or 0
        agg["cache_write"] += record.get("cache_write") or 0
        accounted_cost = _trusted_hermes_accounting_cost(record)
        record_tokens_total = record.get("tokens_total") or 0
        if accounted_cost is not None:
            agg["accounted_cost"] += float(accounted_cost)
            agg["accounted_sessions"] += 1
            agg["accounted_tokens_total"] += record_tokens_total
        else:
            agg["unaccounted_sessions"] += 1
            agg["unaccounted_tokens_total"] += record_tokens_total
    models = sorted(grouped.values(), key=lambda item: item["tokens_effective_total"], reverse=True)
    for item in models:
        item["session_ids"] = sorted(item.pop("_session_ids"))
        accounted_sessions = item.get("accounted_sessions", 0)
        unaccounted_sessions = item.get("unaccounted_sessions", 0)
        if accounted_sessions and not unaccounted_sessions:
            accounted_cost = item.pop("accounted_cost")
            item.update({
                "estimated_cost": accounted_cost,
                "pricing_status": "priced",
                "pricing_source": "Hermes session accounting",
                "pricing_model_id": item["chart_model_id"],
                "pricing_url": _hermes_pricing_url(item["provider"], item["model_id"]),
                "cost_basis": "actual_or_session_estimate",
                "cost_breakdown": None,
            })
        elif accounted_sessions:
            accounted_cost = item.pop("accounted_cost")
            provider_estimate = estimate_cost(
                item["provider"],
                item["model_id"],
                item["tokens_input"],
                item["tokens_output"],
                item["cache_read"],
                item["cache_write"],
            )
            accounting_note = f"Hermes session accounting covers {accounted_sessions}/{item['sessions']} sessions"
            if provider_estimate.get("pricing_status") == "unpriced":
                item.update({
                    "estimated_cost": None,
                    "pricing_status": "partial",
                    "pricing_source": accounting_note,
                    "pricing_model_id": item["chart_model_id"],
                    "pricing_url": _hermes_pricing_url(item["provider"], item["model_id"]),
                    "cost_basis": "partial_actual_or_session_estimate",
                    "partial_cost_usd": accounted_cost,
                    "cost_breakdown": None,
                })
            else:
                provider_source = provider_estimate.get("pricing_source") or "provider/model pricing"
                provider_estimate["pricing_source"] = f"{provider_source}; {accounting_note}"
                provider_estimate["cost_basis"] = "api_equivalent_estimate_with_partial_session_accounting"
                provider_estimate["session_accounting_partial_cost_usd"] = accounted_cost
                provider_estimate["session_accounting_note"] = accounting_note
                item.update(provider_estimate)
        else:
            item.pop("accounted_cost", None)
            item.update(estimate_cost(
                item["provider"],
                item["model_id"],
                item["tokens_input"],
                item["tokens_output"],
                item["cache_read"],
                item["cache_write"],
            ))
    return models
