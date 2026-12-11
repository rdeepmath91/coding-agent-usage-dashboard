"""Configuration and tool-source metadata for the dashboard."""

from pathlib import Path
import os
import sqlite3
import sys


def _env_path(name: str, default: str) -> str:
    """Return a user-expanded path from an env var, falling back to default."""
    value = os.environ.get(name)
    if value:
        return os.path.expanduser(value)
    return os.path.expanduser(default)


DB_PATH = _env_path("OPENCODE_DB_PATH", "~/.local/share/opencode/opencode.db")
CODEX_STATE_PATH = os.path.expanduser("~/.codex/state_5.sqlite")
CODEX_SESSIONS_DIR = os.path.expanduser("~/.codex/sessions")
CODEX_SOURCE_PATH = CODEX_STATE_PATH
CODEX_ROLLOUT_CACHE_PATH = _env_path(
    "DASHBOARD_CODEX_ROLLOUT_CACHE_PATH",
    os.path.join(
        os.environ.get("XDG_CACHE_HOME") or "~/.cache",
        "coding-agent-usage-dashboard",
        "codex-rollouts.sqlite3",
    ),
)
HERMES_STATE_PATH = os.path.expanduser("~/.hermes/state.db")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8321
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def server_settings(env: dict | None = None) -> tuple[str, int, bool]:
    """Resolve bind host, port, and debug flag; loopback with no debug by default.

    The dashboard exposes local usage and session metadata, so broader binding
    and debug mode are explicit operator opt-ins. Debug is only allowed on a
    loopback host.
    """
    env = os.environ if env is None else env
    host = str(env.get("DASHBOARD_HOST") or "").strip() or DEFAULT_HOST
    port = int(env.get("PORT", DEFAULT_PORT))
    debug = str(env.get("DASHBOARD_DEBUG", "")).strip().lower() in {"1", "true", "yes", "on"}
    if debug and host not in LOOPBACK_HOSTS:
        raise ValueError("DASHBOARD_DEBUG requires a loopback host")
    return host, port, debug


def default_cursor_state_path(platform_name: str | None = None, env: dict | None = None) -> str:
    """Return the default Cursor global-storage SQLite path for this platform."""
    env = os.environ if env is None else env
    override = env.get("DASHBOARD_CURSOR_STATE_PATH")
    if override:
        return os.path.expanduser(override)
    platform_name = platform_name or sys.platform
    if platform_name == "darwin":
        return os.path.expanduser("~/Library/Application Support/Cursor/User/globalStorage/state.vscdb")
    if platform_name.startswith("win"):
        appdata = env.get("APPDATA")
        if appdata:
            return os.path.join(appdata, "Cursor", "User", "globalStorage", "state.vscdb")
        return os.path.expanduser("~/AppData/Roaming/Cursor/User/globalStorage/state.vscdb")
    return os.path.expanduser("~/.config/Cursor/User/globalStorage/state.vscdb")


CURSOR_STATE_PATH = default_cursor_state_path()
CURSOR_SOURCE_PATH = CURSOR_STATE_PATH


def display_path(path: str) -> str:
    """Return a stable, user-facing local path."""
    home = os.path.expanduser("~")
    return path.replace(home, "~", 1) if path.startswith(home) else path

TOOL_SOURCES = [
    {
        "id": "opencode",
        "label": "OpenCode",
        "status": "active",
        "status_label": "Active source",
        "source_type": "SQLite database",
        "source_path": display_path(DB_PATH),
        "repo_url": "https://github.com/anomalyco/opencode/",
        "color": "#3B82F6",
        "issue": None,
    },
    {
        "id": "codex",
        "label": "Codex CLI",
        "status": "placeholder",
        "status_label": "Planned adapter",
        "source_type": "SQLite state + JSONL rollouts",
        "source_path": "TBD",
        "repo_url": "https://github.com/openai/codex/",
        "color": "#BA68C8",
        "issue": None,
    },
    {
        "id": "hermes",
        "label": "Hermes",
        "status": "placeholder",
        "status_label": "Planned adapter",
        "source_type": "Hermes session SQLite database",
        "source_path": "TBD",
        "repo_url": "https://github.com/NousResearch/hermes-agent/",
        "color": "#EAB308",
        "issue": None,
    },
    {
        "id": "cursor",
        "label": "Cursor",
        "status": "placeholder",
        "status_label": "Planned adapter",
        "source_type": "Cursor IDE composer SQLite database",
        "source_path": "TBD",
        "repo_url": "https://github.com/getcursor/cursor/",
        "color": "#6EE7B7",
        "issue": None,
    },
]

TOOL_COLOR_MAP = {item["id"]: item["color"] for item in TOOL_SOURCES}
KNOWN_TOOL_IDS = {item["id"] for item in TOOL_SOURCES}


def codex_source_available() -> bool:
    """Return whether local Codex state exists on this machine."""
    return Path(CODEX_STATE_PATH).exists()


def hermes_source_available() -> bool:
    """Return whether local Hermes session state exists on this machine."""
    return Path(HERMES_STATE_PATH).exists()


