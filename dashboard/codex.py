"""Codex CLI source adapter.

Reads session metadata from ~/.codex/state_5.sqlite and token usage from rollout
JSONL files. Usage is computed from timestamped token events inside the selected
interval (not latest cumulative thread totals), with metadata-only JSONL parsing.
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import urllib.parse
from pathlib import Path

from . import config
from .config import display_path
from .codex_rollout_cache import CodexRolloutCache, MAX_TIMESTAMP_MS, MAX_TOKEN_VALUE
from .intervals import resolve_bounds
from .pricing import estimate_cost, normalize_model, normalize_provider_model, pricing_model_resolution
from .token_metrics import effective_token_total

# Rollout-backed results are only reused for this long; older snapshots re-read the
# (signature-cached) rollouts so appends are reflected without a state-db write. This is
# result freshness, independent of how long parsed cache entries stay revalidatable.
ROLLOUT_FRESHNESS_SECONDS = 300

# Dangling symlink chains are followed this many hops at most when reserving a
# missing source's real spelling; beyond that the chain is not worth resolving.
_MAX_SYMLINK_HOPS = 16


def _safe_int(value, default: int | None = 0) -> int | None:
    if value is None:
        return default
    if type(value) is bool:
        return default
    if type(value) is float:
        # int() truncates: -0.5 would become 0 (an invalid count turned
        # valid) and 1e12 + 0.5 would slip under the field cap. A whole float
        # is still accepted, because SQLite legitimately returns integral
        # REALs for epoch-second timestamps.
        if not value.is_integer():
            return default
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


_USAGE_MARKERS = (
    '"total_token_usage"',
    '"last_token_usage"',
    '"thread_token_usage"',
    '"token_usage_record"',
    '"token_count"',
)


def _line_has_usage(line: str) -> bool:
    return any(marker in line for marker in _USAGE_MARKERS)


def _parse_ts_ms(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value <= 0 or value > MAX_TIMESTAMP_MS:
            return None
        # could be seconds or ms
        try:
            v = int(value)
        except (ValueError, OverflowError):
            return None
        timestamp_ms = v if v > 10_000_000_000 else v * 1000
        return timestamp_ms if timestamp_ms <= MAX_TIMESTAMP_MS else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        # numeric string
        if raw.isdigit():
            digits = raw.lstrip("0") or "0"
            max_digits = str(MAX_TIMESTAMP_MS)
            if len(digits) > len(max_digits) or (
                len(digits) == len(max_digits) and digits > max_digits
            ):
                return None
            try:
                return _parse_ts_ms(int(digits))
            except (ValueError, OverflowError):
                return None
        try:
            # ISO8601
            dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            timestamp_ms = int(dt.timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            return None
        return timestamp_ms if 0 < timestamp_ms <= MAX_TIMESTAMP_MS else None
    return None


def _extract_usage(obj: dict, payload: dict) -> tuple[dict | None, dict | None, str | None, str]:
    """Return (cumulative_total, delta, response_id, kind)."""
    if not isinstance(payload, dict):
        payload = {}
    ptype = payload.get("type")
    if not isinstance(ptype, str) or not ptype:
        ptype = obj.get("type")
    if not isinstance(ptype, str):
        ptype = ""
    response_id = payload.get("response_id")
    if not isinstance(response_id, str) or not response_id:
        response_id = obj.get("response_id")
    if not isinstance(response_id, str):
        response_id = None

    # token_usage_record: fixture writes top-level type token_usage_record with payload fields
    if ptype == "token_usage_record" or obj.get("type") == "token_usage_record":
        total = payload.get("thread_token_usage") or payload.get("total_token_usage")
        delta = payload.get("usage") or payload.get("last_token_usage")
        if not isinstance(total, dict):
            total = None
        if not isinstance(delta, dict):
            delta = None
        return total, delta, response_id, "token_usage_record"

    if ptype in {"token_count", "task_complete"}:
        info = payload.get("info")
        if not isinstance(info, dict):
            info = payload
        total = info.get("total_token_usage") or info.get("thread_token_usage")
        delta = info.get("last_token_usage") or info.get("usage")
        if not isinstance(total, dict):
            total = None
        if not isinstance(delta, dict):
            delta = None
        return total, delta, response_id, ptype

    # generic fallback: look for known fields
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    total = payload.get("thread_token_usage") or payload.get("total_token_usage") or info.get("total_token_usage") or info.get("thread_token_usage")
    delta = payload.get("usage") or payload.get("last_token_usage") or info.get("last_token_usage") or info.get("usage")
    if isinstance(total, dict) or isinstance(delta, dict):
        return (total if isinstance(total, dict) else None,
                delta if isinstance(delta, dict) else None,
                response_id, ptype or "unknown")
    return None, None, None, ""


def _timestamp_ms(value, default: int) -> int:
    """Milliseconds from a SQLite timestamp column, rounding fractions.

    Epoch seconds are often stored as REAL, so ``created_at * 1000`` is a
    fractional millisecond. Milliseconds are the finest unit the dashboard
    represents, so rounding keeps the timestamp instead of discarding it.
    """
    if type(value) is float:
        try:
            return int(round(value))
        except (OverflowError, ValueError):
            return default
    result = _safe_int(value, default)
    return default if result is None else result


def _token_count(value):
    """A token count is a JSON integer: a float is never accepted.

    The JSON decoder rounds, so 1000000000000.00001 arrives as exactly 1e12
    and would look valid to a whole-float check. Timestamps are not read
    through this helper, so SQLite's integral REAL epoch seconds are
    unaffected.
    """
    if type(value) is float:
        return None
    return _safe_int(value, None)


def _usage_fields(usage: dict | None) -> dict | None:
    if not isinstance(usage, dict):
        return None
    raw_input = _token_count(usage.get("input_tokens"))
    output = _token_count(usage.get("output_tokens"))
    cache_read = _token_count(usage.get("cached_input_tokens"))
    if raw_input is None and output is None and cache_read is None:
        # sometimes nested differently; ignore
        return None
    return {
        "raw_input_tokens": raw_input,
        "output_tokens": output,
        "cache_read_tokens": cache_read,
    }


def _delta_from_totals(current: dict | None, previous: dict | None) -> dict | None:
    if not current:
        return None
    if not previous:
        return current
    delta = {}
    for key in ("raw_input_tokens", "output_tokens", "cache_read_tokens"):
        cur = current.get(key)
        prev = previous.get(key)
        if cur is None and prev is None:
            delta[key] = None
        else:
            cur_v = cur or 0
            prev_v = prev or 0
            d = cur_v - prev_v
            if d < 0:
                # reset/compaction; fall back to current total as delta
                d = cur_v
            delta[key] = d
    if all(v is None for v in delta.values()):
        return None
    return delta


def _is_zero_delta(delta: dict | None) -> bool:
    if not delta:
        return True
    vals = []
    for key in ("raw_input_tokens", "output_tokens", "cache_read_tokens"):
        v = delta.get(key)
        if v is None:
            continue
        vals.append(int(v))
    return bool(vals) and all(v == 0 for v in vals) and len(vals) > 0


def _has_any_token_value(d: dict | None) -> bool:
    if not d:
        return False
    for key in ("raw_input_tokens", "output_tokens", "cache_read_tokens"):
        v = d.get(key)
        if v is not None:
            return True
    return False


def _normalize_delta(delta: dict | None) -> dict | None:
    if not delta:
        return None
    out = {}
    for key in ("raw_input_tokens", "output_tokens", "cache_read_tokens"):
        v = delta.get(key)
        out[key] = None if v is None else max(0, int(v))
    return out


def _valid_usage(fields: dict) -> bool:
    """Whether a normalized usage dict satisfies the token field contract.

    Mirrors the cache's own check (dashboard.codex_rollout_cache) so a value
    that would be rejected there is never treated as a valid snapshot here.
    """
    for item in fields.values():
        if item is not None and (type(item) is not int or not 0 <= item <= MAX_TOKEN_VALUE):
            return False
    return True


def _event_identity(event: dict) -> tuple | None:
    rid = event.get("response_id")
    if rid:
        return ("response_id", rid)
    total = event.get("total")
    delta = event.get("delta")
    timestamp = event.get("timestamp_ms")
    if (total or delta) and timestamp is not None:
        def signature(fields):
            if not fields:
                return None
            return tuple((key, fields.get(key)) for key in ("raw_input_tokens", "output_tokens", "cache_read_tokens"))
        # Malformed metadata (a dropped field, a fractional count) is never a
        # duplicate of a well-formed event: including the validity flag keeps
        # a bad snapshot from suppressing the valid one that repeats it.
        def validity(fields):
            return fields is not None and _valid_usage(fields)
        return ("snapshot", timestamp, event.get("kind"), signature(total), signature(delta), validity(total), validity(delta))
    return None


_USAGE_FIELDS = {"input_tokens": None, "output_tokens": None, "cached_input_tokens": None}
_INFO_FIELDS = {
    "total_token_usage": _USAGE_FIELDS,
    "thread_token_usage": _USAGE_FIELDS,
    "last_token_usage": _USAGE_FIELDS,
    "usage": _USAGE_FIELDS,
}
_PAYLOAD_FIELDS = {
    "type": None,
    "timestamp": None,
    "response_id": None,
    "thread_token_usage": _USAGE_FIELDS,
    "total_token_usage": _USAGE_FIELDS,
    "turn_token_usage": _USAGE_FIELDS,
    "usage": _USAGE_FIELDS,
    "last_token_usage": _USAGE_FIELDS,
    "info": _INFO_FIELDS,
}
_EVENT_FIELDS = {"timestamp": None, "type": None, "response_id": None, "payload": _PAYLOAD_FIELDS}


def _skip_json_value(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    if pos >= len(text):
        raise ValueError("Missing JSON value")
    if text[pos] == '"':
        pos += 1
        while pos < len(text):
            if text[pos] == "\\":
                pos += 2
            elif text[pos] == '"':
                return pos + 1
            else:
                pos += 1
        raise ValueError("Unterminated JSON string")
    if text[pos] in "[{":
        opening = text[pos]
        closing = "]" if opening == "[" else "}"
        pos += 1
        while True:
            while pos < len(text) and (text[pos].isspace() or text[pos] in ",:"):
                pos += 1
            if pos >= len(text):
                raise ValueError("Unterminated JSON container")
            if text[pos] == closing:
                return pos + 1
            if opening == "{" and text[pos] == '"':
                pos = _skip_json_value(text, pos)
                while pos < len(text) and text[pos].isspace():
                    pos += 1
                if pos >= len(text) or text[pos] != ":":
                    raise ValueError("Invalid JSON object")
                pos += 1
            pos = _skip_json_value(text, pos)
    while pos < len(text) and text[pos] not in ",}] \t\r\n":
        pos += 1
    return pos


def _decode_selected_object(text: str, pos: int, fields: dict) -> tuple[dict, int]:
    decoder = json.JSONDecoder()
    while pos < len(text) and text[pos].isspace():
        pos += 1
    if pos >= len(text) or text[pos] != "{":
        raise ValueError("Expected JSON object")
    result = {}
    pos += 1
    while True:
        while pos < len(text) and (text[pos].isspace() or text[pos] == ","):
            pos += 1
        if pos >= len(text):
            raise ValueError("Unterminated JSON object")
        if text[pos] == "}":
            return result, pos + 1
        key, pos = decoder.raw_decode(text, pos)
        if not isinstance(key, str):
            raise ValueError("Invalid JSON object key")
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text) or text[pos] != ":":
            raise ValueError("Invalid JSON object")
        pos += 1
        while pos < len(text) and text[pos].isspace():
            pos += 1
        selector = fields.get(key, ...)
        if selector is ...:
            pos = _skip_json_value(text, pos)
        elif selector is None:
            result[key], pos = decoder.raw_decode(text, pos)
        else:
            if text[pos] == "{":
                result[key], pos = _decode_selected_object(text, pos, selector)
            else:
                result[key], pos = decoder.raw_decode(text, pos)


def _parse_codex_usage_events(path: str) -> list[dict]:
    """Metadata-only extraction of usage events from a rollout JSONL."""
    p = Path(path)
    events: list[dict] = []
    with p.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not _line_has_usage(line):
                continue
            try:
                obj, _ = _decode_selected_object(line, 0, _EVENT_FIELDS)
            except (json.JSONDecodeError, ValueError, IndexError, RecursionError):
                continue
            if not isinstance(obj, dict):
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            total, delta, response_id, kind = _extract_usage(obj, payload)
            total_f = _usage_fields(total)
            delta_f = _usage_fields(delta)
            if not _has_any_token_value(total_f) and not _has_any_token_value(delta_f):
                continue
            ts_ms = _parse_ts_ms(obj.get("timestamp"))
            # some events carry timestamp elsewhere
            if ts_ms is None:
                ts_ms = _parse_ts_ms(payload.get("timestamp"))
            events.append({
                "timestamp_ms": ts_ms,
                "total": total_f,
                "delta": delta_f,
                "response_id": response_id,
                "kind": kind,
            })
    # preserve file order; timestamps may be missing but usually present
    return events


def _iter_codex_usage_events(
    path: str | None,
    cache: CodexRolloutCache | None = None,
) -> list[dict]:
    if not path:
        return []
    if cache is not None:
        return cache.get_or_parse(path, _parse_codex_usage_events)
    with CodexRolloutCache(config.CODEX_ROLLOUT_CACHE_PATH) as rollout_cache:
        return rollout_cache.get_or_parse(path, _parse_codex_usage_events)

def _collect_deltas(events: list[dict], *, include_unanchored_total: bool = True) -> list[dict]:
    """Convert raw events to per-event positive deltas, deduping repeats."""
    deduped: list[dict] = []
    seen: set[tuple] = set()
    for event in events:
        ident = _event_identity(event)
        if ident is not None:
            if ident in seen:
                # duplicate cumulative snapshot / duplicate record: no token delta, but still an event
                # keep a zero marker? no, better count as message by not emitting?
                # The tests expect deduped repeated records to not add tokens but to count as one
                # message only when distinct? "deduped" test expects messages==2 for 3 raw records
                # where 2 are duplicates. So duplicates should be dropped entirely.
                continue
            seen.add(ident)
        deduped.append(event)

    out: list[dict] = []
    prev_total: dict | None = None
    saw_total = False
    for event in deduped:
        total = event.get("total")
        reported_delta = _normalize_delta(event.get("delta"))
        delta: dict | None = None

        if total and _has_any_token_value(total):
            computed = _delta_from_totals(total, prev_total)
            if not saw_total:
                if reported_delta and _has_any_token_value(reported_delta):
                    delta = reported_delta
                elif include_unanchored_total:
                    delta = computed
            else:
                if computed and _has_any_token_value(computed) and not _is_zero_delta(computed):
                    delta = computed
                elif reported_delta and _has_any_token_value(reported_delta) and _is_zero_delta(computed):
                    # An unchanged cumulative total is not proof of new usage;
                    # only a stable response ID can distinguish a new event.
                    if event.get("response_id"):
                        delta = reported_delta
                else:
                    delta = computed
            prev_total = total
            saw_total = True
        elif reported_delta and _has_any_token_value(reported_delta):
            delta = reported_delta

        nd = _normalize_delta(delta)
        if not nd or not _has_any_token_value(nd) or _is_zero_delta(nd):
            # For the first cumulative snapshot with no baseline and no reported delta,
            # fall back to the cumulative total as the delta (session started at/after compaction).
            if total and _has_any_token_value(total) and not saw_total and include_unanchored_total and not (reported_delta and _has_any_token_value(reported_delta)):
                nd = _normalize_delta(total)
            else:
                continue
        out.append({
            "timestamp_ms": event.get("timestamp_ms"),
            "delta": nd,
            "kind": event.get("kind"),
            "response_id": event.get("response_id"),
            "message_count": 1,
        })
    return out


def _sum_delta_fields(events: list[dict]) -> dict:
    raw_input = 0
    output = 0
    cache_read = 0
    saw_any = False
    for event in events:
        d = event.get("delta") or {}
        for key, val in (("raw_input_tokens", d.get("raw_input_tokens")),
                         ("output_tokens", d.get("output_tokens")),
                         ("cache_read_tokens", d.get("cache_read_tokens"))):
            if val is None:
                continue
            saw_any = True
            if key == "raw_input_tokens":
                raw_input += int(val)
            elif key == "output_tokens":
                output += int(val)
            elif key == "cache_read_tokens":
                cache_read += int(val)
    if not saw_any:
        return {}
    return {
        "raw_input_tokens": raw_input,
        "output_tokens": output,
        "cache_read_tokens": cache_read,
    }


def _missing_source_spellings(configured: str) -> list[str]:
    """Every plausible spelling of a source path that does not exist yet.

    A missing path cannot be resolved, but its existing prefix can. The
    resolved-prefix spelling is what SQLite would open ('link/../x' with link
    -> real/sub is real/x), while the lexical abspath is what a naive reader
    expects. Reserving both means neither interpretation can alias a source
    sidecar. Raises like abspath (OSError, ValueError) when the path itself
    cannot be made absolute.
    """
    lexical = os.path.abspath(configured)
    prefix, tail = configured, []
    hops = 0
    while prefix:
        try:
            resolved = os.path.realpath(prefix, strict=True)
        except FileNotFoundError:
            head, name = os.path.split(prefix)
            if not name or head == prefix:
                break
            if os.path.islink(prefix):
                # A dangling symlink: SQLite resolves the whole chain before
                # opening, so follow it (bounded) and keep the remaining tail.
                hops += 1
                if hops > _MAX_SYMLINK_HOPS:
                    return [os.path.normpath(lexical)]
                target = os.readlink(prefix)
                if not os.path.isabs(target):
                    target = os.path.join(head, target)
                prefix = os.path.normpath(target)
                continue
            tail.insert(0, name)
            prefix = head
            continue
        return [os.path.join(resolved, *tail), os.path.normpath(lexical)]
    return [os.path.normpath(lexical)]


def codex_records(
    days: int | None = None,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[dict]:
    """Normalize Codex rollout usage events into dashboard records.

    Trust boundary: ~/.codex/state_5.sqlite is used for session metadata and
    rollout paths; rollout JSONL files are parsed for timestamped usage events.
    Candidate threads are selected by updated_at for cheap filtering, then usage
    is filtered by event timestamp. Only typed usage metadata fields are read.
    """
    if not config.codex_source_available():
        return []

    start_ms, end_ms = resolve_bounds(days, start_ms, end_ms)

    def _fetch_rows_with_preview(conn, where: str, params: tuple) -> list[sqlite3.Row]:
        return conn.execute(f"""
            SELECT
                id,
                rollout_path,
                COALESCE(created_at_ms, created_at * 1000) as created_ms,
                COALESCE(updated_at_ms, updated_at * 1000) as updated_ms,
                model_provider,
                model,
                title,
                cwd,
                preview,
                tokens_used
            FROM threads
            {where}
            ORDER BY COALESCE(updated_at_ms, updated_at * 1000, created_at_ms, created_at * 1000) DESC
        """, params).fetchall()

    def _fetch_rows_without_preview(conn, where: str, params: tuple) -> list[sqlite3.Row]:
        return conn.execute(f"""
            SELECT
                id,
                rollout_path,
                COALESCE(created_at_ms, created_at * 1000) as created_ms,
                COALESCE(updated_at_ms, updated_at * 1000) as updated_ms,
                model_provider,
                model,
                title,
                cwd,
                tokens_used
            FROM threads
            {where}
            ORDER BY COALESCE(updated_at_ms, updated_at * 1000, created_at_ms, created_at * 1000) DESC
        """, params).fetchall()

    def _all_rollout_paths() -> list[str]:
        return [
            row[0]
            for row in conn.execute("SELECT rollout_path FROM threads WHERE rollout_path IS NOT NULL").fetchall()
        ]

    conn = sqlite3.connect(f"file:{config.CODEX_STATE_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    updated_column = "COALESCE(updated_at_ms, updated_at * 1000, created_at_ms, created_at * 1000)"
    clauses = []
    params: list = []
    # cheap candidate filter by updated_at; actual usage is filtered by event timestamp
    if start_ms is not None:
        clauses.append(f"{updated_column} >= ?")
        params.append(start_ms)
    # do not apply end_ms to updated_at candidate selection (thread may have events before end)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    qparams = tuple(params)
    try:
        try:
            rows = _fetch_rows_with_preview(conn, where, qparams)
        except sqlite3.OperationalError as e:
            if "no such column: preview" in str(e).lower():
                rows = _fetch_rows_without_preview(conn, where, qparams)
            else:
                raise
        # Every rollout the dashboard could read, not just the range-selected rows:
        # a cache-path override must never overwrite any of them. Read before the
        # connection closes. A failure here only disables caching: one malformed
        # path must not degrade the selected rows.
        try:
            all_rollout_paths = _all_rollout_paths()
        except (sqlite3.Error, UnicodeDecodeError, ValueError, MemoryError):
            # A reservation query that cannot be materialized is not a reason
            # to fail the source: skip caching instead.
            all_rollout_paths = []
            reserve_all = False
        else:
            reserve_all = True
    finally:
        conn.close()

    records: list[dict] = []
    # The state databases and their SQLite sidecars are sources too: a cache
    # sidecar aliasing them would corrupt a database the dashboard reads.
    # SQLite resolves the main filename before appending sidecar suffixes, so
    # reserve the real filename, not the symlink the user configured. A path
    # that cannot be resolved (an I/O error, a removed working directory) is
    # skipped: the fetched rows are still parsed below. Every configured source
    # database is reserved, not only Codex's: the cache override is
    # user-controlled, and a cache that aliased another source's live sidecar
    # would overwrite it. Each is resolved the same way SQLite resolves it
    # before appending a sidecar suffix.
    source_paths = []
    all_sources_resolved = True
    for configured in (
        config.CODEX_STATE_PATH,
        config.DB_PATH,
        config.HERMES_STATE_PATH,
        config.CURSOR_STATE_PATH,
    ):
        # The dashboard reads these sources as file: URIs
        # (sqlite3.connect(f"file:{path}?mode=ro", uri=True)). SQLite cuts the
        # filename at the first RAW "#" or "?" (before percent-decoding), then
        # percent-decodes it, then resolves it as a filesystem path. So
        # "real.db?mode=ro#frag" opens real.db, and "alias.db#frag" opens
        # alias.db (a symlink target is only followed afterwards). Mirror that
        # order exactly: split first, decode second, resolve third.
        candidates = [configured]
        # The earliest of either delimiter ends the filename, not "#" first:
        # in "real.db?mode=ro#frag" the query starts at "?", so the file is
        # "real.db", not "real.db?mode=ro".
        cut = min((configured.find(d) for d in ("#", "?") if d in configured), default=-1)
        if cut > 0:
            candidates.append(configured[:cut])
        spellings: list[str] = []
        unresolved = False
        for candidate in dict.fromkeys(candidates):
            try:
                decoded_configured = urllib.parse.unquote(candidate, errors="strict")
            except (UnicodeDecodeError, ValueError, MemoryError):
                # Undecodable or unallocatable: an unidentifiable source
                # disables caching for this load, never the source itself.
                unresolved = True
                continue
            # SQLite decodes the URI, but the file on disk may literally be
            # named "Open%20Code.db": reserve BOTH interpretations, so a
            # literal name is never mistaken for an encoded one (reserving
            # only the decoded spelling left the literal file unprotected).
            for interpretation in dict.fromkeys([candidate, decoded_configured]):
                try:
                    # strict=True: an unresolvable component (an EIO, a symlink
                    # loop) must be an error, not a silently echoed path
                    # (non-strict realpath returns the input unchanged on an
                    # EIO, leaving the real sidecars unreserved).
                    resolved = os.path.realpath(interpretation, strict=True)
                    # SQLite resolves the name for its main file but creates
                    # sidecars beside the name as given (alias.db-journal next
                    # to a symlink alias.db), so both spellings must be
                    # reserved.
                    lexical = os.path.abspath(interpretation)
                    spellings.extend(dict.fromkeys([resolved, lexical]))
                except FileNotFoundError:
                    # A missing source cannot be fully resolved, but its
                    # existing prefix can: 'link/../source.db' is NOT
                    # 'source.db' when link is a symlink, because '..' applies
                    # after resolution. Reserve both the resolved-prefix
                    # spelling and the lexical one, so neither interpretation
                    # can alias a source sidecar.
                    try:
                        spellings.extend(_missing_source_spellings(interpretation))
                    except (OSError, ValueError, RecursionError):
                        # abspath or the prefix walk failed (a removed working
                        # directory): an unidentifiable source disables caching.
                        unresolved = True
                except (OSError, ValueError, RecursionError):
                    # A source whose identity is unknown might be aliased:
                    # caching is skipped for this load rather than risking
                    # its sidecars.
                    unresolved = True
        if unresolved:
            all_sources_resolved = False
            continue
        for spelling in dict.fromkeys(spellings):
            source_paths.append(spelling)
            source_paths.extend(f"{spelling}{suffix}" for suffix in ("-wal", "-shm", "-journal"))
    reserved = (
        all_rollout_paths
        + [row["rollout_path"] for row in rows if row["rollout_path"]]
        + source_paths
    )
    cache_path = config.CODEX_ROLLOUT_CACHE_PATH if reserve_all and all_sources_resolved else None
    with CodexRolloutCache(cache_path, reserved_paths=reserved) as rollout_cache:
        for row in rows:
            events = _iter_codex_usage_events(row["rollout_path"], cache=rollout_cache)
            deltas = _collect_deltas(
                events,
                include_unanchored_total=start_ms is None and end_ms is None,
            )
            # filter by event timestamp
            filtered: list[dict] = []
            for ev in deltas:
                ts = ev.get("timestamp_ms")
                if ts is None:
                    # no timestamp: only include when no explicit interval
                    if start_ms is None and end_ms is None:
                        filtered.append(ev)
                    continue
                if start_ms is not None and ts < start_ms:
                    continue
                if end_ms is not None and ts >= end_ms:
                    continue
                filtered.append(ev)
            if not filtered:
                continue

            # group by local event date
            by_date: dict[str, list[dict]] = {}
            for ev in filtered:
                ts = ev.get("timestamp_ms")
                if ts is None:
                    day = None
                else:
                    day = datetime.datetime.fromtimestamp(ts / 1000).date().isoformat()
                key = day or "unknown"
                by_date.setdefault(key, []).append(ev)

            model_id = row["model"] or "unknown"
            provider = row["model_provider"] or "unknown"
            provider, model_id = normalize_provider_model(provider, model_id)
            created_ms = _timestamp_ms(row["created_ms"], 0) or 0
            updated_ms = _timestamp_ms(row["updated_ms"], created_ms) or created_ms
            created_dt = datetime.datetime.fromtimestamp(created_ms / 1000) if created_ms else None
            updated_dt = datetime.datetime.fromtimestamp(updated_ms / 1000) if updated_ms else None
            thread_id = row["id"]
            title = row["title"] or (row["preview"] if "preview" in row.keys() else "") or thread_id
            cwd = row["cwd"]

            for day_key, day_events in by_date.items():
                totals = _sum_delta_fields(day_events)
                raw_input_tokens = totals.get("raw_input_tokens")
                output_tokens = totals.get("output_tokens")
                cache_read = totals.get("cache_read_tokens")
                input_tokens = raw_input_tokens
                if raw_input_tokens is not None and cache_read is not None:
                    input_tokens = max(0, raw_input_tokens - cache_read)
                # representative timestamp: latest event in day
                ts_vals = [ev.get("timestamp_ms") for ev in day_events if ev.get("timestamp_ms")]
                rep_ts = max(ts_vals) if ts_vals else updated_ms
                rep_dt = datetime.datetime.fromtimestamp(rep_ts / 1000) if rep_ts else updated_dt
                date_value = day_key if day_key != "unknown" else (rep_dt.date().isoformat() if rep_dt else None)
                records.append({
                    "tool": "Codex CLI",
                    "tool_id": "codex",
                    "tool_color": config.TOOL_COLOR_MAP.get("codex", "#BA68C8"),
                    "source_path": display_path(config.CODEX_SOURCE_PATH),
                    "id": thread_id,
                    "session_id": thread_id,
                    "timestamp": rep_ts,
                    "created": rep_dt.strftime("%Y-%m-%d %H:%M:%S") if rep_dt else None,
                    "created_at": created_dt.strftime("%Y-%m-%d %H:%M:%S") if created_dt else None,
                    "updated": updated_dt.strftime("%Y-%m-%d %H:%M:%S") if updated_dt else None,
                    "date": date_value,
                    "title": title,
                    "directory": cwd,
                    "provider": provider,
                    "model_id": model_id,
                    "model": f"{provider}/{model_id}",
                    "chart_model_id": f"{provider}/{model_id}",
                    "label": normalize_model(json.dumps({"id": model_id, "providerID": provider}))["label"],
                    "sessions": 1,
                    "messages": len(day_events),
                    "tokens_input": input_tokens,
                    "raw_tokens_input": raw_input_tokens,
                    "tokens_output": output_tokens,
                    "tokens_total": (input_tokens or 0) + (output_tokens or 0) if input_tokens is not None and output_tokens is not None else None,
                    "tokens_effective_total": effective_token_total(
                        (input_tokens or 0) + (output_tokens or 0) if input_tokens is not None and output_tokens is not None else None,
                        cache_read,
                        None,
                    ),
                    "cache_read": cache_read,
                    "cache_write": None,
                    "cache_write_available": False,
                    "metrics_note": "Codex interval totals use timestamped rollout usage events inside the selected range (deltas/snapshots deduped; metadata-only parse). Cache write is unavailable.",
                    "files_changed": None,
                    "additions": None,
                    "deletions": None,
                })
    return records


def codex_overview(days: int | None = None, *, records: list[dict] | None = None) -> dict | None:
    records = records if records is not None else codex_records(days)
    if not records:
        return None
    dates = sorted({r["date"] for r in records if r.get("date")})
    total_input = sum(r.get("tokens_input") or 0 for r in records)
    total_output = sum(r.get("tokens_output") or 0 for r in records)
    return {
        "total_sessions": len({r["session_id"] for r in records}),
        "total_input": total_input,
        "total_output": total_output,
        "total_tokens": total_input + total_output,
        "cache_read": sum(r.get("cache_read") or 0 for r in records),
        "cache_write": None,
        "first_session": dates[0] if dates else None,
        "last_session": dates[-1] if dates else None,
        "metrics_note": "Codex interval totals use timestamped rollout usage events inside the selected range (deduped).",
    }


def aggregate_codex_models(days: int | None = 30, *, records: list[dict] | None = None) -> list[dict]:
    grouped = {}
    for record in (records if records is not None else codex_records(days)):
        key = (record["provider"], record["model_id"])
        agg = grouped.setdefault(key, {
            "tool": "Codex CLI",
            "tool_id": "codex",
            "tool_color": config.TOOL_COLOR_MAP.get("codex", "#BA68C8"),
            "source_path": display_path(config.CODEX_SOURCE_PATH),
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
            "cache_write": None,
            "cache_write_available": False,
            "metrics_note": "Codex interval totals use timestamped rollout usage events inside the selected range (deduped). Cache write unavailable.",
        })
        agg["_session_ids"].add(record["session_id"])
        agg["messages"] += record.get("messages") or 0
        agg["tokens_input"] += record.get("tokens_input") or 0
        agg["tokens_output"] += record.get("tokens_output") or 0
        agg["tokens_total"] += record.get("tokens_total") or 0
        agg["tokens_effective_total"] += effective_token_total(
            record.get("tokens_total"),
            record.get("cache_read"),
            None,
        )
        agg["cache_read"] += record.get("cache_read") or 0
    models = []
    for item in grouped.values():
        item["session_ids"] = sorted(item.pop("_session_ids"))
        item["sessions"] = len(item["session_ids"])
        item.update(estimate_cost(
            item["provider"],
            item["model_id"],
            item["tokens_input"],
            item["tokens_output"],
            item["cache_read"],
            0,
        ))
        # preserve chart_model_id as pricing reference when resolution is unknown
        resolution = pricing_model_resolution(item["provider"], item["model_id"])
        if resolution.model_id:
            item.setdefault("pricing_model_id", resolution.model_id)
        else:
            item.setdefault("pricing_model_id", item["chart_model_id"])
        models.append(item)
    return sorted(models, key=lambda item: item["tokens_effective_total"], reverse=True)
