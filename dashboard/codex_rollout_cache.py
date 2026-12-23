"""Bounded persistent cache for metadata parsed from Codex rollout JSONL files."""

from __future__ import annotations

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

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None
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
# Sources whose image is larger than the copy budget, keyed by identity and
# size: copying is skipped for them until the file changes, instead of being
# retried on every open.
_OVER_BUDGET_MEMO: dict[tuple, bool] = {}
# Definitive negative hot-journal verdicts, keyed by file signature.
_RECOVERY_MEMO: dict[tuple, bool] = {}
_PREFLIGHT_PREFIX = "codex-cache-preflight-"
_WAL_MAGICS = (0x377F0682, 0x377F0683)
_WAL_INDEX_VERSION = 3007000
_ROLLBACK_JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"
# SQLite's sector size is a power of two from 32 to 65536 (SQLITE_MIN_SECTORSIZE
# is 32, not the more familiar 512).
_SECTOR_SIZES = (32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536)
_CHILD_FUTURE_EXIT = 3
_CHILD_RECOVERY_EXIT = 4
# A child that could not decide (an I/O error, a lock): never memoized as foreign.
_CHILD_INDETERMINATE_EXIT = 5
# The schema is ours but empty: an open would initialize it in place. The
# parent must then refuse if sidecars exist that the main file cannot own,
# without ever opening the database itself.
_CHILD_INIT_EXIT = 6
# A hot-journal or WAL check copies the database; refuse anything implausibly
# large. It must exceed MAX_CACHE_BYTES plus the largest sidecars: a cache at its
# own limit is valid, and its WAL can legitimately be several times the main
# file (SQLite's default journal_size_limit allows a WAL up to ~4x the database),
# so 3x is a bound a valid cache practically never reaches.
_RECOVERY_COPY_LIMIT_BYTES = 3 * MAX_CACHE_BYTES
# SQLite's compiled-in default cache size (sqlite3_open does not change it), so
# a tableless file storing anything else was configured by someone else.
_DEFAULT_CACHE_SIZE = -2000
# SQLite's build default page size for a freshly created database.
_DEFAULT_PAGE_SIZE = 4096
# Deeper than any real cache location; mkdir(parents=True) recurses per level.
_MAX_MKDIR_DEPTH = 64
# The smallest possible wal-index header+page: anything below was not a usable
# wal-index, so a guard-grown file of that size can be truncated back exactly.
_WAL_INDEX_MIN_BYTES = 32768
# How long an opener waits for another process's cache initialization before
# giving up and parsing without the cache. The whole Codex load has a 2 s
# worker budget by default, so this must stay a small fraction of it: waiting
# the whole budget would turn a contended open into a degraded result instead
# of the promised uncached fallback. Setup itself is milliseconds.
_INIT_LOCK_TIMEOUT_SECONDS = 0.2
# SQLite integers are signed 64-bit: an aggregate beyond this overflows.
_SQLITE_INT_MAX = 2**63 - 1
# SQLite extended result codes for "a hot journal must be rolled back first".
_SQLITE_READONLY_ROLLBACK = 776
_SQLITE_BUSY_RECOVERY = 261
# The child is started with an absolute path to this file and inserts the package
# root itself, so it works when the dashboard runs outside the repository.
_CHILD_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from dashboard import codex_rollout_cache as m; "
    "sys.exit(m._preflight_child_main(sys.argv[2]))"
)
_timezone_cache: dict[tuple, str] = {}


def _wal_checksum(data: bytes, magic: int) -> tuple[int, int]:
    """SQLite's WAL header checksum over the first 24 bytes.

    The low bit of the magic declares the byte order the checksum words were
    summed in (0 = little-endian, 1 = big-endian), exactly as SQLite's
    walChecksumBytes does; the two results are stored big-endian in the header.
    """
    order = "big" if magic & 1 else "little"
    words = [int.from_bytes(data[offset:offset + 4], order) for offset in range(0, len(data), 4)]
    mask = 0xFFFFFFFF
    total = 0
    total2 = 0
    for index in range(0, len(words), 2):
        total = (total + words[index] + total2) & mask
        total2 = (total2 + words[index + 1] + total) & mask
    return total, total2


_ZERO_SCAN_LIMIT_BYTES = 4 * 1024 * 1024


def _current_modes(database: Path) -> tuple[tuple[str, int, tuple[int, int, int]], ...] | None:
    """The current mode, identity and size of a cache and its sidecars.

    The identity (device, inode) is kept so a later restore only touches a
    file that is still the one whose mode was recorded: after another cache
    instance has committed and chmodded it, the stale mode must not be put
    back over its work. The size is kept for the empty -shm case: a guard
    probe can grow an existing zero-length wal-index in place, and a refusal
    must truncate it back or the next open refuses the orphaned file.

    None when a file exists but cannot be inspected: an incomplete snapshot
    must not be mistaken for absence, or a later cleanup would delete a
    sidecar it never recorded.
    """
    modes = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            info = os.lstat(str(database) + suffix)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if stat_module.S_ISREG(info.st_mode):
            modes.append((suffix, stat_module.S_IMODE(info.st_mode), (info.st_dev, info.st_ino, info.st_size)))
    return tuple(modes)


def _zero_padding(sidecar: Path, offset: int) -> bool:
    """Whether everything after offset is zero, bounded while reading.

    A cleared PERSIST journal has a zero header; anything after it is either
    zero padding or retained page records, judged by the caller. The scan is
    bounded by bytes actually read (not by an earlier stat), so a file that
    grows after the check cannot exhaust the loader's time budget.
    """
    remaining = _ZERO_SCAN_LIMIT_BYTES
    try:
        with open(sidecar, "rb") as handle:
            handle.seek(offset)
            while remaining > 0:
                chunk = handle.read(min(65536, remaining))
                if not chunk:
                    return True
                remaining -= len(chunk)
                if chunk.count(0) != len(chunk):
                    return False
            # The allowance ran out: only accept it if the file ends here.
            return not handle.read(1)
    except FileNotFoundError:
        return False


def _shm_header_ok(path: Path, head: bytes, size: int, db_page_size: int = 0, wal_salt: bytes | None = None) -> bool:
    """Whether a -shm file looks like a wal-index rather than an unrelated file.

    The wal-index header is iVersion, unused, iChange, unused, szPage, then
    three more fields: the version must be SQLite's (or the whole file zero for
    one it zeroed) and the page size must be a power of two in range. A SQLite
    database, text or other content is refused, and the zero check is bounded
    by bytes actually read.
    """
    if len(head) < 16:
        # Shorter than a wal-index header: only an empty file (which SQLite
        # recreates) is acceptable.
        return not head
    version_le = int.from_bytes(head[0:4], "little")
    version_be = int.from_bytes(head[0:4], "big")
    if version_le == _WAL_INDEX_VERSION:
        order = "little"
    elif version_be == _WAL_INDEX_VERSION:
        order = "big"
    elif head[0:4] == b"\x00" * 4:
        # SQLite zeroed it (or never finished writing): a reader recreates it,
        # but the whole file being zero is what proves that. A zero prefix
        # followed by other content is not a wal-index.
        if head.count(0) != len(head):
            return False
        remaining = size - len(head)
        with open(path, "rb") as handle:
            handle.seek(len(head))
            scanned = 0
            while remaining > 0 and scanned < _ZERO_SCAN_LIMIT_BYTES:
                chunk = handle.read(min(65536, remaining, _ZERO_SCAN_LIMIT_BYTES - scanned))
                if not chunk:
                    # A premature EOF: bytes are unexamined, so they are not
                    # proven zero. Fail closed instead of accepting the tail.
                    return False
                remaining -= len(chunk)
                scanned += len(chunk)
                if chunk.count(0) != len(chunk):
                    return False
            # Beyond the scan limit the file must end: an unexamined tail is
            # not proof of anything.
            return remaining == 0 or not handle.read(1)
    else:
        return False
    # The wal-index header carries the WAL's salt at 32:40 (two big-endian
    # integers), copied from the WAL header's 16:24. A mismatch proves the
    # index belongs to a different WAL, whatever the page size says, so this
    # runs before the zero-page-size shortcut below. A truncated header is
    # compared on whatever salt bytes it does have: contradictory evidence
    # counts even when the file is short.
    if wal_salt is not None and len(head) > 32:
        present = head[32:40]
        if present != b"\x00" * len(present) and not wal_salt.startswith(present):
            return False
    page_size = int.from_bytes(head[14:16], order)
    if page_size == 0:
        return True
    if page_size == 1:
        page_size = 65536
    if not (512 <= page_size <= 65536 and page_size % 512 == 0 and page_size & (page_size - 1) == 0):
        return False
    # The wal-index names the page size of the database it belongs to: an
    # unrelated -shm names a different one.
    return db_page_size == 0 or page_size == db_page_size


def _wal_salt(database: Path) -> bytes | None:
    """The WAL header's salts (bytes 16:24), or None if there is no WAL.

    The wal-index copies these from the WAL it indexes, so a mismatch proves
    the index belongs to a different WAL. An all-zero salt is SQLite's
    uninitialized marker and is reported as None (unknown); an unreadable or
    short WAL returns b"" (unprovable), which callers must refuse rather than
    treat as a wildcard.
    """
    try:
        size = os.stat(str(database) + "-wal").st_size
        with open(str(database) + "-wal", "rb") as handle:
            header = handle.read(32)
    except FileNotFoundError:
        return None
    except OSError:
        return b""
    if size == 0 and not header:
        # A genuinely empty WAL has no salt yet: SQLite initializes it on the
        # next open, and its SHM is still this database's own.
        return None
    if len(header) < min(size, 32):
        # A short read of a nonempty WAL is a read failure, not an absent salt.
        return b""
    salt = header[16:24]
    return None if salt == b"\x00" * 8 else salt


def _sidecar_belongs_to(database: Path, suffix: str) -> bool:
    """Whether an existing sidecar could belong to this database.

    Must only run in a process that holds no SQLite locks: closing any file
    descriptor for a locked file releases this process's POSIX locks on it.
    Each sidecar format is checked for a structurally possible header, not just
    a prefix, so unrelated files are refused before SQLite would delete or
    overwrite them.
    """
    sidecar = str(database) + suffix
    try:
        info = os.lstat(sidecar)
    except FileNotFoundError:
        return False
    # Any other stat error is not absence: it propagates as indeterminate.
    # Only a regular file can be a SQLite sidecar: reading a symlink or a device
    # would touch something that is not this database's file at all.
    if not stat_module.S_ISREG(info.st_mode):
        return False
    if info.st_nlink > 1:
        # A hardlinked sidecar is shared with some other name: SQLite would
        # overwrite that other file, so it is never treated as ours.
        return False
    size = info.st_size
    if size == 0:
        # An empty sidecar is what a clean close or crash leaves behind.
        return True
    try:
        with open(sidecar, "rb") as handle:
            head = handle.read(128)
    except OSError:
        # Unreadable is not the same as not ours: say so instead of letting a
        # transient failure look like a verdict.
        raise
    if len(head) < min(size, 128):
        # A short read of a nonempty file cannot be judged: a premature EOF
        # must not become ownership evidence (it would look like a zero tail).
        raise OSError(5, "short read")
    if _page_size_of(head):
        # A complete database where a sidecar should be: not ours.
        return False
    if suffix == "-wal":
        if len(head) < 32 or int.from_bytes(head[0:4], "big") not in _WAL_MAGICS:
            return False
        page_size = int.from_bytes(head[8:12], "big")
        if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
            return False
        # The WAL declares the page size of the database it belongs to: one
        # that disagrees belongs to a different database (and accepting it
        # would let SQLite delete it on close). An unreadable main header is
        # not a wildcard: without the page size, ownership is unprovable.
        main_header = _main_header(database)
        if main_header is None:
            return False
        db_page_size = _page_size_of(main_header)
        if db_page_size and page_size != db_page_size:
            return False
        # The format version is written as a real value; zero is not one SQLite
        # writes, so such a file is not a WAL.
        if int.from_bytes(head[4:8], "big") != _WAL_INDEX_VERSION:
            return False
        # The 32-byte header ends with a checksum over its first 24 bytes: it is
        # mandatory, and it is what distinguishes a real header from data that
        # merely starts with the magic.
        if len(head) < 32:
            return False
        stored = int.from_bytes(head[24:28], "big"), int.from_bytes(head[28:32], "big")
        if stored != _wal_checksum(head[:24], int.from_bytes(head[0:4], "big")):
            return False
        # Interrupted writers leave partial frames that SQLite itself ignores,
        # and an interrupted writer can even stop right after the 32-byte
        # header (before any frame header), which SQLite recovers cleanly. So a
        # header-only WAL is accepted.
        if size < 32:
            return False
        # A frame's first field is its page number, which SQLite never writes
        # as zero. There is deliberately no upper bound here: a WAL can hold
        # pages beyond the current main-file length (SQLite spills into it
        # before checkpointing), so the main file's size is not a limit.
        if len(head) >= 36 and int.from_bytes(head[32:36], "big") == 0:
            return False
        return True
    if suffix == "-journal":
        # A rollback journal header is magic, page count, nonce, original
        # database size, sector size, page size. Both forms SQLite leaves are
        # accepted only when the whole header is structurally possible: a
        # bare magic (or a zero prefix followed by arbitrary data) is not a
        # journal, and SQLite would delete the file on the next open.
        magic = head[:8] == _ROLLBACK_JOURNAL_MAGIC
        cleared = head == b"\x00" * len(head)
        if cleared:
            # A clean PERSIST leftover: its whole header is zero, and
            # journal_size_limit can truncate it below a full header. SQLite
            # never replays it (a zeroed magic means "not hot"), but a WAL
            # switch would still delete it, so it is only accepted as ours
            # when the tail is zero padding. Anything else behind the header
            # cannot be proven to be this database's journal, and an
            # unprovable file is preserved rather than deleted.
            return _zero_padding(Path(sidecar), len(head))
        if len(head) < 28:
            return False
        original_pages = int.from_bytes(head[16:20], "big")
        sector_size = int.from_bytes(head[20:24], "big")
        page_size = int.from_bytes(head[24:28], "big")
        # PERSIST mode clears the header instead of deleting the file, and an
        # interrupted transaction can leave it partially written: the first
        # fields zero, the rest populated. Nothing in that content can prove
        # which database the journal belongs to, so it is not treated as ours
        # on the strength of a plausible size: only a fully cleared header
        # with a zero tail is accepted (see _zero_padding). An ambiguous
        # journal is preserved and caching is skipped for that open.
        if not magic:
            return False
        if (
            original_pages <= 0
            or sector_size not in _SECTOR_SIZES
            or not 512 <= page_size <= 65536
            or page_size % 512
            or page_size & (page_size - 1)
        ):
            return False
        if magic:
            # A finalized journal declares how many page records follow: they
            # must actually be there, or SQLite would "recover" a database from
            # a journal that never held them (resizing it to original_pages).
            # 0xffffffff is SQLite's sentinel for "records to end of file", not
            # a literal count.
            records = int.from_bytes(head[8:12], "big")
            if records != 0xFFFFFFFF and records and size < sector_size + records * (page_size + 8):
                return False
        return True
    # -shm: a wal-index. A fully built one is a whole number of 32 KiB blocks,
    # but a WAL setup that failed part-way can leave a smaller or partial file
    # behind, and a stale one must not make the cache permanently unreachable:
    # a reader recreates it. Its header must be structurally possible AND agree
    # with this database's page size: an unrelated -shm names its own.
    page_size = _page_size_of(_main_header(database))
    if not page_size:
        # Without a valid nonzero main page size the wal-index cannot be shown
        # to belong to this database: refuse rather than wildcard it.
        return False
    salt = _wal_salt(database)
    if salt == b"":
        # A WAL that could not be read proves nothing: refuse rather than
        # treat the salt as a wildcard.
        return False
    if not _shm_header_ok(Path(sidecar), head, size, page_size, salt):
        return False
    # A wal-index beside no WAL at all is evidence against ownership: SQLite
    # keeps one only while a WAL exists (it deletes both together on the last
    # close), so a non-empty -shm with no -wal was left by something else, and
    # accepting it would let SQLite delete it. An existing but empty -wal is
    # different: SQLite itself leaves that pair behind after an interrupted
    # WAL setup, so it counts as present. Reject-only: a matching page size
    # proves nothing.
    try:
        os.lstat(str(database) + "-wal")
    except FileNotFoundError:
        if size:
            return False
    except OSError:
        return False
    return True


