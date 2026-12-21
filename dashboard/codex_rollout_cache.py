"""Bounded persistent cache for metadata parsed from Codex rollout JSONL files."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as stat_module
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterable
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
_PREFLIGHT_MEMO: dict[tuple, str] = {}
_PREFLIGHT_PREFIX = "codex-cache-preflight-"
# The preflight probe materializes only the pages the schema btree references,
# from the main file and from a complete copy of the WAL, so its cost is bounded
# by the schema size, not by the database or WAL size.
_PROBE_MAX_PAGES = 8192
_PROBE_WAL_BYTES = 256 * 1024 * 1024
_WAL_MAGICS = (0x377F0682, 0x377F0683)
_CHILD_FUTURE_EXIT = 3
# The child is started with an absolute path to this file and inserts the package
# root itself, so it works when the dashboard runs outside the repository.
_CHILD_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from dashboard import codex_rollout_cache as m; "
    "sys.exit(m._preflight_child_main(sys.argv[2]))"
)
_timezone_cache: dict[tuple, str] = {}


def _sidecar_belongs_to(database: Path, suffix: str) -> bool:
    """Whether an existing sidecar could belong to this database.

    WAL, SHM and journal files are written incrementally and can be empty,
    stale or truncated at any moment, so their content proves little. What a
    misdirected cache path actually produces is a *complete* SQLite database
    sitting at a sidecar name, so only that is disqualifying; a rollback
    journal is additionally checked for its magic because it is only meaningful
    while a transaction is live.
    """
    sidecar = str(database) + suffix
    try:
        with open(sidecar, "rb") as handle:
            head = handle.read(100)
    except OSError:
        return False
    if _page_size_of(head):
        # A complete database where a sidecar should be: not ours.
        return False
    return True


def _null_context():
    """A no-op context manager for the optional WAL handle."""
    return contextlib.nullcontext()


def _page_size_of(header: bytes) -> int:
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        return 0
    page_size = int.from_bytes(header[16:18], "big")
    return 65536 if page_size == 1 else page_size


def _wal_page_map(wal_path: str, page_size: int) -> dict[int, int] | None:
    """Committed page number -> offset in the WAL, or None if incomplete/invalid.

    Only committed frames count: a trailing uncommitted transaction must not
    make the probe see a schema the database does not actually have.
    """
    try:
        size = os.path.getsize(wal_path)
    except OSError:
        return None
    if size > _PROBE_WAL_BYTES:
        return None
    try:
        with open(wal_path, "rb") as handle:
            header = handle.read(32)
            if len(header) < 32:
                return None
            if int.from_bytes(header[0:4], "big") not in _WAL_MAGICS:
                return None
            if int.from_bytes(header[8:12], "big") != page_size:
                return None
            frame_size = 24 + page_size
            frames = (size - 32) // frame_size
            if frames <= 0:
                return None
            committed = 0
            for index in range(frames):
                handle.seek(32 + index * frame_size + 8)
                if int.from_bytes(handle.read(4), "big"):
                    committed = index + 1
            page_map: dict[int, int] = {}
            for index in range(committed):
                offset = 32 + index * frame_size
                handle.seek(offset)
                pgno = int.from_bytes(handle.read(4), "big")
                if pgno:
                    page_map[pgno] = offset + 24
            return page_map
    except OSError:
        return None


def _read_page(reader, wal_handle, page_number: int, page_size: int, main_size: int, wal_map: dict[int, int] | None) -> bytes | None:
    """Read one page, preferring the newest committed WAL copy."""
    if wal_map is not None and page_number in wal_map and wal_handle is not None:
        wal_handle.seek(wal_map[page_number])
        data = wal_handle.read(page_size)
    else:
        offset = (page_number - 1) * page_size
        if offset + page_size > main_size:
            return None
        reader.seek(offset)
        data = reader.read(page_size)
    return data if len(data) == page_size else None


def _read_page_one(reader, wal_handle, page_size: int, main_size: int, wal_map: dict[int, int] | None) -> bytes | None:
    """Page 1, preferring the newest committed WAL copy.

    A WAL frame holds the complete page, header included, so a committed
    user_version or schema change only in the WAL is visible here. The header's
    page count is reconciled by the caller against what the probe contains.
    """
    if wal_map is not None and 1 in wal_map and wal_handle is not None:
        wal_handle.seek(wal_map[1])
        page = wal_handle.read(page_size)
    else:
        if page_size > main_size:
            return None
        reader.seek(0)
        page = reader.read(page_size)
    if page is None or len(page) != page_size:
        return None
    return page


def _local_payload_length(payload_length: int, usable: int) -> int:
    """Bytes of a cell payload stored on the page itself (the rest overflows)."""
    max_local = usable - 35
    if payload_length <= max_local:
        return payload_length
    min_local = ((usable - 12) * 32 // 255) - 23
    candidate = min_local + (payload_length - min_local) % (usable - 4)
    return candidate if candidate <= max_local else min_local


def _materialize_schema_pages(source: str, scratch: str, wal_map: dict[int, int] | None) -> str | None:
    """Write a database containing only the pages sqlite_schema references.

    sqlite_schema is an ordinary table btree rooted at page 1, so only child
    pointers, cell payloads and overflow chains of that btree are read. All
    other pages are left as sparse holes, which SQLite never reads during
    schema introspection. Cost is therefore bounded by the schema, not by the
    database or WAL size.
    """
    main_size = os.path.getsize(source)
    destination = os.path.join(scratch, "probe.sqlite3")
    with open(source, "rb") as reader, (
        open(source + "-wal", "rb") if wal_map is not None and os.path.isfile(source + "-wal") else _null_context()
    ) as wal_handle:
        header = reader.read(100)
        page_size = _page_size_of(header)
        if not page_size:
            return None
        usable = page_size - header[20]
        page_one = _read_page_one(reader, wal_handle, page_size, main_size, wal_map)
        if page_one is None:
            return None
        visited: set[int] = set()
        queue = [1]
        overflow_pages: set[int] = set()
        schema_roots: list[int] = []
        while queue:
            page_number = queue.pop()
            if page_number in visited:
                continue
            if len(visited) >= _PROBE_MAX_PAGES:
                # Schema too large to prove ownership cheaply: refuse.
                return None
            visited.add(page_number)
            page = page_one if page_number == 1 else _read_page(reader, wal_handle, page_number, page_size, main_size, wal_map)
            if page is None:
                return None
            header_offset = 100 if page_number == 1 else 0
            kind = page[header_offset]
            if kind not in (5, 13):
                return None
            cell_count = int.from_bytes(page[header_offset + 3:header_offset + 5], "big")
            pointer_base = header_offset + 8 + (4 if kind == 5 else 0)
            for index in range(cell_count):
                position = pointer_base + 2 * index
                if position + 2 > len(page):
                    return None
                cell = int.from_bytes(page[position:position + 2], "big")
                if cell >= len(page):
                    return None
                if kind == 5:
                    child = int.from_bytes(page[cell:cell + 4], "big")
                    if child:
                        queue.append(child)
                    continue
                payload_length = _varint(page, cell)
                cursor = cell + _varint_length(page, cell)
                cursor += _varint_length(page, cursor)  # rowid
                local = _local_payload_length(payload_length, usable)
                # sqlite_master rows are (type, name, tbl_name, rootpage, sql):
                # the rootpage is a 32-bit big-endian field at a fixed offset in
                # the record body, so the schema's own tables resolve.
                if local >= 5:
                    rootpage = _record_rootpage(page, cursor)
                    if rootpage:
                        schema_roots.append(rootpage)
                if local < payload_length:
                    pointer = cursor + local
                    if pointer + 4 > len(page):
                        return None
                    overflow = int.from_bytes(page[pointer:pointer + 4], "big")
                    while overflow:
                        if overflow in overflow_pages or len(overflow_pages) >= _PROBE_MAX_PAGES:
                            return None
                        overflow_pages.add(overflow)
                        overflow_page = _read_page(reader, wal_handle, overflow, page_size, main_size, wal_map)
                        if overflow_page is None:
                            return None
                        overflow = int.from_bytes(overflow_page[0:4], "big")
            if kind == 5:
                right = int.from_bytes(page[header_offset + 8:header_offset + 12], "big")
                if right:
                    queue.append(right)
        total_pages = int.from_bytes(header[28:32], "big") or ((main_size + page_size - 1) // page_size)
        if wal_map:
            total_pages = max(total_pages, *wal_map.keys())
        # SQLite parses the schema of every object at open time, so each
        # object's root page must be present too, not just sqlite_master.
        for rootpage in schema_roots:
            total_pages = max(total_pages, rootpage)
            visited.add(rootpage)
        with open(destination, "wb") as writer:
            writer.truncate(total_pages * page_size)
            for page_number in visited | overflow_pages:
                page = page_one if page_number == 1 else _read_page(reader, wal_handle, page_number, page_size, main_size, wal_map)
                if page is None:
                    return None
                writer.seek((page_number - 1) * page_size)
                writer.write(page)
            # The header's page count must match what this file really contains,
            # or SQLite treats root pages beyond the original count as invalid.
            writer.seek(28)
            writer.write(total_pages.to_bytes(4, "big"))
    return destination


def _record_rootpage(page: bytes, payload_start: int) -> int:
    """The rootpage field of a sqlite_master record: (type, name, tbl_name, rootpage, sql)."""
    header_length = _varint(page, payload_start)
    cursor = payload_start + _varint_length(page, payload_start)
    header_end = payload_start + header_length
    if header_length <= 0 or header_end > len(page):
        return 0
    sizes: list[int] = []
    while cursor < header_end:
        serial_type = _varint(page, cursor)
        cursor += _varint_length(page, cursor)
        sizes.append(_serial_type_size(serial_type))
    body = header_end
    for index, size in enumerate(sizes):
        if index == 3:
            # rootpage is an integer, and SQLite stores integers in their
            # smallest serial type (1, 2, 3, 4, 5, 6 or 8 bytes), not always 4.
            if size == 0 or size > 8 or page[body] is None:
                return 0
            return int.from_bytes(page[body:body + size], "big")
        body += size
    return 0


def _serial_type_size(serial_type: int) -> int:
    if serial_type in (0, 8, 9):
        return 0
    if serial_type in (1, 2, 3, 4):
        return serial_type
    if serial_type == 5:
        return 6
    if serial_type in (6, 7):
        return 8
    if serial_type in (10, 11):
        return 0
    return (serial_type - 12) // 2


def _varint(data: bytes, offset: int) -> int:
    value = 0
    for index in range(9):
        byte = data[offset + index]
        if index == 8:
            return (value << 8) | byte
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value
    return value


def _varint_length(data: bytes, offset: int) -> int:
    for index in range(9):
        byte = data[offset + index]
        if index == 8 or not byte & 0x80:
            return index + 1
    return 9


def _classify_copy(source: str, scratch: str) -> int:
    """Classify source from a bounded, schema-only materialization.

    Returns 1 when the schema is ours, 0 when it is not, and 3 when the source
    holds a schema version newer than this code understands. Only the pages the
    schema actually references are read, so cost is independent of database and
    WAL size, and only committed WAL frames are considered.
    """
    page_size = 0
    try:
        with open(source, "rb") as handle:
            page_size = _page_size_of(handle.read(100))
    except OSError:
        return 0
    if not page_size:
        return 0
    wal_path = source + "-wal"
    wal_map: dict[int, int] | None = None
    if os.path.isfile(wal_path) and not os.path.islink(wal_path) and os.path.getsize(wal_path) > 0:
        wal_map = _wal_page_map(wal_path, page_size)
        if wal_map is None:
            # Incomplete or unreadable WAL: ownership cannot be proven.
            return 0
    materialized = _materialize_schema_pages(source, scratch, wal_map)
    if materialized is None:
        return 0
    connection = sqlite3.connect(materialized, timeout=0.1)
    try:
        connection.execute("PRAGMA busy_timeout=100")
        if int(connection.execute("PRAGMA user_version").fetchone()[0]) > CACHE_SCHEMA_VERSION:
            return _CHILD_FUTURE_EXIT
        return 1 if _classify_schema(connection) is not None else 0
    except sqlite3.Error:
        return 0
    finally:
        connection.close()


def _preflight_child_main(source: str) -> int:
    scratch = tempfile.mkdtemp(prefix=_PREFLIGHT_PREFIX)
    try:
        Path(scratch, _scratch_marker()).touch()
        result = _classify_copy(source, scratch)
    except (OSError, sqlite3.Error, ValueError):
        return 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if result == 1:
        return 0  # exit 0 means "owned"
    return result if result == _CHILD_FUTURE_EXIT else 1


def _scratch_marker() -> str:
    """A file name only this application writes into its preflight scratch dirs."""
    return ".codex-rollout-cache-preflight"


def _remove_owned_scratch(candidate: str) -> None:
    """Remove candidate only if it is provably this application's scratch dir.

    A name prefix is not ownership: another program's directory can share it.
    The marker file, written only by the preflight child, is the proof.
    """
    try:
        if not os.path.isdir(candidate) or os.path.islink(candidate):
            return
        marker = os.path.join(candidate, _scratch_marker())
        # lstat: a symlinked marker proves nothing about who owns the directory.
        if os.path.islink(marker) or not stat_module.S_ISREG(os.lstat(marker).st_mode):
            return
        shutil.rmtree(candidate, ignore_errors=True)
    except OSError:
        return


def _sweep_stale_preflight_dirs() -> None:
    """Remove marker-verified preflight scratch dirs left by killed workers."""
    root = tempfile.gettempdir()
    cutoff = time.time() - 3600
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not name.startswith(_PREFLIGHT_PREFIX):
            continue
        candidate = os.path.join(root, name)
        try:
            if os.lstat(candidate).st_mtime >= cutoff:
                continue
        except OSError:
            continue
        _remove_owned_scratch(candidate)


def _timezone_fingerprint() -> str:
    """Identity of the timezone used to interpret naive timestamps.

    Offsets sampled across three years distinguish most zones, but zones that
    agree over that window (America/Vancouver vs America/Los_Angeles around a
    given date) would still collide, so the zone name is included when the
    effective zone is known: TZ when set, otherwise the /etc/localtime target
    that libc actually uses. Recomputed whenever the process timezone changes
    (time.tzset updates TZ/time.tzname/time.timezone).
    """
    zone = os.environ.get("TZ") or _system_zone_name()
    key = (zone, time.tzname, time.timezone, time.altzone)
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
    fingerprint = "|".join([zone, *key[1], *(str(offset) for offset in offsets)])
    _timezone_cache[key] = fingerprint
    return fingerprint


def _system_zone_name() -> str:
    """The zone libc uses when TZ is unset, from the /etc/localtime target."""
    try:
        target = os.path.realpath("/etc/localtime")
    except OSError:
        return ""
    marker = "/zoneinfo/"
    index = target.find(marker)
    return target[index + len(marker):] if index >= 0 else target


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


def _is_plain_index(index_row: tuple) -> bool:
    """True for an ordinary non-unique, non-partial index (seq, name, unique, origin, partial)."""
    return index_row[2] == 0 and index_row[3] == "c" and index_row[4] == 0


def _index_shape(connection: sqlite3.Connection, index_name: str, index_column: str) -> bool:
    """A plain ascending BINARY index on exactly index_column of the cache table."""
    rows = connection.execute(f"PRAGMA index_xinfo({index_name})").fetchall()
    # (seqno, cid, name, desc, coll, key) plus one trailing rowid row.
    keyed = [row for row in rows if row[5]]
    if len(keyed) != 1 or len(rows) != 2:
        return False
    seqno, _cid, name, desc, coll, _key = keyed[0]
    return seqno == 0 and name == index_column and desc == 0 and str(coll).upper() == "BINARY"


_FORBIDDEN_DDL_TOKENS = frozenset({"check", "references", "collate", "unique", "strict", "conflict"})


def _table_ddl_is_plain(connection: sqlite3.Connection) -> bool:
    """Reject constraints that PRAGMA introspection cannot see.

    CHECK and REFERENCES clauses are stored only in the table text, and their
    spelling is free-form (",CHECK(x)" or ",FOREIGN KEY(y)REFERENCES z"), so the
    text is normalized to word tokens rather than matched as substrings. Our own
    schema contains none of the forbidden keywords.
    """
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (_TABLE,)
    ).fetchone()
    if row is None or not isinstance(row[0], str):
        return False
    tokens = set(re.findall(r"[a-z_]+", row[0].lower()))
    if tokens & _FORBIDDEN_DDL_TOKENS:
        return False
    if "without" in tokens and "rowid" in tokens:
        return False
    foreign_keys = connection.execute(f"PRAGMA foreign_key_list({_TABLE})").fetchall()
    return not foreign_keys


def _classify_schema(connection: sqlite3.Connection) -> str | None:
    """Return 'empty', 'legacy' or 'current' for this cache's database, else None.

    Only the exact known cache shapes qualify: any other table, view, trigger or
    index, or a same-named table with different column definitions, generated
    columns, constraints or index properties, means the file belongs to something
    else and must not be modified.
    """
    try:
        # A database tagged with an application id is not ours whatever its tables.
        application_id = int(connection.execute("PRAGMA application_id").fetchone()[0])
        if application_id not in (0,):
            return None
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
        # table_xinfo adds hidden rows (generated columns) that table_info omits.
        columns = tuple(
            (row[1], str(row[2]).upper(), int(row[3]), row[4], int(row[5]))
            for row in connection.execute(f"PRAGMA table_xinfo({_TABLE})").fetchall()
            if int(row[6]) == 0
        )
        hidden = [
            row for row in connection.execute(f"PRAGMA table_xinfo({_TABLE})").fetchall() if int(row[6]) != 0
        ]
        if hidden:
            return None
        if not _table_ddl_is_plain(connection):
            return None
        # Exactly the primary-key autoindex for path, plus our plain indexes.
        index_list = connection.execute(f"PRAGMA index_list({_TABLE})").fetchall()
        for index_row in index_list:
            name, origin = index_row[1], index_row[3]
            if origin == "pk":
                pk_rows = connection.execute(f"PRAGMA index_xinfo({name})").fetchall()
                pk_keyed = [row for row in pk_rows if row[5]]
                if (
                    index_row[2] != 1
                    or len(pk_keyed) != 1
                    or pk_keyed[0][2] != "path"
                    or pk_keyed[0][3] != 0
                    or str(pk_keyed[0][4]).upper() != "BINARY"
                ):
                    # A DESC, COLLATE or composite primary key is a different table.
                    return None
                continue
            if origin != "c" or name not in _EXPECTED_INDEXES or not _is_plain_index(index_row):
                return None
            if not _index_shape(connection, name, _EXPECTED_INDEXES[name]):
                return None
        for index_name in _EXPECTED_INDEXES:
            if index_name in indexes:
                target = connection.execute(
                    "SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = ?",
                    (index_name,),
                ).fetchone()
                if target is None or target[0] != _TABLE:
                    return None
        if columns == _LEGACY_DEFS:
            return "legacy"
        if columns in _CURRENT_DEFS:
            return "current"
    except sqlite3.Error:
        return None
    return None


def _reserve(reserved: Iterable[str]) -> tuple[set[str], set[tuple[int, int]], bool]:
    """Precompute reserved real paths and (device, inode) pairs once per open.

    The third value is True when some source could not be identified (other than
    by not existing): its aliases are then unknown and caching must be refused.
    """
    real_paths: set[str] = set()
    identities: set[tuple[int, int]] = set()
    uncertain = False
    for item in reserved:
        if not item:
            continue
        try:
            real_paths.add(os.path.realpath(item))
        except ValueError:
            # Embedded NUL: not a filesystem path, so it cannot be aliased.
            continue
        except OSError:
            uncertain = True
            continue
        try:
            stat = os.stat(item)
        except (FileNotFoundError, NotADirectoryError):
            # A source that no longer exists cannot be aliased either.
            continue
        except (OSError, ValueError):
            uncertain = True
            continue
        identities.add((stat.st_dev, stat.st_ino))
    return real_paths, identities, uncertain


def _aliases(candidate: Path, reservation: tuple[set[str], set[tuple[int, int]], bool]) -> bool:
    """True if candidate names the same file as any reserved source path.

    realpath covers lexical aliases and symlinks; (device, inode) covers
    hardlinks. Uncertain cases return True so the cache is skipped rather than
    risk overwriting a source file.
    """
    real_paths, identities, uncertain = reservation
    if uncertain:
        # Some source's identity is unknown: never write where it might be.
        return True
    try:
        if os.path.realpath(candidate) in real_paths:
            return True
        stat = os.stat(candidate)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return (stat.st_dev, stat.st_ino) in identities


class CodexRolloutCache:
    """Cache selected usage events by path and cheap filesystem metadata.

    Only parsed token-usage metadata is persisted; rollout text is never copied
    into the cache. A cache failure falls back to parsing the source file.
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | None,
        reserved_paths: Iterable[str] = (),
    ):
        self._connection: sqlite3.Connection | None = None
        self._pending_writes = 0
        self._last_commit = time.monotonic()
        self._entry_count = 0
        self._event_bytes = 0
        self._data_version_seen: int | None = None
        self._preflight_accepted = False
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
            reservation = _reserve(reserved_paths)
            for candidate in (
                self.path,
                *(Path(str(self.path) + suffix) for suffix in ("-wal", "-shm", "-journal")),
            ):
                if _aliases(candidate, reservation):
                    # The configured cache path (or one of its SQLite sidecars)
                    # names a source rollout: writing there would destroy it.
                    self.path = None
                    return
            exists = self.path.exists()
            if not exists:
                # Pre-existing sidecars next to a missing main file belong to
                # something else: opening SQLite here would overwrite or delete
                # them (a -wal is recovered into the new database, -journal and
                # -shm are removed).
                for suffix in ("-wal", "-shm", "-journal"):
                    if os.path.lexists(str(self.path) + suffix):
                        self.path = None
                        return
            if exists:
                verdict = self._preflight()
                if verdict != "owned":
                    # Never touch a file that is not this cache's database: no
                    # chmod, no journal change, no checkpoint of someone else's
                    # WAL, and no live open (closing one would checkpoint the WAL
                    # into the main file even if the schema is then rejected).
                    self.path = None
                    return
                self._preflight_accepted = True
            # Every directory mkdir would create must also be checked: creating
            # a directory where a reserved source sidecar should be (for example
            # <state>-journal/cache.db) would break access to that source.
            missing = self.path.parent
            while not missing.exists() and missing != missing.parent:
                if _aliases(missing, reservation):
                    self.path = None
                    return
                missing = missing.parent
            if exists:
                # Sidecars belonging to something else would be deleted or
                # recovered into this database by a live open, even when the main
                # file itself is ours.
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = str(self.path) + suffix
                    if os.path.lexists(sidecar) and not _sidecar_belongs_to(self.path, suffix):
                        self.path = None
                        return
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # A live open recovers any pending WAL into the main file before a
            # single pragma can be read, so a WAL holding a future schema (or a
            # foreign one) must be judged before connecting. Preflight already
            # did that; refuse anything it did not positively accept.
            if exists and not self._preflight_accepted:
                self.path = None
                return
            connection = sqlite3.connect(self.path, timeout=0.1)
            self._connection = connection
            connection.execute("PRAGMA busy_timeout=100")
            # Classify the live handle before chmod or any write: preflight saw a
            # copy, and another process may have changed the file since. The live
            # view includes WAL content that an immutable read would miss.
            if _classify_schema(connection) is None:
                self._disable()
                return
            if int(connection.execute("PRAGMA user_version").fetchone()[0]) > CACHE_SCHEMA_VERSION:
                # A future schema is someone else's file: refuse before any chmod.
                self._disable()
                return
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
            # Read the version before the counts: a commit in between then only
            # makes the counts newer than the version, never stale-but-current.
            self._data_version_seen = self._data_version()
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

    def _preflight(self) -> str:
        """Decide ownership from the committed state without touching the original.

        With no WAL, an immutable read of the main file is the whole truth and
        takes no locks. With a pending WAL, the schema may live only there, so
        the schema pages are materialized and classified in a child process:
        reading from this process would interact with the POSIX locks it already
        holds, and a real open would recover (mutate) the WAL.

        Returns "owned", "foreign" or "future" (a schema version this code does
        not understand, which must be refused without a live open).
        """
        if self.path is None:
            return "foreign"
        if self._has_pending_wal():
            return self._classify_in_child()
        try:
            uri = f"file:{quote(str(self.path))}?mode=ro&immutable=1"
            connection = sqlite3.connect(uri, uri=True, timeout=0.1)
            try:
                if int(connection.execute("PRAGMA user_version").fetchone()[0]) > CACHE_SCHEMA_VERSION:
                    return "future"
                return "owned" if _classify_schema(connection) is not None else "foreign"
            finally:
                connection.close()
        except (sqlite3.Error, ValueError):
            return "foreign"

    def _classify_in_child(self) -> str:
        if self.path is None:
            return "foreign"
        try:
            stat = os.stat(self.path)
            sidecars = []
            for suffix in ("-wal", "-shm"):
                try:
                    sidecar_stat = os.stat(str(self.path) + suffix)
                except OSError:
                    sidecars.append((suffix, None, None, None))
                else:
                    sidecars.append((suffix, sidecar_stat.st_size, sidecar_stat.st_mtime_ns, sidecar_stat.st_ino))
            # Sidecar state is part of the memo key: a WAL that grows or is
            # replaced changes what the committed state contains.
            memo_key = (
                str(self.path),
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                tuple(sidecars),
            )
        except (OSError, ValueError):
            return "foreign"
        memoized = _PREFLIGHT_MEMO.get(memo_key)
        if memoized is not None:
            return memoized
        _sweep_stale_preflight_dirs()
        try:
            completed = subprocess.run(
                [sys.executable, "-c", _CHILD_BOOTSTRAP, str(Path(__file__).resolve().parent.parent), str(self.path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            # A spawn failure is not an ownership decision: do not memoize it.
            return "foreign"
        if completed.returncode == _CHILD_FUTURE_EXIT:
            # A future schema version: refuse without touching the file.
            return "future"
        verdict = "owned" if completed.returncode == 0 else "foreign"
        if len(_PREFLIGHT_MEMO) > 4096:
            _PREFLIGHT_MEMO.clear()
        _PREFLIGHT_MEMO[memo_key] = verdict
        return verdict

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

    def _data_version(self) -> int | None:
        connection = self._connection
        if connection is None:
            return None
        try:
            return int(connection.execute("PRAGMA data_version").fetchone()[0])
        except sqlite3.Error:
            return None

    def _sync_counts(self, data_version: int | None) -> None:
        """Re-read authoritative counts only when another connection wrote.

        PRAGMA data_version changes when a different connection commits, not for
        this connection's own writes (which are tracked incrementally), so a
        cold fill no longer aggregates the whole table on every admission.
        """
        if data_version is None:
            return
        if data_version == self._data_version_seen:
            return
        counts = self._counts()
        if counts is None:
            self._disable()
            return
        self._entry_count, self._event_bytes = counts
        self._data_version_seen = data_version

    def _prune_if_needed(self, *, force: bool = False) -> None:
        connection = self._connection
        if connection is None:
            return
        if not force and self._entry_count <= MAX_CACHE_ENTRIES and self._event_bytes <= MAX_CACHE_BYTES:
            return
        # Another instance's committed writes are visible through data_version.
        version_before = self._data_version()
        self._sync_counts(version_before)
        if self._connection is None:
            return
        if self._entry_count <= MAX_CACHE_ENTRIES and self._event_bytes <= MAX_CACHE_BYTES:
            self._maybe_commit(force=force)
            return
        entry_target = max(1, int(MAX_CACHE_ENTRIES * _PRUNE_TARGET_RATIO))
        byte_target = max(1, int(MAX_CACHE_BYTES * _PRUNE_TARGET_RATIO))
        evicted: list[tuple[int]] = []
        kept = 0
        kept_bytes = 0
        try:
            cursor = connection.execute(
                f"SELECT rowid, events_bytes FROM {_TABLE} ORDER BY parsed_at_ns DESC, rowid DESC"
            )
            while True:
                rows = cursor.fetchmany(256)
                if not rows:
                    break
                for rowid, byte_count in rows:
                    byte_count = _row_bytes(byte_count)
                    if byte_count is None:
                        self._disable()
                        return
                    if not kept:
                        # Keep the newest entry if it fits the hard caps, even when
                        # it alone exceeds the low-water target.
                        entry_limit, byte_limit = MAX_CACHE_ENTRIES, MAX_CACHE_BYTES
                    else:
                        entry_limit, byte_limit = entry_target, byte_target
                    if kept < entry_limit and kept_bytes + byte_count <= byte_limit:
                        kept += 1
                        kept_bytes += byte_count
                    else:
                        evicted.append((rowid,))
            if evicted:
                # Key on rowid: a legacy NULL path can never be matched by path.
                connection.executemany(f"DELETE FROM {_TABLE} WHERE rowid = ?", evicted)
                self._entry_count = kept
                self._event_bytes = kept_bytes
                connection.commit()
                self._pending_writes = 0
                self._last_commit = time.monotonic()
                # Only trust the kept counts for version_before (read before the
                # eviction); anything newer is re-read on the next check.
                self._data_version_seen = version_before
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
                payload = cached[5]
                # The cap is on encoded bytes: multi-byte text can be far larger
                # on disk and in memory than its character count suggests.
                if (
                    not isinstance(payload, str)
                    or len(payload.encode("utf-8", "surrogatepass")) > MAX_EVENT_CACHE_BYTES
                ):
                    # A tampered or corrupt row must not be decoded past the cap.
                    self._delete(cache_key)
                else:
                    try:
                        events = json.loads(payload)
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


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    if len(sys.argv) == 3 and sys.argv[1] == "--preflight":
        sys.exit(_preflight_child_main(sys.argv[2]))
    sys.exit(2)