OPENCODE_SUPPORTED_SCHEMA = {
    "session": {"id", "title", "directory", "model", "tokens_input", "tokens_output", "summary_files", "summary_additions", "summary_deletions", "time_created", "time_updated"},
    "message": {"session_id", "time_created", "data"},
}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str] | None:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    return {row[1] for row in rows}


def opencode_source_status(db_path: str | None = None) -> dict:
    """Return OpenCode source availability without reading conversation content.

    Only the currently supported legacy schema (session/message tables with the
    columns this adapter reads) is treated as active. Other schemas are reported
    unavailable with an explicit reason; no field semantics are guessed.
    """
    path = db_path or DB_PATH
    db_file = Path(path)
    if not db_file.exists():
        return {
            "status": "placeholder",
            "status_label": "No local DB",
            "reason": "OpenCode database not found at the configured path.",
        }
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return {
            "status": "unavailable",
            "status_label": "Unavailable",
            "reason": f"OpenCode database could not be opened read-only: {exc.__class__.__name__}.",
        }
    try:
        try:
            conn.execute("PRAGMA query_only=ON")
            table_rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        except sqlite3.Error as exc:
            return {
                "status": "unavailable",
                "status_label": "Unavailable",
                "reason": f"OpenCode database schema could not be inspected: {exc.__class__.__name__}.",
            }
        tables = {row[0] for row in table_rows}
        missing = [name for name in ("session", "message") if name not in tables]
        if missing:
            observed_v2 = {"session_v2", "session_message"} & tables
            reason = (
                "OpenCode database schema is incompatible with this dashboard adapter "
                f"(missing required table(s): {', '.join(missing)})."
            )
            if observed_v2 == {"session_v2", "session_message"}:
                reason = (
                    "OpenCode v2 tables (session_v2 and session_message) are present, but this "
                    "schema is incompatible with this dashboard adapter because no verified "
                    "v2 mapping exists for session selection and message counting, timestamps "
                    "and date filtering, model/provider fields, or token/cache totals; source "
                    "remains unavailable and totals are not guessed."
                )
            elif observed_v2:
                observed = ", ".join(sorted(observed_v2))
                reason += (
                    f" Observed {observed} table(s), but their field semantics are not verified "
                    "for this adapter; totals are not guessed."
                )
            return {
                "status": "unavailable",
                "status_label": "Unsupported schema",
                "reason": reason,
            }
        for table, required in OPENCODE_SUPPORTED_SCHEMA.items():
            columns = _table_columns(conn, table) or set()
            missing_cols = sorted(required - columns)
            if missing_cols:
                return {
                    "status": "unavailable",
                    "status_label": "Unsupported schema",
                    "reason": (
                        "OpenCode database schema is missing required columns for this adapter "
                        f"({table}: {', '.join(missing_cols)}); totals are not guessed."
                    ),
                }
        return {"status": "active", "status_label": "Active source", "reason": None}
    finally:
        conn.close()


def cursor_source_available() -> bool:
    """Return whether local Cursor composer state with token rows exists."""
    state_path = Path(CURSOR_STATE_PATH)
    if not state_path.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{CURSOR_STATE_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute(
                """
                SELECT 1
                FROM cursorDiskKV
                WHERE key LIKE 'composerData:%'
                  AND (
                    (CAST(value AS TEXT) LIKE '%tokenCount%' AND CAST(value AS TEXT) LIKE '%inputTokens%')
                    OR CAST(value AS TEXT) LIKE '%promptTokenBreakdown%'
                    OR CAST(value AS TEXT) LIKE '%contextTokensUsed%'
                  )
                LIMIT 1
                """
            ).fetchone()
            if row:
                return True
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return False


def current_tool_sources() -> list[dict]:
    """Return tool source metadata with the active DB path baked in."""
    sources = []
    for source in TOOL_SOURCES:
        item = dict(source)
        if item["id"] == "opencode":
            item["source_path"] = display_path(DB_PATH)
            schema = opencode_source_status()
            if schema["status"] != "active":
                item.update({
                    "status": schema["status"],
                    "status_label": schema["status_label"],
                    "source_type": "SQLite database",
                    "metrics_note": schema.get("reason"),
                })
        elif item["id"] == "codex" and codex_source_available():
            item.update({
                "status": "active",
                "status_label": "Active source",
                "source_type": "SQLite state + JSONL rollouts",
                "source_path": display_path(CODEX_SOURCE_PATH),
            })
        elif item["id"] == "hermes" and hermes_source_available():
            item.update({
                "status": "active",
                "status_label": "Active source",
                "source_type": "Hermes session SQLite database",
                "source_path": display_path(HERMES_STATE_PATH),
            })
        elif item["id"] == "cursor" and cursor_source_available():
            item.update({
                "status": "active",
                "status_label": "Cursor IDE source detected",
                "source_type": "Cursor IDE composer SQLite database",
                "source_path": display_path(CURSOR_SOURCE_PATH),
            })
        sources.append(item)
    return sources


def tool_source_label(tool_id: str | None) -> str | None:
    if not tool_id:
        return None
    for source in current_tool_sources():
        if source["id"] == tool_id:
            return source["label"]
    return tool_id
