"""Bounded persistent cache for metadata parsed from Codex rollout JSONL files."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Callable
from urllib.parse import quote

CACHE_SCHEMA_VERSION = 2
MAX_CACHE_ENTRIES = 8192
# Sized for real local corpora: a single 2.5 GB rollout can produce >4 MB of
# parsed events, and dropping those entries re-parses GBs on every request.
# Measured on a 15 GB corpus: warm 30-day pass 642s at a 4 MB entry cap vs 22s at 64 MB.
MAX_EVENT_CACHE_BYTES = 64 * 1024 * 1024
MAX_CACHE_BYTES = 512 * 1024 * 1024
COMMIT_EVERY_WRITES = 32
# Commit completed entries on a bounded interval so a killed worker keeps its progress.
COMMIT_EVERY_SECONDS = 0.25
# Evict below the caps in one pass: pruning is O(cache size), so doing it once per
# tenth of the cap keeps admission cheap on a full cache.
_PRUNE_TARGET_RATIO = 0.9
# Re-validate cached rollout files after this long even if their stat signature is unchanged.
# Rollouts are append-only, so size/mtime/ctime already catch every append; this TTL only
# guards against writes that preserve all three. It must stay far longer than one full
# corpus pass (minutes on large corpora), or the pass invalidates its own entries.
CACHE_ENTRY_TTL_SECONDS = 24 * 60 * 60
# Leave timezone-conversion headroom for downstream local datetime formatting.
MAX_TIMESTAMP_MS = 253_370_764_799_999
# Token counts feed pricing arithmetic; absurd values overflow it downstream.
MAX_TOKEN_VALUE = 10**12
# A single rollout cannot produce more events than this; bounds decode work per entry.
MAX_CACHE_EVENTS_PER_ENTRY = 2_000_000
_TABLE = "rollout_usage"
_EVENT_FIELDS = ("timestamp_ms", "total", "delta", "response_id", "kind")
_TOKEN_FIELDS = ("raw_input_tokens", "output_tokens", "cache_read_tokens")
_LEGACY_COLUMNS = frozenset(
    {"path", "device", "inode", "size", "mtime_ns", "ctime_ns", "events_json", "parsed_at_ns"}
)
_CURRENT_COLUMNS = _LEGACY_COLUMNS | {"events_bytes"}
# Full column definitions (name, type, notnull, default, pk), in declaration order.
# Names alone are not ownership: a foreign table can reuse every name.
_LEGACY_DEFS = (
    ("path", "TEXT", 0, None, 1),
    ("device", "INTEGER", 1, None, 0),
    ("inode", "INTEGER", 1, None, 0),
    ("size", "INTEGER", 1, None, 0),
    ("mtime_ns", "INTEGER", 1, None, 0),
    ("ctime_ns", "INTEGER", 1, None, 0),
    ("events_json", "TEXT", 1, None, 0),
    ("parsed_at_ns", "INTEGER", 1, None, 0),
)
# events_bytes may be added by ALTER TABLE (appended, default '0') or be part of
# the original CREATE TABLE (before parsed_at_ns, no default).
_EVENTS_BYTES_DEF = ("events_bytes", "INTEGER", 1, None, 0)
_CURRENT_DEFS = (
    _LEGACY_DEFS[:7] + (_EVENTS_BYTES_DEF,) + _LEGACY_DEFS[7:],
    _LEGACY_DEFS + (("events_bytes", "INTEGER", 1, "0", 0),),
)
_EXPECTED_INDEXES = {
    f"{_TABLE}_parsed_at": "parsed_at_ns",
    f"{_TABLE}_events_bytes": "events_bytes",
}
# Parser output can depend on the local timezone (naive timestamps become local ms),
# so entries are keyed by the timezone's behavior, not its abbreviation: Asia/Shanghai
# and America/Regina are both "CST" and 14 hours apart.
_TZ_SAMPLE_START = 1_600_000_000  # 2020-09-13T12:26:40Z
_TZ_SAMPLE_STEP = 30 * 24 * 60 * 60
_TZ_SAMPLE_COUNT = 36
_timezone_cache: dict[tuple, str] = {}


def _timezone_fingerprint() -> str:
    """Identity of the current timezone's UTC offsets across three years.

    Recomputed whenever the process timezone changes (time.tzset updates
    time.tzname/time.timezone), so callers never reuse another zone's entries.
    """
    key = (time.tzname, time.timezone, time.altzone)
    cached = _timezone_cache.get(key)
    if cached is not None:
        return cached
    offsets = []
    for step in range(_TZ_SAMPLE_COUNT):
        stamp = _TZ_SAMPLE_START + step * _TZ_SAMPLE_STEP
        local = time.localtime(stamp)
        gmtoff = getattr(local, "tm_gmtoff", None)
        if gmtoff is None:
            gmtoff = int(time.mktime(local) - stamp)
        offsets.append(int(gmtoff))
    fingerprint = "|".join([*key[0], *(str(offset) for offset in offsets)])
    _timezone_cache[key] = fingerprint
    return fingerprint


def _is_usage_fields(value: object) -> bool:
    if value is None:
        return True
    # Hot path: avoid building sets per event.
    if type(value) is not dict or len(value) != len(_TOKEN_FIELDS):
        return False
    raw = value.get("raw_input_tokens")
    output = value.get("output_tokens")
    cache_read = value.get("cache_read_tokens")
    if "raw_input_tokens" not in value or "output_tokens" not in value or "cache_read_tokens" not in value:
        return False
    if raw is None and output is None and cache_read is None:
        return False
    for item in (raw, output, cache_read):
        if item is not None and (type(item) is not int or not 0 <= item <= MAX_TOKEN_VALUE):
            return False
    return True


def _is_cached_events(events: object) -> bool:
    """Check that decoded cache data matches the parser's event contract."""
    if not isinstance(events, list) or len(events) > MAX_CACHE_EVENTS_PER_ENTRY:
        return False
    for event in events:
        if type(event) is not dict or len(event) != len(_EVENT_FIELDS):
            return False
        if any(field not in event for field in _EVENT_FIELDS):
            return False
        timestamp = event["timestamp_ms"]
        if timestamp is not None and (
            type(timestamp) is not int or not 0 < timestamp <= MAX_TIMESTAMP_MS
        ):
            return False
        if event["response_id"] is not None and not isinstance(event["response_id"], str):
            return False
        if not isinstance(event["kind"], str):
            return False
        if not _is_usage_fields(event["total"]) or not _is_usage_fields(event["delta"]):
            return False
        if event["total"] is None and event["delta"] is None:
            return False
    return True


