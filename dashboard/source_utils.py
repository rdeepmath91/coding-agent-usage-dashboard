"""Shared helpers for local source adapters."""

from __future__ import annotations


def safe_int(value, default: int | None = 0) -> int | None:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def sum_available(records: list[dict], key: str) -> int | None:
    values = [r.get(key) for r in records if r.get(key) is not None]
    if not values:
        return None
    return sum(values)


def sum_only_when_complete(records: list[dict], key: str) -> int | None:
    values = [r.get(key) for r in records]
    if not values or any(value is None for value in values):
        return None
    return sum(values)


def record_tool_source_totals(records: list[dict], source: dict) -> dict:
    item = dict(source)
    matching = [r for r in records if r.get("tool_id") == item["id"]]
    item.update({
        "sessions": len({r.get("session_id") or r.get("id") for r in matching}),
        "tokens_total": sum_available(matching, "tokens_total"),
        "tokens_input": sum_available(matching, "tokens_input"),
        "tokens_output": sum_available(matching, "tokens_output"),
        "cache_read": sum_available(matching, "cache_read"),
        "cache_write": sum_available(matching, "cache_write"),
        "tokens_effective_total": (
            sum_available(matching, "tokens_total") or 0
        ) + (
            sum_available(matching, "cache_read") or 0
        ) + (
            sum_available(matching, "cache_write") or 0
        ),
    })
    return item
