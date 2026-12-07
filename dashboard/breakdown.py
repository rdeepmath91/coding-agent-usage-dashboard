"""Per-harness, per-model breakdown shaping for dashboard APIs/UI."""

from __future__ import annotations

from .config import TOOL_COLOR_MAP, tool_source_label
from .token_metrics import effective_token_total


def _n(v):
    return int(v or 0)


def _availability(record: dict) -> dict:
    # cache write: Cursor has it explicitly unavailable; Codex None but unavailable; Hermes has it (even 0).
    tool = record.get("tool_id")
    cache_read_available = record.get("cache_read") is not None
    # cache_write_available may be explicit
    if "cache_write_available" in record:
        cache_write_available = bool(record.get("cache_write_available"))
    else:
        cache_write_available = record.get("cache_write") is not None
    # output available when not None
    output_available = record.get("tokens_output") is not None
    input_available = record.get("tokens_input") is not None or record.get("non_cache_input") is not None
    return {
        "input_available": bool(input_available),
        "output_available": bool(output_available),
        "cache_read_available": bool(cache_read_available),
        "cache_write_available": bool(cache_write_available),
    }


def enrich_model_row(record: dict) -> dict:
    """Return a model-row shape with harness/availability metadata."""
    tool_id = record.get("tool_id")
    tool_label = record.get("tool") or tool_source_label(tool_id) or tool_id
    non_cache_input = record.get("non_cache_input")
    if non_cache_input is None:
        non_cache_input = record.get("tokens_input")
    cache_read = record.get("cache_read")
    cache_write = record.get("cache_write")
    total = record.get("tokens_total")
    if total is None and record.get("tokens_input") is not None and record.get("tokens_output") is not None:
        total = _n(record.get("tokens_input")) + _n(record.get("tokens_output"))
    effective = record.get("tokens_effective_total")
    if effective is None:
        effective = effective_token_total(total, cache_read, cache_write)
    row = dict(record)
    row.update({
        "harness_id": tool_id,
        "harness_label": tool_label,
        "tool": tool_label,
        "tool_color": record.get("tool_color") or TOOL_COLOR_MAP.get(tool_id, "#64748B"),
        "non_cache_input": non_cache_input,
        "tokens_total": total,
        "tokens_effective_total": effective,
        "sessions": _n(record.get("sessions")),
        "messages": _n(record.get("messages")),
        "tokens_input": record.get("tokens_input"),
        "tokens_output": record.get("tokens_output"),
        "cache_read": cache_read,
        "cache_write": cache_write,
    })
    row.update(_availability(row))
    return row


def snapshot_model_rows(snapshot: dict) -> list[dict]:
    rows: list[dict] = []
    # OpenCode aggregates: snapshot['opencode']['models']? depends
    opencode = snapshot.get("opencode") or {}
    # try common shapes
    op_models = opencode.get("models") or opencode.get("model_rows") or []
    # fallback: build from opencode['daily']? not needed
    for r in op_models:
        item = dict(r)
        item.setdefault("tool_id", "opencode")
        item.setdefault("tool", "OpenCode")
        rows.append(enrich_model_row(item))

    for key, tool_id, label in (
        ("codex_models", "codex", "Codex CLI"),
        ("hermes_models", "hermes", "Hermes"),
        ("cursor_models", "cursor", "Cursor"),
    ):
        for r in snapshot.get(key) or []:
            item = dict(r)
            item.setdefault("tool_id", tool_id)
            item.setdefault("tool", label)
            rows.append(enrich_model_row(item))
    # preserve ranking-ish order by effective then total
    rows.sort(key=lambda r: (_n(r.get("tokens_effective_total")), _n(r.get("tokens_total"))), reverse=True)
    return rows


def build_harness_model_breakdown(model_rows: list[dict], days: int | None) -> dict:
    rows = [enrich_model_row(r) for r in model_rows]
    harnesses: dict[str, dict] = {}
    for row in rows:
        hid = row.get("harness_id") or row.get("tool_id") or "unknown"
        h = harnesses.setdefault(hid, {
            "id": hid,
            "label": row.get("harness_label") or row.get("tool") or tool_source_label(hid) or hid,
            "tool_id": hid,
            "tool_color": row.get("tool_color") or TOOL_COLOR_MAP.get(hid, "#64748B"),
            "sessions": 0,
            "messages": 0,
            "tokens_input": 0,
            "tokens_output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "tokens_total": 0,
            "tokens_effective_total": 0,
            "models_count": 0,
            "_session_ids": set(),
            "_has_session_ids": True,
            "input_available": False,
            "output_available": False,
            "cache_read_available": False,
            "cache_write_available": False,
            "models": [],
        })
        session_ids = row.get("session_ids")
        if session_ids is None:
            h["_has_session_ids"] = False
        else:
            h["_session_ids"].update(session_ids)
        h["messages"] += _n(row.get("messages"))
        h["tokens_input"] += _n(row.get("tokens_input"))
        h["tokens_output"] += _n(row.get("tokens_output"))
        h["cache_read"] += _n(row.get("cache_read"))
        h["cache_write"] += _n(row.get("cache_write"))
        h["tokens_total"] += _n(row.get("tokens_total"))
        h["tokens_effective_total"] += _n(row.get("tokens_effective_total"))
        h["models_count"] += 1
        for k in ("input_available", "output_available", "cache_read_available", "cache_write_available"):
            h[k] = bool(h[k] or row.get(k))
        h["models"].append(row)

    # ensure known harness order
    order = ["opencode", "codex", "hermes", "cursor"]
    ordered = []
    for hid in order:
        if hid in harnesses:
            ordered.append(harnesses.pop(hid))
    for hid, h in sorted(harnesses.items()):
        ordered.append(h)
    for h in ordered:
        h["models"].sort(key=lambda r: (_n(r.get("tokens_effective_total")), _n(r.get("tokens_total"))), reverse=True)
        if h["_has_session_ids"]:
            h["sessions"] = len(h["_session_ids"])
        elif h["models_count"] == 1:
            h["sessions"] = _n(h["models"][0].get("sessions"))
        else:
            h["sessions"] = None
        h.pop("_session_ids")
        h.pop("_has_session_ids")
        for model in h["models"]:
            model.pop("session_ids", None)

    for row in rows:
        row.pop("session_ids", None)

    totals = {
        "sessions": sum(h["sessions"] or 0 for h in ordered),
        "messages": sum(h["messages"] for h in ordered),
        "tokens_input": sum(h["tokens_input"] for h in ordered),
        "tokens_output": sum(h["tokens_output"] for h in ordered),
        "cache_read": sum(h["cache_read"] for h in ordered),
        "cache_write": sum(h["cache_write"] for h in ordered),
        "tokens_total": sum(h["tokens_total"] for h in ordered),
        "tokens_effective_total": sum(h["tokens_effective_total"] for h in ordered),
        "harness_count": len(ordered),
        "model_count": sum(h["models_count"] for h in ordered),
    }
    return {
        "days": days,
        "harnesses": ordered,
        "totals": totals,
        "models": rows,
    }


def build_snapshot_harness_model_breakdown(snapshot: dict, days: int | None) -> dict:
    return build_harness_model_breakdown(snapshot_model_rows(snapshot), days)