def _file_signature(path: str) -> tuple[int, int, int, int, int]:
    stat = os.stat(path)
    return (
        int(stat.st_dev),
        int(stat.st_ino),
        int(stat.st_size),
        int(getattr(stat, "st_mtime_ns", stat.st_mtime * 1_000_000_000)),
        int(getattr(stat, "st_ctime_ns", stat.st_ctime * 1_000_000_000)),
    )


def _row_bytes(value: object) -> int | None:
    """Validate a persisted size field; None means the row is malformed."""
    if type(value) is not int or value < 0:
        return None
    return value


def _classify_schema(connection: sqlite3.Connection) -> str | None:
    """Return 'empty', 'legacy' or 'current' for this cache's database, else None.

    Only the exact known cache shapes qualify: any other table, view, trigger or
    index, or a same-named table with different column or index definitions,
    means the file belongs to something else and must not be modified.
    """
    try:
        rows = connection.execute(
            "SELECT type, name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
        ).fetchall()
        if any(kind not in ("table", "index") for kind, _ in rows):
            return None
        tables = {name for kind, name in rows if kind == "table"}
        indexes = {name for kind, name in rows if kind == "index"}
        if tables - {_TABLE} or indexes - set(_EXPECTED_INDEXES):
            return None
        if not tables:
            return "empty" if not rows else None
        columns = tuple(
            (row[1], str(row[2]).upper(), int(row[3]), row[4], int(row[5]))
            for row in connection.execute(f"PRAGMA table_info({_TABLE})").fetchall()
        )
        for index_name, index_column in _EXPECTED_INDEXES.items():
            if index_name not in indexes:
                continue
            index_columns = [
                row[2] for row in connection.execute(f"PRAGMA index_info({index_name})").fetchall()
            ]
            index_row = connection.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = ?",
                (index_name,),
            ).fetchone()
            if index_columns != [index_column] or index_row is None or index_row[0] != _TABLE:
                return None
        if columns == _LEGACY_DEFS:
            return "legacy"
        if columns in _CURRENT_DEFS:
            return "current"
    except sqlite3.Error:
        return None
    return None


