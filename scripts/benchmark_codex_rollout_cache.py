"""Measure Codex rollout cache I/O, latency, output equivalence, and peak RSS.

Run with ``uv run python scripts/benchmark_codex_rollout_cache.py``. The script
creates and removes a synthetic Codex state database and rollout corpus; it does
not read the user's configured Codex state.
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import resource
except ImportError:  # pragma: no cover - not available on Windows
    resource = None

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _install_synthetic_config(state_path: Path, cache_path: str | None) -> None:
    from dashboard import config

    config.CODEX_STATE_PATH = str(state_path)
    config.CODEX_SOURCE_PATH = str(state_path)
    config.CODEX_ROLLOUT_CACHE_PATH = cache_path


def _install_read_counter():
    from dashboard import codex

    original_parser = codex._parse_codex_usage_events
    counts = {"files": 0, "bytes": 0}

    def counted_parser(path: str) -> list[dict]:
        counts["files"] += 1
        counts["bytes"] += os.path.getsize(path)
        return original_parser(path)

    codex._parse_codex_usage_events = counted_parser
    return codex, counts


def _peak_rss_kib() -> int | None:
    if resource is None:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak / 1024) if sys.platform == "darwin" else int(peak)


def _child(state_path: Path, cache_path: str | None, days: int) -> None:
    _install_synthetic_config(state_path, cache_path)
    codex, counts = _install_read_counter()
    records = codex.codex_records(days=days)
    print(json.dumps({
        "records": len(records),
        "files_read": counts["files"],
        "bytes_read": counts["bytes"],
        "peak_rss_kib": _peak_rss_kib(),
    }, sort_keys=True))


def _create_fixture(root: Path, file_count: int, filler_bytes: int) -> tuple[Path, Path, int]:
    rollout_dir = root / "rollouts"
    rollout_dir.mkdir()
    state_path = root / "state.sqlite"
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    filler = "x" * filler_bytes
    connection = sqlite3.connect(state_path)
    connection.execute(
        """CREATE TABLE threads (
            id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL, created_at_ms INTEGER, updated_at_ms INTEGER,
            source TEXT NOT NULL, model_provider TEXT NOT NULL, cwd TEXT NOT NULL,
            title TEXT NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0,
            preview TEXT, model TEXT
        )"""
    )
    for index in range(file_count):
        age_days = index % 30
        updated_ms = now_ms - age_days * 86_400_000 - 60_000
        created_ms = updated_ms - 3_600_000
        rollout_path = rollout_dir / f"thread-{index:04}.jsonl"
        metadata = {
            "timestamp": datetime.datetime.fromtimestamp(
                created_ms / 1000, datetime.timezone.utc
            ).isoformat(),
            "type": "session_meta",
            "payload": {"id": f"thread-{index}"},
        }
        usage = {
            "timestamp": datetime.datetime.fromtimestamp(
                updated_ms / 1000, datetime.timezone.utc
            ).isoformat(),
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 100,
                        "output_tokens": 50,
                    },
                    "last_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 100,
                        "output_tokens": 50,
                    },
                },
                "conversation": filler,
            },
        }
        rollout_path.write_text(
            json.dumps(metadata) + "\n" + json.dumps(usage) + "\n", encoding="utf-8"
        )
        connection.execute(
            "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"thread-{index}", str(rollout_path), created_ms // 1000,
                updated_ms // 1000, created_ms, updated_ms, "cli", "openai",
                "/synthetic", "synthetic", 1050, "", "gpt-synthetic",
            ),
        )
    connection.commit()
    connection.close()
    total_bytes = sum(path.stat().st_size for path in rollout_dir.iterdir())
    return state_path, rollout_dir, total_bytes


def _measure(codex, counts: dict[str, int], days: int, cache_path: str | None):
    from dashboard import config

    config.CODEX_ROLLOUT_CACHE_PATH = cache_path
    counts.update(files=0, bytes=0)
    started = time.perf_counter()
    records = codex.codex_records(days=days)
    elapsed_ms = (time.perf_counter() - started) * 1000
    return records, elapsed_ms, counts["files"], counts["bytes"]


def _fresh_cache(path: Path) -> str:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()
    return str(path)


def _summarize(label: str, records: list[dict], times: list[float], files: list[int], byte_counts: list[int]) -> None:
    print(json.dumps({
        "mode": label,
        "records": len(records),
        "files_read_per_run": files,
        "bytes_read_per_run": byte_counts,
        "median_ms": round(statistics.median(times), 2),
        "range_ms": [round(min(times), 2), round(max(times), 2)],
    }, sort_keys=True))


def _memory_run(state_path: Path, cache_path: str | None, days: int) -> dict:
    cache_arg = cache_path or "-"
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--child", str(state_path), cache_arg, str(days)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    )
    return json.loads(result.stdout)


def _benchmark(file_count: int = 256, filler_bytes: int = 128 * 1024) -> None:
    with tempfile.TemporaryDirectory(prefix="codex-rollout-cache-benchmark-") as temp_dir:
        root = Path(temp_dir)
        state_path, _, total_bytes = _create_fixture(root, file_count, filler_bytes)
        _install_synthetic_config(state_path, None)
        codex, counts = _install_read_counter()
        print(json.dumps({
            "fixture_files": file_count,
            "fixture_bytes": total_bytes,
            "conversation_bytes_per_file": filler_bytes,
            "corpus_path": "temporary synthetic data",
        }, sort_keys=True))

        reference_records = {}
        for days in (7, 30):
            records, _, _, _ = _measure(codex, counts, days, None)
            reference_records[days] = records
            baseline_times = []
            baseline_files = []
            baseline_bytes = []
            for _ in range(3):
                measured, elapsed, files, byte_count = _measure(codex, counts, days, None)
                assert measured == records
                baseline_times.append(elapsed)
                baseline_files.append(files)
                baseline_bytes.append(byte_count)
            _summarize("baseline", records, baseline_times, baseline_files, baseline_bytes)

            cold_times = []
            cold_files = []
            cold_bytes = []
            for run in range(3):
                cache_path = _fresh_cache(root / f"cold-{days}-{run}.sqlite3")
                measured, elapsed, files, byte_count = _measure(codex, counts, days, cache_path)
                assert measured == records
                cold_times.append(elapsed)
                cold_files.append(files)
                cold_bytes.append(byte_count)
            _summarize("cold-cache", records, cold_times, cold_files, cold_bytes)

            warm_path = _fresh_cache(root / f"warm-{days}.sqlite3")
            measured, _, _, _ = _measure(codex, counts, days, warm_path)
            assert measured == records
            warm_times = []
            warm_files = []
            warm_bytes = []
            for _ in range(5):
                measured, elapsed, files, byte_count = _measure(codex, counts, days, warm_path)
                assert measured == records
                warm_times.append(elapsed)
                warm_files.append(files)
                warm_bytes.append(byte_count)
            _summarize("warm-cache", records, warm_times, warm_files, warm_bytes)

            for mode, cache_path in (
                ("baseline", None),
                ("cold-cache", _fresh_cache(root / f"memory-cold-{days}.sqlite3")),
                ("warm-cache", warm_path),
            ):
                memory = _memory_run(state_path, cache_path, days)
                assert memory["records"] == len(records)
                print(json.dumps({"mode": mode, "days": days, **memory}, sort_keys=True))

        cross_path = _fresh_cache(root / "cross-range.sqlite3")
        seven, _, seven_files, seven_bytes = _measure(codex, counts, 7, cross_path)
        thirty, _, extra_files, extra_bytes = _measure(codex, counts, 30, cross_path)
        repeated, _, repeat_files, repeat_bytes = _measure(codex, counts, 30, cross_path)
        assert seven == reference_records[7]
        assert thirty == reference_records[30]
        assert repeated == thirty
        print(json.dumps({
            "mode": "cross-range",
            "seven_day_files": seven_files,
            "seven_day_bytes": seven_bytes,
            "additional_thirty_day_files": extra_files,
            "additional_thirty_day_bytes": extra_bytes,
            "repeated_thirty_day_files": repeat_files,
            "repeated_thirty_day_bytes": repeat_bytes,
        }, sort_keys=True))


def main() -> None:
    if len(sys.argv) == 5 and sys.argv[1] == "--child":
        _child(Path(sys.argv[2]), None if sys.argv[3] == "-" else sys.argv[3], int(sys.argv[4]))
        return
    _benchmark()


if __name__ == "__main__":
    main()