_NOATIME = getattr(os, "O_NOATIME", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _header_open_flags() -> tuple[int, ...]:
    """Open flags for reading a header without disturbing the file.

    O_NOFOLLOW refuses a symlink instead of following it (where the platform
    has it). O_NOATIME (Linux only) keeps the read from updating the file's
    ctime, which would invalidate a signature comparison; the second entry is
    the fallback for files it cannot open (EPERM when they belong to another
    user) and for platforms that do not define it at all.
    """
    return (os.O_RDONLY | _NOFOLLOW | _NOATIME, os.O_RDONLY | _NOFOLLOW)


def _main_header(database: Path) -> bytes | None:
    """The first bytes of the main database, or None when unreadable.

    None is distinct from empty bytes: a short read of a tiny file is real
    content, but an I/O error means the page size is unknown, and callers
    must refuse rather than treat it as a wildcard.
    """
    for flags in _header_open_flags():
        try:
            descriptor = os.open(database, flags)
        except OSError:
            continue
        try:
            size = os.fstat(descriptor).st_size
            header = os.read(descriptor, 100)
        except OSError:
            return None
        finally:
            os.close(descriptor)
        # A short read of a file that is at least 100 bytes long is a read
        # failure, not content: treating it as the header would make the page
        # size look unknown-or-different and could authorize an unprovable
        # sidecar. Only a genuinely tiny file may return fewer bytes.
        if len(header) < min(size, 100):
            return None
        return header
    return None


def _page_size_of(header: bytes | None) -> int:
    if not header or len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        return 0
    page_size = int.from_bytes(header[16:18], "big")
    return 65536 if page_size == 1 else page_size


def _committed_state(signature: tuple) -> tuple:
    """A signature with sidecar ctime removed: what identifies committed content.

    ctime is the strongest identity for detecting a replacement, but a read-only
    SQLite probe refreshes it on a journal, so comparisons made after such a
    probe ignore it for sidecars while keeping device, inode, size and mtime.
    The main file keeps its ctime: SQLite does not change it there.
    """
    parts = []
    for index, entry in enumerate(signature):
        if entry[1] is None or index == 0:
            parts.append(entry)
        else:
            parts.append(tuple(entry[:5]))
    return tuple(parts)


def _fit_batch(batch: list[tuple], byte_budget: int) -> list[tuple]:
    """Trim a batch so its combined payload fits the budget (at least one row).

    Each row's rollback footprint is roughly its event payload plus a page, so
    bounding the batch keeps an interrupted migration recoverable.
    """
    if len(batch) <= 1:
        return batch
    total = 0
    for index, (_, size) in enumerate(batch):
        total += int(size or 0)
        if total > byte_budget:
            return batch[: max(index, 1)]
    return batch


def _projected_total_valid(connection: sqlite3.Connection) -> bool:
    """Whether the aggregate after the pending backfill fits a SQLite integer."""
    try:
        projected = connection.execute(
            f"SELECT COALESCE(SUM(CASE WHEN events_bytes = 0 THEN length(CAST(events_json AS BLOB)) ELSE events_bytes END), 0) "
            f"FROM {_TABLE}"
        ).fetchone()[0]
    except sqlite3.Error:
        return False
    return 0 <= int(projected or 0) <= _SQLITE_INT_MAX


def _pending_backfill_count(connection: sqlite3.Connection) -> int | None:
    """How many non-empty payloads are still marked unsized, or None on error."""
    try:
        return int(
            connection.execute(
                f"SELECT COUNT(*) FROM {_TABLE} WHERE events_bytes = 0 AND length(CAST(events_json AS BLOB)) > 0"
            ).fetchone()[0]
        )
    except sqlite3.Error:
        return None


def _readonly_identity(source: str) -> tuple[int, str | None]:
    """The version and schema kind of a database, read without any side effect.

    Used where a hot journal may exist: an immutable read sees the main file
    alone and creates nothing.
    """
    try:
        connection = sqlite3.connect(f"file:{quote(source)}?mode=ro&immutable=1", uri=True, timeout=0.1)
    except sqlite3.Error:
        return CACHE_SCHEMA_VERSION + 1, None
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        return version, _classify_schema(connection)
    except (sqlite3.Error, ValueError):
        return CACHE_SCHEMA_VERSION + 1, None
    finally:
        connection.close()


def _size_metadata_valid(connection: sqlite3.Connection) -> bool | None:
    """Whether stored events_bytes values form a usable total.

    True or False when that is definitively known, None when the check itself
    failed (an I/O error, a lock): a refusal must not be remembered from an
    indeterminate answer, or a transient failure would become permanent.

    SUM alone accepts text like 'bad' or a negative number as a valid total, and
    an aggregate that overflows a 64-bit integer raises only when summed, so the
    total is computed here with the same expression the counts use.
    """
    try:
        row = connection.execute(
            f"SELECT COUNT(*), COALESCE(SUM(events_bytes), 0), "
            f"COALESCE(SUM(typeof(events_bytes) != 'integer' OR events_bytes < 0), 0) "
            f"FROM {_TABLE}"
        ).fetchone()
    except sqlite3.Error:
        return None
    if int(row[2] or 0):
        return False
    return 0 <= int(row[1] or 0) <= _SQLITE_INT_MAX


def _bounded_copy(source: Path, destination: Path, budget: int) -> int | None:
    """Copy at most ``budget`` bytes; return bytes copied, or None on failure.

    Streaming keeps a file that grows during the copy within the budget, and a
    zero-length read is only EOF once the whole source has been consumed.

    A source larger than the budget is remembered (by identity and size) so a
    valid but large cache is not copied, and rejected, on every single open:
    the memo entry is dropped as soon as the file changes.
    """
    key = None
    try:
        info = os.stat(source)
        key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if info.st_size > budget and _OVER_BUDGET_MEMO.get(key):
            return None
    except OSError:
        # A failed stat is not a licence to copy unverified: without the
        # expected size a premature EOF cannot be detected, so refuse.
        return None
    if budget <= 0:
        return None
    copied = 0
    expected = key[2]
    try:
        with open(source, "rb") as reader, open(destination, "wb") as writer:
            while copied < budget:
                chunk = reader.read(min(1024 * 1024, budget - copied))
                if not chunk:
                    # No more data within the budget: only a complete source
                    # counts, so check for a byte beyond it (reader still open).
                    if reader.read(1):
                        return None
                    # A premature EOF (an injected or transient error that
                    # reads as empty) must not pass as a complete copy: the
                    # copied length has to match the size observed up front.
                    if copied != expected:
                        return None
                    return copied
                writer.write(chunk)
                copied += len(chunk)
            # The budget is exhausted: a source larger than it is incomplete.
            if reader.read(1):
                _OVER_BUDGET_MEMO[key] = True
                if len(_OVER_BUDGET_MEMO) > 1024:
                    _OVER_BUDGET_MEMO.clear()
                return None
            return copied
    except OSError:
        return None


def _signature(path: Path) -> tuple:
    """Identity of a database and its committed-state files.

    -shm is excluded: it is a transient wal-index that any reader (including the
    preflight child's read-only connection) updates, so its mtime says nothing
    about whether committed state changed.
    """
    parts: list[tuple] = []
    for index, candidate in enumerate((path, Path(str(path) + "-wal"), Path(str(path) + "-journal"))):
        try:
            stat = os.stat(candidate)
        except FileNotFoundError:
            parts.append((str(candidate), None))
        # Any other stat error propagates: it is not absence, and recording it
        # as one would let an unreadable sidecar pass as unchanged.
        else:
            # ctime is included for every file, including the main database: it
            # is the one identity a replacement cannot restore, and this cache's
            # own writes already change the signature it compares against.
            parts.append((str(candidate), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return tuple(parts)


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


def _readonly_classify(source: str, immutable: bool) -> tuple[int, bool]:
    """Classify a database read-only. Returns (result, needs_recovery).

    With immutable=True SQLite reads the main file alone, ignoring any WAL or
    hot journal and creating no sidecar files; that is used first so a normal
    database is classified without SQLite touching anything. Otherwise a plain
    read-only connection is used, which sees committed WAL content and
    recovers nothing (a hot journal makes it fail with needs_recovery).
    """
    uri = f"file:{quote(source)}?mode=ro" + ("&immutable=1" if immutable else "")
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=0.1)
    except (sqlite3.Error, ValueError):
        # Indeterminate: a connect failure says nothing about the file.
        return _CHILD_INDETERMINATE_EXIT, False
    try:
        connection.execute("PRAGMA busy_timeout=100")
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version > CACHE_SCHEMA_VERSION:
            return _CHILD_FUTURE_EXIT, False
        kind = _classify_schema(connection)
        if kind is None:
            return 0, False
        # A legacy schema is ours too: it is what an interrupted migration
        # leaves behind, and refusing it would make that database unrecoverable.
        return 1, False
    except sqlite3.OperationalError as error:
        # A hot rollback journal can only be rolled back by a read-write open.
        # The message text is not stable across versions, so use SQLite's own
        # extended error code when it is available.
        code = getattr(error, "sqlite_errorcode", None)
        name = str(getattr(error, "sqlite_errorname", "") or "")
        if code in (_SQLITE_READONLY_ROLLBACK, _SQLITE_BUSY_RECOVERY) or "ROLLBACK" in name or "RECOVERY" in name:
            return 0, True
        # Any other SQLite error is indeterminate, not a verdict.
        return _CHILD_INDETERMINATE_EXIT, False
    except (sqlite3.DatabaseError, ValueError) as error:
        if isinstance(error, sqlite3.DatabaseError) and not isinstance(error, sqlite3.OperationalError):
            # A malformed image is a verdict, not an I/O accident: the file
            # cannot be ours (SQLite says its pages are corrupt), so refuse it
            # instead of reporting indeterminate, which the parent treats as
            # acceptable while a WAL is pending.
            return 0, False
        # Indeterminate: reported separately so the parent never remembers it.
        return _CHILD_INDETERMINATE_EXIT, False
    finally:
        connection.close()


def _readonly_classify_copy_in(source: str, scratch: str) -> tuple[int, bool]:
    """_readonly_classify(immutable=False) against a private copy of source.

    A read-only SQLite open of the original can still chmod a zero-length
    -wal to match the database's mode, and a -shm is created and later
    deleted. Copying the main file and its sidecars first means the probe
    can only ever touch files that are already ours.
    """
    copy = Path(scratch, "probe.sqlite3")
    budget = _RECOVERY_COPY_LIMIT_BYTES
    copied = _bounded_copy(Path(source), copy, budget)
    if copied is None:
        return _CHILD_INDETERMINATE_EXIT, False
    budget -= copied
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = source + suffix
        try:
            os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError:
            return _CHILD_INDETERMINATE_EXIT, False
        if os.path.islink(sidecar) or not os.path.isfile(sidecar):
            return _CHILD_INDETERMINATE_EXIT, False
        written = _bounded_copy(Path(sidecar), Path(str(copy) + suffix), budget)
        if written is None:
            return _CHILD_INDETERMINATE_EXIT, False
        budget -= written
    return _readonly_classify(str(copy), immutable=False)


def _classify_copy(source: str, scratch: str) -> int:
    """Classify source using SQLite itself, in this (child) process.

    Runs only in the preflight child: a raw open of a locked file in the
    lock-owning process would release its POSIX locks.

    Returns 1 when the schema is ours, 0 when it is not, and 3 when the source
    holds a schema version newer than this code understands.
    """
    # Sidecars belonging to something else must be refused before anything
    # opens the database: even a read-only SQLite open can overwrite an
    # unrelated -shm/-wal and delete a -journal.
    for suffix in ("-wal", "-shm", "-journal"):
        target = source + suffix
        try:
            # lstat, not lexists: lexists reports an I/O error as absence, which
            # would skip validation entirely.
            os.lstat(target)
        except FileNotFoundError:
            continue
        try:
            belongs = _sidecar_belongs_to(Path(source), suffix)
        except OSError:
            # An unreadable sidecar is not a verdict about the database.
            return _CHILD_INDETERMINATE_EXIT
        if not belongs:
            return 0
    # An immutable read ignores any WAL or journal and creates no sidecar
    # files, so a cleanly closed database is classified without SQLite
    # touching anything. A journal may still be hot, though: it is never
    # trusted from the immutable view alone.
    immutable, _ = _readonly_classify(source, immutable=True)
    # A journal with no content is not pending: SQLite has nothing to replay.
    pending_journal = os.path.lexists(source + "-journal") and os.lstat(source + "-journal").st_size > 0
    if immutable == 1 and pending_journal:
        # A PERSIST-mode journal is a legitimate part of a cache that keeps its
        # header between transactions, and a read-only open would not change
        # it. Only an owned database gets that benefit of the doubt: for
        # anything else the journal may be hot, and it is never trusted from
        # the immutable view alone.
        try:
            # Only the header is needed; never read a multi-gigabyte journal.
            with open(source + "-journal", "rb") as handle:
                journal_head = handle.read(16)
                journal_size = os.fstat(handle.fileno()).st_size
        except OSError:
            journal_head = b""
            journal_size = -1
        # An empty journal is not hot: SQLite has nothing to roll back and
        # ignores it entirely.
        empty_journal = journal_size == 0
        zero_header = len(journal_head) > 0 and journal_head == b"\x00" * len(journal_head)
        # Also when only part of the header was cleared: PERSIST mode zeroes it
        # field by field, and an interrupted transaction can leave a mix.
        partial_zero = len(journal_head) >= 12 and journal_head[:12] == b"\x00" * 12
        if (
            (empty_journal or zero_header or partial_zero)
            and _readonly_is_owned(source)
            and not _wal_names_future_or_foreign(source)
            and _wal_is_intact(source)
        ):
            return immutable
    if immutable == 1 and not pending_journal and not _wal_is_pending(source):
        # A WAL that holds committed frames can only be judged by the live
        # view below: the immutable read ignores it, so accepting here would
        # trust a WAL that was never classified (a foreign one can checkpoint
        # an unrelated page over an index).
        if _readonly_schema_is_empty(source):
            # A schema-empty main file: an open would initialize it in place,
            # which is only safe with no sidecar at all. The parent needs the
            # verdict even when no sidecar exists yet, because one can appear
            # while it waits for the initialization lock.
            return _CHILD_INIT_EXIT
        return immutable
    if not (_sidecar_exists(source + "-wal") or pending_journal):
        # Nothing pending: the immutable view was the whole truth.
        return immutable
    # A WAL can only add to a main database's committed state, never replace
    # its identity: a main file that is definitively foreign or from a future
    # version stays foreign/future, whatever a cache-shaped WAL beside it says
    # (accepting its WAL view would rewrite the main file and delete the WAL).
    # An indeterminate immutable read is not ownership either: without
    # affirmative evidence the WAL view must never replace the main file, so
    # only immutable == 1 continues past here.
    if immutable != 1:
        return immutable
    if pending_journal:
        # A real hot journal (not the owned cleared one handled above): the
        # read-only view cannot roll it back, so hand it to the parent's
        # verified-recovery path instead of trusting a WAL view over it.
        return _CHILD_RECOVERY_EXIT
    # The immutable read ignores the WAL, so it cannot see whether the combined
    # image is intact: a WAL can overwrite an index page while the schema still
    # classifies as ours. Check the combined image on a private copy.
    if not _wal_is_intact(source):
        return 0
    # A pending WAL or journal needs the normal read-only view, which sees
    # committed WAL content (but never recovers anything). It runs on a
    # private copy: even a read-only SQLite open chmods a zero-length -wal to
    # match the database (measured), and a refusal must leave the original
    # exactly as it was.
    live, needs_recovery = _readonly_classify_copy_in(source, scratch)
    if live == 1:
        # The schema is ours, but a valid-looking WAL can still checkpoint an
        # unrelated page over one of our index pages: a schema-only check
        # passes while integrity fails. Run the full check on this private
        # copy before accepting the WAL view (the original is never touched,
        # and the copy is deleted after). It is a full scan, so it stays on
        # this rare path: a database with no pending WAL never reaches it.
        if _sidecar_exists(source + "-wal") and not _copy_is_intact(scratch):
            return 0
        # An empty schema is "ours" only on the main file's word: a WAL can
        # hold no cache schema at all while being valid SQLite, so the
        # combined view is checked for an empty schema before it is adopted.
        # Reported separately so the parent can refuse when the sidecars
        # cannot be shown to belong to this cache.
        if _copy_schema_is_empty(scratch):
            return _CHILD_INIT_EXIT
        return live
    if needs_recovery:
        # A hot journal left by an interrupted write can only be rolled back by
        # a read-write open, which would recover committed progress. Refuse
        # here (never recovering someone else's file), but report it as a
        # recoverable state rather than a foreign database.
        return _CHILD_RECOVERY_EXIT
    return live


def _sidecar_exists(path: str) -> bool:
    """Whether a sidecar exists, treating a stat error as possible presence.

    lexists reports an I/O error as absence, which would skip every later check
    on a sidecar that may well be there; only FileNotFoundError means absent.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _wal_is_pending(database: str) -> bool:
    """Whether database's -wal holds at least one committed frame.

    A zero-length WAL (SQLite's leftover after an interrupted WAL setup) adds
    nothing, so the immutable view is the whole truth for it. Any nonempty WAL
    must be judged by the live view instead, because the immutable read skips
    it entirely. Only the file's size is read here, never its content.
    """
    try:
        return os.lstat(database + "-wal").st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        # An unreadable WAL is not an absent one: assume it may hold frames so
        # every later check runs (and refuses when it cannot read it).
        return True


def _readonly_schema_is_empty(source: str) -> bool:
    """Whether source's main-file schema is empty, read-only and immutable.

    No sidecar is created and nothing is written; an unreadable file counts
    as empty so an ambiguous state is refused rather than adopted.
    """
    try:
        connection = sqlite3.connect(
            f"file:{quote(source)}?mode=ro&immutable=1", uri=True, timeout=0.1
        )
    except (sqlite3.Error, ValueError):
        return True
    try:
        return _classify_schema(connection) == "empty"
    except (sqlite3.Error, MemoryError):
        return True
    finally:
        connection.close()


def _copy_is_intact(scratch: str) -> bool:
    """Whether the private probe copy in scratch passes PRAGMA integrity_check.

    A schema-only classification passes for a WAL that checkpointed an
    unrelated table page over one of our index pages, so the combined image is
    checked before the WAL view is trusted. Runs on a throwaway copy, never on
    the original; an unreadable copy counts as not intact.
    """
    copy = Path(scratch, "probe.sqlite3")
    try:
        connection = sqlite3.connect(f"file:{quote(str(copy))}?mode=ro", uri=True, timeout=0.1)
    except (sqlite3.Error, ValueError):
        return False
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()
        return bool(result) and str(result[0]) == "ok"
    except sqlite3.Error:
        return False
    finally:
        connection.close()


def _copy_schema_is_empty(scratch: str) -> bool:
    """Whether the combined schema of the private probe copy is empty.

    A normal read-only view (WAL included): the copy is throwaway, so even a
    chmod of a zero-length WAL affects nothing callers own. An unreadable copy
    counts as empty so an ambiguous state is refused rather than adopted.
    """
    copy = Path(scratch, "probe.sqlite3")
    try:
        connection = sqlite3.connect(f"file:{quote(str(copy))}?mode=ro", uri=True, timeout=0.1)
    except (sqlite3.Error, ValueError):
        return True
    try:
        return _classify_schema(connection) == "empty"
    except (sqlite3.Error, MemoryError):
        return True
    finally:
        connection.close()


def _any_sidecar_exists(database: str) -> bool:
    """Whether a WAL, SHM or journal exists beside database.

    Only stat is used, so no file is opened. An unreadable sidecar counts as
    existing: an ambiguous state is refused rather than adopted.
    """
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            os.lstat(database + suffix)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def _wal_is_intact(database: str) -> bool:
    """Whether database plus its WAL (if any) is intact on a private copy.

    Reject-only: True when there is no pending WAL, or when the combined image
    passes integrity_check on a copy. A WAL with committed frames can replace
    an index page, which a schema-only classification cannot see, so every path
    that accepts a database while a WAL is pending must ask this first.
    """
    if not _wal_is_pending(database):
        return True
    scratch = None
    try:
        scratch = tempfile.mkdtemp(prefix="codex-wal-intact-")
        if _readonly_classify_copy_in(database, scratch)[0] != 1:
            return False
        return _copy_is_intact(scratch)
    except OSError:
        return False
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def _wal_names_future_or_foreign(database: str) -> bool:
    """Whether the WAL beside database commits a future version or foreign schema.

    A pending WAL can hold a version or schema that the main file does not
    show yet, and a read-write open would checkpoint it into the main file.
    This reads it through a private copy, so the answer costs nothing to the
    original. Reject-only: it returns True only when the WAL view is clearly
    not ours, and an unreadable WAL is left to the later checks.
    """
    scratch = None
    try:
        scratch = tempfile.mkdtemp(prefix="codex-wal-")
        live, _ = _readonly_classify_copy_in(database, scratch)
        return live != 1
    except OSError:
        return False
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def _headerless_main(source: str) -> bool | None:
    """Whether a nonempty main file lacks an SQLite header; None if unknowable.

    Only a real header can be an empty database that is ours: SQLite reports
    a headerless file (even one byte) as empty and would then overwrite it. An
    unreadable file returns None: a read failure must never look like a valid
    header.
    """
    try:
        info = os.lstat(source)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if not stat_module.S_ISREG(info.st_mode) or info.st_size == 0:
        return False
    try:
        with open(source, "rb") as handle:
            head = handle.read(16)
    except OSError:
        return None
    if not head:
        return None
    return head != b"SQLite format 3\x00"


def _looks_like_sidecar(source: str) -> bool:
    """Whether source is really another database's sidecar, not a database.

    A zero-byte ``X-journal``/``X-wal`` beside an existing ``X`` is that
    database's own file (a TRUNCATE journal, a reader's WAL): SQLite would
    initialize it and rewrite it as this cache. Only called in a child process.
    """
    for suffix in ("-wal", "-shm", "-journal"):
        if not source.endswith(suffix):
            continue
        base = source[: -len(suffix)]
        try:
            base_size = os.stat(base).st_size
        except FileNotFoundError:
            return False
        except OSError:
            # An unreadable owner is not an absent one: it may be another
            # database's sidecar, so say so rather than allowing adoption.
            return True
        if base_size == 0:
            # A zero-length owner is not proof of anything: SQLite can leave a
            # zero-byte database beside a genuine journal (a rolled-back first
            # transaction under TRUNCATE). Only a nonempty owner makes a
            # zero-length sidecar unambiguously its own.
            try:
                if os.stat(source).st_size == 0:
                    return True
            except FileNotFoundError:
                return False
            except OSError:
                return True
            return False
        try:
            if os.stat(source).st_size == 0:
                return True
        except FileNotFoundError:
            return False
        except OSError:
            return True
    return False


def _preflight_child_main(source: str) -> int:
    try:
        scratch = tempfile.mkdtemp(prefix=_PREFLIGHT_PREFIX)
    except OSError:
        # No scratch space is a transient condition, not a verdict about the
        # database: exit indeterminate so the parent does not memoize it.
        return _CHILD_INDETERMINATE_EXIT
    try:
        Path(scratch, _scratch_marker()).touch()
        # Every file open happens in this child, never in the parent that may
        # hold SQLite locks (closing any descriptor releases this process's
        # POSIX locks on that file), so the header check lives here too.
        headerless = _headerless_main(source)
        if headerless is None:
            return _CHILD_INDETERMINATE_EXIT
        if headerless:
            return 1
        if _looks_like_sidecar(source):
            # The candidate is itself a SQLite sidecar (another database's
            # zero-byte -journal or a live -wal): initializing it would rewrite
            # that database's file as this cache. Refused, not adopted.
            return 1
        result = _classify_copy(source, scratch)
    except (OSError, sqlite3.Error, ValueError):
        # Indeterminate, not foreign: the parent must not remember this.
        return _CHILD_INDETERMINATE_EXIT
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if result == 1:
        return 0  # exit 0 means "owned"
    return result if result in (_CHILD_FUTURE_EXIT, _CHILD_RECOVERY_EXIT, _CHILD_INDETERMINATE_EXIT, _CHILD_INIT_EXIT) else 1


def _recover_child_main(source: str, signature: tuple) -> int:
    """Verify a private recovery of source, in this (child) process.

    Every file open happens here, never in the parent that may hold SQLite
    locks: copying the database in the parent would release this process's
    POSIX locks even when the database is then refused. Exit 0 means the
    recovered copy is our cache, 1 that it is not, 5 that no verdict was
    possible.
    """
    try:
        scratch = tempfile.mkdtemp(prefix=_PREFLIGHT_PREFIX)
    except OSError:
        return _CHILD_INDETERMINATE_EXIT
    try:
        Path(scratch, _scratch_marker()).touch()
        verdict = _recover_copy_in(source, scratch, signature)
    except (OSError, sqlite3.Error, ValueError):
        return _CHILD_INDETERMINATE_EXIT
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if verdict is None:
        return _CHILD_INDETERMINATE_EXIT
    return 0 if verdict else 1


_RECOVER_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from dashboard import codex_rollout_cache as m; "
    "sys.exit(m._recover_child_main(sys.argv[2], eval(sys.argv[3])))"
)


def _recover_copy_in(source: str, scratch: str, signature: tuple) -> bool | None:
    """Whether a private copy of source recovers to our schema.

    None when the answer is indeterminate (an I/O error, a changed file): such
    a result must not be remembered, or a transient failure becomes permanent.
    """
    copy = Path(scratch, "recover.sqlite3")
    # Copies are streamed with one shared byte allowance, so a file that grows
    # while being copied still cannot exceed the budget. The allowance is
    # debited by bytes actually written, not by the sizes sampled earlier.
    budget = _RECOVERY_COPY_LIMIT_BYTES
    copied = _bounded_copy(Path(source), copy, budget)
    if copied is None:
        return None
    budget -= copied
    for suffix in ("-wal", "-journal"):
        sidecar = source + suffix
        try:
            # lstat, not lexists: an I/O error must not silently leave a hot
            # journal out of the copy that authorizes recovery.
            os.lstat(sidecar)
        except FileNotFoundError:
            continue
        # Only regular files: a symlinked sidecar would copy its target.
        if os.path.islink(sidecar) or not os.path.isfile(sidecar):
            return None
        written = _bounded_copy(Path(sidecar), Path(str(copy) + suffix), budget)
        if written is None:
            return None
        budget -= written
    # The identity captured before copying must still hold, and it is this
    # verified signature that the caller requires at the live open: if the
    # files were replaced meanwhile, this verdict describes something else.
    if _signature(Path(source)) != signature:
        return None
    # A journal cannot change the page size of the database it belongs to
    # (only a complete, committed VACUUM can, and that leaves no hot
    # journal), and it declares that page size itself: a journal whose
    # declared size differs from the source's came from another database,
    # whatever the recovered copy looks like. Judge the copies before any
    # connection: opening the copy rolls the journal back and deletes it.
    source_page_size = _page_size_of(_main_header(Path(source)))
    journal = Path(str(copy) + "-journal")
    try:
        journal_head = journal.read_bytes()[:28] if journal.exists() else b""
    except OSError:
        return None
    if len(journal_head) >= 28 and journal_head[:8] == _ROLLBACK_JOURNAL_MAGIC:
        if int.from_bytes(journal_head[24:28], "big") != source_page_size:
            return None
        # The extent a finalized journal declares is the extent of the
        # database it belongs to. (An unfinalized journal declares
        # 0xffffffff, SQLite's "records to end of file" sentinel, which says
        # nothing about the extent.)
        declared_pages = int.from_bytes(journal_head[16:20], "big")
        source_pages = Path(source).stat().st_size // (source_page_size or 1)
        if declared_pages not in (0, 0xFFFFFFFF) and declared_pages != source_pages:
            return None
    connection = sqlite3.connect(copy, timeout=0.1)
    try:
        # A recovered copy must be internally consistent: a journal from
        # another database can happen to recover to a cache-shaped schema
        # while declaring a different size. `integrity_check` catches a
        # copy whose declared extent disagrees with its actual content
        # (and any other corruption) before the original is trusted.
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.Error:
            return None
        if not integrity or str(integrity[0]) != "ok":
            return None
        # The recovered copy must itself be our cache (current, or legacy from
        # an interrupted migration): recovering a future or foreign database
        # in the original would modify it.
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        kind = _classify_schema(connection) if version <= CACHE_SCHEMA_VERSION else None
        # The live initializer applies the same pairing: a v2 mark on a
        # legacy/empty table is refused there, so it must not be recovered
        # here (recovery would truncate a refused database).
        owned = (
            kind == "current"
            or (kind == "legacy" and version < CACHE_SCHEMA_VERSION)
            or (kind == "empty" and version < CACHE_SCHEMA_VERSION)
        )
        # Recovering discards whatever the main file holds now, so it is only
        # ours when the main file does not itself identify a foreign database
        # (a future version, a foreign application id or a foreign schema): a
        # stale journal must never authorize replacing one, whatever schema
        # the journal would restore.
        main_version, main_kind = _readonly_identity(source)
        if main_kind is None:
            return None
        # The same pairing the live initializer enforces: a version mark that
        # does not match its schema (a legacy table or an empty file marked
        # v2) is refused there, so it must not be recovered here.
        main_paired = (
            main_kind == "current"
            or (main_kind == "empty" and main_version < CACHE_SCHEMA_VERSION)
            or (main_kind == "legacy" and main_version < CACHE_SCHEMA_VERSION)
        )
        owned = owned and main_version <= CACHE_SCHEMA_VERSION and main_paired
        if owned and kind == "current":
            # Its own size metadata must be valid too, or the live open would
            # reject it after recovering the original. Only a definitive answer
            # counts: an indeterminate read must not become a refusal.
            metadata = _size_metadata_valid(connection)
            if metadata is None:
                # An indeterminate read is not a refusal: the caller must not
                # remember it as one.
                return None
            owned = metadata is True
            if owned:
                # The pending backfill must not overflow either, and a
                # completed v2 cache must have none left: the live open would
                # truncate the original before finding out.
                try:
                    projected = connection.execute(
                        f"SELECT COALESCE(SUM(CASE WHEN events_bytes = 0 THEN length(CAST(events_json AS BLOB)) ELSE events_bytes END), 0) "
                        f"FROM {_TABLE}"
                    ).fetchone()[0]
                except sqlite3.Error:
                    return None
                pending = _pending_backfill_count(connection) if version == CACHE_SCHEMA_VERSION else 0
                if pending is None:
                    return None
                owned = 0 <= int(projected or 0) <= _SQLITE_INT_MAX and pending == 0
        return owned
    finally:
        connection.close()


def _stat_identity(path: str) -> tuple:
    """A file's stat identity, or () when it does not exist.

    An I/O error is not absence: it propagates so the caller refuses.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ()
    return (info.st_dev, info.st_ino, info.st_size, info.st_nlink)


def _present(path: str) -> bool:
    """Whether path exists; an I/O error is not absence and propagates."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _readonly_is_owned(source: str) -> bool:
    """Read-only proof that this is our cache without any side effect.

    Used to decide whether a PERSIST journal is a legitimate part of an owned
    cache. An immutable read creates nothing and sees the main file alone. A
    legacy schema counts too: it is what an interrupted migration leaves.
    """
    try:
        # mode=ro: immutable alone still lets SQLite create a missing database.
        connection = sqlite3.connect(f"file:{quote(source)}?mode=ro&immutable=1", uri=True, timeout=0.1)
    except sqlite3.Error:
        return False
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0]) <= CACHE_SCHEMA_VERSION and _classify_schema(connection) in ("current", "legacy")
    except (sqlite3.Error, ValueError):
        return False
    finally:
        connection.close()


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


def _validated_events(events: object) -> list[dict]:
    """Keep only well-formed events from any parser path.

    The same contract applies whether the events came from the cache, from a
    fresh parse, or from a parse with the cache disabled: malformed entries
    are dropped (their valid neighbours are kept) and token fields enter
    downstream aggregation only with the bounds the cache already enforces.
    """
    if not isinstance(events, list):
        return []
    return [event for event in events if _is_cached_event(event)]


def _is_cached_events(events: object) -> bool:
    """Check that decoded cache data matches the parser's event contract."""
    if not isinstance(events, list) or len(events) > MAX_CACHE_EVENTS_PER_ENTRY:
        return False
    return all(_is_cached_event(event) for event in events)


def _is_cached_event(event: object) -> bool:
    """Check one event against the parser's event contract."""
    if type(event) is not dict or len(event) != len(_EVENT_FIELDS):
        return False
    fields: dict = event
    if any(field not in fields for field in _EVENT_FIELDS):
        return False
    timestamp = fields["timestamp_ms"]
    if timestamp is not None and (
        type(timestamp) is not int or not 0 < timestamp <= MAX_TIMESTAMP_MS
    ):
        return False
    if fields["response_id"] is not None and not isinstance(fields["response_id"], str):
        return False
    if not isinstance(fields["kind"], str):
        return False
    if not _is_usage_fields(fields["total"]) or not _is_usage_fields(fields["delta"]):
        return False
    if fields["total"] is None and fields["delta"] is None:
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
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        # A schema version newer than this code understands belongs to a newer
        # application, whatever its tables look like: never classify it as ours.
        # A negative version is not one this cache ever writes.
        if version > CACHE_SCHEMA_VERSION or version < 0:
            return None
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
        # Internal-only tables (sqlite_stat1 after ANALYZE, sqlite_sequence for
        # AUTOINCREMENT) mean a real application created content here: an
        # empty cache has none, so adopting it as "empty" would rewrite
        # someone else's database.
        internal = connection.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'sqlite_*' AND type = 'table'"
        ).fetchall()
        if internal:
            return None
        if not tables:
            # A database with no schema at all is only plausibly ours when it
            # carries no evidence of having been initialized by anything else:
            # no version, no schema changes, no auto_vacuum setting (a plain
            # VACUUM of an unrelated file leaves all three behind), and a
            # default cache size (a PRAGMA default_cache_size is stored in the
            # header and survives with nothing else).
            if rows or version != 0:
                return None
            try:
                schema_version = int(connection.execute("PRAGMA schema_version").fetchone()[0])
                auto_vacuum = int(connection.execute("PRAGMA auto_vacuum").fetchone()[0])
                cache_size = int(connection.execute("PRAGMA cache_size").fetchone()[0])
                page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            except (sqlite3.Error, ValueError, TypeError):
                return None
            # A nondefault page size is explicit configuration too (a plain
            # sqlite3 file uses the build default).
            if (
                schema_version != 0
                or auto_vacuum != 0
                or cache_size not in (0, _DEFAULT_CACHE_SIZE)
                or page_size != _DEFAULT_PAGE_SIZE
            ):
                return None
            return "empty"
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
        # Indeterminate: the file could not be read, which is different from a
        # definitive "not ours" and must not be remembered as one.
        raise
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
        if isinstance(item, bytes):
            # A BLOB column can hold a path as bytes; the cache compares
            # string paths, so decode exactly as the parser does.
            item = os.fsdecode(item)
        try:
            real_paths.add(os.path.realpath(item))
        except RecursionError:
            # A symlink chain too deep to resolve: its aliases are unknown, so
            # caching must be refused rather than the whole source disabled.
            uncertain = True
            continue
        except ValueError:
            # Embedded NUL: not a filesystem path, so it cannot be aliased.
            continue
        except TypeError:
            # A non-path value (an untyped column can hold an int): it names
            # no file, so it cannot be aliased either, and it must not take
            # the whole source down.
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
    except RecursionError:
        # A symlink chain too deep to resolve: refuse caching, never the source.
        return True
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
        self._open_guard: sqlite3.Connection | None = None
        # Set once initialization starts tightening permissions, so a later
        # refusal can put them back instead of leaving the cache half-secured.
        self._modes_before: tuple[tuple[str, int, tuple[int, int, int]], ...] | None = None
        # The page size, read once before any SQLite handle exists: _unwind
        # needs it to recognise a guard-created wal-index, and it must not
        # open the database afterwards (closing a descriptor would release
        # this process's SQLite locks on it).
        self._page_size_before: int = 0
        # The version found before a migration, so a refusal can put it back.
        self._version_before_migration: int | None = None
        # Held only while setup mutates files; see _acquire_init_lock.
        self._init_lock: int | None = None
        self.path: Path | None = None
        if not path:
            return

        # Bound before the protected block: an early failure (a bad path, a
        # failed connect) must fall back to uncached parsing, and the handler
        # below reads this.
        mode_before = None
        try:
            raw = os.fspath(path)
            expanded = os.path.expanduser(raw)
            if not isinstance(expanded, str):
                expanded = os.fsdecode(expanded)
            # expanduser leaves "~user" unchanged when the user is unknown; a
            # literal relative directory would silently become a bogus cache.
            if expanded.startswith("~"):
                return
            # A "file:..." path is a SQLite URI on builds with USE_URI: SQLite
            # would open a different filename than the one checked and
            # reserved here. Only a plain filesystem path is accepted, and the
            # normalized name is what SQLite sees, so check that ("./file:x"
            # normalizes to "file:x").
            normalized = os.path.normpath(expanded)
            if normalized.startswith("file:") or expanded.startswith("file:"):
                return
            # ":memory:" (or "./:memory:") is not a file: SQLite opens an
            # in-memory database, so no on-disk file is ever classified as
            # ours, yet a mode restore would still chmod a foreign disk file
            # of that name. Only a real filesystem path is accepted.
            if normalized == ":memory:":
                return
            self.path = Path(expanded)
            if self.path.is_symlink():
                self.path = None
                return
            # Before anything can open it: a FIFO or device would block or
            # misbehave on open (a FIFO with no writer hangs os.open forever),
            # so only a regular file or an absent path is ever considered.
            try:
                info = os.lstat(self.path)
            except FileNotFoundError:
                info = None
            except OSError:
                self.path = None
                return
            if info is not None and not stat_module.S_ISREG(info.st_mode):
                self.path = None
                return
            # A nonempty file without an SQLite header is refused by the
            # preflight child (never here: opening a file in this process
            # would release this process's SQLite locks, even on a refusal).
            try:
                reservation = _reserve(reserved_paths)
            except MemoryError:
                # Reserving is part of the optional cache: an allocation
                # failure skips caching for this open instead of failing the
                # source.
                self.path = None
                return
            for candidate in (
                self.path,
                *(Path(str(self.path) + suffix) for suffix in ("-wal", "-shm", "-journal")),
            ):
                if _aliases(candidate, reservation):
                    # The configured cache path (or one of its SQLite sidecars)
                    # names a source rollout: writing there would destroy it.
                    self.path = None
                    return
            try:
                exists = os.lstat(self.path) is not None
            except FileNotFoundError:
                exists = False
            except OSError:
                # An unreadable main path is not an absent one: refuse rather
                # than treat it as permission to create over it.
                self.path = None
                return
            signature_at_preflight: tuple = ()
            shm_at_preflight: tuple | None = None
            if exists and os.path.getsize(self.path) == 0:
                # An empty main file beside any sidecar is ambiguous: the
                # sidecar may hold an unrelated database, and any SQLite open
                # would recover it into the empty file (or delete it). Treat
                # it like a missing main file: only a main file with no
                # sidecars at all is treated as simply missing.
                #
                # An empty main file is also not provably ours when it sits
                # beside an existing empty sidecar: SQLite would initialize
                # that pair, so an unrelated database's zero-byte -journal
                # (or a reader's live -wal) would be adopted and rewritten as
                # this cache.
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = str(self.path) + suffix
                    try:
                        os.lstat(sidecar)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        self.path = None
                        return
                    # Any existing sidecar, even an empty one, means this
                    # file's ownership cannot be shown: SQLite initializes
                    # the pair and would rewrite (or delete) the sidecar,
                    # so an empty main file beside an empty -wal is still
                    # someone else's state, not a fresh cache.
                    self.path = None
                    return
            if not exists:
                if not self._creation_is_safe():
                    return
            if exists:
                try:
                    main_info = os.lstat(self.path)
                except OSError:
                    self.path = None
                    return
                if not stat_module.S_ISREG(main_info.st_mode) or main_info.st_nlink > 1:
                    # A hardlinked main file is shared with another name: writing
                    # through it would modify that file too (and recovery would
                    # rewrite it), so it is never treated as ours.
                    self.path = None
                    return
                signature_at_preflight = _signature(self.path)
                # -shm is excluded from the signature (readers update it), so
                # its identity is bound separately: a -shm that appears or is
                # replaced after the child validated the old state was never
                # checked, and SQLite would overwrite it.
                shm_at_preflight = _stat_identity(str(self.path) + "-shm")
                verdict = self._preflight()
                recovery_verified = False
                if verdict == "recoverable":
                    # Our own interrupted write left a hot journal. SQLite can
                    # only roll it back with a read-write open, so verify with a
                    # private copy first (the original stays untouched). The
                    # signature is the one recovery verified, not a fresh one:
                    # anything that changed since must fail the later check.
                    recovered, signature_at_preflight = self._recover_copy()
                    if recovered is None:
                        self.path = None
                        return
                    verdict = "owned" if recovered else "foreign"
                    recovery_verified = bool(recovered)
                if verdict not in ("owned", "owned-empty"):
                    # Never touch a file that is not this cache's database: no
                    # chmod, no journal change, no checkpoint of someone else's
                    # WAL, and no live open (closing one would checkpoint the WAL
                    # into the main file even if the schema is then rejected).
                    self.path = None
                    return
            # Every directory mkdir would create must also be checked: creating
            # a directory where a reserved source sidecar should be (for example
            # <state>-journal/cache.db) would break access to that source.
            missing = self.path.parent
            depth = 0
            while not missing.exists() and missing != missing.parent:
                if _aliases(missing, reservation):
                    self.path = None
                    return
                # Each missing level costs a recursive mkdir frame: an absurd
                # override must skip caching, not raise RecursionError.
                depth += 1
                if depth > _MAX_MKDIR_DEPTH:
                    self.path = None
                    return
                missing = missing.parent
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # The lock is taken before anything is created, not only before
            # mutating an existing file: a creator that skipped it could record
            # modes for a file another process then initialized, and a later
            # unwind would restore stale modes over that process's work. It is
            # held for the whole setup section and released in the finally.
            self._init_lock = self._acquire_init_lock(self.path)
            if self._init_lock is None and fcntl is not None:
                # Another opener is initializing this cache: parse without it
                # rather than race its permission changes.
                self.path = None
                return
            # Anything that appeared while waiting for the lock invalidates the
            # preflight: it classified the state before the wait, and a cache
            # created (or replaced) in between must be classified afresh, not
            # adopted with its sidecars unchecked. A path that is still absent
            # is unaffected, so a fresh creation proceeds.
            try:
                exists = os.lstat(self.path) is not None
            except FileNotFoundError:
                exists = False
            except OSError:
                # An unreadable main path is not an absent one: refuse rather
                # than treat it as permission to create over it.
                self.path = None
                return
            if exists and not signature_at_preflight:
                # It appeared while we waited: no preflight verdict covers it.
                self.path = None
                return
            if not exists and not self._creation_is_safe():
                # Sidecars can appear during the wait too: re-decide the
                # missing-main case under the lock before creating anything.
                return
            # A commit between preflight and the live open could still turn an
            # accepted database into a future-version one, and a live open would
            # checkpoint it before any pragma could see it. The stat signature
            # touches nothing; if it changed (or a sidecar appeared), preflight's
            # verdict no longer applies and the open is refused (the next call
            # re-probes). -shm is excluded because readers update it.
            # The permission snapshot is taken before the preflight probe as
            # well as before the guard: a read-only SQLite connection can change
            # a zero-length WAL's permissions to match the database, and a later
            # refusal must restore what was there before that.
            if self._modes_before is None:
                self._modes_before = _current_modes(self.path)
                if self._journal_needs_preserving():
                    # An existing journal (a cleared PERSIST one, a hot one) is
                    # never opened in this process: doing so would release this
                    # process's locks on it, and the setup below could delete a
                    # cleared one. Skip caching instead, which loses nothing.
                    self.path = None
                    return
            guard: sqlite3.Connection | None = None
            if exists:
                before = {entry[0]: entry for entry in signature_at_preflight}
                after = {entry[0]: entry for entry in _signature(self.path)}
                # A file present before must be present and identical now, so a
                # replacement is refused. A file absent before may only appear
                # as a transient SQLite artifact: a -shm (readers update it), or
                # an *empty* -wal. A nonempty -wal that was not there before is
                # refused: nothing in this process creates one any more (the
                # probe runs on a private copy), so it came from elsewhere.
                #
                # An empty -wal is only a harmless artifact when the main file
                # carries our schema. Beside a schema-empty database it is the
                # same ambiguous pair the preflight refuses: this process never
                # creates one there, so SQLite would initialize the pair and
                # delete the WAL. The preflight already decided the schema, so
                # no file is opened here.
                empty_main = verdict == "owned-empty"
                allowed_new = {
                    "-wal": lambda value: value[3] == 0 and not empty_main,
                    "-shm": lambda value: True,
                }
                for key, old in before.items():
                    new = after.get(key)
                    old_present = old[1] is not None
                    new_present = new is not None and new[1] is not None
                    if old_present and old != new:
                        self.path = None
                        return
                    if not old_present and new_present:
                        allowed = allowed_new.get(key[len(str(self.path)):])
                        if allowed is None or not allowed(new):
                            self.path = None
                            return
                        # An allowed-new sidecar must still be a plain,
                        # unshared file that names no rollout: SQLite would
                        # overwrite a hardlinked one.
                        try:
                            appeared = os.lstat(key)
                        except OSError:
                            self.path = None
                            return
                        if (
                            not stat_module.S_ISREG(appeared.st_mode)
                            or appeared.st_nlink > 1
                            or _aliases(Path(key), reservation)
                        ):
                            self.path = None
                            return
                # -shm is excluded from the signature (readers update it), but a
                # reservation is still honored: a -shm hardlinked to a rollout
                # would be overwritten by SQLite.
                shm = str(self.path) + "-shm"
                try:
                    shm_info = os.lstat(shm)
                except FileNotFoundError:
                    shm_info = None
                except OSError:
                    self.path = None
                    return
                if shm_info is not None:
                    if (
                        not stat_module.S_ISREG(shm_info.st_mode)
                        # A hardlinked -shm is shared with another name, which
                        # SQLite would overwrite: never ours.
                        or shm_info.st_nlink > 1
                        or _aliases(Path(shm), reservation)
                    ):
                        self.path = None
                        return
                    # Its content is validated by the preflight child: reading
                    # it here would close a descriptor and release this
                    # process's POSIX locks on the database. Its identity must
                    # still be the one the child validated.
                    if _stat_identity(shm) != shm_at_preflight:
                        self.path = None
                        return
                # One read-only connection does double duty: its read makes it a
                # real reader, so the read-write close skips its checkpoint (a
                # concurrent commit cannot be recovered into the main file), and
                # it is the live view used to classify. It is kept for the whole
                # initialization and closed before any later SQLite call, so
                # nothing this process does can invalidate a later comparison.
                # The initialization lock taken above is still held here.
                try:
                    # The modes are captured before the guard connects: a
                    # read-only SQLite connection can itself change a
                    # zero-length WAL's permissions to match the database, and
                    # a later refusal must restore what was there before that.
                    if self._modes_before is None:
                        self._modes_before = _current_modes(self.path)
                        if self._modes_before is None:
                            # An incomplete snapshot cannot be unwound safely
                            # (a later cleanup would delete a sidecar it never
                            # recorded), so refuse before the guard opens.
                            self.path = None
                            return
                    guard = sqlite3.connect(f"file:{quote(str(self.path))}?mode=ro", uri=True, timeout=0.1)
                    # Registered immediately, before anything fallible runs:
                    # an OSError during classification must not leave the
                    # guard (and its mapping) open until garbage collection.
                    self._open_guard = guard
                    guard.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()
                    # Read from the guard itself, never by opening the file: any
                    # open/close in this process would release the POSIX locks
                    # its other connections hold (measured cross-process).
                    # The guard does not change it (measured), and _unwind
                    # needs it to recognise a guard-created wal-index.
                    try:
                        guard_page_size = int(guard.execute("PRAGMA page_size").fetchone()[0])
                    except (sqlite3.Error, ValueError, TypeError):
                        guard_page_size = 0
                    if guard_page_size > 0:
                        self._page_size_before = guard_page_size
                    # The live view includes WAL content: a future version or a
                    # foreign schema committed only into the WAL would otherwise
                    # reach the read-write open below (whose close checkpoints
                    # it into the main file).
                    guard_version = int(guard.execute("PRAGMA user_version").fetchone()[0])
                    guard_kind = _classify_schema(guard)
                    paired = guard_kind == "current" or guard_kind == "empty" or (guard_kind == "legacy" and guard_version < CACHE_SCHEMA_VERSION)
                    if guard_version > CACHE_SCHEMA_VERSION or not paired:
                        guard.close()
                        guard = None
                        # The probe above can chmod an empty WAL and leave a
                        # -shm behind; a refusal restores what it captured.
                        self._unwind(None, self._modes_before)
                        self.path = None
                        return
                except (sqlite3.Error, ValueError) as error:
                    if guard is not None:
                        guard.close()
                    guard = None
                    code = getattr(error, "sqlite_errorcode", None)
                    name = str(getattr(error, "sqlite_errorname", "") or "")
                    needs_recovery = code in (_SQLITE_READONLY_ROLLBACK, _SQLITE_BUSY_RECOVERY) or "ROLLBACK" in name or "RECOVERY" in name
                    if needs_recovery and recovery_verified and (
                        _committed_state(signature_at_preflight) == _committed_state(_signature(self.path))
                    ):
                        # A hot journal of our own was already verified by the
                        # private copy, and only a read-write open can roll it
                        # back: a read-only probe fails however long it waits.
                        # Only the sidecars are compared without ctime: the
                        # probe refreshes a journal's ctime, which would
                        # otherwise reject itself. The main file's ctime is
                        # kept, since SQLite does not change it there.
                        pass
                    else:
                        # Without the guard reader the read-write close would
                        # checkpoint a refused database's WAL into it (and delete
                        # the WAL), so the open is refused instead of continued.
                        # The failed probe may still have chmodded a WAL or left
                        # a -shm: a refusal restores what was captured, exactly
                        # as the ordinary schema-refusal path does.
                        self._unwind(None, self._modes_before)
                        self.path = None
                        return
            try:
                connection = sqlite3.connect(self.path, timeout=0.1)
            except (sqlite3.Error, OSError):
                # Do not leak the guard if the read-write open itself fails
                # (an OSError, not only a SQLite error, can come from connect:
                # a leaked guard keeps the wal-index mapped and the next open
                # can then crash on it).
                if guard is not None:
                    guard.close()
                raise
            self._connection = connection
            self._open_guard = guard
            guard = None  # Owned by self._open_guard now.
            connection.execute("PRAGMA busy_timeout=100")
            # Classify the live handle before chmod or any write: preflight saw a
            # copy, and another process may have changed the file since. The live
            # view includes WAL content that an immutable read would miss.
            kind = _classify_schema(connection)
            if kind is None:
                self._unwind(None, self._modes_before)
                self._disable()
                return
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > CACHE_SCHEMA_VERSION:
                # A future schema is someone else's file: refuse before any chmod.
                self._unwind(None, self._modes_before)
                self._disable()
                return
            if version == CACHE_SCHEMA_VERSION and kind != "current":
                # Version 2 must have the current schema; anything else (an empty
                # or legacy table marked v2) is refused before chmod or a journal
                # mode change.
                self._unwind(None, self._modes_before)
                self._disable()
                return
            # Size metadata is validated before any persistent change: a cache
            # whose own metadata is malformed is refused without being
            # chmodded, migrated or switched to WAL. Only a current schema has
            # the column (a new or legacy database is initialized below).
            if kind == "current" and not _size_metadata_valid(connection):
                self._unwind(None, self._modes_before)
                self._disable()
                return
            # A completed v2 cache has no pending backfill: a non-empty payload
            # still marked zero would be excluded from the byte budget forever.
            # This is also what decides whether the projected-total scan below
            # is needed: it is index-backed, while the projection scans every
            # payload, so on a healthy warm open it must not run.
            pending = _pending_backfill_count(connection) if kind == "current" else 0
            if kind == "current" and pending is None:
                # An indeterminate count cannot prove the cache is healthy.
                self._unwind(None, self._modes_before)
                self._disable()
                return
            if kind == "current" and version == CACHE_SCHEMA_VERSION and pending != 0:
                self._unwind(None, self._modes_before)
                self._disable()
                return
            # The aggregate the migration would produce is validated here too:
            # discovering an overflow inside the migration would happen after
            # the first chmod.
            if kind == "current" and pending and not _projected_total_valid(connection):
                self._unwind(None, self._modes_before)
                self._disable()
                return
            # Migration writes usage payloads, so its targets are made private
            # first: a later refusal must not leave them committed into a
            # world-readable WAL. This only tightens permissions (no schema
            # change), and the privacy pass runs again after every check.
            # The modes are remembered so a later refusal can put them back.
            if self._modes_before is None:
                self._modes_before = _current_modes(self.path)
            if not self._secure_files():
                self._unwind(None, self._modes_before)
                self._disable()
                return
            # Connection-local, and set before the migration: a migration leaves
            # its final step pending (see _commit_migration), and SQLite refuses
            # to change the synchronous level inside a transaction. A reopened
            # cache reverts to FULL without this.
            connection.execute("PRAGMA synchronous = NORMAL")
            # The guard stays held through the migration: it is what keeps a
            # concurrent commit from being checkpointed into the main file
            # while this connection is still writing. It is released once the
            # cache is fully initialized (or refused).
            if version < CACHE_SCHEMA_VERSION:
                self._version_before_migration = version
            if version < CACHE_SCHEMA_VERSION and not self._initialize_schema(connection):
                self._unwind(None, self._modes_before)
                self._disable()
                return
            if _classify_schema(connection) != "current":
                self._unwind(None, self._modes_before)
                self._disable()
                return
            # Everything is verified: only now change permissions again (the
            # migration may have created a WAL).
            if not self._secure_files():
                self._unwind(None, self._modes_before)
                self._disable()
                return
            mode_before = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode_before != "wal":
                try:
                    connection.execute("PRAGMA journal_mode = WAL")
                except sqlite3.Error:
                    # A half-completed WAL setup can leave the main header marked
                    # WAL and a partial -shm behind: undo the mark so the cache
                    # is not permanently unreachable.
                    try:
                        connection.execute("PRAGMA journal_mode = DELETE")
                    except sqlite3.Error:
                        pass
                    self._unwind(mode_before, self._modes_before)
                    self._disable()
                    return
            try:
                # Counts are read only now, after the journal-mode setup, and
                # the data version is read first: a commit in between then only
                # makes the counts newer than the version, never stale-but-
                # current. The first real WAL access can fail after the mode
                # switch succeeded, so it uses reads that raise (the normal
                # helpers swallow errors, which would hide exactly that).
                self._data_version_seen = int(connection.execute("PRAGMA data_version").fetchone()[0])
                counts = self._counts_strict()
            except (sqlite3.Error, MemoryError):
                # A cache-only failure (a query error, or an allocation the
                # cache needed) unwinds like a refusal: modes restored, cache
                # disabled, source unaffected.
                self._unwind(mode_before, self._modes_before)
                self._disable()
                return
            if counts is None:
                self._unwind(mode_before, self._modes_before)
                self._disable()
                return
            self._entry_count, self._event_bytes = counts
            # The WAL now exists: its permissions are tightened here, after every
            # check has passed, so a failure cannot leave a half-secured cache.
            # A partial failure here only leaves some files at their previous
            # mode; nothing is written to the database.
            if not self._secure_files():
                self._unwind(mode_before, self._modes_before)
                self._disable()
                return
            if not self._prune_if_needed():
                self._unwind(mode_before, self._modes_before)
                self._disable()
                return
            # Everything fallible is done: only now may the guard reader be
            # closed. Released earlier, a later refusal's close would checkpoint
            # and delete a pre-existing WAL (and change the main file).
            self._release_guard()
            self._version_before_migration = None
        except (OSError, sqlite3.Error, ValueError, NotImplementedError, MemoryError):
            # MemoryError included: a cache-only allocation failure must still
            # restore modes and disable the cache, never escape and fail the
            # source.
            self._unwind(mode_before, self._modes_before)
            self._disable()
        finally:
            # Setup is complete (or abandoned): normal cache use is not
            # serialized, only the mutating part was.
            self._release_init_lock(self._init_lock)
            self._init_lock = None

    def _has_pending_wal(self) -> bool:
        if self.path is None:
            return False
        try:
            return Path(str(self.path) + "-wal").stat().st_size > 0
        except OSError:
            return False

    def _memo_negative(self, signature: tuple) -> bool:
        """Whether this exact file state was already proven unrecoverable."""
        return _RECOVERY_MEMO.get(signature) is False

    def _remember_negative(self, signature: tuple) -> None:
        _RECOVERY_MEMO[signature] = False

    def _preflight(self) -> str:
        """Decide ownership from the committed state without touching the original.

        Always runs in a child process: opening any file descriptor for a
        database or sidecar that another connection in this process has locked
        releases this process's POSIX locks on it, which can lose committed
        writes. The child materializes the schema-referenced pages (from the
        main file and from checksum-validated committed WAL frames) and
        classifies them.

        Returns "owned", "foreign" or "future" (a schema version this code does
        not understand, which must be refused without a live open).
        """
        if self.path is None:
            return "foreign"
        try:
            # A definitive negative hot-journal verdict for exactly this file
            # state is checked here, in the parent, before spawning the probe:
            # the probe's live read-only open can refresh the journal's ctime,
            # which would otherwise defeat the memo on every attempt.
            if os.path.lexists(str(self.path) + "-journal") and self._memo_negative(_signature(self.path)):
                return "recoverable"
        except OSError:
            pass
        return self._classify_in_child()

    def _run_child(self, bootstrap: str, argument: str) -> int | None:
        """Run a preflight-style child; None when no exit code was produced.

        A spawn failure, a timeout or a signal is not a verdict: the caller
        must not memoize it as one.
        """
        try:
            completed = subprocess.run(
                [sys.executable, "-c", bootstrap, str(Path(__file__).resolve().parent.parent), str(self.path), argument],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if completed.returncode < 0:
            return None
        return completed.returncode

    def _recover_copy(self) -> tuple[bool | None, tuple]:
        """Whether a private copy of this database recovers to our schema.

        Only used for this application's own cache when a hot journal blocks a
        read-only open. The copy and every inspection run in a child process:
        opening the original's files here would release this process's POSIX
        locks even when the database is then refused. None means the check was
        impossible. Returns the verdict and the signature that was actually
        verified, so the caller can require that exact state at the live open.
        """
        if self.path is None:
            return None, ()
        try:
            signature = _signature(self.path)
            total_size = os.path.getsize(self.path) + sum(
                os.lstat(str(self.path) + suffix).st_size
                for suffix in ("-wal", "-journal")
                if _present(str(self.path) + suffix)
            )
        except OSError:
            return None, ()
        # The whole copy is bounded, not just the main file: a hot journal can
        # be as large as the database itself.
        if total_size > _RECOVERY_COPY_LIMIT_BYTES:
            # Implausibly large for this small cache: refuse instead of copying
            # it again on every open.
            self._remember_negative(signature)
            return None, ()
        # A definitive refusal for this exact file state is remembered: without
        # it, every open would copy the same large journal again.
        if self._memo_negative(signature):
            return None, ()
        exit_code = self._run_child(_RECOVER_BOOTSTRAP, repr(signature))
        if exit_code is None or exit_code == _CHILD_INDETERMINATE_EXIT:
            # Indeterminate: no verdict, so nothing is remembered and an
            # unchanged retry can succeed.
            return None, ()
        if exit_code == 0:
            return True, signature
        self._remember_negative(signature)
        return False, signature

    def _classify_in_child(self) -> str:
        if self.path is None:
            return "foreign"
        try:
            stat = os.stat(self.path)
            sidecars = []
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    sidecar_stat = os.lstat(str(self.path) + suffix)
                except FileNotFoundError:
                    sidecars.append((suffix, None, None, None))
                # Any other stat error propagates (caught below): it is not
                # absence, and treating it as one would skip validation.
                else:
                    # A symlink (or anything else that is not a regular file) is
                    # never trusted, even when a memoized verdict exists: the
                    # memo key uses these identity fields, so the type check has
                    # to happen before the lookup, not only inside the child.
                    if not stat_module.S_ISREG(sidecar_stat.st_mode):
                        return "foreign"
                    # ctime is included: it is the only identity a replacement
                    # cannot restore, and the memo must not outlive one. It is
                    # safe here because the preflight itself no longer opens the
                    # database (the read-only guard is created after the key).
                    sidecars.append((suffix, sidecar_stat.st_size, sidecar_stat.st_mtime_ns, sidecar_stat.st_ino, sidecar_stat.st_ctime_ns))
            # Sidecar state is part of the memo key: a WAL that grows or is
            # replaced changes what the committed state contains, and a journal
            # appearing means a recovery may be pending.
            memo_key = (
                str(self.path),
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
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
        if completed.returncode == _CHILD_RECOVERY_EXIT:
            # A hot journal: recoverable by a read-write open, so this is not
            # memoized as a final verdict.
            return "recoverable"
        if completed.returncode == _CHILD_INDETERMINATE_EXIT:
            # The child could not decide (an I/O error, a lock): refusing now is
            # right, but remembering it would make the failure permanent.
            return "foreign"
        if completed.returncode == _CHILD_INIT_EXIT:
            # Ours, but empty: an open would initialize it in place. Any
            # existing sidecar may belong to an unrelated empty database, so
            # only a sidecar-free file is adopted. This never opens the
            # database in the parent (closing a descriptor would release this
            # process's SQLite locks on it). The distinct verdict is memoized
            # too, so a later call still knows a newly appeared sidecar must
            # not be accepted.
            if _any_sidecar_exists(str(self.path)):
                return "foreign"
            _PREFLIGHT_MEMO[memo_key] = "owned-empty"
            return "owned-empty"
        if completed.returncode < 0:
            # Killed by a signal: no decision was made.
            return "foreign"
        verdict = "owned" if completed.returncode == 0 else "foreign"
        if len(_PREFLIGHT_MEMO) > 4096:
            _PREFLIGHT_MEMO.clear()
        _PREFLIGHT_MEMO[memo_key] = verdict
        return verdict

    def _secure_files(self) -> bool:
        """Make the cache and its sidecars private; False if that is impossible."""
        if self.path is None:
            return False
        # Everything is checked before anything is changed: a failure on a later
        # file must not leave earlier permissions already tightened on a cache
        # that initialization then refuses.
        pending = []
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(self.path) + suffix)
            try:
                # lstat, not lexists: lexists reports an I/O error as absence,
                # which would let a world-readable WAL be skipped silently.
                info = os.lstat(candidate)
            except FileNotFoundError:
                continue
            except OSError:
                return False
            try:
                if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
                    # A symlinked sidecar would chmod an unrelated target.
                    return False
                mode = stat_module.S_IMODE(info.st_mode)
                if mode != 0o600:
                    pending.append((candidate, mode))
            except OSError:
                return False
        changed = []
        for candidate, original_mode in pending:
            try:
                # Only when needed: a chmod changes ctime, which is part of the
                # identity a concurrent opener compares against.
                os.chmod(candidate, 0o600, follow_symlinks=False)
                changed.append((candidate, original_mode))
            except (OSError, NotImplementedError):
                # All or nothing: restore each file's own original mode, so a
                # refused cache is left exactly as it was found (never more
                # permissive than before). NotImplementedError is a platform
                # without no-follow chmod support: the cache is skipped rather
                # than the whole source disabled, and the no-follow requirement
                # is never weakened.
                for done, mode in changed:
                    try:
                        os.chmod(done, mode, follow_symlinks=False)
                    except (OSError, NotImplementedError):
                        pass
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
            if version >= CACHE_SCHEMA_VERSION:
                # Nothing left for this open to migrate: do not let a later
                # refusal reset a version this instance did not set.
                self._version_before_migration = None
                connection.rollback()
                return version == CACHE_SCHEMA_VERSION
            kind = _classify_schema(connection)
            if kind is None:
                connection.rollback()
                return False
            if kind == "legacy":
                connection.execute(
                    f"ALTER TABLE {_TABLE} ADD COLUMN events_bytes INTEGER NOT NULL DEFAULT 0"
                )
                # The rows are backfilled by the bounded, resumable batch loop
                # below, each batch validated before it commits: a single
                # whole-table UPDATE here would block a worker for minutes and
                # leave a database too large to recover if interrupted.
                connection.commit()
                kind = "current"
            if kind == "current":
                # Existing size metadata must be valid before anything is
                # changed: a malformed value would otherwise be discovered only
                # after a migration had already altered the database.
                if not _size_metadata_valid(connection):
                    connection.rollback()
                    return False
                # Repair rows the migration has not sized yet, in bounded batches
                # keyed by rowid (a legacy cache may hold NULL paths), each checked
                # for progress so a stuck batch cannot loop forever.
                while True:
                    # Re-validate under the write lock before each batch: a
                    # concurrent writer may have upgraded or replaced this
                    # database since the last commit. The initial BEGIN may
                    # still be open when no repair was needed yet.
                    if connection.in_transaction:
                        connection.rollback()
                    connection.execute("BEGIN IMMEDIATE")
                    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                    if version > CACHE_SCHEMA_VERSION or _classify_schema(connection) is None:
                        connection.rollback()
                        return False
                    # The complete projection is validated once before the first
                    # repair: a later batch could otherwise commit repairs to a
                    # database that is refused anyway for an overflowing total.
                    try:
                        projected = connection.execute(
                            f"SELECT COALESCE(SUM(CASE WHEN events_bytes = 0 THEN length(CAST(events_json AS BLOB)) ELSE events_bytes END), 0) "
                            f"FROM {_TABLE}"
                        ).fetchone()[0]
                    except sqlite3.Error:
                        connection.rollback()
                        return False
                    if not 0 <= int(projected or 0) <= _SQLITE_INT_MAX:
                        connection.rollback()
                        return False
                    # Bounded by bytes as well as rows: a batch's rollback
                    # footprint must stay inside the recovery-copy limit, or an
                    # interrupted migration could not be recovered.
                    batch = connection.execute(
                        f"SELECT rowid, length(CAST(events_json AS BLOB)) FROM {_TABLE} "
                        f"WHERE events_bytes = 0 AND length(CAST(events_json AS BLOB)) > 0 "
                        f"ORDER BY rowid LIMIT 128"
                    ).fetchall()
                    batch = _fit_batch(batch, _RECOVERY_COPY_LIMIT_BYTES // 3)
                    if not batch:
                        connection.rollback()
                        break
                    updated_before = connection.total_changes
                    connection.executemany(
                        f"UPDATE {_TABLE} SET events_bytes = ? WHERE rowid = ?",
                        [(int(size or 0), rowid) for rowid, size in batch],
                    )
                    # The repaired rows could push the aggregate over the
                    # integer limit: that is checked before the batch commits,
                    # so an invalid total is never durable.
                    if _size_metadata_valid(connection) is not True:
                        connection.rollback()
                        return False
                    connection.commit()
                    if connection.total_changes == updated_before:
                        return False
                connection.execute("BEGIN IMMEDIATE")
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version == CACHE_SCHEMA_VERSION:
                    # Fully repaired by an earlier, interrupted run.
                    connection.rollback()
                    return True
                # Inside the write lock, re-check that this is still exactly the
                # database we were migrating: a concurrent writer may have
                # upgraded it to a newer version or replaced its schema.
                if version > CACHE_SCHEMA_VERSION or _classify_schema(connection) is None:
                    connection.rollback()
                    return False
                # The repairs above could have pushed the aggregate over the
                # integer limit even though it was valid before them, so the
                # projection is checked before the version is advanced.
                if _size_metadata_valid(connection) is not True:
                    connection.rollback()
                    return False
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
        except (sqlite3.Error, MemoryError):
            try:
                connection.rollback()
            except (sqlite3.Error, MemoryError):
                pass
            return False
        return True

    def _restore_version_if_migrated(self, connection: sqlite3.Connection) -> None:
        """Put the pre-migration version back after a refusal.

        The migration itself is committed (an interrupted one must stay
        resumable), but a refused open must not leave the database marked as
        fully migrated: the previous version mark is what the next open
        expects to find, and the migration is idempotent.

        The caller rolls back first: a pending failed prune must never be
        committed by the version restore.
        """
        version = self._version_before_migration
        if version is None or version >= CACHE_SCHEMA_VERSION:
            return
        try:
            if connection.in_transaction:
                connection.rollback()
            # BEGIN IMMEDIATE then read-then-write in the same transaction: a
            # concurrent migration committing between a bare SELECT and the
            # UPDATE would otherwise have its version overwritten. The write
            # lock also means only a state this connection can see is changed.
            connection.execute("BEGIN IMMEDIATE")
            if int(connection.execute("PRAGMA user_version").fetchone()[0]) != CACHE_SCHEMA_VERSION:
                connection.rollback()
                return
            if _classify_schema(connection) != "current":
                # Someone else changed the schema (application_id, tables)
                # since the migration: this is no longer the half-migrated
                # state this opener left, so its version is not ours to reset.
                connection.rollback()
                return
            connection.execute(f"PRAGMA user_version = {version}")
            connection.commit()
        except (sqlite3.Error, MemoryError):
            try:
                connection.rollback()
            except (sqlite3.Error, MemoryError):
                pass

    def __enter__(self) -> CodexRolloutCache:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _release_guard(self) -> None:
        """Close the reader that suppressed checkpoint-on-close, once ownership is settled."""
        guard = self._open_guard
        self._open_guard = None
        if guard is not None:
            try:
                guard.close()
            except sqlite3.Error:
                pass

    def _journal_needs_preserving(self) -> bool:
        """Whether a journal exists that this open could delete unpreserved.

        Deliberately never opens the journal: opening and closing any descriptor
        releases this process's POSIX locks on that inode, even if the database
        is refused afterwards. So nothing is snapshotted or judged in the
        parent: any existing journal (a cleared one can be deleted by a
        journal-mode switch or a guard close) makes the open skip caching,
        which is always safe. A hot journal is not lost that way either:
        SQLite recovers it on the next real open.
        """
        assert self.path is not None
        try:
            os.lstat(str(self.path) + "-journal")
        except FileNotFoundError:
            return False
        except OSError:
            # Unreadable is not absent: do not touch a file we cannot see.
            return True
        return True

    def _unwind(self, mode_before, modes_before) -> None:
        """Undo what this initialization changed after ownership was settled.

        A refusal must not leave the cache tightened or switched to WAL, but
        it must also not undo anyone else's work: a file is restored only if
        it is still the same file (device and inode) whose mode was recorded,
        and its mode is only put back when it is still the tightened 0600 this
        attempt set. Best effort: a failure is swallowed, never applied as a
        mode the file did not have.
        """
        connection = self._connection
        if connection is not None and mode_before is not None and mode_before != "wal":
            try:
                # A failed prune can leave a transaction open; the journal mode
                # cannot change inside one, so roll back first (it is this
                # attempt's own uncommitted work, never another instance's).
                # This must happen BEFORE the version restore: committing there
                # would durably keep a prune whose own commit failed.
                if connection.in_transaction:
                    connection.rollback()
                connection.execute("PRAGMA journal_mode = DELETE")
            except (sqlite3.Error, MemoryError):
                # Best effort: an allocation failure during the rollback or
                # the mode change must not escape the unwind and fail the
                # source (the restore below is attempted regardless).
                pass
        if connection is not None:
            self._restore_version_if_migrated(connection)
        # Every SQLite handle is closed before any file is touched: truncating
        # a -shm SQLite still has mapped raises SIGBUS (the mapping outlives
        # the file size), so the handles go first, and this is the last SQLite
        # work in the unwind.
        self._disable()
        if not modes_before or self.path is None:
            return
        for suffix, mode, identity in modes_before:
            path = str(self.path) + suffix
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if (info.st_dev, info.st_ino) != identity[:2]:
                # Replaced by another instance: its state is not ours to undo.
                continue
            if suffix == "-shm" and identity[2] != info.st_size:
                # NEVER truncate or extend a wal-index to restore its size:
                # another SQLite reader may have it mapped, and its next access
                # past the new end dies with SIGBUS (measured). A pre-existing
                # file is left at the size SQLite itself gave it; its mode is
                # still restored below.
                without_size = True
            else:
                without_size = False
            current = stat_module.S_IMODE(info.st_mode)
            if current == mode:
                continue
            if without_size or current == 0o600 or suffix:
                # Either still the tightened 0600 this attempt set, or a
                # sidecar the guard probe widened/recreated: restore it.
                try:
                    os.chmod(path, mode, follow_symlinks=False)
                except (OSError, NotImplementedError):
                    # A platform without no-follow chmod support: best effort,
                    # never a mode the file did not have.
                    pass
        # A guard probe can also create sidecars that did not exist before, but
        # they are NOT removed here: another process may be using them right
        # now (the directory flock does not exclude independent SQLite
        # connections), and unlinking a live WAL/-shm pair splits SQLite's
        # locking domain so two connections both commit and one commit is lost
        # (reproduced by a reviewer). SQLite itself removes its sidecars on the
        # last clean close, so leftovers are left to SQLite.
        return

    def _creation_is_safe(self) -> bool:
        """Whether creating the cache beside no main file is safe.

        Pre-existing sidecars next to a missing main file belong to something
        else: opening SQLite here would overwrite or delete them (a -wal is
        recovered into the new database, -journal and -shm are removed). Sets
        path to None when it is not safe.
        """
        assert self.path is not None
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                # lstat, not lexists: a stat error is not absence.
                os.lstat(str(self.path) + suffix)
            except FileNotFoundError:
                continue
            except OSError:
                self.path = None
                return False
            self.path = None
            return False
        return True

    def _acquire_init_lock(self, path: Path) -> int | None:
        """A short, bounded exclusive lock serializing cache initialization.

        Two processes can tighten and unwind the same files at once, and a
        stale restore could then reopen permissions a successful opener had
        just secured. Modes and identity cannot tell shared success apart, so
        the setup section runs under this lock instead. It is taken after the
        read-only preflight and released before any normal cache use, so warm
        readers stay concurrent. Contention is not an error: the caller skips
        caching for this open (the rollout is simply parsed).

        The lock is taken on the containing directory, not a lock file: no
        artifact is created beside the cache, so a refused open leaves the
        directory exactly as it was.
        """
        if fcntl is None:
            return None
        try:
            descriptor = os.open(
                path.parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
            )
        except OSError:
            return None
        try:
            deadline = time.monotonic() + _INIT_LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = descriptor
                    descriptor = -1
                    return acquired
                except OSError:
                    if time.monotonic() >= deadline:
                        return None
                    time.sleep(0.01)
        finally:
            # Any exit that did not hand the descriptor to the caller (timeout,
            # an interrupted sleep, any other exception) closes it here.
            if descriptor >= 0:
                os.close(descriptor)

    @staticmethod
    def _release_init_lock(descriptor: int | None) -> None:
        if descriptor is None:
            return
        try:
            # Closing the descriptor releases the flock anyway, so the explicit
            # unlock is best-effort: an interruption there must not leak it.
            try:
                if fcntl is not None:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass

    def _release_memory(self) -> None:
        """Drop the connection and its page cache to make room for a parse.

        Used only when the cache itself hit MemoryError: closing the connection
        frees the pages SQLite holds, so the direct parse has room to run. The
        guard is deliberately kept: while it is open SQLite skips the
        checkpoint-on-close, so closing here cannot change the database files.
        Caching stays available for later calls.
        """
        connection = self._connection
        self._connection = None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    def _disable(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
        # The guard closes last: while it is open SQLite skips the
        # checkpoint-on-close for the connection above.
        self._release_guard()

    def _counts(self) -> tuple[int, int] | None:
        """Authoritative entry and byte counts, or None if a row is malformed."""
        try:
            return self._counts_strict()
        except sqlite3.Error:
            return None

    def _counts_strict(self) -> tuple[int, int] | None:
        """Like _counts, but a SQLite error raises instead of reading as None."""
        connection = self._connection
        if connection is None:
            return None
        row = connection.execute(
            f"SELECT COUNT(*), COALESCE(SUM(events_bytes), 0), "
            f"COALESCE(SUM(typeof(events_bytes) != 'integer' OR events_bytes < 0), 0) "
            f"FROM {_TABLE}"
        ).fetchone()
        if int(row[2] or 0):
            return None
        return int(row[0]), int(row[1] or 0)

    def _delete(self, path: str, *, only_if_changed_since: tuple | None = None) -> None:
        connection = self._connection
        if connection is None:
            return
        # Clamp to SQLite's signed 64-bit range: a filesystem id can be larger
        # (an unsigned inode), and binding it raw raises OverflowError, which
        # would disable the cache. The clamp only makes the condition more
        # conservative (a clamped id never equals a different real one).
        _SIGNED_MAX = (1 << 63) - 1
        _SIGNED_MIN = -(1 << 63)

        def _bindable(value):
            return max(_SIGNED_MIN, min(_SIGNED_MAX, int(value)))

        try:
            if only_if_changed_since is None:
                row = connection.execute(
                    f"SELECT events_bytes FROM {_TABLE} WHERE path = ?", (path,)
                ).fetchone()
            else:
                # Conditional delete: another instance may have committed a
                # newer parse of this path while ours was running, and that
                # newer entry must survive an older parse's cleanup. Only the
                # row still describing the state we read is ours to drop.
                row = connection.execute(
                    f"""SELECT events_bytes FROM {_TABLE}
                        WHERE path = ?
                          AND (device, inode, size, mtime_ns, ctime_ns) = (?, ?, ?, ?, ?)""",
                    (path, *(_bindable(part) for part in only_if_changed_since)),
                ).fetchone()
            if row is None:
                return
            byte_count = _row_bytes(row[0])
            if byte_count is None:
                self._disable()
                return
            if only_if_changed_since is None:
                connection.execute(f"DELETE FROM {_TABLE} WHERE path = ?", (path,))
            else:
                # The DELETE repeats the same condition: a newer commit between
                # the SELECT above and this statement must not be deleted.
                connection.execute(
                    f"""DELETE FROM {_TABLE}
                        WHERE path = ?
                          AND (device, inode, size, mtime_ns, ctime_ns) = (?, ?, ?, ?, ?)""",
                    (path, *(_bindable(part) for part in only_if_changed_since)),
                )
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

    def _sync_counts(self, data_version: int | None) -> bool:
        """Re-read authoritative counts only when another connection wrote.

        PRAGMA data_version changes when a different connection commits, not for
        this connection's own writes (which are tracked incrementally), so a
        cold fill no longer aggregates the whole table on every admission.
        Returns False when the counts could not be established.
        """
        if data_version is None:
            return True
        if data_version == self._data_version_seen:
            return True
        counts = self._counts()
        if counts is None:
            return False
        self._entry_count, self._event_bytes = counts
        self._data_version_seen = data_version
        return True

    def _prune_if_needed(self, *, force: bool = False) -> bool:
        """Prune to the caps; False means the connection was disabled."""
        connection = self._connection
        if connection is None:
            return False
        if not force and self._entry_count <= MAX_CACHE_ENTRIES and self._event_bytes <= MAX_CACHE_BYTES:
            # Nothing to prune, but this is still a successful prune: pending
            # writes are committed exactly as before.
            self._maybe_commit(force=force)
            return self._connection is not None
        # Another instance's committed writes are visible through data_version.
        version_before = self._data_version()
        if version_before is None:
            # Without it the counters cannot be proven fresh, so a forced prune
            # must not commit against them (the caller keeps the connection and
            # falls back to a plain commit of its own tracked writes).
            return False
        if not self._sync_counts(version_before):
            # A failed recount is a failed prune, not a disabled connection:
            # the caller unwinds the journal mode and permissions.
            return False
        if self._connection is None:
            return False
        if self._entry_count <= MAX_CACHE_ENTRIES and self._event_bytes <= MAX_CACHE_BYTES:
            self._maybe_commit(force=force)
            return True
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
                        # Leave the connection usable: the caller unwinds
                        # the journal mode and permissions it changed.
                        return False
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
            # Same: no _disable here, so the caller can still restore state.
            return False
        return self._connection is not None

    def _store(
        self,
        path: str,
        signature: tuple[int, int, int, int, int],
        events_json: str,
        parse_started_ns: int | None = None,
    ) -> None:
        connection = self._connection
        if connection is None:
            return
        # A row committed after this parse began was read from a newer file
        # state, so it must not be replaced by this (older) result even though
        # this store runs later in wall-clock time.
        cutoff_ns = time.time_ns() if parse_started_ns is None else parse_started_ns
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
            written = connection.execute(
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
                WHERE {_TABLE}.parsed_at_ns <= ?
                   OR (
                       {_TABLE}.device = excluded.device
                       AND {_TABLE}.inode = excluded.inode
                       AND {_TABLE}.size = excluded.size
                       AND {_TABLE}.mtime_ns = excluded.mtime_ns
                       AND {_TABLE}.ctime_ns = excluded.ctime_ns
                   )
                """,
                (path, *signature, events_json, len(events_json), time.time_ns(), cutoff_ns),
            )
            if written.rowcount == 0:
                # A newer entry for this path survived: the conditional
                # update matched nothing, so the counters must not change.
                return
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
            return _validated_events(parser(path))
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
        connection = self._connection
        if connection is None:
            # No cache to consult: always parse. A failed stat is not proof of
            # absence (a transient EIO would otherwise silently drop the
            # record), and _parse_safely already turns a real missing file
            # into an empty result.
            return self._parse_safely(source_path, parser)

        try:
            # Only an active cache needs the key, and abspath can raise on a
            # filesystem error (a removed working directory): that must cost
            # this one record, not the whole uncached source.
            cache_key = hashlib.sha256(
                os.fsencode(os.path.abspath(source_path) + "\0" + _timezone_fingerprint())
            ).hexdigest()
        except (OSError, ValueError, MemoryError):
            return self._parse_safely(source_path, parser)

        try:
            signature = _file_signature(source_path)
        except (OSError, ValueError):
            # A signature error is not file absence: the file may be perfectly
            # readable (a transient EIO on one stat, a name the cache cannot
            # encode). Dropping the entry and returning nothing would silently
            # undercount usage, so drop the entry and parse directly.
            self._delete(cache_key)
            return self._parse_safely(source_path, parser)

        try:
            # The payload is only transferred when its declared size fits the
            # entry limit AND matches the payload's real length: events_bytes
            # is a stored integer, so both tests are decided by SQLite without
            # reading the payload, and a corrupt row (an undersized
            # declaration, a huge blob) costs nothing in this process.
            cached = connection.execute(
                f"""
                SELECT device, inode, size, mtime_ns, ctime_ns,
                       CASE WHEN events_bytes = length(CAST(events_json AS BLOB))
                                 AND events_bytes <= ?
                            THEN events_json ELSE NULL END,
                       parsed_at_ns, events_bytes
                FROM {_TABLE} WHERE path = ?
                """,
                (MAX_EVENT_CACHE_BYTES, cache_key),
            ).fetchone()
        except sqlite3.Error:
            self._disable()
            return self._parse_safely(source_path, parser)
        except MemoryError:
            # A cache-only allocation failure must not disable the source: the
            # rollout is still parsed directly. The connection and its page
            # cache are released first, or the direct parse can fail under the
            # same memory pressure the cache just hit (closing touches no
            # file: the guard handles that).
            self._release_memory()
            return self._parse_safely(source_path, parser)
        if cached is not None and (type(cached[7]) is not int or cached[5] is None):
            # Malformed metadata or a payload whose real size disagrees with
            # its declaration: delete and reparse instead of trusting it.
            self._delete(cache_key)
            cached = None
        elif cached is not None and cached[7] > MAX_EVENT_CACHE_BYTES:
            # Oversized: delete it and reparse rather than decode a bad row.
            self._delete(cache_key)
            cached = None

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
                try:
                    oversized = not isinstance(payload, str) or (
                        len(payload.encode("utf-8", "surrogatepass")) > MAX_EVENT_CACHE_BYTES
                    )
                except MemoryError:
                    # Encoding a huge payload can itself fail: a cache-only
                    # cost, so drop the row and parse directly.
                    oversized = True
                if oversized:
                    # A tampered or corrupt row must not be decoded past the cap.
                    self._delete(cache_key)
                else:
                    try:
                        events = json.loads(payload)
                    except (TypeError, ValueError, RecursionError):
                        self._delete(cache_key)
                    except MemoryError:
                        # A cache-only allocation failure: keep the row out of
                        # the way and continue to the direct parse instead of
                        # failing the whole source. The connection and its
                        # page cache are released first: under the same
                        # pressure the parse below would otherwise fail too.
                        self._delete(cache_key)
                        self._release_memory()
                    else:
                        try:
                            valid = _is_cached_events(events)
                        except MemoryError:
                            # Validating is cache-only work too: drop the row
                            # and fall through to the direct parse.
                            valid = False
                        if valid:
                            return events
                        # A rejected decode must not stay referenced during the
                        # reparse below: under memory pressure it would make
                        # the direct parse fail too.
                        events = None
                        self._delete(cache_key)

        # The cached payload (if any) is no longer needed: drop the reference
        # before parsing, or a memory-pressured reparse would fail holding it.
        payload = None
        cached = None

        # A parse can be long (minutes for giant rollouts) and the worker can be
        # killed mid-parse, so make completed work durable before starting it.
        # Prune first: it recounts every row (including a concurrent instance's),
        # evicts back under the caps, and commits the pending writes with them.
        # On failure the batch must not be committed anyway: that would make
        # the over-cap writes durable. The parse still happens, just uncached.
        if self._prune_if_needed(force=True):
            self._commit_pending()
        # Recorded before the parse: a row committed afterwards, while this
        # parse runs, was read from a newer file state and must win.
        parse_started_ns = time.time_ns()
        try:
            events = parser(source_path)
        except OSError:
            # A failed parse must not delete a newer entry another instance
            # committed while we were parsing.
            self._delete(cache_key, only_if_changed_since=signature)
            return []
        try:
            valid = _is_cached_events(events)
        except MemoryError:
            # Validating is part of the optional cache: on an allocation
            # failure keep the parsed events and cache nothing.
            return _validated_events(events)
        if not valid:
            # Malformed entries never reach aggregation, but the valid
            # neighbours are still worth caching: store exactly what we
            # return, so a later warm read sees the same filtered events.
            events = _validated_events(events)
            if not events:
                self._delete(cache_key, only_if_changed_since=signature)
                return events
        try:
            current_signature = _file_signature(source_path)
        except (OSError, ValueError):
            # A stat failure here is not proof the entry is stale: only drop
            # it if it is still the one we read.
            self._delete(cache_key, only_if_changed_since=signature)
            return events
        if current_signature != signature:
            # The file changed while we parsed it. Drop our own now-stale
            # entry only if it is still the one we read: a newer parse may
            # have committed a better entry meanwhile.
            self._delete(cache_key, only_if_changed_since=signature)
            return events

        try:
            events_json = json.dumps(events, separators=(",", ":"), ensure_ascii=True)
        except (TypeError, ValueError):
            self._delete(cache_key, only_if_changed_since=signature)
            return events
        except MemoryError:
            # Serializing a huge valid result is a cache-only cost: return the
            # parsed events rather than failing the source.
            self._delete(cache_key, only_if_changed_since=signature)
            return events
        if len(events_json) > MAX_EVENT_CACHE_BYTES:
            self._delete(cache_key, only_if_changed_since=signature)
            return events
        try:
            self._store(cache_key, signature, events_json, parse_started_ns)
        except MemoryError:
            # Storing is best-effort: a failed allocation there must not
            # discard an already parsed result.
            self._delete(cache_key, only_if_changed_since=signature)
        return events

    def close(self) -> None:
        connection = self._connection
        if connection is None:
            return
        try:
            # Commit only when the prune succeeded (or there was nothing to
            # prune): committing after a failed prune would persist the
            # over-cap writes it could not evict.
            if self._prune_if_needed(force=bool(self._pending_writes)):
                self._commit_pending()
        except sqlite3.Error:
            pass
        finally:
            self._disable()


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    if len(sys.argv) == 3 and sys.argv[1] == "--preflight":
        sys.exit(_preflight_child_main(sys.argv[2]))
    sys.exit(2)