class CodexRolloutCache:
    """Cache selected usage events by path and cheap filesystem metadata.

    Only parsed token-usage metadata is persisted; rollout text is never copied
    into the cache. A cache failure falls back to parsing the source file.
    """

    def __init__(self, path: str | os.PathLike[str] | None):
        self._connection: sqlite3.Connection | None = None
        self._pending_writes = 0
        self._last_commit = time.monotonic()
        self._entry_count = 0
        self._event_bytes = 0
        self.path: Path | None = None
        if not path:
            return

        try:
            raw = os.fspath(path)
            expanded = os.path.expanduser(raw)
            if not isinstance(expanded, str):
                expanded = os.fsdecode(expanded)
            # expanduser leaves "~user" unchanged when the user is unknown; a
            # literal relative directory would silently become a bogus cache.
            if expanded.startswith("~"):
                return
            self.path = Path(expanded)
            if self.path.is_symlink():
                self.path = None
                return
            exists = self.path.exists()
            if exists and not self._preflight():
                # Never touch a file that is not this cache's database: no chmod,
                # no journal change, no checkpoint of someone else's WAL.
                self.path = None
                return
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            connection = sqlite3.connect(self.path, timeout=0.1)
            self._connection = connection
            connection.execute("PRAGMA busy_timeout=100")
            if not self._secure_files():
                self._disable()
                return
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > CACHE_SCHEMA_VERSION:
                self._disable()
                return
            if version < CACHE_SCHEMA_VERSION and not self._initialize_schema(connection):
                self._disable()
                return
            if _classify_schema(connection) is None:
                self._disable()
                return
            # Connection-local: a reopened cache reverts to FULL without this.
            connection.execute("PRAGMA synchronous = NORMAL")
            if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                try:
                    connection.execute("PRAGMA journal_mode = WAL")
                except sqlite3.Error:
                    pass
            if not self._secure_files():
                self._disable()
                return
            counts = self._counts()
            if counts is None:
                self._disable()
                return
            self._entry_count, self._event_bytes = counts
            self._prune_if_needed()
        except (OSError, sqlite3.Error, ValueError):
            self._disable()

    def _has_pending_wal(self) -> bool:
        if self.path is None:
            return False
        try:
            return Path(str(self.path) + "-wal").stat().st_size > 0
        except OSError:
            return False

    def _preflight(self) -> bool:
        """Inspect an existing file read-only before opening it for writing.

        Uses immutable mode so SQLite neither creates -shm/-wal files nor
        checkpoints someone else's WAL.
        """
        if self.path is None:
            return False
        uri = f"file:{quote(str(self.path))}?mode=ro&immutable=1"
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=0.1)
        except sqlite3.Error:
            return False
        try:
            connection.execute("PRAGMA busy_timeout=100")
            kind = _classify_schema(connection)
        except sqlite3.Error:
            return False
        finally:
            connection.close()
        if kind in ("legacy", "current"):
            return True
        if kind == "empty":
            # Immutable reads ignore the WAL: an apparently empty main file may
            # still hold a foreign schema in pending WAL frames. Only treat it as
            # ours when there is no pending WAL content to recover and mutate.
            return not self._has_pending_wal()
        return False

    def _secure_files(self) -> bool:
        """Make the cache and its sidecars private; False if that is impossible."""
        if self.path is None:
            return False
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            try:
                if not os.path.lexists(candidate):
                    continue
                if candidate.is_symlink() or not candidate.is_file():
                    # A symlinked sidecar would chmod an unrelated target.
                    return False
                os.chmod(candidate, 0o600, follow_symlinks=False)
            except OSError:
                return False
        return True

    def _initialize_schema(self, connection: sqlite3.Connection) -> bool:
        """Create or migrate the cache schema, completing the repair before v2.

        A migration killed part-way keeps its committed batches and stays on v1,
        so the next open resumes instead of restarting or undercounting.
        """
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            return False
        try:
            # Another process may have migrated while this one waited for the lock.
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > CACHE_SCHEMA_VERSION:
                connection.rollback()
                return False
            if version == CACHE_SCHEMA_VERSION:
                connection.rollback()
                return True
            kind = _classify_schema(connection)
            if kind is None:
                connection.rollback()
                return False
            if kind == "legacy":
                connection.execute(
                    f"ALTER TABLE {_TABLE} ADD COLUMN events_bytes INTEGER NOT NULL DEFAULT 0"
                )
                connection.commit()
                kind = "current"
            if kind == "current":
                # Repair rows the migration has not sized yet, in bounded batches
                # keyed by rowid (a legacy cache may hold NULL paths), each checked
                # for progress so a stuck batch cannot loop forever.
                while True:
                    batch = connection.execute(
                        f"SELECT rowid, length(events_json) FROM {_TABLE} "
                        f"WHERE events_bytes = 0 AND length(events_json) > 0 LIMIT 128"
                    ).fetchall()
                    if not batch:
                        break
                    updated_before = connection.total_changes
                    connection.executemany(
                        f"UPDATE {_TABLE} SET events_bytes = ? WHERE rowid = ?",
                        [(int(size or 0), rowid) for rowid, size in batch],
                    )
                    connection.commit()
                    if connection.total_changes == updated_before:
                        return False
                if connection.in_transaction:
                    # The initial BEGIN is still open when no repair was needed;
                    # drop its lock before taking a fresh one.
                    connection.rollback()
                connection.execute("BEGIN IMMEDIATE")
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version == CACHE_SCHEMA_VERSION:
                    # Fully repaired by an earlier, interrupted run.
                    connection.rollback()
                    return True
            connection.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {_TABLE} (
                    path TEXT PRIMARY KEY,
                    device INTEGER NOT NULL,
                    inode INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    events_json TEXT NOT NULL,
                    events_bytes INTEGER NOT NULL,
                    parsed_at_ns INTEGER NOT NULL
                )
                """
            )
            connection.execute(f"CREATE INDEX IF NOT EXISTS {_TABLE}_parsed_at ON {_TABLE}(parsed_at_ns)")
            # Covering index: recounting COUNT(*) and SUM(events_bytes) reads only the
            # index, so forced pre-parse recounts stay sub-millisecond on large caches.
            connection.execute(f"CREATE INDEX IF NOT EXISTS {_TABLE}_events_bytes ON {_TABLE}(events_bytes)")
            connection.execute(f"PRAGMA user_version = {CACHE_SCHEMA_VERSION}")
            connection.commit()
        except sqlite3.Error:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            return False
        return True

    def __enter__(self) -> CodexRolloutCache:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _disable(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    def _counts(self) -> tuple[int, int] | None:
        """Authoritative entry and byte counts, or None if a row is malformed."""
        connection = self._connection
        if connection is None:
            return None
        try:
            row = connection.execute(
                f"SELECT COUNT(*), COALESCE(SUM(events_bytes), 0), "
                f"COALESCE(SUM(typeof(events_bytes) != 'integer' OR events_bytes < 0), 0) "
                f"FROM {_TABLE}"
            ).fetchone()
        except sqlite3.Error:
            return None
        if int(row[2] or 0):
            return None
        return int(row[0]), int(row[1] or 0)

    def _delete(self, path: str) -> None:
        connection = self._connection
        if connection is None:
            return
        try:
            row = connection.execute(
                f"SELECT events_bytes FROM {_TABLE} WHERE path = ?", (path,)
            ).fetchone()
            if row is None:
                return
            byte_count = _row_bytes(row[0])
            if byte_count is None:
                self._disable()
                return
            connection.execute(f"DELETE FROM {_TABLE} WHERE path = ?", (path,))
            self._entry_count -= 1
            self._event_bytes -= byte_count
            self._pending_writes += 1
            if (
                self._pending_writes >= COMMIT_EVERY_WRITES
                or time.monotonic() - self._last_commit >= COMMIT_EVERY_SECONDS
            ):
                # Commit through the limit check: concurrent instances may have
                # pushed the cache over its bounds while this one held pending writes.
                self._prune_if_needed(force=True)
        except sqlite3.Error:
            self._disable()

    def _maybe_commit(self, *, force: bool = False) -> None:
        """Commit completed entries on a bounded write or time interval."""
        if self._pending_writes and (
            force
            or self._pending_writes >= COMMIT_EVERY_WRITES
            or time.monotonic() - self._last_commit >= COMMIT_EVERY_SECONDS
        ):
            self._commit_pending()

    def _commit_pending(self) -> None:
        connection = self._connection
        if connection is None or not self._pending_writes:
            return
        try:
            connection.commit()
        except sqlite3.Error:
            self._disable()
            return
        self._pending_writes = 0
        self._last_commit = time.monotonic()

    def _prune_if_needed(self, *, force: bool = False) -> None:
        connection = self._connection
        if connection is None:
            return
        if not force and self._entry_count <= MAX_CACHE_ENTRIES and self._event_bytes <= MAX_CACHE_BYTES:
            return
        counts = self._counts()
        if counts is None:
            self._disable()
            return
        self._entry_count, self._event_bytes = counts
        if self._entry_count <= MAX_CACHE_ENTRIES and self._event_bytes <= MAX_CACHE_BYTES:
            self._maybe_commit(force=force)
            return
        entry_target = max(1, int(MAX_CACHE_ENTRIES * _PRUNE_TARGET_RATIO))
        byte_target = max(1, int(MAX_CACHE_BYTES * _PRUNE_TARGET_RATIO))
        evicted: list[tuple[str]] = []
        kept_paths: set[str] = set()
        kept_bytes = 0
        try:
            cursor = connection.execute(
                f"SELECT path, events_bytes FROM {_TABLE} ORDER BY parsed_at_ns DESC, path DESC"
            )
            while True:
                rows = cursor.fetchmany(256)
                if not rows:
                    break
                for path, byte_count in rows:
                    byte_count = _row_bytes(byte_count)
                    if byte_count is None:
                        self._disable()
                        return
                    if not kept_paths:
                        # Keep the newest entry if it fits the hard caps, even when
                        # it alone exceeds the low-water target.
                        entry_limit, byte_limit = MAX_CACHE_ENTRIES, MAX_CACHE_BYTES
                    else:
                        entry_limit, byte_limit = entry_target, byte_target
                    if len(kept_paths) < entry_limit and kept_bytes + byte_count <= byte_limit:
                        kept_paths.add(path)
                        kept_bytes += byte_count
                    else:
                        evicted.append((path,))
            if evicted:
                connection.executemany(f"DELETE FROM {_TABLE} WHERE path = ?", evicted)
                self._entry_count = len(kept_paths)
                self._event_bytes = kept_bytes
                connection.commit()
                self._pending_writes = 0
                self._last_commit = time.monotonic()
        except sqlite3.Error:
            self._disable()

    def _store(self, path: str, signature: tuple[int, int, int, int, int], events_json: str) -> None:
        connection = self._connection
        if connection is None:
            return
        try:
            previous = connection.execute(
                f"SELECT events_bytes FROM {_TABLE} WHERE path = ?", (path,)
            ).fetchone()
            previous_bytes = 0
            if previous is not None:
                previous_bytes = _row_bytes(previous[0])
                if previous_bytes is None:
                    self._disable()
                    return
            connection.execute(
                f"""
                INSERT INTO {_TABLE} (
                    path, device, inode, size, mtime_ns, ctime_ns, events_json, events_bytes, parsed_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    device = excluded.device,
                    inode = excluded.inode,
                    size = excluded.size,
                    mtime_ns = excluded.mtime_ns,
                    ctime_ns = excluded.ctime_ns,
                    events_json = excluded.events_json,
                    events_bytes = excluded.events_bytes,
                    parsed_at_ns = excluded.parsed_at_ns
                """,
                (path, *signature, events_json, len(events_json), time.time_ns()),
            )
            if previous is None:
                self._entry_count += 1
            else:
                self._event_bytes -= previous_bytes
            self._event_bytes += len(events_json)
            self._pending_writes += 1
            if (
                self._entry_count > MAX_CACHE_ENTRIES
                or self._event_bytes > MAX_CACHE_BYTES
                or self._pending_writes >= COMMIT_EVERY_WRITES
                or time.monotonic() - self._last_commit >= COMMIT_EVERY_SECONDS
            ):
                # Re-query counts so concurrent cache instances still prune together.
                self._prune_if_needed(force=True)
        except OverflowError:
            # Unsigned filesystem ids can exceed SQLite's signed 64-bit integers.
            # Skip caching this file instead of failing the whole source.
            return
        except sqlite3.Error:
            self._disable()

    @staticmethod
    def _parse_safely(path: str, parser: Callable[[str], list[dict]]) -> list[dict]:
        try:
            return parser(path)
        except (OSError, ValueError):
            return []

    def get_or_parse(self, path: str | os.PathLike[str] | None, parser: Callable[[str], list[dict]]) -> list[dict]:
        if not path:
            return []
        try:
            # Pass the path through unchanged: expanding "~" or resolving ".."
            # would read a different file than the recorded path names.
            source_path = os.fspath(path)
            if not isinstance(source_path, str):
                source_path = os.fsdecode(source_path)
            if "\0" in source_path:
                return []
        except (TypeError, ValueError):
            return []
        cache_key = hashlib.sha256(
            os.fsencode(os.path.abspath(source_path) + "\0" + _timezone_fingerprint())
        ).hexdigest()

        connection = self._connection
        if connection is None:
            try:
                os.stat(source_path)
            except (OSError, ValueError):
                return []
            return self._parse_safely(source_path, parser)

        try:
            signature = _file_signature(source_path)
        except (OSError, ValueError):
            self._delete(cache_key)
            return []

        try:
            cached = connection.execute(
                f"""
                SELECT device, inode, size, mtime_ns, ctime_ns, events_json, parsed_at_ns
                FROM {_TABLE} WHERE path = ?
                """,
                (cache_key,),
            ).fetchone()
        except sqlite3.Error:
            self._disable()
            return self._parse_safely(source_path, parser)

        if cached is not None and tuple(cached[:5]) == signature:
            cached_at = cached[6]
            now_ns = time.time_ns()
            if type(cached_at) is not int or not 0 < cached_at <= now_ns:
                # Missing, malformed or future timestamps cannot prove freshness.
                self._delete(cache_key)
            elif now_ns - cached_at < CACHE_ENTRY_TTL_SECONDS * 1_000_000_000:
                try:
                    events = json.loads(cached[5])
                except (TypeError, ValueError, RecursionError):
                    self._delete(cache_key)
                else:
                    if _is_cached_events(events):
                        return events
                    self._delete(cache_key)

        # A parse can be long (minutes for giant rollouts) and the worker can be
        # killed mid-parse, so make completed work durable before starting it.
        # Prune first: it recounts every row (including a concurrent instance's),
        # evicts back under the caps, and commits the pending writes with them.
        self._prune_if_needed(force=True)
        self._commit_pending()
        try:
            events = parser(source_path)
        except OSError:
            self._delete(cache_key)
            return []
        if not _is_cached_events(events):
            self._delete(cache_key)
            return events
        try:
            current_signature = _file_signature(source_path)
        except (OSError, ValueError):
            self._delete(cache_key)
            return events
        if current_signature != signature:
            self._delete(cache_key)
            return events

        try:
            events_json = json.dumps(events, separators=(",", ":"), ensure_ascii=True)
        except (TypeError, ValueError):
            self._delete(cache_key)
            return events
        if len(events_json) > MAX_EVENT_CACHE_BYTES:
            self._delete(cache_key)
            return events
        self._store(cache_key, signature, events_json)
        return events

    def close(self) -> None:
        connection = self._connection
        if connection is None:
            return
        try:
            self._prune_if_needed(force=bool(self._pending_writes))
        except sqlite3.Error:
            pass
        finally:
            self._commit_pending()
            self._disable()
