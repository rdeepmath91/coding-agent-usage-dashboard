"""Compatibility surface for local source adapters.

Source-specific logic lives in focused modules:
- `dashboard.codex` for Codex CLI
- `dashboard.cursor` for Cursor IDE
- `dashboard.hermes` for Hermes

This module keeps OpenCode DB access and shared record helpers used by the
snapshot/overview layers, and re-exports the adapter entry points so existing
imports remain stable.
"""

from __future__ import annotations

import sqlite3

from . import config
from .codex import aggregate_codex_models, codex_overview, codex_records
from .cursor import aggregate_cursor_models, cursor_overview, cursor_records
from .hermes import aggregate_hermes_models, hermes_overview, hermes_records
from .source_utils import record_tool_source_totals, safe_int, sum_available, sum_only_when_complete

# Backward-compatible private aliases used by tests/callers that patched them.
_safe_int = safe_int
_sum_available = sum_available
_sum_only_when_complete = sum_only_when_complete
_record_tool_source_totals = record_tool_source_totals


def get_db():
    """Return a read-only connection to the OpenCode SQLite DB."""
    conn = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


__all__ = [
    "aggregate_codex_models",
    "aggregate_cursor_models",
    "aggregate_hermes_models",
    "codex_overview",
    "codex_records",
    "cursor_overview",
    "cursor_records",
    "get_db",
    "hermes_overview",
    "hermes_records",
    "record_tool_source_totals",
    "safe_int",
    "sum_available",
    "sum_only_when_complete",
]
