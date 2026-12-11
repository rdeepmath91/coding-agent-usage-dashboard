# Coding Agent Usage Dashboard

Local dashboard for inspecting coding-agent usage from your machine.

## Data Sources

Right now the active sources are:

- OpenCode via `~/.local/share/opencode/opencode.db`
- Codex CLI via `~/.codex/state_5.sqlite` plus rollout JSONL files referenced by that state DB
- Hermes via `~/.hermes/state.db`
- Cursor IDE Composer via local global storage, defaulting to `~/.config/Cursor/User/globalStorage/state.vscdb` on Linux and `~/Library/Application Support/Cursor/User/globalStorage/state.vscdb` on macOS

Codex interval totals come from timestamped rollout usage events inside the
selected range. Repeated cumulative snapshots are deduplicated, so a
long-lived thread does not pull older usage into a recent window.
Parsed usage metadata is cached in `~/.cache/coding-agent-usage-dashboard/`
(or `$XDG_CACHE_HOME`) and invalidated when rollout file metadata changes. The
cache stores selected usage-event metadata, not rollout text, and hashes local
rollout paths. It is bounded and rebuildable; `DASHBOARD_CODEX_ROLLOUT_CACHE_PATH`
can override its location.

## Setup

### 1. Install uv

This repo uses [uv](https://docs.astral.sh/uv/) as a proper project environment,
so the committed `pyproject.toml` and `uv.lock` are the source of truth for a
reproducible local setup.

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# alternative
pip install uv
```

### 2. Sync the project environment

```bash
cd coding-agent-usage-dashboard
uv sync
```

That creates the local environment from the committed lockfile.

### 3. Run the dashboard

```bash
uv run python app.py
```

The server binds to `127.0.0.1:8321` with Flask debug mode off by default.
To expose it beyond loopback (for example from a container), opt in explicitly:

```bash
DASHBOARD_HOST=0.0.0.0 PORT=8321 uv run python app.py
```

Only do that on a trusted network: the dashboard exposes local usage and session
metadata. Debug mode is also opt-in via `DASHBOARD_DEBUG=1` and must not be
enabled on a shared interface.

Then open:

```text
http://localhost:8321
```

Once the dashboard is running a version that includes the homepage `Update App` control,
future `main` updates can be pulled from the dashboard itself.

For a deterministic fake dataset that is useful for screenshots and UI checks,
open:

```text
http://localhost:8321/?simulate=1
```

## Screenshots

All screenshots use the simulated dataset from `?simulate=1`, so the examples are deterministic for docs, screenshots, and regression checks.

### Overview

<img src="docs/screenshots/dashboard-overview.png" alt="Dashboard overview cards" width="800">

The overview cards show full token volume, API-equivalent estimated cost, input/output split, and session count for the selected range. Sources that do not expose local cache or model metadata still appear with explicit unavailable-state provenance instead of guessed values.

### Tool Sources

<img src="docs/screenshots/dashboard-tool-sources.png" alt="Dashboard tool sources" width="800">

Tool Sources shows how OpenCode, Codex CLI, Hermes, and Cursor can appear in one dashboard while keeping source provenance visible.

### Daily Tokens by Model

<img src="docs/screenshots/dashboard-daily-tokens.png" alt="Dashboard daily tokens chart" width="800">

Daily Tokens by Model shows stacked model usage over time, with categorical colors and source filtering.

### Model Breakdown

<img src="docs/screenshots/dashboard-model-breakdown.png" alt="Dashboard model breakdown table" width="800">

Model Breakdown lists sessions, token totals, cache read, and pricing status per model. Table totals use session-token semantics: non-cache input plus output.

### Usage History

<img src="docs/screenshots/dashboard-usage-history.png" alt="Dashboard usage history table" width="800">

Usage History shows recent sessions with source, date, model, title, and token details.

## Current data rules

- active sources: OpenCode local SQLite DB, Codex local state DB plus rollout JSONL, Hermes local session DB, and Cursor IDE Composer local global-storage state DB when present
- Overview `Total Tokens` = non-cache input + output assistant-message tokens + cache read/write
- session and model-history totals use session-token semantics: non-cache input + output assistant-message tokens
- API-equivalent estimated cost is based on matched public provider pricing, not necessarily actual subscription spend
- unmatched model pricing stays unpriced instead of guessed
- Cursor token totals come from Cursor IDE Composer `composerData` assistant-bubble `tokenCount` fields, or from `promptTokenBreakdown.totalUsedTokens` / `contextTokensUsed` when newer local records omit bubble counts; trusted Cursor cache metrics and model IDs remain unavailable locally. Cursor Agent CLI chats under `~/.cursor` are not counted as token totals.

See [source contracts](docs/source-contracts.md) for adapter-specific field and token rules.

## Date ranges

The dashboard range control supports rolling presets (`3d`, `7d`, `30d`, `90d`, `All`), a `This week` preset that runs from Monday through today in local time, and custom `From`/`To` dates. Custom dates are inclusive at both ends.

The APIs accept the same selection:

- `days=N` or `days=all` for rolling windows
- `preset=week` for Monday through today in the server's local timezone
- `from=YYYY-MM-DD&to=YYYY-MM-DD` for an inclusive calendar interval

Invalid, incomplete, or reversed intervals return HTTP 400. `/api/overview`, `/api/models`, `/api/daily`, `/api/usage-history`, and the `/api/history` alias apply the selected interval to their results.

Live `/api/daily` responses expose `date_axis`: `calendar` means the selected sources are complete and every date in the bounded range is shown; absent model/day buckets are known zero. `calendar_partial` means the date range is shown but at least one selected source is incomplete, so absent buckets stay unknown rather than becoming zero. For all-time queries, the calendar spans the first through last observed record. `observed` is used when an all-time query has no records or any requested span exceeds 3,660 days; only dates with records are returned. The chart keeps absent model buckets sparse in the payload. Simulated responses use a complete calendar for their generated range.
