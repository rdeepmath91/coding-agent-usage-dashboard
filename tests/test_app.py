import datetime
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import app as dashboard_app
from dashboard import config as dashboard_config
from dashboard import codex as dashboard_codex
from dashboard import codex_rollout_cache as dashboard_codex_rollout_cache
from dashboard import codex_loader as dashboard_codex_loader
import os
import threading
from dashboard import pricing as dashboard_pricing
from dashboard import sources as dashboard_sources
from dashboard.daily import build_daily_from_model_records, calendar_daily_dates
from dashboard.breakdown import build_snapshot_harness_model_breakdown
from dashboard import intervals as dashboard_intervals
import dashboard.snapshot as dashboard_snapshot


HOME_PREFIX = f"{Path.home()}/"
UPDATE_HEADERS = {"X-Dashboard-Update": "1"}


def display_like_app(path: Path) -> str:
    raw = str(path)
    return raw.replace(HOME_PREFIX, "~/", 1) if raw.startswith(HOME_PREFIX) else raw




def build_incompatible_opencode_v2_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            directory TEXT,
            title TEXT,
            model TEXT,
            tokens_input INTEGER,
            tokens_output INTEGER,
            tokens_cache_read INTEGER,
            tokens_cache_write INTEGER,
            time_created INTEGER,
            time_updated INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            type TEXT NOT NULL,
            seq INTEGER NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        )
        """
    )
    # No rows needed: schema incompatibility is the case under test.
    conn.commit()
    conn.close()


def build_incomplete_opencode_v2_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()


def write_message(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    created_ms: int,
    role: str,
    model_id: str | None = None,
    provider_id: str | None = None,
    tokens_input: int = 0,
    tokens_output: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
) -> None:
    payload = {
        "role": role,
        "tokens": {
            "input": tokens_input,
            "output": tokens_output,
            "cache": {
                "read": cache_read,
                "write": cache_write,
            },
        },
    }
    if model_id is not None:
        payload["modelID"] = model_id
    if provider_id is not None:
        payload["providerID"] = provider_id
    conn.execute(
        "INSERT INTO message (session_id, time_created, data) VALUES (?, ?, ?)",
        (session_id, created_ms, json.dumps(payload)),
    )


class DashboardApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.tmpdir.name) / "opencode-test.db"
        cls.original_db_path = dashboard_config.DB_PATH
        cls.original_codex_state_path = dashboard_config.CODEX_STATE_PATH
        cls.original_codex_sessions_dir = dashboard_config.CODEX_SESSIONS_DIR
        cls.original_codex_source_path = dashboard_config.CODEX_SOURCE_PATH
        cls.original_codex_rollout_cache_path = dashboard_config.CODEX_ROLLOUT_CACHE_PATH
        cls.original_hermes_state_path = dashboard_config.HERMES_STATE_PATH
        cls.original_cursor_state_path = dashboard_config.CURSOR_STATE_PATH
        cls.original_cursor_source_path = dashboard_config.CURSOR_SOURCE_PATH
        cls.codex_state_path = Path(cls.tmpdir.name) / "missing-codex-state.sqlite"
        cls.hermes_state_path = Path(cls.tmpdir.name) / "missing-hermes-state.db"
        cls.cursor_state_path = Path(cls.tmpdir.name) / "missing-cursor-state.vscdb"
        cls.cursor_fixture_state_path = Path(cls.tmpdir.name) / "cursor-state.vscdb"
        cls.codex_sessions_dir = Path(cls.tmpdir.name) / "codex-sessions"
        cls._build_test_db(cls.db_path)
        dashboard_config.DB_PATH = str(cls.db_path)
        dashboard_config.CODEX_STATE_PATH = str(cls.codex_state_path)
        dashboard_config.CODEX_SESSIONS_DIR = str(cls.codex_sessions_dir)
        dashboard_config.CODEX_SOURCE_PATH = str(cls.codex_state_path)
        dashboard_config.HERMES_STATE_PATH = str(cls.hermes_state_path)
        dashboard_config.CURSOR_STATE_PATH = str(cls.cursor_state_path)
        dashboard_config.CURSOR_SOURCE_PATH = str(cls.cursor_state_path)

    @classmethod
    def tearDownClass(cls):
        dashboard_config.DB_PATH = cls.original_db_path
        dashboard_config.CODEX_STATE_PATH = cls.original_codex_state_path
        dashboard_config.CODEX_SESSIONS_DIR = cls.original_codex_sessions_dir
        dashboard_config.CODEX_SOURCE_PATH = cls.original_codex_source_path
        dashboard_config.CODEX_ROLLOUT_CACHE_PATH = cls.original_codex_rollout_cache_path
        dashboard_config.HERMES_STATE_PATH = cls.original_hermes_state_path
        dashboard_config.CURSOR_STATE_PATH = cls.original_cursor_state_path
        dashboard_config.CURSOR_SOURCE_PATH = cls.original_cursor_source_path
        cls.tmpdir.cleanup()

    @classmethod
    def _build_test_db(cls, db_path: Path) -> None:
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                title TEXT,
                directory TEXT,
                model TEXT,
                tokens_input INTEGER,
                tokens_output INTEGER,
                summary_files INTEGER,
                summary_additions INTEGER,
                summary_deletions INTEGER,
                time_created INTEGER,
                time_updated INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE message (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                data TEXT NOT NULL
            )
            """
        )

        now_ms = int(time.time() * 1000)
        session_rows = [
            {
                "id": "sess-1",
                "title": "Daily usage dashboard cleanup",
                "directory": "/tmp/project-one",
                "model": json.dumps({"id": "kimi-k2.6", "providerID": "opencode-go"}),
                "tokens_input": 1200,
                "tokens_output": 3400,
                "summary_files": 2,
                "summary_additions": 24,
                "summary_deletions": 6,
                "time_created": now_ms - 2 * 86400000,
                "time_updated": now_ms - 2 * 86400000 + 120000,
            },
            {
                "id": "sess-2",
                "title": "Legend accessibility pass",
                "directory": "/tmp/project-two",
                "model": json.dumps({"id": "deepseek-v4-flash", "providerID": "opencode-go"}),
                "tokens_input": 900,
                "tokens_output": 1600,
                "summary_files": 1,
                "summary_additions": 12,
                "summary_deletions": 3,
                "time_created": now_ms - 86400000,
                "time_updated": now_ms - 86400000 + 180000,
            },
        ]
        for row in session_rows:
            conn.execute(
                """
                INSERT INTO session (
                    id, title, directory, model, tokens_input, tokens_output,
                    summary_files, summary_additions, summary_deletions,
                    time_created, time_updated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row["title"],
                    row["directory"],
                    row["model"],
                    row["tokens_input"],
                    row["tokens_output"],
                    row["summary_files"],
                    row["summary_additions"],
                    row["summary_deletions"],
                    row["time_created"],
                    row["time_updated"],
                ),
            )

        write_message(
            conn,
            session_id="sess-1",
            created_ms=now_ms - 2 * 86400000,
            role="assistant",
            model_id="kimi-k2.6",
            provider_id="opencode-go",
            tokens_input=1200,
            tokens_output=3400,
            cache_read=300,
            cache_write=125,
        )
        write_message(
            conn,
            session_id="sess-1",
            created_ms=now_ms - 2 * 86400000 + 60000,
            role="user",
        )
        write_message(
            conn,
            session_id="sess-2",
            created_ms=now_ms - 86400000,
            role="assistant",
            model_id="deepseek-v4-flash",
            provider_id="opencode-go",
            tokens_input=900,
            tokens_output=1600,
            cache_read=75,
            cache_write=40,
        )
        conn.commit()
        conn.close()

    def setUp(self):
        dashboard_config.CODEX_STATE_PATH = str(self.codex_state_path)
        dashboard_config.CODEX_SESSIONS_DIR = str(self.codex_sessions_dir)
        dashboard_config.CODEX_SOURCE_PATH = str(self.codex_state_path)
        dashboard_config.CODEX_ROLLOUT_CACHE_PATH = str(
            Path(self.tmpdir.name) / f"codex-cache-{self._testMethodName}.sqlite3"
        )
        dashboard_config.HERMES_STATE_PATH = str(self.hermes_state_path)
        dashboard_config.CURSOR_STATE_PATH = str(self.cursor_state_path)
        dashboard_config.CURSOR_SOURCE_PATH = str(self.cursor_state_path)
        if self.cursor_fixture_state_path.exists():
            self.cursor_fixture_state_path.unlink()
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        self.client = dashboard_app.app.test_client()

    def _daily_payload_for_snapshot(self, snapshot, records, query):
        with mock.patch.object(dashboard_app, "simulate_enabled", return_value=False), \
                mock.patch.object(dashboard_app, "load_dashboard_snapshot", return_value=snapshot), \
                mock.patch.object(dashboard_app, "daily_records_for_tool", return_value=(records, None)):
            response = self.client.get(f"/api/daily?{query}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_overview_exposes_tool_source_metadata(self):
        response = self.client.get('/api/overview?days=30')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()

        self.assertEqual(
            payload['token_total_definition'],
            'total token volume = input tokens + output tokens; includes cache read/write',
        )
        self.assertEqual(payload['input_token_definition'], 'input tokens = non-cache input + cache read + cache write')
        self.assertEqual(payload['session_token_definition'], 'session tokens = non-cache input + output assistant-message tokens')
        self.assertEqual(payload['non_cache_input'], 2100)
        self.assertEqual(payload['total_output'], 5000)
        self.assertEqual(payload['cache_read'], 375)
        self.assertEqual(payload['cache_write'], 165)
        self.assertEqual(payload['session_tokens'], 7100)
        self.assertEqual(payload['total_input'], 2640)
        self.assertEqual(payload['total_tokens'], 7640)
        self.assertEqual(payload['active_tool'], 'opencode')
        self.assertEqual(payload['active_tool_label'], 'OpenCode')
        self.assertEqual(payload['source_path'], display_like_app(self.db_path))

        sources = {item['id']: item for item in payload['tool_sources']}
        self.assertEqual(sources['opencode']['status'], 'active')
        self.assertEqual(sources['opencode']['status_label'], 'Active source')
        self.assertEqual(sources['opencode']['color'], '#3B82F6')
        self.assertEqual(sources['opencode']['source_path'], display_like_app(self.db_path))
        self.assertEqual(sources['opencode']['repo_url'], 'https://github.com/anomalyco/opencode/')
        self.assertEqual(sources['codex']['status'], 'placeholder')
        self.assertEqual(sources['codex']['status_label'], 'Planned adapter')
        self.assertEqual(sources['codex']['color'], '#BA68C8')
        self.assertEqual(sources['codex']['source_path'], 'TBD')
        self.assertEqual(sources['codex']['repo_url'], 'https://github.com/openai/codex/')
        self.assertIsNone(sources['codex']['issue'])
        self.assertEqual(sources['hermes']['status'], 'placeholder')
        self.assertEqual(sources['hermes']['status_label'], 'Planned adapter')
        self.assertEqual(sources['hermes']['color'], '#EAB308')
        self.assertEqual(sources['hermes']['source_path'], 'TBD')
        self.assertEqual(sources['hermes']['repo_url'], 'https://github.com/NousResearch/hermes-agent/')
        self.assertIsNone(sources['hermes']['issue'])
        self.assertEqual(sources['cursor']['status'], 'placeholder')
        self.assertEqual(sources['cursor']['status_label'], 'Planned adapter')
        self.assertEqual(sources['cursor']['color'], '#6EE7B7')
        self.assertEqual(sources['cursor']['source_path'], 'TBD')
        self.assertEqual(sources['cursor']['repo_url'], 'https://github.com/getcursor/cursor/')
        self.assertIsNone(sources['cursor']['issue'])

    def test_cursor_default_state_path_is_platform_aware_and_overridable(self):
        self.assertEqual(
            dashboard_config.default_cursor_state_path("linux", {}),
            str(Path.home() / ".config/Cursor/User/globalStorage/state.vscdb"),
        )
        self.assertEqual(
            dashboard_config.default_cursor_state_path("darwin", {}),
            str(Path.home() / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"),
        )
        self.assertEqual(
            dashboard_config.default_cursor_state_path("win32", {"APPDATA": r"C:\Users\Ray\AppData\Roaming"}),
            r"C:\Users\Ray\AppData\Roaming/Cursor/User/globalStorage/state.vscdb",
        )
        self.assertEqual(
            dashboard_config.default_cursor_state_path("linux", {"DASHBOARD_CURSOR_STATE_PATH": "~/cursor/custom.vscdb"}),
            str(Path.home() / "cursor/custom.vscdb"),
        )

    def test_server_settings_default_to_loopback_without_debug(self):
        self.assertEqual(dashboard_config.server_settings({}), ("127.0.0.1", 8321, False))
        self.assertEqual(
            dashboard_config.server_settings({"PORT": "9000"}),
            ("127.0.0.1", 9000, False),
        )
        self.assertEqual(
            dashboard_config.server_settings({"DASHBOARD_DEBUG": "off"}),
            ("127.0.0.1", 8321, False),
        )
        self.assertEqual(
            dashboard_config.server_settings({"DASHBOARD_HOST": "   "}),
            ("127.0.0.1", 8321, False),
        )

    def test_server_settings_require_explicit_opt_in_for_broader_exposure(self):
        self.assertEqual(
            dashboard_config.server_settings({"DASHBOARD_HOST": "0.0.0.0", "PORT": "9000"}),
            ("0.0.0.0", 9000, False),
        )
        self.assertEqual(
            dashboard_config.server_settings({"DASHBOARD_HOST": "", "DASHBOARD_DEBUG": "true"}),
            ("127.0.0.1", 8321, True),
        )

    def test_server_settings_reject_debug_on_non_loopback_host(self):
        with self.assertRaisesRegex(ValueError, "DASHBOARD_DEBUG requires a loopback host"):
            dashboard_config.server_settings({"DASHBOARD_HOST": "0.0.0.0", "DASHBOARD_DEBUG": "1"})

    def test_main_binds_safe_defaults_and_honors_opt_in(self):
        with mock.patch.object(dashboard_app.app, "run") as run, mock.patch("builtins.print"):
            dashboard_app.main({})
        run.assert_called_once_with(host="127.0.0.1", port=8321, debug=False)

        with mock.patch.object(dashboard_app.app, "run") as run, mock.patch("builtins.print"):
            dashboard_app.main({"DASHBOARD_HOST": "0.0.0.0", "PORT": "9000"})
        run.assert_called_once_with(host="0.0.0.0", port=9000, debug=False)

    def test_main_rejects_debug_on_non_loopback_host(self):
        with mock.patch.object(dashboard_app.app, "run") as run, mock.patch("builtins.print"), \
                self.assertRaisesRegex(ValueError, "DASHBOARD_DEBUG requires a loopback host"):
            dashboard_app.main({"DASHBOARD_HOST": "0.0.0.0", "PORT": "9000", "DASHBOARD_DEBUG": "yes"})
        run.assert_not_called()

    def test_codex_tool_source_filter_returns_empty_result_when_data_missing(self):
        response = self.client.get('/api/daily?days=30&tool_id=codex')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()

        self.assertEqual(payload['selected_tool_id'], 'codex')
        self.assertEqual(payload['selected_tool_label'], 'Codex CLI')
        self.assertEqual(payload['models'], [])
        self.assertEqual(payload['data'], {})
        self.assertEqual(payload['error'], 'Codex CLI data is unavailable.')

    def test_hermes_tool_source_filter_returns_empty_result_when_data_missing(self):
        response = self.client.get('/api/daily?days=30&tool_id=hermes')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()

        self.assertEqual(payload['selected_tool_id'], 'hermes')
        self.assertEqual(payload['selected_tool_label'], 'Hermes')
        self.assertEqual(payload['models'], [])
        self.assertEqual(payload['data'], {})
        self.assertEqual(payload['error'], 'Hermes data is unavailable.')

    def test_unknown_tool_source_filter_returns_http_400(self):
        response = self.client.get('/api/daily?days=30&tool_id=unknown')
        self.assertEqual(response.status_code, 400)
        payload = response.get_json()

        self.assertEqual(payload['models'], [])
        self.assertEqual(payload['data'], {})
        self.assertEqual(payload['error'], 'Unsupported tool_id: unknown.')

    def test_models_and_history_include_tool_color(self):
        models_response = self.client.get('/api/models?days=30')
        self.assertEqual(models_response.status_code, 200)
        models = models_response.get_json()
        self.assertTrue(models)
        self.assertEqual(models[0]['tool'], 'OpenCode')
        self.assertEqual(models[0]['tool_id'], 'opencode')
        self.assertEqual(models[0]['tool_color'], '#3B82F6')

        history_response = self.client.get('/api/usage-history?limit=5')
        self.assertEqual(history_response.status_code, 200)
        history = history_response.get_json()
        self.assertTrue(history)
        self.assertEqual(history[0]['tool'], 'OpenCode')
        self.assertEqual(history[0]['tool_id'], 'opencode')
        self.assertEqual(history[0]['tool_color'], '#3B82F6')

    def test_models_api_cost_breakdown_supports_top_level_aggregate_summary(self):
        self._write_codex_fixture()
        response = self.client.get('/api/models?days=30')
        self.assertEqual(response.status_code, 200)
        models = response.get_json()

        priced = [
            item
            for item in models
            if item['estimated_cost'] is not None and item.get('cost_breakdown')
        ]
        self.assertTrue(priced)

        estimated_total = sum(item['estimated_cost'] for item in priced)
        breakdown_total = sum(sum(item['cost_breakdown'].values()) for item in priced)
        self.assertAlmostEqual(estimated_total, breakdown_total)

        component_totals = {
            'input': sum(item['cost_breakdown']['input'] for item in priced),
            'output': sum(item['cost_breakdown']['output'] for item in priced),
            'cache_read': sum(item['cost_breakdown']['cache_read'] for item in priced),
            'cache_write': sum(item['cost_breakdown']['cache_write'] for item in priced),
        }
        self.assertGreater(component_totals['input'], 0)
        self.assertGreater(component_totals['output'], 0)
        self.assertGreaterEqual(component_totals['cache_read'], 0)
        self.assertGreaterEqual(component_totals['cache_write'], 0)
        api_priced = [
            item for item in models
            if item.get('pricing_model_id')
            and str(item.get('cost_basis', '')).startswith('api_equivalent')
            and item.get('pricing_status') in {'priced', 'partial'}
        ]
        self.assertTrue(api_priced)
        self.assertTrue(all(
            item.get('pricing_url', '').startswith('https://openrouter.ai/')
            or item.get('pricing_url') == dashboard_pricing.OPENAI_PRICING_URL
            for item in api_priced
        ))

    def test_usage_history_applies_offset_after_merging_sources(self):
        response = self.client.get('/api/usage-history?limit=1&offset=1')
        self.assertEqual(response.status_code, 200)
        history = response.get_json()

        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['id'], 'sess-1')

    def test_usage_history_keeps_older_open_code_rows_and_tokens_total(self):
        conn = sqlite3.connect(self.db_path)
        old_created_ms = int(time.time() * 1000) - 45 * 86400000
        conn.execute(
            """
            INSERT INTO session (
                id, title, directory, model, tokens_input, tokens_output,
                summary_files, summary_additions, summary_deletions,
                time_created, time_updated
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                'sess-old',
                'Older OpenCode session',
                '/tmp/project-old',
                json.dumps({"id": "gpt-5.5", "providerID": "openai"}),
                111,
                222,
                7,
                24,
                6,
                old_created_ms,
                old_created_ms + 60000,
            ),
        )
        write_message(
            conn,
            session_id='sess-old',
            created_ms=old_created_ms,
            role='assistant',
            model_id='gpt-5.5',
            provider_id='openai',
            tokens_input=111,
            tokens_output=222,
        )
        conn.commit()
        conn.close()

        response = self.client.get('/api/usage-history?limit=10')
        self.assertEqual(response.status_code, 200)
        history = response.get_json()
        old = next(item for item in history if item['id'] == 'sess-old')

        self.assertEqual(old['tokens_input'], 111)
        self.assertEqual(old['tokens_output'], 222)
        self.assertEqual(old['tokens_total'], 333)
        self.assertEqual(old['files_changed'], 7)
        self.assertEqual(old['additions'], 24)
        self.assertEqual(old['deletions'], 6)
        self.assertNotIn('summary_files', old)
        self.assertNotIn('summary_additions', old)
        self.assertNotIn('summary_deletions', old)

    def test_week_interval_uses_local_monday_through_today(self):
        interval = dashboard_intervals.week_to_date_interval(datetime.date(2026, 12, 6))

        self.assertEqual(interval.start_date, datetime.date(2026, 11, 30))
        self.assertEqual(interval.end_date, datetime.date(2026, 12, 6))
        self.assertEqual(interval.kind, 'week')
        self.assertEqual(
            interval.end_ms,
            int(datetime.datetime(2026, 12, 7, 0, 0).timestamp() * 1000),
        )

    def test_week_preset_returns_interval_metadata_from_api(self):
        payload = self.client.get('/api/overview?preset=week').get_json()
        today = datetime.date.today()
        expected_start = today - datetime.timedelta(days=today.weekday())

        self.assertEqual(payload['interval']['kind'], 'week')
        self.assertEqual(payload['interval']['label'], 'This week')
        self.assertEqual(payload['interval']['start'], expected_start.isoformat())
        self.assertEqual(payload['interval']['end'], today.isoformat())

    def test_interval_endpoints_reject_invalid_and_reversed_ranges(self):
        for path in ('/api/overview', '/api/models', '/api/daily', '/api/history'):
            reversed_response = self.client.get(f'{path}?from=2026-03-10&to=2026-03-01')
            self.assertEqual(reversed_response.status_code, 400, msg=path)
            self.assertIn('Start date must be on or before end date.', reversed_response.get_json()['error'])
            self.assertIsNone(reversed_response.get_json()['interval'])

            invalid_response = self.client.get(f'{path}?from=2026-02-30&to=2026-03-01')
            self.assertEqual(invalid_response.status_code, 400, msg=path)
            self.assertIn('Invalid from date', invalid_response.get_json()['error'])

            incomplete_response = self.client.get(f'{path}?from=2026-03-01')
            self.assertEqual(incomplete_response.status_code, 400, msg=path)
            self.assertIn('Both from and to dates are required', incomplete_response.get_json()['error'])

    def _message_day(self, session_id: str) -> datetime.date:
        conn = sqlite3.connect(self.db_path)
        try:
            timestamp_ms = conn.execute(
                """
                SELECT time_created
                FROM message
                WHERE session_id = ? AND json_extract(data, '$.role') = 'assistant'
                ORDER BY time_created
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        return datetime.datetime.fromtimestamp(timestamp_ms / 1000).date()

    def test_explicit_interval_is_propagated_to_all_dashboard_endpoints(self):
        day = self._message_day('sess-1')
        query = f'from={day.isoformat()}&to={day.isoformat()}'

        overview = self.client.get(f'/api/overview?{query}').get_json()
        self.assertEqual(overview['total_sessions'], 1)
        self.assertEqual(overview['session_tokens'], 4600)
        self.assertEqual(overview['total_tokens'], 5025)
        self.assertEqual(overview['interval']['start'], day.isoformat())
        self.assertEqual(overview['interval']['end'], day.isoformat())

        models = self.client.get(f'/api/models?{query}').get_json()
        self.assertEqual([model['model_id'] for model in models], ['kimi-k2.6'])

        daily = self.client.get(f'/api/daily?{query}').get_json()
        self.assertEqual(daily['dates'], [day.isoformat()])
        self.assertEqual(daily['interval']['kind'], 'interval')

        history = self.client.get(f'/api/usage-history?{query}&limit=10').get_json()
        self.assertEqual([item['id'] for item in history], ['sess-1'])
        history_alias = self.client.get(f'/api/history?{query}&limit=10').get_json()
        self.assertEqual([item['id'] for item in history_alias], ['sess-1'])

    def test_explicit_interval_includes_start_day_and_excludes_end_boundary(self):
        conn = sqlite3.connect(self.db_path)
        day = self._message_day('sess-1')
        start_ms = int(datetime.datetime.combine(day, datetime.time.min).timestamp() * 1000)
        end_ms = int(
            datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time.min).timestamp() * 1000
        )
        rows = [
            ('interval-start', start_ms, 10, 20),
            ('interval-end', end_ms, 30, 40),
        ]
        try:
            for session_id, timestamp_ms, tokens_input, tokens_output in rows:
                conn.execute(
                    """
                    INSERT INTO session (
                        id, title, directory, model, tokens_input, tokens_output,
                        summary_files, summary_additions, summary_deletions,
                        time_created, time_updated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id, session_id, '/tmp/interval-project',
                        json.dumps({'id': 'interval-model', 'providerID': 'opencode-go'}),
                        tokens_input, tokens_output, 0, 0, 0, timestamp_ms, timestamp_ms,
                    ),
                )
                write_message(
                    conn,
                    session_id=session_id,
                    created_ms=timestamp_ms,
                    role='assistant',
                    model_id='interval-model',
                    provider_id='opencode-go',
                    tokens_input=tokens_input,
                    tokens_output=tokens_output,
                )
            conn.commit()
            dashboard_snapshot.clear_dashboard_snapshot_cache()

            history = self.client.get(
                f'/api/usage-history?from={day.isoformat()}&to={day.isoformat()}&limit=20'
            ).get_json()
            ids = {item['id'] for item in history}
            self.assertIn('interval-start', ids)
            self.assertNotIn('interval-end', ids)
        finally:
            conn.execute("DELETE FROM message WHERE session_id IN ('interval-start', 'interval-end')")
            conn.execute("DELETE FROM session WHERE id IN ('interval-start', 'interval-end')")
            conn.commit()
            conn.close()
            dashboard_snapshot.clear_dashboard_snapshot_cache()

    def test_breakdown_counts_distinct_harness_sessions_across_models(self):
        snapshot = {
            "opencode": {"models": [
                {"tool_id": "opencode", "tool": "OpenCode", "model_id": "a", "sessions": 1,
                 "session_ids": ["shared-session"], "tokens_total": 10, "tokens_input": 10,
                 "tokens_output": 0, "messages": 1},
                {"tool_id": "opencode", "tool": "OpenCode", "model_id": "b", "sessions": 1,
                 "session_ids": ["shared-session"], "tokens_total": 20, "tokens_input": 20,
                 "tokens_output": 0, "messages": 1},
            ]},
            "codex_models": [], "hermes_models": [], "cursor_models": [],
        }
        payload = build_snapshot_harness_model_breakdown(snapshot, 30)
        harness = payload["harnesses"][0]
        self.assertEqual(harness["sessions"], 1)
        self.assertEqual([model["sessions"] for model in harness["models"]], [1, 1])
        self.assertNotIn("session_ids", payload["models"][0])

    def test_history_uses_in_range_messages_for_session_activity_and_tokens(self):
        day = datetime.date.today()
        day_start = int(datetime.datetime.combine(day, datetime.time.min).timestamp() * 1000)
        next_day = day_start + 86400000
        old_created = day_start - 40 * 86400000
        conn = sqlite3.connect(self.db_path)
        try:
            for session_id, created_ms in (("active-old", old_created), ("active-current", day_start)):
                conn.execute(
                    """INSERT INTO session (
                        id, title, directory, model, tokens_input, tokens_output,
                        summary_files, summary_additions, summary_deletions, time_created, time_updated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (session_id, session_id, "/tmp/project", json.dumps({"id": "model", "providerID": "p"}),
                     9000, 9000, 0, 0, 0, created_ms, created_ms),
                )
            write_message(conn, session_id="active-old", created_ms=day_start + 1000,
                          role="assistant", model_id="model", provider_id="p", tokens_input=11, tokens_output=2)
            write_message(conn, session_id="active-current", created_ms=day_start + 2000,
                          role="assistant", model_id="model", provider_id="p", tokens_input=13, tokens_output=3)
            write_message(conn, session_id="active-current", created_ms=next_day + 2000,
                          role="assistant", model_id="model", provider_id="p", tokens_input=1000, tokens_output=1000)
            conn.commit()
        finally:
            conn.close()
        dashboard_snapshot.clear_dashboard_snapshot_cache()

        history = self.client.get(
            f"/api/usage-history?from={day.isoformat()}&to={day.isoformat()}&limit=20"
        ).get_json()
        open_code = {row["id"]: row for row in history if row["tool_id"] == "opencode"}
        self.assertEqual(set(open_code), {"active-old", "active-current"})
        self.assertEqual(open_code["active-old"]["tokens_total"], 13)
        self.assertEqual(open_code["active-current"]["tokens_total"], 16)
        self.assertEqual(open_code["active-current"]["messages"], 1)

        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM message WHERE session_id IN ('active-old', 'active-current')")
        conn.execute("DELETE FROM session WHERE id IN ('active-old', 'active-current')")
        conn.commit()
        conn.close()
        dashboard_snapshot.clear_dashboard_snapshot_cache()

    def test_cursor_and_hermes_model_aggregates_expose_session_ids(self):
        stamp = datetime.datetime(2026, 4, 15, 12, 0)
        stamp_ms = int(stamp.timestamp() * 1000)
        self._write_hermes_fixture(started_at=stamp.timestamp(), session_id='hermes-interval')
        self._write_cursor_fixture(session_id='cursor-interval', timestamp_ms=stamp_ms - 60_000)

        hermes_models = dashboard_sources.aggregate_hermes_models(days=None)
        self.assertEqual(len(hermes_models), 1)
        self.assertEqual(hermes_models[0]['sessions'], 1)
        self.assertEqual(hermes_models[0]['session_ids'], ['hermes-interval'])

        cursor_models = dashboard_sources.aggregate_cursor_models(days=None)
        self.assertEqual(len(cursor_models), 1)
        self.assertEqual(cursor_models[0]['sessions'], 1)
        self.assertEqual(cursor_models[0]['session_ids'], ['cursor-interval'])

    def test_codex_hermes_and_cursor_records_accept_explicit_interval(self):
        stamp = datetime.datetime(2026, 4, 15, 12, 0)
        stamp_ms = int(stamp.timestamp() * 1000)
        self._write_codex_fixture(created_ms=stamp_ms - 3_600_000, updated_ms=stamp_ms, thread_id='codex-interval')
        self._write_hermes_fixture(started_at=stamp.timestamp(), session_id='hermes-interval')
        self._write_cursor_fixture(session_id='cursor-interval', timestamp_ms=stamp_ms - 60_000)

        inside = dashboard_intervals.date_range_interval(
            datetime.date(2026, 4, 15), datetime.date(2026, 4, 15)
        )
        outside = dashboard_intervals.date_range_interval(
            datetime.date(2026, 4, 16), datetime.date(2026, 4, 16)
        )

        for records_fn in (
            dashboard_sources.codex_records,
            dashboard_sources.hermes_records,
            dashboard_sources.cursor_records,
        ):
            self.assertEqual(
                len(records_fn(start_ms=inside.start_ms, end_ms=inside.end_ms)),
                1,
                msg=records_fn.__name__,
            )
            self.assertEqual(
                records_fn(start_ms=outside.start_ms, end_ms=outside.end_ms),
                [],
                msg=records_fn.__name__,
            )

    def test_simulated_interval_uses_requested_dates(self):
        payload = self.client.get(
            '/api/daily?simulate=1&from=2026-11-01&to=2026-11-03&top_n=5'
        ).get_json()

        self.assertEqual(payload['dates'], ['2026-11-01', '2026-11-02', '2026-11-03'])
        self.assertEqual(payload['interval']['start'], '2026-11-01')
        self.assertEqual(payload['interval']['end'], '2026-11-03')

    def test_simulated_breakdown_session_totals_match_overview(self):
        day = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
        query = f"simulate=1&from={day}&to={day}"
        overview = self.client.get(f"/api/overview?{query}").get_json()
        breakdown = self.client.get(f"/api/breakdown?{query}").get_json()
        models = self.client.get(f"/api/models?{query}").get_json()

        self.assertEqual(breakdown["totals"]["sessions"], overview["total_sessions"])
        self.assertEqual(sum(harness["sessions"] for harness in breakdown["harnesses"]), overview["total_sessions"])
        self.assertTrue(all("session_ids" not in model for model in models))

    def test_dashboard_snapshot_cache_includes_wal_signatures(self):
        wal_path = Path(f'{self.db_path}-wal')
        shm_path = Path(f'{self.db_path}-shm')
        wal_path.write_text('wal-1', encoding='utf-8')
        shm_path.write_text('shm-1', encoding='utf-8')
        dashboard_snapshot.clear_dashboard_snapshot_cache()

        with mock.patch.object(dashboard_snapshot, "_build_snapshot", wraps=dashboard_snapshot._build_snapshot) as build_snapshot:
            first = dashboard_snapshot.load_dashboard_snapshot(30)
            wal_path.write_text('wal-2-updated', encoding='utf-8')
            shm_path.write_text('shm-2-updated', encoding='utf-8')
            second = dashboard_snapshot.load_dashboard_snapshot(30)

        self.assertEqual(build_snapshot.call_count, 2)
        self.assertIsNot(first, second)

    def test_dashboard_snapshot_key_excludes_codex_rollout_file_scans(self):
        self._write_codex_fixture()
        dashboard_snapshot.clear_dashboard_snapshot_cache()

        with mock.patch.object(dashboard_snapshot, "_codex_rollout_signatures") as rollout_sigs:
            rollout_sigs.side_effect = AssertionError("shared snapshot key must not scan codex rollouts")
            dashboard_snapshot.load_dashboard_snapshot(30)

        self.assertFalse(rollout_sigs.called)

    def test_overview_ignores_malformed_numeric_usage_and_keeps_valid_neighbors(self):
        # API-level check for F3: a rollout mixing a malformed numeric usage
        # event with valid ones must contribute only the valid tokens to the
        # overview, whether the cache is cold, warm or disabled.
        now_ms = int(time.time() * 1000)
        valid = {
            "timestamp_ms": now_ms - 60000,
            "total": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 500},
            "delta": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 500},
        }
        malformed = {
            "timestamp_ms": now_ms - 30000,
            "total": {
                "input_tokens": -5,
                "cached_input_tokens": 0,
                "output_tokens": 10**40,
            },
            "delta": {
                "input_tokens": -5,
                "cached_input_tokens": 0,
                "output_tokens": 10**40,
            },
        }
        self._write_codex_fixture(events=[valid, malformed])

        expected = 1500
        for label in ("cold", "warm"):
            with self.subTest(label):
                dashboard_snapshot.clear_dashboard_snapshot_cache()
                dashboard_codex_loader.clear_codex_loader_cache()
                overview = self.client.get('/api/overview?days=30').get_json()
                codex_sources = [
                    item for item in overview.get('tool_sources', []) if item.get('id') == 'codex'
                ]
                self.assertEqual(len(codex_sources), 1, label)
                self.assertEqual(codex_sources[0].get('session_tokens'), expected, label)

    def test_overview_ignores_fractional_token_usage(self):
        # int() truncation used to turn -0.5 into 0 (a "valid" count) and
        # 1e12 + 0.5 into a value under the field cap. A fractional token
        # count is malformed metadata and must never be counted.
        now_ms = int(time.time() * 1000)
        valid_first = {
            "timestamp_ms": now_ms - 90000,
            "total": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 500},
            "delta": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 500},
        }
        fractional = {
            "timestamp_ms": now_ms - 60000,
            "total": {"input_tokens": -0.5, "cached_input_tokens": 0, "output_tokens": 120},
            "delta": {"input_tokens": -0.5, "cached_input_tokens": 0, "output_tokens": 120},
        }
        oversized_fraction = {
            "timestamp_ms": now_ms - 45000,
            "total": {"input_tokens": 10**12 + 0.5, "cached_input_tokens": 0, "output_tokens": 0},
            "delta": {"input_tokens": 10**12 + 0.5, "cached_input_tokens": 0, "output_tokens": 0},
        }
        valid_second = {
            "timestamp_ms": now_ms - 30000,
            "total": {"input_tokens": 1100, "cached_input_tokens": 0, "output_tokens": 550},
            "delta": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50},
        }
        self._write_codex_fixture(
            events=[valid_first, fractional, oversized_fraction, valid_second]
        )

        # The fractional input counts are not counted; the oversized one is
        # rejected outright. (The malformed events' other fields are handled
        # by the existing field-level normalization, tracked in a follow-up.)
        expected = 3270
        for label in ("cold", "warm"):
            with self.subTest(label):
                dashboard_snapshot.clear_dashboard_snapshot_cache()
                dashboard_codex_loader.clear_codex_loader_cache()
                overview = self.client.get('/api/overview?days=30').get_json()
                codex_sources = [
                    item for item in overview.get('tool_sources', []) if item.get('id') == 'codex'
                ]
                self.assertEqual(len(codex_sources), 1, label)
                self.assertEqual(codex_sources[0].get('session_tokens'), expected, label)

    def test_overview_refreshes_codex_after_rollout_only_change(self):
        self._write_codex_fixture(thread_id="codex-rollout-only")
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        dashboard_codex_loader.clear_codex_loader_cache()

        first = self.client.get('/api/overview?days=30').get_json()
        self.assertGreater(first['total_tokens'], 0)

        appended = {
            "timestamp_ms": int(time.time() * 1000) - 30000,
            "total": {"input_tokens": 1700, "cached_input_tokens": 450, "output_tokens": 300},
            "delta": {"input_tokens": 200, "cached_input_tokens": 50, "output_tokens": 75},
        }
        with self.codex_rollout_path.open("a", encoding="utf-8") as handle:
            handle.write(self._codex_event_line(appended) + "\n")

        # Same range, same state DB: only the rollout changed.
        same_key = self.client.get('/api/overview?days=30').get_json()
        self.assertEqual(same_key['total_tokens'], first['total_tokens'])

        # After the bounded freshness window, the append is reflected.
        future_bucket = dashboard_codex_loader.rollout_freshness_bucket() + 1000
        with mock.patch.object(dashboard_codex_loader, "rollout_freshness_bucket", return_value=future_bucket), \
                mock.patch.object(dashboard_snapshot, "rollout_freshness_bucket", return_value=future_bucket):
            refreshed = self.client.get('/api/overview?days=30').get_json()
        self.assertGreater(refreshed['total_tokens'], first['total_tokens'])

    def test_overview_returns_partial_when_codex_loader_times_out(self):
        self._write_codex_fixture()
        dashboard_snapshot.clear_dashboard_snapshot_cache()

        def slow_compute(*args, **kwargs):
            time.sleep(0.3)
            return {"records": [], "overview": None, "models": [], "status": "ok", "status_label": "Active source", "reason": None, "partial": False}

        with mock.patch.dict(os.environ, {"DASHBOARD_CODEX_BUDGET_SECONDS": "0.05", "DASHBOARD_CODEX_COOLDOWN_SECONDS": "0.01"}, clear=False):
            with mock.patch.object(dashboard_codex_loader, "_compute_codex_payload", side_effect=slow_compute):
                started = time.perf_counter()
                response = self.client.get('/api/overview?days=30')
                elapsed = time.perf_counter() - started

        self.assertEqual(response.status_code, 200)
        self.assertLess(elapsed, 2.0)
        payload = response.get_json()
        self.assertTrue(payload.get('partial'))
        sources = {item['id']: item for item in payload['tool_sources']}
        self.assertEqual(sources['codex']['status'], 'degraded')
        self.assertIn('timed out', (sources['codex'].get('metrics_note') or '').lower())
        self.assertIsNone(sources['codex'].get('sessions'))
        # Healthy OpenCode totals remain visible.
        self.assertGreater(payload['total_sessions'], 0)
        self.assertGreater(payload['total_tokens'], 0)

    def test_codex_loader_marks_busy_when_job_already_running(self):
        self._write_codex_fixture()
        dashboard_codex_loader.clear_codex_loader_cache()

        import multiprocessing as mp
        ctx = mp.get_context("fork") if "fork" in mp.get_all_start_methods() else mp.get_context()
        q = ctx.Queue()
        proc = ctx.Process(target=time.sleep, args=(0.4,))
        proc.start()
        key = dashboard_codex_loader._job_key(30, None, None)
        with dashboard_codex_loader._CODEX_LOCK:
            dashboard_codex_loader._CODEX_INFLIGHT["job"] = {"key": key, "process": proc, "queue": q, "started_at": time.monotonic()}
        try:
            result = dashboard_codex_loader.load_codex_snapshot(30)
        finally:
            proc.join(timeout=1)
            with dashboard_codex_loader._CODEX_LOCK:
                if dashboard_codex_loader._CODEX_INFLIGHT.get("job", {}).get("key") == key:
                    dashboard_codex_loader._CODEX_INFLIGHT["job"] = None
            try:
                q.close(); q.join_thread()
            except Exception:
                pass
        self.assertTrue(result.get('partial'))
        self.assertEqual(result.get('status'), 'degraded')
        self.assertIn('busy', (result.get('reason') or '').lower())

    def test_codex_loader_returns_large_successful_payload(self):
        self._write_codex_fixture()
        dashboard_codex_loader.clear_codex_loader_cache()
        big = "x" * (1024 * 1024)

        def big_compute(*args, **kwargs):
            return {
                "records": [{"id": "r1", "blob": big, "session_id": "r1", "date": "2026-05-30", "model": "openai/gpt-5", "messages": 1, "tokens_input": 1, "tokens_output": 1, "tokens_total": 2, "cache_read": 0, "cache_write": 0, "tool_id": "codex", "provider": "openai", "model_id": "gpt-5", "chart_model_id": "openai/gpt-5", "label": "gpt-5", "timestamp": 0}],
                "overview": {"total_sessions": 1, "total_input": 1, "total_output": 1, "total_tokens": 2, "cache_read": 0, "cache_write": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"},
                "models": [],
                "status": "ok",
                "status_label": "Active source",
                "reason": None,
                "partial": False,
            }

        with mock.patch.dict(os.environ, {"DASHBOARD_CODEX_BUDGET_SECONDS": "2.0"}, clear=False):
            with mock.patch.object(dashboard_codex_loader, "_compute_codex_payload", side_effect=big_compute):
                result = dashboard_codex_loader.load_codex_snapshot(30)

        self.assertFalse(result.get('partial'))
        self.assertEqual(result.get('status'), 'ok')
        self.assertEqual(len((result.get('records') or [{}])[0].get('blob') or ''), 1024 * 1024)

    def test_codex_loader_busy_is_global_across_ranges(self):
        self._write_codex_fixture()
        dashboard_codex_loader.clear_codex_loader_cache()

        import multiprocessing as mp
        ctx = mp.get_context("fork") if "fork" in mp.get_all_start_methods() else mp.get_context()
        q = ctx.Queue()
        proc = ctx.Process(target=time.sleep, args=(0.4,))
        proc.start()
        key30 = dashboard_codex_loader._job_key(30, None, None)
        with dashboard_codex_loader._CODEX_LOCK:
            dashboard_codex_loader._CODEX_INFLIGHT["job"] = {"key": key30, "process": proc, "queue": q, "started_at": time.monotonic()}
        try:
            result = dashboard_codex_loader.load_codex_snapshot(7)
        finally:
            proc.join(timeout=1)
            with dashboard_codex_loader._CODEX_LOCK:
                if dashboard_codex_loader._CODEX_INFLIGHT.get("job", {}).get("key") == key30:
                    dashboard_codex_loader._CODEX_INFLIGHT["job"] = None
            try:
                q.close(); q.join_thread()
            except Exception:
                pass

        self.assertTrue(result.get('partial'))
        self.assertEqual(result.get('status'), 'degraded')
        self.assertIn('busy', (result.get('reason') or '').lower())

    def test_snapshot_does_not_cache_partial_codex_and_recovers(self):
        self._write_codex_fixture()
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        calls = {"n": 0}

        def flaky_codex(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"records": [], "overview": None, "models": [], "status": "degraded", "status_label": "Degraded", "reason": "Codex timed out while reading local rollout data.", "partial": True}
            return {
                "records": [{"session_id": "c1", "date": "2026-05-30", "model": "openai/gpt-5", "messages": 1, "tokens_input": 1, "tokens_output": 1, "tokens_total": 2, "cache_read": 0, "cache_write": 0, "tool_id": "codex", "provider": "openai", "model_id": "gpt-5", "chart_model_id": "openai/gpt-5", "label": "gpt-5", "timestamp": 0, "id": "c1", "created": "2026-05-30 00:00:00", "created_at": "2026-05-30 00:00:00", "updated": "2026-05-30 00:00:00", "title": "t", "directory": None, "tool": "Codex CLI", "tool_color": "#BA68C8", "source_path": "x"}],
                "overview": {"total_sessions": 1, "total_input": 1, "total_output": 1, "total_tokens": 2, "cache_read": 0, "cache_write": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"},
                "models": [],
                "status": "ok",
                "status_label": "Active source",
                "reason": None,
                "partial": False,
            }

        with mock.patch.object(dashboard_snapshot, "load_codex_snapshot", side_effect=flaky_codex):
            first = dashboard_snapshot.load_dashboard_snapshot(30)
            second = dashboard_snapshot.load_dashboard_snapshot(30)

        self.assertTrue((first.get("codex_status") or {}).get("partial"))
        self.assertFalse((second.get("codex_status") or {}).get("partial"))
        self.assertEqual(calls["n"], 2)

    def test_snapshot_follower_does_not_rewait_forever_on_held_builder(self):
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        key = dashboard_snapshot._snapshot_key(30, None, None)
        held = threading.Event()
        with dashboard_snapshot._SNAPSHOT_LOCK:
            dashboard_snapshot._SNAPSHOT_IN_FLIGHT[key] = {"event": held, "result": None, "error": None}

        real_wait = threading.Event.wait

        def fast_wait(self, timeout=None):
            return real_wait(self, 0.01)

        try:
            with mock.patch.object(threading.Event, "wait", autospec=True, side_effect=fast_wait):
                with self.assertRaises(dashboard_snapshot.SnapshotBuildTimeoutError):
                    dashboard_snapshot.load_dashboard_snapshot(30)
        finally:
            with dashboard_snapshot._SNAPSHOT_LOCK:
                dashboard_snapshot._SNAPSHOT_IN_FLIGHT.pop(key, None)

    def test_snapshot_partial_builder_shares_result_with_followers(self):
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        started = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def slow_build(*args, **kwargs):
            calls["n"] += 1
            started.set()
            release.wait(timeout=2)
            return {
                "days": 30,
                "codex_records": [], "codex_overview": None, "codex_models": [],
                "codex_status": {"status": "degraded", "status_label": "Degraded", "reason": "Codex timed out while reading local rollout data.", "partial": True},
                "opencode": {"overview": {"total_sessions": 1, "total_input": 10, "total_output": 20, "total_tokens": 30, "session_tokens": 30, "cache_read": 0, "cache_write": 0, "cache_total": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"}, "models": [], "daily_records": [], "history": []},
                "hermes_records": [], "hermes_overview": None, "hermes_models": [],
                "cursor_records": [], "cursor_overview": None, "cursor_models": [],
            }

        results = []
        errors = []
        def worker():
            try:
                results.append(dashboard_snapshot.load_dashboard_snapshot(30))
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(dashboard_snapshot, "_snapshot_key", return_value=("fixed-key-30",)):
            with mock.patch.object(dashboard_snapshot, "_build_snapshot", side_effect=slow_build):
                t1 = threading.Thread(target=worker)
                t1.start()
                self.assertTrue(started.wait(timeout=1))
                t2 = threading.Thread(target=worker)
                t3 = threading.Thread(target=worker)
                t2.start(); t3.start()
                time.sleep(0.05)
                release.set()
                t1.join(timeout=2); t2.join(timeout=2); t3.join(timeout=2)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 3)
        self.assertTrue(all((r.get("codex_status") or {}).get("partial") for r in results))
        self.assertEqual(calls["n"], 1)

    def test_snapshot_follower_receives_original_complete_result_after_cache_eviction(self):
        started = threading.Event()
        release = threading.Event()
        build_calls = {"count": 0}

        def slow_complete_build(days, start_ms, end_ms):
            build_calls["count"] += 1
            started.set()
            release.wait(timeout=2)
            return {
                "days": days,
                "codex_records": [{"session_id": "c1"}],
                "codex_overview": {"total_sessions": 1, "total_input": 5, "total_output": 5, "total_tokens": 10, "cache_read": 0, "cache_write": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"},
                "codex_models": [],
                "codex_status": {"status": "ok", "status_label": "Active source", "reason": None, "partial": False},
                "opencode": {"overview": {"total_sessions": 1, "total_input": 10, "total_output": 20, "total_tokens": 30, "session_tokens": 30, "cache_read": 0, "cache_write": 0, "cache_total": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"}, "models": [], "daily_records": [], "history": []},
                "hermes_records": [], "hermes_overview": None, "hermes_models": [],
                "cursor_records": [], "cursor_overview": None, "cursor_models": [],
            }

        original_wait = threading.Event.wait
        follower_joined = threading.Event()
        results = []
        errors = []

        def follower_wait(self, timeout=None):
            if timeout == 30:
                follower_joined.set()
            result = original_wait(self, timeout)
            if timeout == 30:
                # Simulate cache pressure evicting the completed snapshot before waiter consumes it.
                with dashboard_snapshot._SNAPSHOT_LOCK:
                    dashboard_snapshot._SNAPSHOT_CACHE.clear()
            return result

        def worker():
            try:
                results.append(dashboard_snapshot.load_dashboard_snapshot(30, None, None))
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(dashboard_snapshot, "_snapshot_key", return_value=("evict-key-30",)):
            with mock.patch.object(dashboard_snapshot, "_build_snapshot", side_effect=slow_complete_build):
                with mock.patch("dashboard.snapshot.threading.Event.wait", new=follower_wait):
                    builder = threading.Thread(target=worker)
                    builder.start()
                    self.assertTrue(started.wait(timeout=1))
                    follower = threading.Thread(target=worker)
                    follower.start()
                    try:
                        self.assertTrue(follower_joined.wait(timeout=1))
                    finally:
                        release.set()
                    builder.join(timeout=2)
                    follower.join(timeout=2)

        self.assertEqual(errors, [])
        self.assertEqual(build_calls["count"], 1)
        self.assertEqual(len(results), 2)
        self.assertTrue(all((r.get("codex_overview") or {}).get("total_sessions") == 1 for r in results))

    def test_overview_partial_builder_serves_followers_and_recovers(self):
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        started = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def build(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                started.set()
                release.wait(timeout=2)
                return {
                    "days": 30,
                    "codex_records": [], "codex_overview": None, "codex_models": [],
                    "codex_status": {"status": "degraded", "status_label": "Degraded", "reason": "Codex timed out while reading local rollout data.", "partial": True},
                    "opencode": {"overview": {"total_sessions": 1, "total_input": 10, "total_output": 20, "total_tokens": 30, "session_tokens": 30, "cache_read": 0, "cache_write": 0, "cache_total": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"}, "models": [], "daily_records": [], "history": []},
                    "hermes_records": [], "hermes_overview": None, "hermes_models": [],
                    "cursor_records": [], "cursor_overview": None, "cursor_models": [],
                }
            return {
                "days": 30,
                "codex_records": [{"session_id": "c1"}], "codex_overview": {"total_sessions": 1, "total_input": 5, "total_output": 5, "total_tokens": 10, "cache_read": 0, "cache_write": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"}, "codex_models": [],
                "codex_status": {"status": "ok", "status_label": "Active source", "reason": None, "partial": False},
                "opencode": {"overview": {"total_sessions": 1, "total_input": 10, "total_output": 20, "total_tokens": 30, "session_tokens": 30, "cache_read": 0, "cache_write": 0, "cache_total": 0, "first_session": "2026-05-30", "last_session": "2026-05-30"}, "models": [], "daily_records": [], "history": []},
                "hermes_records": [], "hermes_overview": None, "hermes_models": [],
                "cursor_records": [], "cursor_overview": None, "cursor_models": [],
            }

        responses = []
        errors = []

        def worker():
            try:
                client = dashboard_app.app.test_client()
                responses.append(client.get('/api/overview?days=30'))
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(dashboard_snapshot, "_snapshot_key", return_value=("fixed-key-30",)):
            with mock.patch.object(dashboard_snapshot, "_build_snapshot", side_effect=build):
                t1 = threading.Thread(target=worker)
                t1.start()
                self.assertTrue(started.wait(timeout=1))
                t2 = threading.Thread(target=worker)
                t3 = threading.Thread(target=worker)
                t2.start(); t3.start()
                time.sleep(0.05)
                release.set()
                t1.join(timeout=2); t2.join(timeout=2); t3.join(timeout=2)

                self.assertEqual(errors, [])
                self.assertEqual(len(responses), 3)
                payloads = [r.get_json() for r in responses]
                self.assertTrue(all(r.status_code == 200 for r in responses))
                self.assertTrue(all(p.get('partial') is True for p in payloads))
                self.assertTrue(all('timed out' in (p.get('source_warning') or '').lower() for p in payloads))

                # Fresh request after partial build should recover (partial not cached).
                r4 = self.client.get('/api/overview?days=30')
                self.assertEqual(r4.status_code, 200)
                p4 = r4.get_json()
                self.assertNotEqual(p4.get('partial'), True)
                codex = {s['id']: s for s in p4.get('tool_sources', [])}.get('codex', {})
                self.assertNotIn('timed out', (codex.get('metrics_note') or '').lower())
                self.assertEqual(codex.get('sessions'), 1)
                self.assertEqual(p4.get('total_sessions'), 2)

        self.assertEqual(calls["n"], 2)

    def test_overview_snapshot_wait_timeout_returns_retryable_503(self):
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        key = dashboard_snapshot._snapshot_key(30, None, None)
        held = threading.Event()
        with dashboard_snapshot._SNAPSHOT_LOCK:
            dashboard_snapshot._SNAPSHOT_IN_FLIGHT[key] = {"event": held, "result": None, "error": None}

        real_wait = threading.Event.wait

        def fast_wait(self, timeout=None):
            return real_wait(self, 0.01)

        try:
            with mock.patch.object(threading.Event, "wait", autospec=True, side_effect=fast_wait):
                response = self.client.get('/api/overview?days=30')
        finally:
            with dashboard_snapshot._SNAPSHOT_LOCK:
                dashboard_snapshot._SNAPSHOT_IN_FLIGHT.pop(key, None)

        self.assertEqual(response.status_code, 503)
        payload = response.get_json()
        self.assertTrue(payload.get('retryable'))
        self.assertIn('retry', (payload.get('error') or '').lower())

    def test_dashboard_snapshot_refreshes_relative_ranges_when_time_bucket_changes(self):
        dashboard_snapshot.clear_dashboard_snapshot_cache()

        with mock.patch("dashboard.snapshot.time.time") as mock_time, mock.patch.object(
            dashboard_snapshot, "_build_snapshot", wraps=dashboard_snapshot._build_snapshot
        ) as build_snapshot:
            mock_time.return_value = 1000.0
            first = dashboard_snapshot.load_dashboard_snapshot(30)
            second = dashboard_snapshot.load_dashboard_snapshot(30)
            mock_time.return_value = 1300.0
            third = dashboard_snapshot.load_dashboard_snapshot(30)

        self.assertEqual(build_snapshot.call_count, 2)
        self.assertIs(first, second)
        self.assertIsNot(first, third)

    def test_dashboard_snapshot_is_reused_across_dashboard_endpoints(self):
        with mock.patch.object(dashboard_snapshot, "_build_snapshot", wraps=dashboard_snapshot._build_snapshot) as build_snapshot:
            overview = self.client.get('/api/overview?days=30')
            models = self.client.get('/api/models?days=30')
            daily = self.client.get('/api/daily?days=30&top_n=8')
            history = self.client.get('/api/usage-history?limit=30')

        self.assertEqual(overview.status_code, 200)
        self.assertEqual(models.status_code, 200)
        self.assertEqual(daily.status_code, 200)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(build_snapshot.call_count, 2)

    def test_daily_top_eight_and_other_have_distinct_colors(self):
        rows = [{
            'date': '2026-05-29', 'chart_model_id': f'p/model-{i}',
            'label': f'model-{i}', 'model_id': f'model-{i}', 'provider': 'p',
            'sessions': 1, 'messages': 1, 'tokens_input': 10 - i,
            'tokens_output': 0, 'tokens_total': 10 - i,
            'cache_read': 1, 'cache_write': 0,
        } for i in range(9)]
        payload = build_daily_from_model_records(rows, 8, None, None)
        models = payload['models']
        self.assertEqual([m['id'] for m in models], [f'p/model-{i}' for i in range(8)] + ['other'])
        self.assertNotIn(models[-1]['color'], [m['color'] for m in models[:-1]])
        self.assertEqual(payload['data']['2026-05-29']['other']['tokens_effective_total'], 3)
        self.assertEqual(models[-1]['tokens_effective_total'], 3)

        simulated = self.client.get('/api/daily?simulate=1&days=7&top_n=8').get_json()
        self.assertEqual(len(simulated['models']), 9)
        self.assertEqual(simulated['models'][-1]['id'], 'other')
        self.assertEqual(simulated['models'][-1]['color'], models[-1]['color'])
        self.assertNotIn(simulated['models'][-1]['color'], [m['color'] for m in simulated['models'][:-1]])

    def test_daily_other_zero_bucket_preserves_cache_fields(self):
        payload = build_daily_from_model_records([
            {
                'date': '2026-05-29',
                'chart_model_id': 'provider/top-model',
                'label': 'top-model',
                'model_id': 'top-model',
                'provider': 'provider',
                'sessions': 1,
                'messages': 1,
                'tokens_input': 1000,
                'tokens_output': 500,
                'tokens_total': 1500,
                'cache_read': 100,
                'cache_write': 25,
            },
            {
                'date': '2026-05-30',
                'chart_model_id': 'provider/other-model',
                'label': 'other-model',
                'model_id': 'other-model',
                'provider': 'provider',
                'sessions': 1,
                'messages': 1,
                'tokens_input': 100,
                'tokens_output': 50,
                'tokens_total': 150,
                'cache_read': 10,
                'cache_write': 5,
            },
        ], top_n=1, selected_model_id=None, selected_tool_id=None)
        other = payload['data']['2026-05-29']['other']

        self.assertEqual(other['tokens_total'], 0)
        self.assertEqual(other['cache_read'], 0)
        self.assertEqual(other['cache_write'], 0)

    def test_daily_sparse_models_keep_zero_buckets_and_selection_semantics(self):
        def row(day, model, total, cache=0):
            return {
                'date': day, 'chart_model_id': f'p/{model}', 'label': model,
                'model_id': model, 'provider': 'p', 'sessions': 1, 'messages': 1,
                'tokens_input': total, 'tokens_output': 0, 'tokens_total': total,
                'cache_read': cache, 'cache_write': 0,
            }

        rows = [row('2026-01-01', 'a', 20), row('2026-01-02', 'b', 10, 10),
                row('2026-01-03', 'c', 5)]
        zero = dict.fromkeys(('sessions', 'messages', 'tokens_input', 'tokens_output',
                              'tokens_total', 'tokens_effective_total', 'cache_read', 'cache_write'), 0)
        payload = build_daily_from_model_records(rows, 1, None, None)
        self.assertEqual([model['id'] for model in payload['models']], ['p/a', 'other'])
        self.assertEqual(payload['other_count'], 2)
        self.assertEqual(payload['data']['2026-01-02']['p/a'], zero)
        self.assertEqual(payload['data']['2026-01-01']['other'], zero)
        self.assertEqual(payload['data']['2026-01-02']['other']['cache_read'], 10)
        self.assertEqual(payload['models'][1]['tokens_effective_total'], 25)

        selected = build_daily_from_model_records(rows, 1, 'p/b', None)
        self.assertEqual(selected['selected_model_id'], 'p/b')
        self.assertEqual(selected['models'][0]['rank'], 2)
        self.assertEqual(selected['data']['2026-01-01']['p/b'], zero)
        self.assertNotIn('other', selected['data']['2026-01-03'])

        missing = build_daily_from_model_records(rows, 1, 'p/missing', None)
        self.assertIsNone(missing['selected_model_id'])
        self.assertEqual(missing['other_count'], 0)
        self.assertNotIn('other', missing['data']['2026-01-02'])

    def test_daily_api_adds_bounded_calendar_dates_without_dense_model_buckets(self):
        def row(day, model, total):
            return {
                'date': day,
                'chart_model_id': f'p/{model}',
                'label': model,
                'model_id': model,
                'provider': 'p',
                'sessions': 1,
                'messages': 1,
                'tokens_input': total,
                'tokens_output': 0,
                'tokens_total': total,
                'cache_read': 0,
                'cache_write': 0,
            }

        rows = [
            row('2026-01-01', 'a', 100),
            row('2026-01-01', 'b', 80),
            row('2026-01-01', 'c', 60),
            row('2026-01-01', 'd', 40),
            row('2026-01-03', 'a', 5),
        ]
        snapshot = {
            'opencode': {'overview': {'source_available': True}},
            'codex_status': {'partial': False},
        }

        payload = self._daily_payload_for_snapshot(
            snapshot,
            rows,
            'from=2026-01-01&to=2026-01-03&top_n=3',
        )

        self.assertEqual(payload['date_axis'], 'calendar')
        self.assertEqual(payload['dates'], ['2026-01-01', '2026-01-02', '2026-01-03'])
        self.assertEqual(payload['data']['2026-01-02'], {})
        self.assertEqual(payload['data']['2026-01-01']['other']['tokens_total'], 40)

        all_time = self._daily_payload_for_snapshot(snapshot, rows, 'days=all&top_n=3')
        self.assertEqual(all_time['date_axis'], 'calendar')
        self.assertEqual(all_time['dates'], ['2026-01-01', '2026-01-02', '2026-01-03'])
        self.assertEqual(all_time['data']['2026-01-02'], {})

    def test_daily_api_includes_empty_calendar_days_for_complete_fixture(self):
        snapshot = {
            'opencode': {'overview': {'source_available': True}},
            'codex_status': {'partial': False},
        }
        payload = self._daily_payload_for_snapshot(
            snapshot,
            [],
            'from=2026-01-01&to=2026-01-03',
        )

        self.assertEqual(payload['date_axis'], 'calendar')
        self.assertEqual(payload['dates'], ['2026-01-01', '2026-01-02', '2026-01-03'])
        self.assertEqual(payload['models'], [])
        self.assertEqual(payload['data'], {
            '2026-01-01': {},
            '2026-01-02': {},
            '2026-01-03': {},
        })
        all_time = self._daily_payload_for_snapshot(snapshot, [], 'days=all')
        self.assertEqual(all_time['date_axis'], 'observed')
        self.assertEqual(all_time['dates'], [])

    def test_daily_api_keeps_incomplete_calendar_cells_unknown(self):
        rows = [{
            'date': '2026-01-01',
            'chart_model_id': 'p/a',
            'label': 'a',
            'model_id': 'a',
            'provider': 'p',
            'sessions': 1,
            'messages': 1,
            'tokens_input': 100,
            'tokens_output': 0,
            'tokens_total': 100,
            'cache_read': 0,
            'cache_write': 0,
        }, {
            'date': '2026-01-01',
            'chart_model_id': 'p/b',
            'label': 'b',
            'model_id': 'b',
            'provider': 'p',
            'sessions': 1,
            'messages': 1,
            'tokens_input': 25,
            'tokens_output': 0,
            'tokens_total': 25,
            'cache_read': 0,
            'cache_write': 0,
        }, {
            'date': '2026-01-03',
            'chart_model_id': 'p/a',
            'label': 'a',
            'model_id': 'a',
            'provider': 'p',
            'sessions': 1,
            'messages': 1,
            'tokens_input': 50,
            'tokens_output': 0,
            'tokens_total': 50,
            'cache_read': 0,
            'cache_write': 0,
        }]
        query = 'from=2026-01-01&to=2026-01-03'

        for snapshot in (
            {
                'opencode': {'overview': {'source_available': True}},
                'codex_status': {'partial': True},
            },
            {
                'opencode': {'overview': {'source_available': False}},
                'codex_status': {'partial': False},
            },
        ):
            with self.subTest(snapshot=snapshot):
                payload = self._daily_payload_for_snapshot(snapshot, rows, query)
                self.assertEqual(payload['date_axis'], 'calendar_partial')
                self.assertEqual(payload['dates'], ['2026-01-01', '2026-01-02', '2026-01-03'])
                self.assertEqual(payload['data']['2026-01-02'], {})
                self.assertNotIn('p/b', payload['data']['2026-01-03'])

        selected_opencode = self._daily_payload_for_snapshot(
            {
                'opencode': {'overview': {'source_available': True}},
                'codex_status': {'partial': True},
            },
            rows,
            f'{query}&tool_id=opencode',
        )
        self.assertEqual(selected_opencode['date_axis'], 'calendar')
        self.assertEqual(selected_opencode['dates'], ['2026-01-01', '2026-01-02', '2026-01-03'])
        self.assertEqual(selected_opencode['data']['2026-01-03']['p/b']['tokens_total'], 0)

    def test_daily_calendar_axis_rejects_ranges_over_ten_years(self):
        self.assertIsNone(calendar_daily_dates(
            datetime.date(2000, 1, 1),
            datetime.date(2011, 1, 1),
        ))

    def test_daily_ordering_uses_effective_tokens(self):
        payload = build_daily_from_model_records([
            {
                'date': '2026-05-30',
                'chart_model_id': 'provider/high-cache',
                'label': 'high-cache',
                'model_id': 'high-cache',
                'provider': 'provider',
                'sessions': 1,
                'messages': 1,
                'tokens_input': 900,
                'tokens_output': 100,
                'tokens_total': 1000,
                'cache_read': 7_000,
                'cache_write': 25,
            },
            {
                'date': '2026-05-30',
                'chart_model_id': 'provider/high-total',
                'label': 'high-total',
                'model_id': 'high-total',
                'provider': 'provider',
                'sessions': 1,
                'messages': 1,
                'tokens_input': 6_000,
                'tokens_output': 700,
                'tokens_total': 6_700,
                'cache_read': 10,
                'cache_write': 5,
            },
        ], top_n=1, selected_model_id=None, selected_tool_id=None)

        self.assertEqual(payload['models'][0]['id'], 'provider/high-cache')


    def _write_codex_fixture(
        self,
        *,
        created_ms: int | None = None,
        updated_ms: int | None = None,
        thread_id: str = "codex-1",
        title: str = "Codex adapter spike",
        include_preview: bool = True,
        model_provider: str = "openai",
        model_id: str = "gpt-5.5",
        events: list[dict] | None = None,
    ) -> None:
        state = Path(self.tmpdir.name) / "codex-state.sqlite"
        if state.exists():
            state.unlink()
        rollout = Path(self.tmpdir.name) / f"{thread_id}-rollout.jsonl"
        created_ms = created_ms if created_ms is not None else int(time.time() * 1000) - 3600000
        updated_ms = updated_ms if updated_ms is not None else created_ms + 120000
        if events is None:
            events = [
                {
                    "timestamp_ms": created_ms + 30000,
                    "total": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                    "delta": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                },
                {
                    "timestamp_ms": updated_ms,
                    "total": {"input_tokens": 1500, "cached_input_tokens": 400, "output_tokens": 225},
                    "delta": {"input_tokens": 500, "cached_input_tokens": 150, "output_tokens": 100},
                },
            ]
        lines = [json.dumps({
            "timestamp": self._codex_timestamp(created_ms),
            "type": "session_meta",
            "payload": {"id": thread_id},
        })]
        lines.extend(self._codex_event_line(event) for event in events)
        rollout.write_text('\n'.join(lines) + '\n')
        conn = sqlite3.connect(state)
        preview_column = ",\n                preview TEXT NOT NULL DEFAULT ''" if include_preview else ""
        conn.execute(
            f"""
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                created_at_ms INTEGER,
                updated_at_ms INTEGER,
                source TEXT NOT NULL,
                model_provider TEXT NOT NULL,
                cwd TEXT NOT NULL,
                title TEXT NOT NULL,
                tokens_used INTEGER NOT NULL DEFAULT 0{preview_column},
                model TEXT
            )
            """
        )
        if include_preview:
            conn.execute(
                """
                INSERT INTO threads (
                    id, rollout_path, created_at, updated_at, created_at_ms, updated_at_ms,
                    source, model_provider, cwd, title, tokens_used, preview, model
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id, str(rollout), created_ms // 1000, updated_ms // 1000, created_ms, updated_ms,
                    "cli", model_provider, "/tmp/codex-project", title, 1725, "Codex adapter spike", model_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO threads (
                    id, rollout_path, created_at, updated_at, created_at_ms, updated_at_ms,
                    source, model_provider, cwd, title, tokens_used, model
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id, str(rollout), created_ms // 1000, updated_ms // 1000, created_ms, updated_ms,
                    "cli", model_provider, "/tmp/codex-project", title, 1725, model_id,
                ),
            )
        conn.commit()
        conn.close()
        dashboard_config.CODEX_STATE_PATH = str(state)
        dashboard_config.CODEX_SOURCE_PATH = str(state)
        self.codex_rollout_path = rollout

    def test_codex_rollout_cache_reuses_usage_across_ranges(self):
        self._write_codex_fixture(thread_id="codex-cache-reuse")
        lines = self.codex_rollout_path.read_text(encoding="utf-8").splitlines()
        usage_event = json.loads(lines[1])
        usage_event["conversation"] = "private rollout text"
        lines[1] = json.dumps(usage_event)
        self.codex_rollout_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        parser = dashboard_codex._parse_codex_usage_events
        with mock.patch.object(dashboard_codex, "_parse_codex_usage_events", wraps=parser) as parse:
            seven_day_records = dashboard_sources.codex_records(days=7)
            thirty_day_records = dashboard_sources.codex_records(days=30)

        self.assertEqual(seven_day_records, thirty_day_records)
        self.assertEqual(parse.call_count, 1)
        conn = sqlite3.connect(dashboard_config.CODEX_ROLLOUT_CACHE_PATH)
        try:
            cached_path, cached_events = conn.execute(
                "SELECT path, events_json FROM rollout_usage"
            ).fetchone()
        finally:
            conn.close()
        expected_cache_key = hashlib.sha256(
            os.fsencode(os.path.abspath(self.codex_rollout_path) + "\0" + dashboard_codex_rollout_cache._timezone_fingerprint())
        ).hexdigest()
        self.assertEqual(cached_path, expected_cache_key)
        self.assertNotIn("private rollout text", cached_events)
        self.assertNotIn("conversation", cached_events)
        self.assertEqual(Path(dashboard_config.CODEX_ROLLOUT_CACHE_PATH).stat().st_mode & 0o077, 0)

    def test_codex_rollout_cache_invalidates_appended_and_replaced_files(self):
        # One anchor for every event in this test, at a fixed local midday so
        # no event can fall on a different calendar day: records are grouped
        # by day, and deriving events from the wall clock made the assertions
        # depend on when the suite ran (they failed across midnight).
        anchor = (datetime.datetime.now() - datetime.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        base_ms = int(anchor.timestamp() * 1000)
        self._write_codex_fixture(thread_id="codex-cache-invalidation", created_ms=base_ms, updated_ms=base_ms + 120000)
        parser = dashboard_codex._parse_codex_usage_events
        with mock.patch.object(dashboard_codex, "_parse_codex_usage_events", wraps=parser) as parse:
            dashboard_sources.codex_records(days=30)
            self.assertEqual(parse.call_count, 1)

            appended = {
                "timestamp_ms": base_ms + 180000,
                "total": {"input_tokens": 1700, "cached_input_tokens": 450, "output_tokens": 300},
                "delta": {"input_tokens": 200, "cached_input_tokens": 50, "output_tokens": 75},
            }
            with self.codex_rollout_path.open("a", encoding="utf-8") as handle:
                handle.write(self._codex_event_line(appended) + "\n")
            appended_records = dashboard_sources.codex_records(days=30)
            self.assertEqual(parse.call_count, 2)
            self.assertEqual(appended_records[0]["tokens_total"], 1550)

            replacement = Path(self.tmpdir.name) / "replacement-rollout.jsonl"
            replacement.write_text(
                self._codex_event_line({
                    "timestamp_ms": base_ms + 240000,
                    "total": {"input_tokens": 300, "cached_input_tokens": 50, "output_tokens": 25},
                    "delta": {"input_tokens": 300, "cached_input_tokens": 50, "output_tokens": 25},
                }) + "\n",
                encoding="utf-8",
            )
            os.replace(replacement, self.codex_rollout_path)
            replaced_records = dashboard_sources.codex_records(days=30)
            self.assertEqual(parse.call_count, 3)
            self.assertEqual(replaced_records[0]["tokens_total"], 275)

    def test_codex_rollout_cache_skips_malformed_lines_and_drops_missing_files(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(thread_id="codex-cache-missing", events=[])
        valid_event = self._codex_event_line({
            "timestamp_ms": now_ms - 60000,
            "kind": "token_usage_record",
            "response_id": "valid-after-malformed",
            "total": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 13},
            "delta": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 13},
        })
        malformed_key_line = (
            '{["bad"]:0,"payload":{"type":"task_complete","info":'
            '{"total_token_usage":{"input_tokens":1,"output_tokens":1}}}}'
        )
        self.codex_rollout_path.write_text(
            '{"type":"event_msg","payload":{"total_token_usage":\n'
            + malformed_key_line
            + "\n"
            + valid_event
            + "\n",
            encoding="utf-8",
        )

        parser = dashboard_codex._parse_codex_usage_events
        with mock.patch.object(dashboard_codex, "_parse_codex_usage_events", wraps=parser) as parse:
            first = dashboard_sources.codex_records(days=30)
            second = dashboard_sources.codex_records(days=30)
            self.assertEqual(first, second)
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["tokens_total"], 73)
            self.assertEqual(parse.call_count, 1)

            cache_conn = sqlite3.connect(dashboard_config.CODEX_ROLLOUT_CACHE_PATH)
            try:
                cache_conn.execute("UPDATE rollout_usage SET events_json = 'broken-cache-json'")
                cache_conn.commit()
            finally:
                cache_conn.close()
            recovered = dashboard_sources.codex_records(days=30)
            self.assertEqual(recovered, first)
            self.assertEqual(parse.call_count, 2)

            self.codex_rollout_path.unlink()
            self.assertEqual(dashboard_sources.codex_records(days=30), [])
            # A missing file still goes through the parser once (which finds
            # nothing): a signature error must never be mistaken for absence.
            self.assertEqual(parse.call_count, 3)

        conn = sqlite3.connect(dashboard_config.CODEX_ROLLOUT_CACHE_PATH)
        try:
            remaining = conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(remaining, 0)

    def test_codex_rollout_cache_reparses_invalid_event_shapes(self):
        self._write_codex_fixture(thread_id="codex-cache-invalid-event")
        parser = dashboard_codex._parse_codex_usage_events
        with mock.patch.object(dashboard_codex, "_parse_codex_usage_events", wraps=parser) as parse:
            expected = dashboard_sources.codex_records(days=30)
            self.assertEqual(parse.call_count, 1)

            conn = sqlite3.connect(dashboard_config.CODEX_ROLLOUT_CACHE_PATH)
            try:
                cached_json = conn.execute(
                    "SELECT events_json FROM rollout_usage"
                ).fetchone()[0]
            finally:
                conn.close()
            cached_events = json.loads(cached_json)
            first_event = cached_events[0]
            invalid_payloads = [
                '[{"total":"bad"}]',
                json.dumps([
                    {
                        **first_event,
                        "total": {
                            **first_event["total"],
                            "raw_input_tokens": "bad",
                        },
                    },
                    *cached_events[1:],
                ]),
                json.dumps([
                    {**first_event, "response_id": []},
                    *cached_events[1:],
                ]),
                json.dumps([
                    {
                        **first_event,
                        "timestamp_ms": dashboard_codex_rollout_cache.MAX_TIMESTAMP_MS + 1,
                    },
                    *cached_events[1:],
                ]),
            ]

            for index, events_json in enumerate(invalid_payloads, start=1):
                with self.subTest(index=index):
                    conn = sqlite3.connect(dashboard_config.CODEX_ROLLOUT_CACHE_PATH)
                    try:
                        conn.execute(
                            "UPDATE rollout_usage SET events_json = ?",
                            (events_json,),
                        )
                        conn.commit()
                    finally:
                        conn.close()

                    self.assertEqual(dashboard_sources.codex_records(days=30), expected)
                    self.assertEqual(parse.call_count, index + 1)
                    self.assertEqual(dashboard_sources.codex_records(days=30), expected)
                    self.assertEqual(parse.call_count, index + 1)

    def test_codex_rollout_parser_normalizes_unhashable_response_id(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(thread_id="codex-cache-invalid-response-id", events=[])
        self.codex_rollout_path.write_text(
            self._codex_event_line({
                "timestamp_ms": now_ms - 60000,
                "kind": "token_usage_record",
                "response_id": ["not-a-string"],
                "total": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 13},
                "delta": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 13},
            })
            + "\n",
            encoding="utf-8",
        )

        parser = dashboard_codex._parse_codex_usage_events
        with mock.patch.object(dashboard_codex, "_parse_codex_usage_events", wraps=parser) as parse:
            first = dashboard_sources.codex_records(days=30)
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["tokens_total"], 73)
            self.assertEqual(dashboard_sources.codex_records(days=30), first)
            self.assertEqual(parse.call_count, 1)

        conn = sqlite3.connect(dashboard_config.CODEX_ROLLOUT_CACHE_PATH)
        try:
            cached_json = conn.execute(
                "SELECT events_json FROM rollout_usage"
            ).fetchone()[0]
        finally:
            conn.close()
        cached_events = json.loads(cached_json)
        self.assertIsNone(cached_events[0]["response_id"])
        self.assertTrue(dashboard_codex_rollout_cache._is_cached_events(cached_events))

    def test_codex_rollout_parser_normalizes_malformed_selected_types(self):
        self._write_codex_fixture(thread_id="codex-cache-malformed-selected-types", events=[])
        malformed_event = json.dumps({
            "timestamp": float("inf"),
            "type": "event_msg",
            "payload": {
                "type": ["not-a-string"],
                "response_id": ["not-a-string"],
                "info": {
                    "total_token_usage": {
                        "input_tokens": float("inf"),
                        "output_tokens": 9,
                    },
                },
            },
        })
        self.codex_rollout_path.write_text(malformed_event + "\n", encoding="utf-8")

        events = dashboard_codex._parse_codex_usage_events(str(self.codex_rollout_path))

        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["timestamp_ms"])
        self.assertIsNone(events[0]["response_id"])
        self.assertEqual(events[0]["kind"], "event_msg")
        self.assertEqual(events[0]["total"], {
            "raw_input_tokens": None,
            "output_tokens": 9,
            "cache_read_tokens": None,
        })
        self.assertTrue(dashboard_codex_rollout_cache._is_cached_events(events))

    def test_codex_rollout_parser_skips_oversized_numeric_timestamp_strings(self):
        self._write_codex_fixture(thread_id="codex-oversized-timestamp-string", events=[])
        now_ms = int(time.time() * 1000)
        event = json.loads(self._codex_event_line({
            "timestamp_ms": now_ms - 60000,
            "kind": "task_complete",
            "response_id": "oversized-time",
            "total": {"input_tokens": 20, "cached_input_tokens": 0, "output_tokens": 3},
            "delta": {"input_tokens": 20, "cached_input_tokens": 0, "output_tokens": 3},
        }))
        event["timestamp"] = "9" * 5000
        valid_event = self._codex_event_line({
            "timestamp_ms": now_ms - 30000,
            "kind": "task_complete",
            "response_id": "valid-after-oversized-time",
            "total": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 13},
            "delta": {"input_tokens": 60, "cached_input_tokens": 20, "output_tokens": 10},
        })
        self.codex_rollout_path.write_text(
            json.dumps(event) + "\n" + valid_event + "\n",
            encoding="utf-8",
        )

        events = dashboard_codex._parse_codex_usage_events(str(self.codex_rollout_path))

        self.assertEqual(len(events), 2)
        self.assertIsNone(events[0]["timestamp_ms"])
        self.assertIsNotNone(events[1]["timestamp_ms"])

    def test_codex_records_handles_out_of_range_numeric_timestamp_all_time(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(thread_id="codex-out-of-range-timestamp", events=[])
        event = json.loads(self._codex_event_line({
            "timestamp_ms": now_ms - 60000,
            "kind": "task_complete",
            "response_id": "out-of-range-time",
            "total": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 13},
            "delta": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 13},
        }))
        event["timestamp"] = 1e300
        self.codex_rollout_path.write_text(json.dumps(event) + "\n", encoding="utf-8")

        records = dashboard_sources.codex_records(days=None)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["tokens_total"], 73)
        self.assertEqual(records[0]["date"], records[0]["updated"][:10])
        conn = sqlite3.connect(dashboard_config.CODEX_ROLLOUT_CACHE_PATH)
        try:
            cached_events = json.loads(conn.execute(
                "SELECT events_json FROM rollout_usage"
            ).fetchone()[0])
        finally:
            conn.close()
        self.assertIsNone(cached_events[0]["timestamp_ms"])
        self.assertTrue(dashboard_codex_rollout_cache._is_cached_events(cached_events))

    def test_codex_rollout_cache_enforces_entry_and_byte_limits(self):
        cache_path = Path(self.tmpdir.name) / "bounded-rollout-cache.sqlite3"
        rollout_paths = [Path(self.tmpdir.name) / f"cache-entry-{index}.jsonl" for index in range(2)]
        for path in rollout_paths:
            path.write_text("fixture", encoding="utf-8")

        def events_for(value):
            return [{
                "timestamp_ms": value + 1,
                "total": {
                    "raw_input_tokens": value,
                    "output_tokens": None,
                    "cache_read_tokens": None,
                },
                "delta": None,
                "response_id": None,
                "kind": "fixture",
            }]

        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_ENTRIES", 1):
            with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
                for index, path in enumerate(rollout_paths):
                    cache.get_or_parse(path, lambda _path, value=index: events_for(value))

        conn = sqlite3.connect(cache_path)
        try:
            cached_count = conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(cached_count, 1)

        concurrent_cache_path = Path(self.tmpdir.name) / "concurrent-rollout-cache.sqlite3"
        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_ENTRIES", 1):
            with mock.patch.object(dashboard_codex_rollout_cache, "COMMIT_EVERY_WRITES", 1):
                first_cache = dashboard_codex_rollout_cache.CodexRolloutCache(concurrent_cache_path)
                second_cache = dashboard_codex_rollout_cache.CodexRolloutCache(concurrent_cache_path)
                try:
                    first_cache.get_or_parse(rollout_paths[0], lambda _path: events_for(1))
                    second_cache.get_or_parse(rollout_paths[1], lambda _path: events_for(2))
                finally:
                    first_cache.close()
                    second_cache.close()
        conn = sqlite3.connect(concurrent_cache_path)
        try:
            concurrent_entry_count = conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(concurrent_entry_count, 1)

        byte_cache_path = Path(self.tmpdir.name) / "bounded-byte-cache.sqlite3"
        single_entry_bytes = len(json.dumps(events_for(0), separators=(",", ":")))
        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_ENTRIES", 10):
            with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_BYTES", single_entry_bytes):
                with dashboard_codex_rollout_cache.CodexRolloutCache(byte_cache_path) as cache:
                    for index, path in enumerate(rollout_paths):
                        cache.get_or_parse(path, lambda _path, value=index: events_for(value))
        conn = sqlite3.connect(byte_cache_path)
        try:
            byte_count, entry_count = conn.execute(
                "SELECT COALESCE(SUM(length(events_json)), 0), COUNT(*) FROM rollout_usage"
            ).fetchone()
        finally:
            conn.close()
        self.assertLessEqual(byte_count, single_entry_bytes)
        self.assertEqual(entry_count, 1)

        oversized_cache_path = Path(self.tmpdir.name) / "oversized-rollout-cache.sqlite3"
        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_EVENT_CACHE_BYTES", 1):
            with dashboard_codex_rollout_cache.CodexRolloutCache(oversized_cache_path) as cache:
                cache.get_or_parse(rollout_paths[0], lambda _path: events_for(0))
        conn = sqlite3.connect(oversized_cache_path)
        try:
            oversized_count = conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(oversized_count, 0)

    def test_codex_rollout_cache_commits_completed_entries_before_kill(self):
        cache_path = Path(self.tmpdir.name) / "partial-progress.sqlite3"
        first_rollout = Path(self.tmpdir.name) / "first-rollout.jsonl"
        slow_rollout = Path(self.tmpdir.name) / "slow-rollout.jsonl"
        first_rollout.write_text("first", encoding="utf-8")
        slow_rollout.write_text("slow", encoding="utf-8")
        first_events = [{"timestamp_ms": 100, "total": {"raw_input_tokens": 1, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "task_complete"}]
        seen_during_parse = []

        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        cache.get_or_parse(first_rollout, lambda _path: first_events)

        def killed_parser(_path):
            # Worker is killed mid-parse: completed work must already be durable.
            conn = sqlite3.connect(cache_path)
            try:
                seen_during_parse.append(conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0])
            finally:
                conn.close()
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            cache.get_or_parse(slow_rollout, killed_parser)
        cache._disable()
        self.assertEqual(seen_during_parse, [1])

        parser_calls = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            reused = cache.get_or_parse(
                first_rollout,
                lambda path: parser_calls.append(path) or [],
            )
        self.assertEqual(reused, first_events)
        self.assertEqual(parser_calls, [])

    def test_codex_rollout_cache_revalidates_entries_after_ttl(self):
        cache_path = Path(self.tmpdir.name) / "ttl.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "ttl-rollout.jsonl"
        rollout_path.write_text("original", encoding="utf-8")
        cached_events = [{"timestamp_ms": 200, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "task_complete"}]
        fresh_events = [{"timestamp_ms": 300, "total": {"raw_input_tokens": 7, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "task_complete"}]

        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            self.assertEqual(cache.get_or_parse(rollout_path, lambda _path: cached_events), cached_events)

        conn = sqlite3.connect(cache_path)
        try:
            conn.execute(
                "UPDATE rollout_usage SET parsed_at_ns = ?",
                (time.time_ns() - (dashboard_codex_rollout_cache.CACHE_ENTRY_TTL_SECONDS + 1) * 1_000_000_000,),
            )
            conn.commit()
        finally:
            conn.close()

        parser_calls = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            result = cache.get_or_parse(rollout_path, lambda path: parser_calls.append(path) or fresh_events)
        self.assertEqual(result, fresh_events)
        self.assertEqual(parser_calls, [str(rollout_path)])

    def test_codex_rollout_cache_reparses_entries_with_malformed_expiry(self):
        cache_path = Path(self.tmpdir.name) / "malformed-expiry.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "malformed-expiry.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 200, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "task_complete"}]

        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: events)
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("UPDATE rollout_usage SET parsed_at_ns = 'bad'")
            conn.commit()
        finally:
            conn.close()

        parser_calls = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            result = cache.get_or_parse(rollout_path, lambda path: parser_calls.append(path) or events)
        self.assertEqual(result, events)
        self.assertEqual(parser_calls, [str(rollout_path)])

    def test_codex_rollout_cache_prunes_concurrent_instances_before_commit(self):
        cache_path = Path(self.tmpdir.name) / "concurrent-prune.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "concurrent-prune.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")

        def events_for(value):
            return [{"timestamp_ms": value + 1, "total": {"raw_input_tokens": value, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]

        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_ENTRIES", 1):
            # A clock that stands still just after the open: the store below then
            # deterministically takes the time-based prune branch (the flaky
            # path), whatever the machine's real speed.
            opened_at = time.monotonic()
            current = [opened_at]
            with mock.patch.object(dashboard_codex_rollout_cache.time, "monotonic", side_effect=lambda: current[0]):
                cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            try:
                # Another instance committed a row this instance's counts never saw.
                other = sqlite3.connect(cache_path)
                try:
                    other.execute(
                        f"INSERT INTO {dashboard_codex_rollout_cache._TABLE} "
                        "(path, device, inode, size, mtime_ns, ctime_ns, events_json, events_bytes, parsed_at_ns) "
                        "VALUES ('other-instance', 0, 0, 0, 0, 0, '[]', 2, 1)"
                    )
                    other.commit()
                finally:
                    other.close()
                current[0] = opened_at + 1.0
                with mock.patch.object(dashboard_codex_rollout_cache, "_PRUNE_TARGET_RATIO", 0.5), \
                        mock.patch.object(dashboard_codex_rollout_cache.time, "monotonic", side_effect=lambda: current[0]):
                    cache._store("own-entry", (0, 1, 0, 0, 0), '[{"a": 1}]')
                # The concurrent row pushes the cache over the cap, so the store
                # must prune it. That prune can commit this instance's write, which
                # legitimately resets _pending_writes; the durable proof is that
                # the fresh row survived and the concurrent one was evicted.
                self.assertEqual(cache._pending_writes, 0)
                conn = sqlite3.connect(cache_path)
                try:
                    paths = {row[0] for row in conn.execute("SELECT path FROM rollout_usage")}
                finally:
                    conn.close()
                self.assertIn("own-entry", paths)
                self.assertNotIn("other-instance", paths)

                def killed_parser(_path):
                    raise KeyboardInterrupt

                with self.assertRaises(KeyboardInterrupt):
                    cache.get_or_parse(rollout_path, killed_parser)

                conn = sqlite3.connect(cache_path)
                try:
                    committed = conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0]
                finally:
                    conn.close()
                # The forced pre-parse commit must prune back to the cap, not just commit.
                self.assertLessEqual(committed, 1)
            finally:
                cache._disable()

    def test_codex_rollout_cache_keeps_newer_entry_from_older_parse(self):
        cache_path = Path(self.tmpdir.name) / "older-parse.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "older-parse.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            key = str(rollout_path)
            signature_a = dashboard_codex_rollout_cache._file_signature(key)
            # A starts parsing here, then the rollout is appended in place.
            parse_started_a = time.time_ns()
            with open(rollout_path, "a", encoding="utf-8") as handle:
                handle.write("appended\n")
            signature_b = dashboard_codex_rollout_cache._file_signature(key)
            self.assertNotEqual(signature_a, signature_b)

            # B reads the newer state and commits first, even though A stores
            # later in wall-clock time.
            payload_b = '[{"timestamp_ms": 2}]'
            cache._store(key, signature_b, payload_b, time.time_ns())
            cache._commit_pending()
            cache._store(key, signature_a, '[{"timestamp_ms": 1}]', parse_started_a)
            cache._commit_pending()

            conn = sqlite3.connect(cache_path)
            try:
                stored = conn.execute("SELECT events_json FROM rollout_usage WHERE path = ?", (key,)).fetchone()
            finally:
                conn.close()
            self.assertEqual(stored[0], payload_b)
        finally:
            cache._disable()

    def test_codex_rollout_cache_recount_does_not_scan_payloads(self):
        cache_path = Path(self.tmpdir.name) / "recount.sqlite3"
        rollout_paths = [Path(self.tmpdir.name) / f"recount-{index}.jsonl" for index in range(3)]
        for path in rollout_paths:
            path.write_text("fixture", encoding="utf-8")

        def events_for(value):
            return [{"timestamp_ms": value + 1, "total": {"raw_input_tokens": value, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]

        statements = []

        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_paths[0], lambda _path: events_for(1))
            cache._commit_pending()
            connection = cache._connection
            assert connection is not None
            connection.set_trace_callback(statements.append)
            cache.get_or_parse(rollout_paths[1], lambda _path: events_for(2))
            cache.get_or_parse(rollout_paths[2], lambda _path: events_for(3))

        payload_scans = [sql for sql in statements if "length(events_json)" in sql]
        self.assertEqual(payload_scans, [])

    def test_codex_rollout_cache_warm_open_does_not_need_write_lock(self):
        cache_path = Path(self.tmpdir.name) / "warm-open.sqlite3"
        rollout_paths = [Path(self.tmpdir.name) / f"warm-open-{index}.jsonl" for index in range(2)]
        for path in rollout_paths:
            path.write_text("fixture", encoding="utf-8")

        def events_for(value):
            return [{"timestamp_ms": value + 1, "total": {"raw_input_tokens": value, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]

        writer = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        reader = None
        try:
            writer.get_or_parse(rollout_paths[0], lambda _path: events_for(1))
            # Hold an uncommitted write open while a second instance starts up.
            writer.get_or_parse(rollout_paths[1], lambda _path: events_for(2))
            self.assertGreater(writer._pending_writes, 0)

            reader = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNotNone(reader._connection)
            parser_calls = []
            self.assertEqual(
                reader.get_or_parse(rollout_paths[0], lambda path: parser_calls.append(path) or []),
                events_for(1),
            )
            self.assertEqual(parser_calls, [])
        finally:
            if reader is not None:
                reader.close()
            writer.close()

    def test_codex_rollout_cache_delete_commit_respects_limits(self):
        cache_path = Path(self.tmpdir.name) / "delete-limits.sqlite3"

        def payload(size, value):
            base = f'[{{"timestamp_ms": {value}, "total": {{"raw_input_tokens": {value}, "output_tokens": null, "cache_read_tokens": null}}, "delta": null, "response_id": null, "kind": "'
            return base + "x" * (size - len(base) - 3) + '"}]'

        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_BYTES", 300), mock.patch.object(
            dashboard_codex_rollout_cache, "COMMIT_EVERY_SECONDS", 3600
        ), mock.patch.object(dashboard_codex_rollout_cache, "COMMIT_EVERY_WRITES", 2):
            first = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            try:
                # Another instance committed rows this instance's counts never saw,
                # pushing the cache over its byte cap.
                other = sqlite3.connect(cache_path)
                try:
                    other.executemany(
                        "INSERT INTO rollout_usage "
                        "(path, device, inode, size, mtime_ns, ctime_ns, events_json, events_bytes, parsed_at_ns) "
                        "VALUES (?, 0, 0, 0, 0, 0, '[]', 200, ?)",
                        [("second-a", 1), ("second-b", 2)],
                    )
                    other.commit()
                finally:
                    other.close()

                first._store("first", (0, 3, 0, 0, 0), payload(150, 3))
                self.assertEqual(first._pending_writes, 1)
                # The deletion is the second pending write, so it triggers a commit
                # that must enforce the limits rather than persist the excess.
                first._delete("second-a")
                self.assertEqual(first._pending_writes, 0)

                conn = sqlite3.connect(cache_path)
                try:
                    committed_bytes = conn.execute("SELECT COALESCE(SUM(events_bytes), 0) FROM rollout_usage").fetchone()[0]
                finally:
                    conn.close()
                self.assertLessEqual(committed_bytes, 300)
            finally:
                first._disable()

    def test_codex_rollout_cache_skips_out_of_range_signature(self):
        cache_path = Path(self.tmpdir.name) / "signature-overflow.sqlite3"
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache._store("oversized-inode", (0, 2**63 + 142, 0, 0, 0), '{"a": 1}')
            self.assertIsNotNone(cache._connection)
            self.assertEqual(cache._entry_count, 0)

    def test_codex_rollout_cache_rejects_unbounded_cached_tokens(self):
        huge_total = {"raw_input_tokens": 10**400, "output_tokens": None, "cache_read_tokens": None}
        events = [{"timestamp_ms": 1, "total": huge_total, "delta": None, "response_id": None, "kind": "fixture"}]
        self.assertFalse(dashboard_codex_rollout_cache._is_cached_events(events))

        cache_path = Path(self.tmpdir.name) / "unbounded-tokens.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "unbounded-tokens.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        valid_events = [{"timestamp_ms": 2, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: valid_events)
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("UPDATE rollout_usage SET events_json = ?", (json.dumps(events),))
            conn.commit()
        finally:
            conn.close()
        parser_calls = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            self.assertEqual(cache.get_or_parse(rollout_path, lambda path: parser_calls.append(path) or valid_events), valid_events)
        self.assertEqual(parser_calls, [str(rollout_path)])

    def test_codex_rollout_cache_reparses_future_expiry(self):
        cache_path = Path(self.tmpdir.name) / "future-expiry.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "future-expiry.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 3, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: events)
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("UPDATE rollout_usage SET parsed_at_ns = ?", (time.time_ns() + 10**18,))
            conn.commit()
        finally:
            conn.close()
        parser_calls = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda path: parser_calls.append(path) or events)
        self.assertEqual(parser_calls, [str(rollout_path)])

    def test_codex_rollout_cache_ignores_unstatable_paths(self):
        cache_path = Path(self.tmpdir.name) / "unstatable.sqlite3"
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            self.assertEqual(cache.get_or_parse("bad\0path", lambda _path: self.fail("parser should not run")), [])
            self.assertIsNotNone(cache._connection)

    def test_codex_rollout_cache_migration_is_atomic_and_preserves_entries(self):
        cache_path = Path(self.tmpdir.name) / "migrate.sqlite3"
        events_json = json.dumps([{"timestamp_ms": 1, "total": {"raw_input_tokens": 3, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}])
        for variant in ("clean-v1", "half-migrated"):
            conn = sqlite3.connect(cache_path)
            try:
                conn.execute("DROP TABLE IF EXISTS rollout_usage")
                extra = ", events_bytes INTEGER NOT NULL DEFAULT 0" if variant == "half-migrated" else ""
                conn.execute(
                    "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                    "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
                    f"events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL{extra})"
                )
                columns = "path, device, inode, size, mtime_ns, ctime_ns, events_json, parsed_at_ns"
                conn.execute(f"INSERT INTO rollout_usage ({columns}) VALUES ('k', 0, 0, 0, 0, 0, ?, 1)", (events_json,))
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
            finally:
                conn.close()

            with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
                self.assertIsNotNone(cache._connection, variant)
                self.assertEqual(cache._entry_count, 1, variant)
                self.assertEqual(cache._event_bytes, len(events_json), variant)
            conn = sqlite3.connect(cache_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*), SUM(events_bytes) FROM rollout_usage").fetchone(), (1, len(events_json)), variant)
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2, variant)
            finally:
                conn.close()

    def test_codex_rollout_cache_refuses_unrelated_database(self):
        cache_path = Path(self.tmpdir.name) / "unrelated.sqlite3"
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, tokens_used INTEGER)")
            conn.execute("INSERT INTO threads VALUES ('t', 42)")
            conn.execute("CREATE TABLE sqliteData (id INTEGER PRIMARY KEY, tokens_used INTEGER)")
            conn.commit()
        finally:
            conn.close()
        os.chmod(cache_path, 0o640)

        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        self.assertIsNone(cache._connection)
        cache.close()
        # A refused database keeps its permissions: no chmod before ownership.
        self.assertEqual(oct(cache_path.stat().st_mode & 0o777), oct(0o640))
        conn = sqlite3.connect(cache_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall(),
                [("sqliteData",), ("threads",)],
            )
            self.assertEqual(conn.execute("SELECT tokens_used FROM threads").fetchone()[0], 42)
        finally:
            conn.close()

    def test_codex_rollout_cache_malformed_size_disables_only_cache(self):
        cache_path = Path(self.tmpdir.name) / "malformed-size.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "malformed-size.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 4, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: events)
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("UPDATE rollout_usage SET events_bytes = 'bad'")
            conn.commit()
        finally:
            conn.close()

        parser_calls = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            self.assertIsNone(cache._connection)
            self.assertEqual(cache.get_or_parse(rollout_path, lambda path: parser_calls.append(path) or events), events)
        self.assertEqual(parser_calls, [str(rollout_path)])

    def test_codex_rollout_cache_null_path_without_cache(self):
        # Even with caching unavailable, an unstatable path must not reach the parser.
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(None)
        self.assertEqual(cache.get_or_parse("bad\0path", lambda _path: self.fail("parser should not run")), [])

    def test_codex_rollout_cache_evicts_in_batches_not_per_admission(self):
        cache_path = Path(self.tmpdir.name) / "batched-prune.sqlite3"

        def payload(value):
            return json.dumps([{"timestamp_ms": value + 1, "total": {"raw_input_tokens": value, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}])

        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_ENTRIES", 10):
            with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
                for value in range(10):
                    cache._store(f"k{value}", (0, value, 0, 0, 0), payload(value))
                cache._commit_pending()
                self.assertEqual(cache._entry_count, 10)
                # One admission past the cap prunes in a batch, leaving headroom
                # so the next admissions do not re-sort the whole cache.
                cache._store("k10", (0, 10, 0, 0, 0), payload(10))
                self.assertLessEqual(cache._entry_count, 9)
                self.assertGreaterEqual(cache._entry_count, 1)
                counts = cache._counts()
                assert counts is not None
                conn = sqlite3.connect(cache_path)
                try:
                    self.assertEqual(counts[0], conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0])
                finally:
                    conn.close()

    def test_codex_rollout_cache_invalid_override_falls_back(self):
        rollout_path = Path(self.tmpdir.name) / "invalid-override.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 9, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        for bad_path in ("~no_such_user_codex_cache_3452/m.db", "/dev/null/cache.sqlite3"):
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(bad_path)
            try:
                parser_calls = []
                self.assertEqual(cache.get_or_parse(rollout_path, lambda p: parser_calls.append(p) or events), events)
                self.assertEqual(parser_calls, [str(rollout_path)])
            finally:
                cache.close()

    def test_codex_rollout_cache_follows_symlinked_parent(self):
        base = Path(self.tmpdir.name) / "symlink-root"
        (base / "rollouts").mkdir(parents=True)
        (base / "other" / "sub").mkdir(parents=True)
        link_target = (base / "rollouts" / "thread-0000.jsonl")
        link_target.write_text("via rollouts", encoding="utf-8")
        (base / "other" / "thread-0000.jsonl").write_text("via other", encoding="utf-8")
        (base / "rollouts" / "link").symlink_to(base / "other" / "sub")
        requested = str(base / "rollouts" / "link" / ".." / "thread-0000.jsonl")

        seen = []
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(Path(self.tmpdir.name) / "symlink.sqlite3")
        try:
            cache.get_or_parse(requested, lambda path: seen.append(Path(path).read_text(encoding="utf-8")) or [])
        finally:
            cache.close()
        # The kernel resolves link/.. to other/, so "via other" is the correct file.
        self.assertEqual(seen, ["via other"])

    def test_codex_rollout_cache_sidecars_are_private(self):
        cache_path = Path(self.tmpdir.name) / "sidecar-perms.sqlite3"
        events = [{"timestamp_ms": 5, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": "secret-id", "kind": "fixture"}]
        rollout_path = Path(self.tmpdir.name) / "sidecar.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: events)
        os.chmod(cache_path, 0o644)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(cache_path) + suffix)
            if sidecar.exists():
                os.chmod(sidecar, 0o644)
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: events)
            cache._commit_pending()
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(cache_path) + suffix)
                if candidate.exists():
                    self.assertEqual(oct(candidate.stat().st_mode & 0o777), oct(0o600), suffix)

    def test_codex_rollout_cache_preflight_leaves_foreign_wal_untouched(self):
        cache_path = Path(self.tmpdir.name) / "foreign-wal.sqlite3"
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO threads VALUES ('t')")
            conn.commit()
        finally:
            conn.close()
        before = {p.name: p.read_bytes() for p in cache_path.parent.glob("foreign-wal.sqlite3*")}
        os.chmod(cache_path, 0o640)

        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        self.assertIsNone(cache._connection)
        cache.close()
        after = {p.name: p.read_bytes() for p in cache_path.parent.glob("foreign-wal.sqlite3*") if not p.name.endswith(("-shm", "-wal"))}
        # -shm and an empty -wal are transient files SQLite itself creates for
        # any reader; the database and any real WAL content must be unchanged.
        before.pop("foreign-wal.sqlite3-shm", None)
        if before.get("foreign-wal.sqlite3-wal") == b"":
            before.pop("foreign-wal.sqlite3-wal", None)
        self.assertEqual(before, after)
        self.assertEqual(oct(cache_path.stat().st_mode & 0o777), oct(0o640))

    def test_codex_rollout_cache_rejects_same_named_foreign_schema(self):
        for setup in (
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, events_json TEXT, parsed_at_ns INT)",
            "CREATE VIEW unrelated AS SELECT 1",
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INT NOT NULL, inode INT NOT NULL, size INT NOT NULL, mtime_ns INT NOT NULL, ctime_ns INT NOT NULL, events_json TEXT NOT NULL, parsed_at_ns INT NOT NULL); "
            "CREATE TRIGGER guard AFTER INSERT ON rollout_usage BEGIN SELECT 1; END",
        ):
            cache_path = Path(self.tmpdir.name) / f"foreign-{abs(hash(setup))}.sqlite3"
            conn = sqlite3.connect(cache_path)
            try:
                conn.executescript(setup)
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
                tables_before = conn.execute("SELECT type, name FROM sqlite_master ORDER BY name").fetchall()
            finally:
                conn.close()

            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNone(cache._connection, setup)
            cache.close()
            conn = sqlite3.connect(cache_path)
            try:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1, setup)
                self.assertEqual(conn.execute("SELECT type, name FROM sqlite_master ORDER BY name").fetchall(), tables_before, setup)
            finally:
                conn.close()

    def test_codex_rollout_cache_migration_completes_before_version_advances(self):
        cache_path = Path(self.tmpdir.name) / "complete-migration.sqlite3"
        events_json = json.dumps([{"timestamp_ms": 1, "total": {"raw_input_tokens": 3, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}])
        rows = 600
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute(
                "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
                "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO rollout_usage VALUES (?, 0, 0, 0, 0, 0, ?, 1)",
                [(f"k{index}", events_json) for index in range(rows)],
            )
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
        finally:
            conn.close()

        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            self.assertIsNotNone(cache._connection)
            self.assertEqual(cache._entry_count, rows)
            self.assertEqual(cache._event_bytes, rows * len(events_json))
        conn = sqlite3.connect(cache_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM rollout_usage WHERE events_bytes != length(events_json)").fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_codex_rollout_cache_refuses_unprivate_sidecars(self):
        cache_path = Path(self.tmpdir.name) / "symlink-sidecar.sqlite3"
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path):
            pass
        target = Path(self.tmpdir.name) / "unrelated-target"
        target.write_text("unrelated", encoding="utf-8")
        os.chmod(target, 0o640)
        (Path(str(cache_path) + "-wal")).symlink_to(target)

        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        self.assertIsNone(cache._connection)
        cache.close()
        self.assertEqual(oct(target.stat().st_mode & 0o777), oct(0o640))

    def test_codex_rollout_cache_reapplies_synchronous_on_reopen(self):
        cache_path = Path(self.tmpdir.name) / "synchronous.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "synchronous.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 6, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: events)
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            connection = cache._connection
            assert connection is not None
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 1)
            self.assertEqual(str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")

    def test_codex_rollout_cache_unknown_user_override_creates_nothing(self):
        bad_path = Path(self.tmpdir.name) / "~no_such_user_codex_cache_3452" / "m.db"
        previous = os.getcwd()
        os.chdir(self.tmpdir.name)
        try:
            cache = dashboard_codex_rollout_cache.CodexRolloutCache("~no_such_user_codex_cache_3452/m.db")
            try:
                self.assertIsNone(cache.path)
                self.assertIsNone(cache._connection)
            finally:
                cache.close()
            self.assertFalse(bad_path.parent.exists())
        finally:
            os.chdir(previous)

    def test_codex_rollout_cache_passes_literal_tilde_path(self):
        home = Path(self.tmpdir.name) / "home"
        (home / "a").mkdir(parents=True)
        (home / "a" / "rollout").write_text("from home", encoding="utf-8")
        cwd = Path(self.tmpdir.name) / "cwd"
        (cwd / "~" / "a").mkdir(parents=True)
        (cwd / "~" / "a" / "rollout").write_text("from literal", encoding="utf-8")

        previous = os.getcwd()
        os.chdir(cwd)
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            seen = []
            with dashboard_codex_rollout_cache.CodexRolloutCache(Path(self.tmpdir.name) / "tilde.sqlite3") as cache:
                cache.get_or_parse("~/a/rollout", lambda path: seen.append(Path(path).read_text(encoding="utf-8")) or [])
            self.assertEqual(seen, ["from literal"])
        finally:
            os.chdir(previous)
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home

    def test_codex_rollout_cache_key_includes_timezone(self):
        rollout_path = Path(self.tmpdir.name) / "timezone.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 7, "total": {"raw_input_tokens": 5, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        cache_path = Path(self.tmpdir.name) / "timezone.sqlite3"
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _path: events)
        conn = sqlite3.connect(cache_path)
        try:
            stored = conn.execute("SELECT path FROM rollout_usage").fetchone()[0]
        finally:
            conn.close()
        expected = hashlib.sha256(os.fsencode(os.path.abspath(rollout_path) + "\0" + dashboard_codex_rollout_cache._timezone_fingerprint())).hexdigest()
        self.assertEqual(stored, expected)

    def test_codex_rollout_cache_preflight_ignores_uncheckpointed_wal(self):
        cache_path = Path(self.tmpdir.name) / "live-wal.sqlite3"
        conn = sqlite3.connect(cache_path)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO threads VALUES ('t')")
        conn.commit()
        # Keep the writer open: the schema lives only in the WAL, and immutable
        # reads would see an empty main file.
        try:
            before = {p.name: p.read_bytes() for p in cache_path.parent.glob("live-wal.sqlite3*")}
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNone(cache._connection)
            cache.close()
            after = {p.name: p.read_bytes() for p in cache_path.parent.glob("live-wal.sqlite3*") if not p.name.endswith("-shm")}
            before.pop("live-wal.sqlite3-shm", None)
            self.assertEqual(before, after)
        finally:
            conn.close()

    def test_codex_rollout_cache_rejects_mismatched_column_definitions(self):
        cache_path = Path(self.tmpdir.name) / "untyped.sqlite3"
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute(
                "CREATE TABLE rollout_usage (path, device, inode, size, mtime_ns, ctime_ns, events_json, parsed_at_ns)"
            )
            conn.execute("INSERT INTO rollout_usage VALUES ('foreign', 1, 2, 3, 4, 5, '[]', 6)")
            conn.commit()
        finally:
            conn.close()
        before = cache_path.read_bytes()
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        self.assertIsNone(cache._connection)
        cache.close()
        self.assertEqual(cache_path.read_bytes(), before)

    def test_codex_rollout_cache_rejects_mismatched_index_definition(self):
        cache_path = Path(self.tmpdir.name) / "wrong-index.sqlite3"
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute(
                "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
                "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)"
            )
            conn.execute("CREATE UNIQUE INDEX rollout_usage_parsed_at ON rollout_usage(device)")
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
        finally:
            conn.close()
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        self.assertIsNone(cache._connection)
        cache.close()
        conn = sqlite3.connect(cache_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        finally:
            conn.close()

    def test_codex_rollout_cache_resumes_after_final_repair_batch(self):
        cache_path = Path(self.tmpdir.name) / "resume-final-batch.sqlite3"
        events_json = json.dumps([{"timestamp_ms": 1, "total": {"raw_input_tokens": 3, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}])
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute(
                "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
                "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO rollout_usage VALUES (?, 0, 0, 0, 0, 0, ?, 1)",
                [(f"k{index}", events_json) for index in range(129)],
            )
            # Simulate a run killed right after the last sizing batch committed:
            # every row is sized, the column exists, but the version never advanced.
            conn.execute("ALTER TABLE rollout_usage ADD COLUMN events_bytes INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE rollout_usage SET events_bytes = ?", (len(events_json),))
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
        finally:
            conn.close()

        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            self.assertIsNotNone(cache._connection)
            self.assertEqual(cache._entry_count, 129)
        conn = sqlite3.connect(cache_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        finally:
            conn.close()

    def test_codex_rollout_cache_repairs_null_legacy_paths(self):
        cache_path = Path(self.tmpdir.name) / "null-path.sqlite3"
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute(
                "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
                "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)"
            )
            conn.execute("INSERT INTO rollout_usage VALUES (NULL, 0, 0, 0, 0, 0, '[]', 1)")
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
        finally:
            conn.close()

        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        self.assertIsNotNone(cache._connection)
        cache.close()
        conn = sqlite3.connect(cache_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT events_bytes FROM rollout_usage").fetchone()[0], 2)
        finally:
            conn.close()

    def test_codex_rollout_cache_timezone_key_distinguishes_same_abbreviation(self):
        fingerprints = set()
        previous = os.environ.get("TZ")
        try:
            for zone in ("Asia/Shanghai", "America/Regina", "UTC", "America/Los_Angeles"):
                os.environ["TZ"] = zone
                time.tzset()
                fingerprints.add(dashboard_codex_rollout_cache._timezone_fingerprint())
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()
        self.assertEqual(len(fingerprints), 4)

    def test_codex_rollout_cache_preflight_sees_wal_schema(self):
        cache_path = Path(self.tmpdir.name) / "wal-schema.sqlite3"
        # A normal, committed cache first, so the main file looks like ours.
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path):
            pass
        # Then a foreign writer commits a different table into the WAL only.
        script = (
            "import os, sqlite3, sys\n"
            "conn = sqlite3.connect(sys.argv[1])\n"
            "conn.execute('PRAGMA wal_autocheckpoint = 0')\n"
            "conn.execute('CREATE TABLE threads (id TEXT PRIMARY KEY)')\n"
            "conn.execute(\"INSERT INTO threads VALUES ('t')\")\n"
            "conn.commit()\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script, str(cache_path)], check=True)
        before = {p.name: p.read_bytes() for p in cache_path.parent.glob("wal-schema.sqlite3*")}
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        self.assertIsNone(cache._connection)
        cache.close()
        after = {p.name: p.read_bytes() for p in cache_path.parent.glob("wal-schema.sqlite3*") if not p.name.endswith("-shm")}
        before.pop("wal-schema.sqlite3-shm", None)
        self.assertEqual(before, after)

    def test_codex_rollout_cache_preflight_accepts_own_pending_wal(self):
        cache_path = Path(self.tmpdir.name) / "own-wal.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "own-wal.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 9, "total": {"raw_input_tokens": 4, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        # An empty WAL-mode database: the cache schema will exist only in the WAL.
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.commit()
        finally:
            conn.close()
        # Leave a committed entry in the WAL by exiting the writer abruptly.
        script = (
            "import os, sys\n"
            "from dashboard import codex_rollout_cache\n"
            "cache = codex_rollout_cache.CodexRolloutCache(sys.argv[1])\n"
            "assert cache._connection is not None\n"
            "cache._connection.execute('PRAGMA wal_autocheckpoint = 0')\n"
            f"events = cache.get_or_parse(sys.argv[2], lambda _p: {events!r})\n"
            "assert events, 'fixture did not cache'\n"
            "cache._commit_pending()\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script, str(cache_path), str(rollout_path)], cwd=str(Path(__file__).resolve().parent.parent), check=True)
        self.assertTrue(Path(str(cache_path) + "-wal").exists())
        parser_calls = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            self.assertIsNotNone(cache._connection)
            self.assertEqual(cache._entry_count, 1)
            self.assertEqual(cache.get_or_parse(rollout_path, lambda path: parser_calls.append(path) or []), events)
        self.assertEqual(parser_calls, [])

    def test_codex_rollout_cache_rejects_index_property_mismatches(self):
        setups = (
            "CREATE UNIQUE INDEX rollout_usage_parsed_at ON rollout_usage(parsed_at_ns)",
            "CREATE INDEX rollout_usage_parsed_at ON rollout_usage(parsed_at_ns DESC)",
            "CREATE INDEX rollout_usage_parsed_at ON rollout_usage(parsed_at_ns COLLATE NOCASE)",
            "CREATE INDEX rollout_usage_parsed_at ON rollout_usage(parsed_at_ns) WHERE device > 0",
        )
        for setup in setups:
            cache_path = Path(self.tmpdir.name) / f"index-props-{abs(hash(setup))}.sqlite3"
            conn = sqlite3.connect(cache_path)
            try:
                conn.execute(
                    "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                    "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
                    "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)"
                )
                conn.execute(setup)
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
            finally:
                conn.close()
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNone(cache._connection, setup)
            cache.close()

    def test_codex_rollout_cache_rejects_constraint_and_generated_columns(self):
        setups = (
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL UNIQUE, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)",
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL, meta INT AS (device + 1))",
        )
        for setup in setups:
            cache_path = Path(self.tmpdir.name) / f"constraints-{abs(hash(setup))}.sqlite3"
            conn = sqlite3.connect(cache_path)
            try:
                conn.execute(setup)
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
            finally:
                conn.close()
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNone(cache._connection, setup)
            cache.close()

    def test_codex_rollout_cache_refuses_cache_path_that_aliases_a_source(self):
        rollout_path = Path(self.tmpdir.name) / "aliased-rollout.jsonl"
        rollout_path.write_text("source text", encoding="utf-8")
        alias = Path(self.tmpdir.name) / "alias.jsonl"
        alias.symlink_to(rollout_path)
        for candidate in (rollout_path, alias, Path(self.tmpdir.name) / "." / rollout_path.name):
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(candidate, reserved_paths=[str(rollout_path)])
            try:
                self.assertIsNone(cache._connection, candidate)
                self.assertIsNone(cache.path, candidate)
            finally:
                cache.close()
            self.assertEqual(rollout_path.read_text(encoding="utf-8"), "source text")

    def test_codex_rollout_cache_evicts_null_path_rows(self):
        cache_path = Path(self.tmpdir.name) / "null-evict.sqlite3"
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute(
                "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
                "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO rollout_usage VALUES (NULL, 0, 0, 0, 0, 0, '[]', 1)",
                [()] * 6,
            )
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
        finally:
            conn.close()
        with mock.patch.object(dashboard_codex_rollout_cache, "MAX_CACHE_ENTRIES", 2):
            for _ in range(2):
                with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
                    self.assertIsNotNone(cache._connection)
                    self.assertLessEqual(cache._entry_count, 2)
        conn = sqlite3.connect(cache_path)
        try:
            self.assertLessEqual(conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0], 2)
        finally:
            conn.close()

    def test_codex_rollout_cache_skips_recount_without_concurrent_writes(self):
        cache_path = Path(self.tmpdir.name) / "no-recount.sqlite3"
        rollout_paths = [Path(self.tmpdir.name) / f"no-recount-{index}.jsonl" for index in range(6)]
        for path in rollout_paths:
            path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 5, "total": {"raw_input_tokens": 2, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        statements = []
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            connection = cache._connection
            assert connection is not None
            connection.set_trace_callback(statements.append)
            for path in rollout_paths:
                cache.get_or_parse(path, lambda _path: events)
        aggregates = [sql for sql in statements if sql.strip().upper().startswith("SELECT COUNT(*)")]
        self.assertEqual(aggregates, [])

    def test_codex_rollout_cache_preflight_keeps_held_locks(self):
        # A same-process connection holds a write transaction open; the cache's
        # preflight must not release it by opening and closing the same file.
        foreign_path = Path(self.tmpdir.name) / "locked.sqlite3"
        holder = sqlite3.connect(foreign_path)
        try:
            holder.execute("CREATE TABLE threads (id INTEGER PRIMARY KEY)")
            holder.commit()
            holder.execute("INSERT INTO threads VALUES (1)")
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(foreign_path)
            try:
                self.assertIsNone(cache._connection)
            finally:
                cache.close()
            rival = sqlite3.connect(foreign_path, timeout=0.05)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    rival.execute("INSERT INTO threads VALUES (2)")
                    rival.commit()
            finally:
                rival.close()
            holder.commit()
            self.assertEqual(holder.execute("SELECT COUNT(*) FROM threads").fetchone()[0], 1)
        finally:
            holder.close()

    def test_codex_rollout_cache_reserves_sidecar_names(self):
        cache_path = Path(self.tmpdir.name) / "sidecar-cache.sqlite3"
        for suffix in ("", "-wal", "-shm", "-journal"):
            source = Path(str(cache_path) + suffix)
            source.write_text(f"source{suffix}", encoding="utf-8")
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(
                cache_path, reserved_paths=[str(source)]
            )
            try:
                self.assertIsNone(cache._connection, suffix)
            finally:
                cache.close()
            self.assertEqual(source.read_text(encoding="utf-8"), f"source{suffix}")

    def test_codex_rollout_cache_ignores_unusable_reserved_path(self):
        cache_path = Path(self.tmpdir.name) / "unusable-reserved.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "unusable-reserved.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 3, "total": {"raw_input_tokens": 1, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        with dashboard_codex_rollout_cache.CodexRolloutCache(
            cache_path, reserved_paths=["bad\0path"]
        ) as cache:
            self.assertIsNotNone(cache._connection)
            self.assertEqual(cache.get_or_parse(rollout_path, lambda _p: events), events)

    def test_codex_rollout_cache_rejects_foreign_constraints(self):
        setups = (
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL CHECK(size >= 0), mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)",
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY DESC, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)",
            "CREATE TABLE rollout_usage (path TEXT COLLATE NOCASE PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)",
        )
        for setup in setups:
            cache_path = Path(self.tmpdir.name) / f"table-props-{abs(hash(setup))}.sqlite3"
            conn = sqlite3.connect(cache_path)
            try:
                conn.execute(setup)
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
            finally:
                conn.close()
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNone(cache._connection, setup)
            cache.close()

    def test_codex_rollout_cache_rejects_oversized_payload_on_hit(self):
        cache_path = Path(self.tmpdir.name) / "oversized-hit.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "oversized-hit.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 4, "total": {"raw_input_tokens": 1, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _p: events)
            connection = cache._connection
            assert connection is not None
            connection.execute(
                f"UPDATE {dashboard_codex_rollout_cache._TABLE} SET events_json = printf('%*s[]', 67108864)"
            )
            connection.commit()
            parser_calls = []
            self.assertEqual(cache.get_or_parse(rollout_path, lambda p: parser_calls.append(p) or events), events)
            self.assertEqual(parser_calls, [str(rollout_path)])

    def test_codex_rollout_cache_sweep_only_removes_marked_scratch(self):
        scratch_root = Path(self.tmpdir.name) / "tmp"
        scratch_root.mkdir()
        foreign = scratch_root / f"{dashboard_codex_rollout_cache._PREFLIGHT_PREFIX}backup"
        foreign.mkdir()
        (foreign / "rollout.jsonl").write_text("keep", encoding="utf-8")
        old = time.time() - 4000
        os.utime(foreign, (old, old))
        owned = scratch_root / f"{dashboard_codex_rollout_cache._PREFLIGHT_PREFIX}stale"
        owned.mkdir()
        (owned / dashboard_codex_rollout_cache._scratch_marker()).write_text("", encoding="utf-8")
        os.utime(owned, (old, old))
        with mock.patch.object(dashboard_codex_rollout_cache.tempfile, "gettempdir", return_value=str(scratch_root)):
            dashboard_codex_rollout_cache._sweep_stale_preflight_dirs()
        self.assertTrue((foreign / "rollout.jsonl").exists())
        self.assertFalse(owned.exists())

    def test_codex_rollout_cache_preflight_is_bounded(self):
        cache_path = Path(self.tmpdir.name) / "bounded.sqlite3"
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            connection = cache._connection
            assert connection is not None
            payload = json.dumps([{"timestamp_ms": 1, "total": {"raw_input_tokens": 1, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "x" * 4096}])
            connection.executemany(
                f"INSERT INTO {dashboard_codex_rollout_cache._TABLE} "
                "(path, device, inode, size, mtime_ns, ctime_ns, events_json, events_bytes, parsed_at_ns) "
                "VALUES (?, 0, 0, 0, 0, 0, ?, ?, ?)",
                [(f"k{index}", payload, len(payload), index) for index in range(3000)],
            )
            connection.commit()
            self.assertGreater(cache_path.stat().st_size, 8 * 1024 * 1024)
        # The probe uses SQLite's own read-only view, so its cost is independent
        # of the size of the data pages; what matters is that a huge cache is
        # still classified as ours.
        scratch = Path(self.tmpdir.name) / "probe-scratch"
        scratch.mkdir()
        self.assertEqual(dashboard_codex_rollout_cache._classify_copy(str(cache_path), str(scratch)), 1)

    def test_codex_rollout_cache_rejects_unspaced_constraints(self):
        setups = (
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL,CHECK(size>=0))",
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL,FOREIGN KEY(size)REFERENCES other(id))",
            "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY ON CONFLICT REPLACE, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
            "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, "
            "events_json TEXT NOT NULL, parsed_at_ns INTEGER NOT NULL)",
        )
        for setup in setups:
            cache_path = Path(self.tmpdir.name) / f"unspaced-{abs(hash(setup))}.sqlite3"
            conn = sqlite3.connect(cache_path)
            try:
                conn.execute(setup)
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
            finally:
                conn.close()
            before = cache_path.read_bytes()
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNone(cache._connection, setup)
            cache.close()
            self.assertEqual(cache_path.read_bytes(), before, setup)

    def test_codex_rollout_cache_does_not_decode_oversized_multibyte_payload(self):
        cache_path = Path(self.tmpdir.name) / "multibyte.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "multibyte.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        events = [{"timestamp_ms": 4, "total": {"raw_input_tokens": 1, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": None, "kind": "fixture"}]
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            cache.get_or_parse(rollout_path, lambda _p: events)
        conn = sqlite3.connect(cache_path)
        try:
            # Raw UTF-8 (ensure_ascii=False): 22.4M characters but 67.2M encoded
            # bytes, so only a byte-based cap rejects it.
            oversized = json.dumps([{"timestamp_ms": 4, "total": {"raw_input_tokens": 1, "output_tokens": None, "cache_read_tokens": None}, "delta": None, "response_id": "界" * 22_400_000, "kind": "fixture"}], ensure_ascii=False)
            self.assertLessEqual(len(oversized), dashboard_codex_rollout_cache.MAX_EVENT_CACHE_BYTES)
            self.assertGreater(len(oversized.encode("utf-8")), dashboard_codex_rollout_cache.MAX_EVENT_CACHE_BYTES)
            conn.execute(f"UPDATE {dashboard_codex_rollout_cache._TABLE} SET events_json = ?", (oversized,))
            conn.commit()
        finally:
            conn.close()
        parser_calls = []
        with mock.patch.object(dashboard_codex_rollout_cache.json, "loads", wraps=json.loads) as loads:
            with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
                self.assertEqual(cache.get_or_parse(rollout_path, lambda p: parser_calls.append(p) or events), events)
            self.assertEqual(loads.call_count, 0)
        self.assertEqual(parser_calls, [str(rollout_path)])

    def test_codex_rollout_cache_future_version_keeps_permissions(self):
        for setup in (None, "CREATE TABLE rollout_usage (path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, events_json TEXT NOT NULL, events_bytes INTEGER NOT NULL, parsed_at_ns INTEGER NOT NULL)"):
            cache_path = Path(self.tmpdir.name) / f"future-version-{abs(hash(setup))}.sqlite3"
            conn = sqlite3.connect(cache_path)
            try:
                if setup:
                    conn.execute(setup)
                conn.execute("PRAGMA user_version = 99")
                conn.commit()
            finally:
                conn.close()
            os.chmod(cache_path, 0o640)
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            self.assertIsNone(cache._connection)
            cache.close()
            self.assertEqual(oct(cache_path.stat().st_mode & 0o777), oct(0o640))

    def test_codex_rollout_cache_refuses_unowned_sidecars_without_main(self):
        for suffix in ("-wal", "-shm", "-journal"):
            directory = Path(self.tmpdir.name) / f"unowned{suffix.replace('-', '_')}"
            directory.mkdir()
            cache_path = directory / "cache.sqlite3"
            sidecar = Path(str(cache_path) + suffix)
            conn = sqlite3.connect(sidecar)
            try:
                conn.execute("CREATE TABLE unrelated (id INTEGER)")
                conn.execute("INSERT INTO unrelated VALUES (1)")
                conn.commit()
            finally:
                conn.close()
            before = sidecar.read_bytes()
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            try:
                self.assertIsNone(cache._connection, suffix)
            finally:
                cache.close()
            self.assertEqual(sidecar.read_bytes(), before, suffix)
            self.assertFalse(cache_path.exists(), suffix)

    def test_codex_rollout_cache_preserves_unprovable_cleared_journal(self):
        # A cleared PERSIST header means SQLite will never replay the file, but
        # a WAL switch would delete it: retained records behind the header
        # cannot be proven to be ours, so the file is preserved and caching is
        # skipped instead.
        cache_path = Path(self.tmpdir.name) / "cleared.sqlite3"
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNotNone(cache._connection)
        finally:
            cache.close()
        conn = sqlite3.connect(cache_path)
        try:
            conn.execute("PRAGMA journal_mode=PERSIST")
            conn.execute("PRAGMA user_version=2")
            conn.commit()
        finally:
            conn.close()
        journal = Path(str(cache_path) + "-journal")
        self.assertTrue(journal.exists())
        self.assertTrue(journal.read_bytes().startswith(bytes(512)))
        retained = journal.read_bytes()
        reopened = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNone(reopened._connection)
        finally:
            reopened.close()
        self.assertEqual(journal.read_bytes(), retained)
        # Any journal at all (even fully zeroed) makes this open skip caching:
        # a WAL switch or a guard close can delete it, and it is never opened
        # in the parent to snapshot it (that would release this process's locks
        # on it). Skipping loses nothing, and SQLite recovers a hot journal on
        # the next real open.
        journal.write_bytes(bytes(2048))
        accepted = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNone(accepted._connection)
        finally:
            accepted.close()
        self.assertEqual(journal.read_bytes(), bytes(2048))
        # Unrelated text behind a zero prefix is refused and left untouched.
        journal.write_bytes(bytes(200) + b"unrelated document")
        refused = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNone(refused._connection)
        finally:
            refused.close()
        self.assertEqual(journal.read_bytes(), bytes(200) + b"unrelated document")
        # A real interrupted PERSIST transaction (generated by SQLite itself, not
        # synthetic bytes) leaves a partially zeroed header: the magic is
        # cleared but the nonce and sizes remain. That cannot prove ownership,
        # so the file is preserved and caching is skipped.
        writer = sqlite3.connect(cache_path)
        try:
            writer.execute("PRAGMA journal_mode=PERSIST")
            writer.execute("PRAGMA cache_size=2")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("PRAGMA user_version=2")
        finally:
            # Roll the transaction back but keep the journal on disk: closing
            # without a commit leaves the interrupted header behind.
            writer.interrupt()
            try:
                writer.close()
            except sqlite3.Error:
                pass
        real = journal.read_bytes() if journal.exists() else b""
        self.assertTrue(real)
        self.assertNotEqual(real[:8], dashboard_codex_rollout_cache._ROLLBACK_JOURNAL_MAGIC)
        partial = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNone(partial._connection)
        finally:
            partial.close()
        self.assertEqual(journal.read_bytes(), real)

    def test_codex_rollout_cache_initialization_is_serialized(self):
        # A concurrent opener must not tighten or unwind the same files at the
        # same time: while one holder has the initialization lock, the other
        # skips caching (and just parses) instead of racing its chmods.
        cache_path = Path(self.tmpdir.name) / "serialized.sqlite3"
        first = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNotNone(first._connection)
        finally:
            first.close()
        holder = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNotNone(holder._connection)
            descriptor = holder._acquire_init_lock(cache_path)
            self.assertIsNotNone(descriptor)
            original_timeout = dashboard_codex_rollout_cache._INIT_LOCK_TIMEOUT_SECONDS
            dashboard_codex_rollout_cache._INIT_LOCK_TIMEOUT_SECONDS = 0.05
            try:
                contender = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            finally:
                dashboard_codex_rollout_cache._INIT_LOCK_TIMEOUT_SECONDS = original_timeout
                holder._release_init_lock(descriptor)
            try:
                self.assertIsNone(contender._connection)
            finally:
                contender.close()
        finally:
            holder.close()
        # Once the lock is free the same open succeeds again: contention only
        # skips one open, it never disables the cache.
        reopened = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNotNone(reopened._connection)
        finally:
            reopened.close()

    def test_codex_rollout_cache_refuses_when_reservation_is_uncertain(self):
        cache_path = Path(self.tmpdir.name) / "uncertain.sqlite3"
        with mock.patch.object(
            dashboard_codex_rollout_cache.os, "stat", side_effect=OSError(5, "EIO")
        ):
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(
                cache_path, reserved_paths=[str(Path(self.tmpdir.name) / "some-rollout")]
            )
            try:
                self.assertIsNone(cache._connection)
            finally:
                cache.close()
        self.assertFalse(cache_path.exists())

    def test_codex_rollout_cache_keeps_permissions_for_future_version_in_wal(self):
        cache_path = Path(self.tmpdir.name) / "future-wal.sqlite3"
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path):
            pass
        script = (
            "import os, sys\n"
            "import sqlite3\n"
            "conn = sqlite3.connect(sys.argv[1])\n"
            "conn.execute('PRAGMA wal_autocheckpoint = 0')\n"
            "conn.execute('PRAGMA user_version = 99')\n"
            "conn.commit()\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script, str(cache_path)], check=True)
        for candidate in (cache_path, Path(str(cache_path) + "-wal"), Path(str(cache_path) + "-shm")):
            if candidate.exists():
                os.chmod(candidate, 0o640)
        before = {p.name: oct(p.stat().st_mode & 0o777) for p in cache_path.parent.glob("future-wal.sqlite3*")}
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNone(cache._connection)
        finally:
            cache.close()
        after = {p.name: oct(p.stat().st_mode & 0o777) for p in cache_path.parent.glob("future-wal.sqlite3*")}
        # Closing removes the WAL/SHM; every file that remains must keep its mode.
        self.assertEqual(after, {name: mode for name, mode in before.items() if name in after})

    def test_codex_rollout_cache_sweep_rejects_symlinked_marker(self):
        scratch_root = Path(self.tmpdir.name) / "tmp-symlink"
        scratch_root.mkdir()
        target = Path(self.tmpdir.name) / "unrelated-marker-target"
        target.write_text("", encoding="utf-8")
        symlinked = scratch_root / f"{dashboard_codex_rollout_cache._PREFLIGHT_PREFIX}symlinked"
        symlinked.mkdir()
        (symlinked / "data").write_text("keep", encoding="utf-8")
        (symlinked / dashboard_codex_rollout_cache._scratch_marker()).symlink_to(target)
        old = time.time() - 4000
        os.utime(symlinked, (old, old))
        with mock.patch.object(dashboard_codex_rollout_cache.tempfile, "gettempdir", return_value=str(scratch_root)):
            dashboard_codex_rollout_cache._sweep_stale_preflight_dirs()
        self.assertTrue((symlinked / "data").exists())
        self.assertTrue(target.exists())

    def test_codex_rollout_cache_refuses_database_at_sidecar_name(self):
        # A complete SQLite database sitting at cache.db-wal (or -shm/-journal)
        # belongs to something else; a live open would delete or absorb it.
        for suffix in ("-wal", "-shm", "-journal"):
            cache_path = Path(self.tmpdir.name) / f"sidecar-db{suffix.replace('-', '_')}.sqlite3"
            with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path):
                pass
            sidecar = Path(str(cache_path) + suffix)
            conn = sqlite3.connect(sidecar)
            try:
                conn.execute("CREATE TABLE unrelated (id INTEGER)")
                conn.execute("INSERT INTO unrelated VALUES (1)")
                conn.commit()
            finally:
                conn.close()
            before = sidecar.read_bytes()
            cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
            try:
                self.assertIsNone(cache._connection, suffix)
            finally:
                cache.close()
            self.assertEqual(sidecar.read_bytes(), before, suffix)

    def test_codex_rollout_cache_refuses_reserved_parent_directory(self):
        state_path = Path(self.tmpdir.name) / "state.sqlite"
        conn = sqlite3.connect(state_path)
        try:
            conn.execute("CREATE TABLE threads (id INTEGER)")
            conn.commit()
        finally:
            conn.close()
        # The cache's parent directory would be created exactly where a state
        # sidecar belongs, breaking access to the state database.
        cache_path = Path(str(state_path) + "-journal") / "cache.db"
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path, reserved_paths=[str(state_path) + "-journal"])
        try:
            self.assertIsNone(cache._connection)
        finally:
            cache.close()
        self.assertFalse(Path(str(state_path) + "-journal").exists())
        probe = sqlite3.connect(state_path)
        try:
            probe.execute("INSERT INTO threads VALUES (5)")
            probe.commit()
        finally:
            probe.close()

    def test_codex_rollout_cache_refuses_future_version_committed_in_wal(self):
        cache_path = Path(self.tmpdir.name) / "future-in-wal.sqlite3"
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path):
            pass
        script = (
            "import os, sqlite3, sys\n"
            "conn = sqlite3.connect(sys.argv[1])\n"
            "conn.execute('PRAGMA wal_autocheckpoint = 0')\n"
            "conn.execute('PRAGMA user_version = 99')\n"
            "conn.commit()\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script, str(cache_path)], check=True)
        main_before = cache_path.read_bytes()
        cache = dashboard_codex_rollout_cache.CodexRolloutCache(cache_path)
        try:
            self.assertIsNone(cache._connection)
        finally:
            cache.close()
        self.assertEqual(cache_path.read_bytes(), main_before)

    def test_codex_rollout_cache_failure_falls_back_to_parser(self):
        cache_path = Path(self.tmpdir.name) / "cache-path-is-a-directory"
        cache_path.mkdir()
        rollout_path = Path(self.tmpdir.name) / "uncached-rollout.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        usage = {"raw_input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0}
        event = {
            "timestamp_ms": 123,
            "response_id": None,
            "kind": "task_complete",
            "total": usage,
            "delta": usage,
        }

        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            events = cache.get_or_parse(rollout_path, lambda _path: [event])

        self.assertEqual(events, [event])

    def test_codex_rollout_cache_does_not_store_invalid_fresh_events(self):
        cache_path = Path(self.tmpdir.name) / "invalid-fresh-events.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "invalid-fresh-events.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        invalid_events = [{"timestamp_ms": 123}]

        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            result = cache.get_or_parse(rollout_path, lambda _path: invalid_events)

        self.assertEqual(result, [])
        conn = sqlite3.connect(cache_path)
        try:
            cached_count = conn.execute("SELECT COUNT(*) FROM rollout_usage").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(cached_count, 0)

    def test_codex_rollout_cache_filters_invalid_events_on_every_path(self):
        # Malformed events must never reach downstream aggregation, whether
        # they come from a fresh parse (cached or not) or from the cache.
        usage = {"raw_input_tokens": 1, "output_tokens": 2, "cache_read_tokens": 0}
        good = {
            "timestamp_ms": 123,
            "response_id": None,
            "kind": "task_complete",
            "total": usage,
            "delta": usage,
        }
        bad_token = dict(good, total={"raw_input_tokens": -5, "output_tokens": 2, "cache_read_tokens": 0})
        bad_shape = {"timestamp_ms": 123}
        mixed = [good, bad_token, bad_shape, good]

        with dashboard_codex_rollout_cache.CodexRolloutCache(None) as disabled:
            disabled_events = disabled.get_or_parse("rollout.jsonl", lambda _path: mixed)

        cache_path = Path(self.tmpdir.name) / "mixed-events.sqlite3"
        rollout_path = Path(self.tmpdir.name) / "mixed-events.jsonl"
        rollout_path.write_text("fixture", encoding="utf-8")
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            fresh_events = cache.get_or_parse(rollout_path, lambda _path: mixed)
        with dashboard_codex_rollout_cache.CodexRolloutCache(cache_path) as cache:
            warm_events = cache.get_or_parse(
                rollout_path, lambda _path: self.fail("warm hit must not parse")
            )

        for label, events in (
            ("disabled", disabled_events),
            ("fresh", fresh_events),
            ("warm", warm_events),
        ):
            self.assertEqual(events, [good, good], label)

    @staticmethod
    def _codex_timestamp(timestamp_ms: int) -> str:
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(timestamp_ms / 1000))

    def _codex_event_line(self, event: dict) -> str:
        timestamp = self._codex_timestamp(event["timestamp_ms"])
        total = event["total"]
        delta = event.get("delta")
        kind = event.get("kind", "task_complete")
        if kind == "token_usage_record":
            return json.dumps({
                "timestamp": timestamp,
                "type": "token_usage_record",
                "payload": {
                    "response_id": event.get("response_id"),
                    "thread_token_usage": total,
                    "turn_token_usage": total,
                    "usage": delta or total,
                },
            })
        info = {"total_token_usage": total}
        if delta is not None:
            info["last_token_usage"] = delta
        return json.dumps({
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {"type": kind, "info": info},
        })

    def test_codex_records_flow_into_sources_models_daily_and_history(self):
        self._write_codex_fixture()

        overview = self.client.get('/api/overview?days=30').get_json()
        sources = {item['id']: item for item in overview['tool_sources']}
        self.assertEqual(sources['codex']['status'], 'active')
        self.assertEqual(sources['codex']['status_label'], 'Active source')
        self.assertEqual(sources['codex']['source_type'], 'SQLite state + JSONL rollouts')
        self.assertEqual(sources['codex']['sessions'], 1)
        self.assertEqual(sources['codex']['tokens_input'], 1500)
        self.assertEqual(sources['codex']['non_cache_input'], 1100)
        self.assertEqual(sources['codex']['tokens_output'], 225)
        self.assertEqual(sources['codex']['session_tokens'], 1325)
        self.assertEqual(sources['codex']['tokens_total'], 1725)
        self.assertEqual(sources['codex']['cache_read'], 400)
        self.assertIsNone(sources['codex']['cache_write'])

        models = self.client.get('/api/models?days=30').get_json()
        codex_model = next(item for item in models if item['tool_id'] == 'codex')
        self.assertEqual(codex_model['chart_model_id'], 'openai/gpt-5.5')
        self.assertEqual(codex_model['tokens_input'], 1100)
        self.assertEqual(codex_model['tokens_total'], 1325)
        self.assertEqual(codex_model['tokens_effective_total'], 1725)
        self.assertEqual(codex_model['pricing_model_id'], 'openai/gpt-5.5')
        self.assertEqual(codex_model['pricing_status'], 'priced')
        self.assertIsNotNone(codex_model['estimated_cost'])
        self.assertFalse(codex_model['cache_write_available'])

        daily = self.client.get('/api/daily?days=30&tool_id=codex').get_json()
        self.assertEqual(daily['selected_tool_id'], 'codex')
        self.assertEqual(daily['models'][0]['id'], 'openai/gpt-5.5')
        first_day = next(
            day for day in daily['dates']
            if daily['data'][day].get('openai/gpt-5.5', {}).get('tokens_total')
        )
        self.assertEqual(daily['data'][first_day]['openai/gpt-5.5']['tokens_total'], 1325)
        self.assertEqual(daily['data'][first_day]['openai/gpt-5.5']['tokens_effective_total'], 1725)

        history = self.client.get('/api/usage-history?limit=20').get_json()
        codex_history = next(item for item in history if item['tool_id'] == 'codex')
        self.assertEqual(codex_history['tokens_input'], 1100)
        self.assertIsNone(codex_history['cache_write'])

    def test_codex_plugin_namespace_overrides_compatibility_provider_and_stays_unpriced(self):
        self._write_codex_fixture(
            thread_id="codex-opencode-go",
            model_provider="openai",
            model_id="opencode-go/deepseek-v4-flash",
        )

        records = dashboard_sources.codex_records(days=30)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record['provider'], 'opencode-go')
        self.assertEqual(record['model_id'], 'deepseek-v4-flash')
        self.assertEqual(record['label'], 'deepseek-v4-flash (go)')
        self.assertEqual(record['chart_model_id'], 'opencode-go/deepseek-v4-flash')

        model = next(
            item for item in self.client.get('/api/models?days=30').get_json()
            if item['tool_id'] == 'codex'
        )
        self.assertEqual(model['provider'], 'opencode-go')
        self.assertEqual(model['model_id'], 'deepseek-v4-flash')
        self.assertEqual(model['label'], 'deepseek-v4-flash (go)')
        self.assertEqual(model['pricing_status'], 'unpriced')
        self.assertIsNone(model['estimated_cost'])

    def test_codex_free_plugin_namespace_remains_explicitly_free(self):
        self._write_codex_fixture(
            thread_id="codex-opencode-free",
            model_provider="openai",
            model_id="opencode-free/deepseek-v4-flash-free",
        )

        model = next(
            item for item in self.client.get('/api/models?days=30').get_json()
            if item['tool_id'] == 'codex'
        )
        self.assertEqual(model['provider'], 'opencode-free')
        self.assertEqual(model['model_id'], 'deepseek-v4-flash-free')
        self.assertEqual(model['pricing_status'], 'priced')
        self.assertEqual(model['estimated_cost'], 0.0)

    def test_deepseek_v4_flash_paid_alias_is_unpriced_even_if_remote_pricing_exists(self):
        with mock.patch.object(
            dashboard_pricing,
            'openrouter_prices',
            return_value={
                'deepseek/deepseek-v4-flash': {
                    'prompt': '0.0000001',
                    'completion': '0.0000002',
                }
            },
        ):
            result = dashboard_pricing.estimate_cost(
                'opencode-go',
                'deepseek-v4-flash',
                1000,
                500,
            )

        self.assertEqual(result['pricing_status'], 'unpriced')
        self.assertIsNone(result['estimated_cost'])
        self.assertEqual(result['pricing_model_id'], 'deepseek/deepseek-v4-flash')

    def test_codex_interval_uses_event_deltas_and_ignores_old_cumulative(self):
        now_ms = int(time.time() * 1000)
        created_ms = now_ms - 40 * 86400000
        updated_ms = now_ms - 3600000
        self._write_codex_fixture(created_ms=created_ms, updated_ms=updated_ms, thread_id="codex-long-lived")

        records = dashboard_sources.codex_records(days=30)
        self.assertEqual(len(records), 1)
        record = records[0]
        expected_updated_date = time.strftime('%Y-%m-%d', time.localtime(updated_ms / 1000))
        old_created_date = time.strftime('%Y-%m-%d', time.localtime(created_ms / 1000))
        expected_event_ms = (updated_ms // 1000) * 1000

        self.assertEqual(record['id'], 'codex-long-lived')
        self.assertEqual(record['timestamp'], expected_event_ms)
        self.assertEqual(record['date'], expected_updated_date)
        self.assertTrue(record['created'].startswith(expected_updated_date))
        self.assertNotEqual(record['date'], old_created_date)
        # Only the in-window delta is counted, never the older cumulative total.
        self.assertEqual(record['raw_tokens_input'], 500)
        self.assertEqual(record['cache_read'], 150)
        self.assertEqual(record['tokens_input'], 350)
        self.assertEqual(record['tokens_output'], 100)
        self.assertEqual(record['tokens_total'], 450)
        self.assertEqual(record['tokens_effective_total'], 600)

    def test_codex_all_time_includes_events_before_interval_cutoff(self):
        now_ms = int(time.time() * 1000)
        created_ms = now_ms - 40 * 86400000
        updated_ms = now_ms - 3600000
        self._write_codex_fixture(created_ms=created_ms, updated_ms=updated_ms, thread_id="codex-all-time")

        records = dashboard_sources.codex_records(days=60)

        self.assertEqual(len(records), 2)
        self.assertEqual(sum(record['raw_tokens_input'] for record in records), 1500)
        self.assertEqual(sum(record['cache_read'] for record in records), 400)
        self.assertEqual(sum(record['tokens_input'] for record in records), 1100)
        self.assertEqual(sum(record['tokens_output'] for record in records), 225)

    def test_codex_duplicate_snapshots_and_response_records_are_deduped(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(
            thread_id="codex-deduped",
            events=[
                {
                    "timestamp_ms": now_ms - 300000,
                    "kind": "token_usage_record",
                    "response_id": "response-1",
                    "total": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                    "delta": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                },
                {
                    "timestamp_ms": now_ms - 300000,
                    "kind": "token_usage_record",
                    "response_id": "response-1",
                    "total": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                    "delta": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                },
                {
                    "timestamp_ms": now_ms - 240000,
                    "kind": "token_usage_record",
                    "response_id": "response-2",
                    "total": {"input_tokens": 1500, "cached_input_tokens": 400, "output_tokens": 225},
                    "delta": {"input_tokens": 500, "cached_input_tokens": 150, "output_tokens": 100},
                },
            ],
        )

        records = dashboard_sources.codex_records(days=30)

        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record['messages'], 2)
        self.assertEqual(record['raw_tokens_input'], 1500)
        self.assertEqual(record['cache_read'], 400)
        self.assertEqual(record['tokens_input'], 1100)
        self.assertEqual(record['tokens_output'], 225)

    def test_codex_response_identity_deduplicates_raw_records_across_interval(self):
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - 86400000
        self._write_codex_fixture(thread_id="codex-response-identity")
        cases = [(kind, location) for kind in ("token_usage_record", "token_count", "task_complete", "other")
                 for location in ("top-level", "payload")]
        for kind, identity_location in cases:
            with self.subTest(kind=kind, identity_location=identity_location):
                lines = []
                for timestamp_ms in (start_ms - 10000, start_ms + 10000):
                    event = {
                        "timestamp": self._codex_timestamp(timestamp_ms),
                        "type": kind,
                        "payload": {"last_token_usage": {"input_tokens": 100, "output_tokens": 10}},
                    }
                    target = event if identity_location == "top-level" else event["payload"]
                    target["response_id"] = "same-response"
                    lines.append(json.dumps(event))
                self.codex_rollout_path.write_text("\n".join(lines) + "\n")

                all_time = dashboard_sources.codex_records(days=None)
                self.assertEqual(sum(row["tokens_total"] for row in all_time), 110)
                self.assertEqual(dashboard_sources.codex_records(start_ms=start_ms, end_ms=now_ms), [])

    def test_codex_reported_delta_wins_when_cumulative_baseline_is_missing(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(
            thread_id="codex-truncated-rollout",
            events=[
                {
                    "timestamp_ms": now_ms - 120000,
                    "kind": "token_usage_record",
                    "response_id": "response-after-compaction",
                    "total": {"input_tokens": 1500, "cached_input_tokens": 400, "output_tokens": 225},
                    "delta": {"input_tokens": 500, "cached_input_tokens": 150, "output_tokens": 100},
                },
            ],
        )

        records = dashboard_sources.codex_records(days=30)

        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record['raw_tokens_input'], 500)
        self.assertEqual(record['cache_read'], 150)
        self.assertEqual(record['tokens_input'], 350)
        self.assertEqual(record['tokens_output'], 100)
        self.assertEqual(record['tokens_total'], 450)

    def test_codex_interval_ignores_unanchored_cumulative_first_snapshot(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(
            thread_id="codex-unanchored-total",
            events=[{
                "timestamp_ms": now_ms - 120000,
                "kind": "event_msg",
                "total": {"input_tokens": 1800, "cached_input_tokens": 300, "output_tokens": 200},
            }],
        )
        records = dashboard_sources.codex_records(start_ms=now_ms - 300000, end_ms=now_ms)
        self.assertEqual(records, [])
        all_time = dashboard_sources.codex_records(days=None)
        self.assertEqual(len(all_time), 1)
        self.assertEqual(all_time[0]["tokens_total"], 1700)

    def test_codex_keeps_equal_deltas_from_distinct_responses(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(
            thread_id="codex-equal-deltas",
            events=[
                {"timestamp_ms": now_ms - 2 * 86400000, "kind": "token_usage_record", "response_id": "r1",
                 "total": {"input_tokens": 100, "output_tokens": 10},
                 "delta": {"input_tokens": 100, "output_tokens": 10}},
                {"timestamp_ms": now_ms - 86400000, "kind": "token_usage_record", "response_id": "r2",
                 "total": {"input_tokens": 100, "output_tokens": 10},
                 "delta": {"input_tokens": 100, "output_tokens": 10}},
            ],
        )
        records = dashboard_sources.codex_records(days=None)
        self.assertEqual(len(records), 2)
        self.assertEqual([row["tokens_total"] for row in records], [110, 110])

    def test_codex_does_not_recount_unchanged_snapshot_inside_interval(self):
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - 86400000
        self._write_codex_fixture(
            thread_id="codex-repeated-snapshot-range",
            events=[
                {"timestamp_ms": start_ms - 1000, "kind": "event_msg",
                 "total": {"input_tokens": 100, "output_tokens": 10},
                 "delta": {"input_tokens": 100, "output_tokens": 10}},
                {"timestamp_ms": now_ms - 1000, "kind": "event_msg",
                 "total": {"input_tokens": 100, "output_tokens": 10},
                 "delta": {"input_tokens": 100, "output_tokens": 10}},
            ],
        )
        self.assertEqual(dashboard_sources.codex_records(start_ms=start_ms, end_ms=now_ms), [])

    def test_codex_keeps_valid_usage_when_optional_info_is_null(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(thread_id="codex-null-info", events=[])
        self.codex_rollout_path.write_text(
            self.codex_rollout_path.read_text(encoding="utf-8") + json.dumps({
                "timestamp": self._codex_timestamp(now_ms - 60000),
                "type": "token_usage_record",
                "payload": {"info": None, "usage": {"input_tokens": 44, "output_tokens": 9}},
            }) + "\n",
            encoding="utf-8",
        )
        records = dashboard_sources.codex_records(days=30)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["tokens_total"], 53)

    def test_codex_metadata_only_parser_skips_conversation_records(self):
        now_ms = int(time.time() * 1000)
        self._write_codex_fixture(thread_id="codex-metadata-only")
        rollout = self.codex_rollout_path
        lines = rollout.read_text(encoding="utf-8").splitlines()
        usage_record = json.loads(lines[1])
        usage_record["conversation"] = {"content": [{"type": "input_text", "text": "x" * 10000}]}
        lines[1] = json.dumps(usage_record)
        lines.insert(1, json.dumps({
            "timestamp": self._codex_timestamp(now_ms - 60000),
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "x" * 10000}]},
        }))
        rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")

        decoded_fragments = []
        original_decode = dashboard_codex.json.JSONDecoder.raw_decode

        def tracked_decode(decoder, value, idx=0):
            result, end = original_decode(decoder, value, idx)
            decoded_fragments.append(value[idx:end])
            return result, end

        with mock.patch.object(dashboard_codex.json.JSONDecoder, 'raw_decode', tracked_decode):
            records = dashboard_sources.codex_records(days=30)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['tokens_total'], 1325)
        self.assertFalse(any('x' * 1000 in fragment for fragment in decoded_fragments))
        self.assertFalse(any('input_text' in fragment for fragment in decoded_fragments))

    def test_codex_multi_day_events_report_one_session(self):
        now_ms = int(time.time() * 1000)
        day_one = now_ms - 2 * 86400000
        day_two = now_ms - 86400000
        self._write_codex_fixture(
            created_ms=day_one,
            updated_ms=day_two,
            thread_id="codex-multi-day",
            events=[
                {
                    "timestamp_ms": day_one,
                    "total": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                    "delta": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 125},
                },
                {
                    "timestamp_ms": day_two,
                    "total": {"input_tokens": 1500, "cached_input_tokens": 400, "output_tokens": 225},
                    "delta": {"input_tokens": 500, "cached_input_tokens": 150, "output_tokens": 100},
                },
            ],
        )

        records = dashboard_sources.codex_records(days=30)
        self.assertEqual(len(records), 2)
        self.assertEqual(dashboard_sources.codex_overview(days=30)['total_sessions'], 1)
        models = dashboard_sources.aggregate_codex_models(days=30)
        self.assertEqual(models[0]['sessions'], 1)
        self.assertEqual(models[0]['tokens_total'], 1325)

        daily = self.client.get('/api/daily?days=30&tool_id=codex').get_json()
        self.assertEqual(daily['dates'][0], daily['interval']['start'])
        self.assertEqual(daily['dates'][-1], daily['interval']['end'])
        expected_date_count = (
            datetime.date.fromisoformat(daily['interval']['end'])
            - datetime.date.fromisoformat(daily['interval']['start'])
        ).days + 1
        self.assertEqual(len(daily['dates']), expected_date_count)
        active_dates = [
            date for date in daily['dates']
            if daily['data'][date].get('openai/gpt-5.5', {}).get('tokens_total')
        ]
        self.assertEqual(len(active_dates), 2)
        self.assertEqual(sum(
            daily['data'][date]['openai/gpt-5.5']['tokens_total']
            for date in active_dates
        ), 1325)

    def test_codex_records_support_older_state_without_preview_column(self):
        self._write_codex_fixture(
            thread_id="codex-old-schema",
            title="",
            include_preview=False,
        )

        records = dashboard_sources.codex_records(days=30)

        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record['id'], 'codex-old-schema')
        self.assertEqual(record['title'], 'codex-old-schema')
        self.assertEqual(record['tokens_input'], 1100)
        self.assertEqual(record['tokens_output'], 225)

    def _write_hermes_fixture(self, *, started_at: float | None = None, session_id: str = 'hermes-1') -> None:
        state = Path(self.tmpdir.name) / 'hermes-state.db'
        if state.exists():
            state.unlink()
        started_at = started_at if started_at is not None else time.time() - 3600
        conn = sqlite3.connect(state)
        conn.execute(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                user_id TEXT,
                model TEXT,
                model_config TEXT,
                system_prompt TEXT,
                parent_session_id TEXT,
                started_at REAL NOT NULL,
                ended_at REAL,
                end_reason TEXT,
                message_count INTEGER DEFAULT 0,
                tool_call_count INTEGER DEFAULT 0,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                cache_read_tokens INTEGER DEFAULT 0,
                cache_write_tokens INTEGER DEFAULT 0,
                reasoning_tokens INTEGER DEFAULT 0,
                billing_provider TEXT,
                billing_base_url TEXT,
                billing_mode TEXT,
                estimated_cost_usd REAL,
                actual_cost_usd REAL,
                cost_status TEXT,
                cost_source TEXT,
                pricing_version TEXT,
                title TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO sessions (
                id, source, model, started_at, ended_at, message_count,
                tool_call_count, input_tokens, output_tokens, cache_read_tokens,
                cache_write_tokens, billing_provider, estimated_cost_usd,
                cost_status, cost_source, title
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id, 'cli', 'gpt-5.5', started_at, started_at + 120,
                7, 3, 2000, 500, 8000, 125, 'openai-codex', 0.42,
                'estimated', 'session accounting', 'Hermes adapter implementation',
            ),
        )
        conn.commit()
        conn.close()
        dashboard_config.HERMES_STATE_PATH = str(state)

    def _write_cursor_fixture(self, *, session_id: str = 'cursor-1', timestamp_ms: int | None = None) -> None:
        state = self.cursor_fixture_state_path
        if state.exists():
            state.unlink()
        timestamp_ms = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000) - 3600000
        conn = sqlite3.connect(state)
        conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
        composer = {
            'composerId': session_id,
            'name': 'Fix build failure',
            'createdAt': timestamp_ms,
            'lastUpdatedAt': timestamp_ms + 120000,
            'status': 'completed',
            'context': {
                'fileSelections': [
                    {
                        'uri': {
                            'fsPath': '/tmp/cursor-project/src/main.py',
                        }
                    }
                ]
            },
            'conversation': [
                {
                    'type': 1,
                    'text': 'help fix build',
                },
                {
                    'type': 2,
                    'text': 'I inspected build failure and applied fix.',
                    'usageUuid': f'{session_id}-usage-1',
                    'tokenCount': {'inputTokens': 1200, 'outputTokens': 300},
                    'timingInfo': {
                        'clientStartTime': timestamp_ms,
                        'clientSettleTime': timestamp_ms + 60000,
                        'clientEndTime': timestamp_ms + 60000,
                    },
                },
                {
                    'type': 1,
                    'text': 'also clean warnings',
                },
                {
                    'type': 2,
                    'text': 'Warnings cleaned.',
                    'usageUuid': f'{session_id}-usage-2',
                    'tokenCount': {'inputTokens': 800, 'outputTokens': 200},
                    'timingInfo': {
                        'clientStartTime': timestamp_ms + 61000,
                        'clientSettleTime': timestamp_ms + 120000,
                        'clientEndTime': timestamp_ms + 120000,
                    },
                },
            ],
        }
        conn.execute(
            "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
            (f'composerData:{session_id}', json.dumps(composer)),
        )
        conn.commit()
        conn.close()
        dashboard_config.CURSOR_STATE_PATH = str(state)
        dashboard_config.CURSOR_SOURCE_PATH = str(state)

    def _write_cursor_prompt_fixture(self, *, session_id: str = 'cursor-prompt', timestamp_ms: int | None = None) -> None:
        state = self.cursor_fixture_state_path
        if state.exists():
            state.unlink()
        timestamp_ms = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000) - 3600000
        conn = sqlite3.connect(state)
        conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
        composer = {
            'composerId': session_id,
            'name': 'Explain token summary',
            'createdAt': timestamp_ms,
            'lastUpdatedAt': timestamp_ms + 60000,
            'contextTokensUsed': 3200,
            'promptTokenBreakdown': {
                'totalUsedTokens': 4500,
            },
            'fullConversationHeadersOnly': [
                {'type': 1, 'createdAt': '2026-06-20T10:00:00.000Z'},
                {'type': 2, 'createdAt': '2026-06-20T10:01:00.000Z'},
            ],
            'conversation': [
                {'type': 1, 'text': 'summarize this repo'},
                {'type': 2, 'text': 'summary without tokenCount'},
            ],
        }
        conn.execute(
            "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
            (f'composerData:{session_id}', json.dumps(composer)),
        )
        conn.commit()
        conn.close()
        dashboard_config.CURSOR_STATE_PATH = str(state)
        dashboard_config.CURSOR_SOURCE_PATH = str(state)

    def test_cursor_records_flow_into_sources_and_history_without_invented_tokens(self):
        self._write_cursor_fixture()

        overview = self.client.get('/api/overview?days=30').get_json()
        sources = {item['id']: item for item in overview['tool_sources']}
        self.assertEqual(sources['cursor']['status'], 'active')
        self.assertEqual(sources['cursor']['status_label'], 'Cursor IDE source detected')
        self.assertEqual(sources['cursor']['source_type'], 'Cursor IDE composer SQLite database')
        self.assertEqual(sources['cursor']['sessions'], 1)
        self.assertEqual(sources['cursor']['tokens_input'], 2000)
        self.assertEqual(sources['cursor']['non_cache_input'], 2000)
        self.assertEqual(sources['cursor']['tokens_output'], 500)
        self.assertEqual(sources['cursor']['session_tokens'], 2500)
        self.assertEqual(sources['cursor']['tokens_total'], 2500)
        self.assertIsNone(sources['cursor']['cache_read'])
        self.assertIsNone(sources['cursor']['cache_write'])
        self.assertIn('tokenCount fields', sources['cursor']['metrics_note'])

        models = self.client.get('/api/models?days=30').get_json()
        cursor_model = next(item for item in models if item['tool_id'] == 'cursor')
        self.assertEqual(cursor_model['label'], 'Model unavailable (Cursor)')
        self.assertEqual(cursor_model['sessions'], 1)
        self.assertEqual(cursor_model['tokens_input'], 2000)
        self.assertEqual(cursor_model['tokens_output'], 500)
        self.assertEqual(cursor_model['tokens_total'], 2500)
        self.assertEqual(cursor_model['tokens_effective_total'], 2500)

        daily = self.client.get('/api/daily?days=30&tool_id=cursor').get_json()
        self.assertEqual(daily['selected_tool_id'], 'cursor')
        self.assertEqual(daily['models'][0]['id'], 'cursor/model-unavailable')
        first_day = next(
            day for day in daily['dates']
            if daily['data'][day].get('cursor/model-unavailable', {}).get('tokens_total')
        )
        self.assertEqual(daily['data'][first_day]['cursor/model-unavailable']['tokens_total'], 2500)

        history = self.client.get('/api/usage-history?limit=20').get_json()
        cursor_history = next(item for item in history if item['tool_id'] == 'cursor')
        self.assertEqual(cursor_history['messages'], 4)
        self.assertEqual(cursor_history['tokens_input'], 2000)
        self.assertEqual(cursor_history['tokens_output'], 500)
        self.assertEqual(cursor_history['tokens_total'], 2500)
        self.assertIn('tokenCount fields', cursor_history['metrics_note'])

    def test_cursor_prompt_context_records_flow_without_invented_output_or_cache(self):
        self._write_cursor_prompt_fixture()

        records = dashboard_sources.cursor_records(days=30)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record['tokens_input'], 4500)
        self.assertIsNone(record['tokens_output'])
        self.assertEqual(record['tokens_total'], 4500)
        self.assertEqual(record['messages'], 2)
        self.assertEqual(record['assistant_messages'], 1)
        self.assertIsNone(record['cache_read'])
        self.assertIsNone(record['cache_write'])
        self.assertIn('promptTokenBreakdown.totalUsedTokens', record['metrics_note'])

        overview = self.client.get('/api/overview?days=30').get_json()
        cursor_source = next(item for item in overview['tool_sources'] if item['id'] == 'cursor')
        self.assertEqual(cursor_source['tokens_input'], 4500)
        self.assertIsNone(cursor_source['tokens_output'])
        self.assertEqual(cursor_source['tokens_total'], 4500)

    def test_cursor_mixed_known_and_unknown_output_keeps_output_unavailable(self):
        self._write_cursor_fixture(session_id='cursor-token-count')
        timestamp_ms = int(time.time() * 1000) - 1800000
        conn = sqlite3.connect(self.cursor_fixture_state_path)
        composer = {
            'composerId': 'cursor-prompt-context',
            'name': 'Context only tokens',
            'createdAt': timestamp_ms,
            'lastUpdatedAt': timestamp_ms + 60000,
            'promptTokenBreakdown': {
                'totalUsedTokens': 4500,
            },
            'conversation': [
                {'type': 1, 'text': 'summarize this repo'},
                {'type': 2, 'text': 'summary without tokenCount'},
            ],
        }
        conn.execute(
            "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
            ('composerData:cursor-prompt-context', json.dumps(composer)),
        )
        conn.commit()
        conn.close()

        records = dashboard_sources.cursor_records(days=30)
        self.assertEqual(len(records), 2)
        self.assertIn(None, {record['tokens_output'] for record in records})
        self.assertIn(500, {record['tokens_output'] for record in records})

        overview = self.client.get('/api/overview?days=30').get_json()
        self.assertIsNone(overview['total_output'])
        self.assertIn('Cursor', overview['active_tool_label'])
        cursor_source = next(item for item in overview['tool_sources'] if item['id'] == 'cursor')
        self.assertEqual(cursor_source['tokens_input'], 6500)
        self.assertIsNone(cursor_source['tokens_output'])
        self.assertEqual(cursor_source['tokens_total'], 7000)
        self.assertEqual(cursor_source['session_tokens'], 7000)

        models = self.client.get('/api/models?days=30').get_json()
        cursor_model = next(item for item in models if item['tool_id'] == 'cursor')
        self.assertEqual(cursor_model['tokens_input'], 6500)
        self.assertIsNone(cursor_model['tokens_output'])
        self.assertEqual(cursor_model['tokens_total'], 7000)
        self.assertEqual(cursor_model['tokens_effective_total'], 7000)

    def test_cursor_records_respect_days_window(self):
        old_ms = int((time.time() - 40 * 86400) * 1000)
        self._write_cursor_fixture(session_id='cursor-old', timestamp_ms=old_ms)

        records = dashboard_sources.cursor_records(days=30)
        self.assertEqual(records, [])

        overview = self.client.get('/api/overview?days=30').get_json()
        sources = {item['id']: item for item in overview['tool_sources']}
        self.assertEqual(sources['cursor']['status'], 'active')
        self.assertEqual(sources['cursor']['status_label'], 'Cursor IDE source detected')
        self.assertIsNone(sources['cursor']['sessions'])
        self.assertIsNone(sources['cursor']['tokens_total'])
        self.assertNotIn('Cursor', overview['active_tool_label'])

    def test_hermes_records_flow_into_sources_models_daily_and_history(self):
        self._write_hermes_fixture()

        overview = self.client.get('/api/overview?days=30').get_json()
        self.assertEqual(overview['active_tool_label'], 'OpenCode + Hermes')
        sources = {item['id']: item for item in overview['tool_sources']}
        self.assertEqual(sources['hermes']['status'], 'active')
        self.assertEqual(sources['hermes']['status_label'], 'Active source')
        self.assertEqual(sources['hermes']['source_type'], 'Hermes session SQLite database')
        self.assertEqual(sources['hermes']['sessions'], 1)
        self.assertEqual(sources['hermes']['tokens_input'], 10125)
        self.assertEqual(sources['hermes']['non_cache_input'], 2000)
        self.assertEqual(sources['hermes']['tokens_output'], 500)
        self.assertEqual(sources['hermes']['session_tokens'], 2500)
        self.assertEqual(sources['hermes']['tokens_total'], 10625)
        self.assertEqual(sources['hermes']['cache_read'], 8000)
        self.assertEqual(sources['hermes']['cache_write'], 125)

        models = self.client.get('/api/models?days=30').get_json()
        hermes_model = next(item for item in models if item['tool_id'] == 'hermes')
        self.assertEqual(hermes_model['chart_model_id'], 'openai-codex/gpt-5.5')
        self.assertEqual(hermes_model['tokens_input'], 2000)
        self.assertEqual(hermes_model['tokens_total'], 2500)
        self.assertEqual(hermes_model['tokens_effective_total'], 10625)
        self.assertEqual(hermes_model['pricing_model_id'], 'openai-codex/gpt-5.5')
        self.assertEqual(hermes_model['pricing_url'], 'https://openrouter.ai/openai/gpt-5.5')
        self.assertEqual(hermes_model['pricing_status'], 'priced')
        self.assertEqual(hermes_model['pricing_source'], 'Hermes session accounting')
        self.assertEqual(hermes_model['estimated_cost'], 0.42)
        self.assertEqual(hermes_model['cost_breakdown'], None)
        self.assertEqual(hermes_model['label'], 'gpt-5.5 (openai-codex)')
        self.assertTrue(hermes_model['cache_write_available'])

        daily = self.client.get('/api/daily?days=30&tool_id=hermes').get_json()
        self.assertEqual(daily['selected_tool_id'], 'hermes')
        self.assertEqual(daily['models'][0]['id'], 'openai-codex/gpt-5.5')
        first_day = next(
            day for day in daily['dates']
            if daily['data'][day].get('openai-codex/gpt-5.5', {}).get('tokens_total')
        )
        self.assertEqual(daily['data'][first_day]['openai-codex/gpt-5.5']['tokens_total'], 2500)
        self.assertEqual(daily['data'][first_day]['openai-codex/gpt-5.5']['tokens_effective_total'], 10625)
        self.assertEqual(daily['data'][first_day]['openai-codex/gpt-5.5']['cache_write'], 125)

        all_daily = self.client.get('/api/daily?days=30').get_json()
        self.assertEqual(all_daily['data'][first_day]['openai-codex/gpt-5.5']['cache_write'], 125)

        history = self.client.get('/api/usage-history?limit=20').get_json()
        hermes_history = next(item for item in history if item['tool_id'] == 'hermes')
        self.assertEqual(hermes_history['tokens_input'], 2000)
        self.assertEqual(hermes_history['cache_write'], 125)
        self.assertIn('Hermes session totals', hermes_history['metrics_note'])

    def test_hermes_model_cost_is_partial_when_any_grouped_session_lacks_accounting(self):
        started_at = time.time() - 3600
        self._write_hermes_fixture(started_at=started_at, session_id='hermes-priced')
        conn = sqlite3.connect(dashboard_config.HERMES_STATE_PATH)
        conn.execute(
            """
            INSERT INTO sessions (
                id, source, model, started_at, ended_at, message_count,
                tool_call_count, input_tokens, output_tokens, cache_read_tokens,
                cache_write_tokens, billing_provider, estimated_cost_usd,
                actual_cost_usd, cost_status, cost_source, title
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                'hermes-unpriced', 'cli', 'gpt-5.5', started_at + 60, started_at + 180,
                4, 1, 3000, 700, 9000, 0, 'openai-codex', None, None,
                None, None, 'Hermes session without accounting',
            ),
        )
        conn.commit()
        conn.close()

        models = self.client.get('/api/models?days=30').get_json()
        hermes_model = next(item for item in models if item['tool_id'] == 'hermes')

        self.assertEqual(hermes_model['sessions'], 2)
        self.assertEqual(hermes_model['tokens_total'], 6200)
        self.assertEqual(hermes_model['pricing_status'], 'partial')
        self.assertIsNone(hermes_model['estimated_cost'])
        self.assertIn('OpenAI official API pricing', hermes_model['pricing_source'])
        self.assertIn('Hermes session accounting covers 1/2 sessions', hermes_model['pricing_source'])
        self.assertEqual(hermes_model['pricing_model_id'], 'openai/gpt-5.5')
        self.assertEqual(hermes_model['partial_cost_usd'], 0.0695)
        self.assertEqual(hermes_model['session_accounting_partial_cost_usd'], 0.42)
        self.assertEqual(hermes_model['cost_basis'], 'api_equivalent_estimate_with_partial_session_accounting')
        self.assertAlmostEqual(hermes_model['cost_breakdown']['input'], 0.025)
        self.assertAlmostEqual(hermes_model['cost_breakdown']['output'], 0.036)
        self.assertAlmostEqual(hermes_model['cost_breakdown']['cache_read'], 0.0085)
        self.assertEqual(hermes_model['accounted_sessions'], 1)
        self.assertEqual(hermes_model['unaccounted_sessions'], 1)
        self.assertEqual(hermes_model['accounted_tokens_total'], 2500)
        self.assertEqual(hermes_model['unaccounted_tokens_total'], 3700)

    def test_hermes_unknown_none_zero_cost_uses_pricing_fallback(self):
        self._write_hermes_fixture()
        conn = sqlite3.connect(dashboard_config.HERMES_STATE_PATH)
        conn.execute(
            """
            UPDATE sessions
            SET estimated_cost_usd = 0.0,
                actual_cost_usd = NULL,
                cost_status = 'unknown',
                cost_source = 'none',
                billing_provider = 'openai-codex'
            WHERE id = 'hermes-1'
            """
        )
        conn.commit()
        conn.close()

        models = self.client.get('/api/models?days=30').get_json()
        hermes_model = next(item for item in models if item['tool_id'] == 'hermes')

        self.assertEqual(hermes_model['pricing_status'], 'partial')
        self.assertIn('missing prices for input_cache_write', hermes_model['pricing_source'])
        self.assertEqual(hermes_model['pricing_model_id'], 'openai/gpt-5.5')
        self.assertEqual(hermes_model['accounted_sessions'], 0)
        self.assertEqual(hermes_model['unaccounted_sessions'], 1)
        self.assertIsNone(hermes_model['estimated_cost'])
        self.assertGreater(hermes_model['partial_cost_usd'], 0)

    def test_hermes_records_use_started_timestamp_for_window_and_display_date(self):
        started_at = time.time() - 40 * 86400
        self._write_hermes_fixture(started_at=started_at, session_id='hermes-old')

        records = dashboard_sources.hermes_records(days=30)
        self.assertEqual(records, [])


    def test_settings_page_describes_current_cost_and_token_rules(self):
        response = self.client.get('/settings')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('Overview Total Tokens include session tokens plus cache read/write', html)
        self.assertIn('table/session totals use session-token semantics when labeled', html)
        self.assertIn('OpenCode is always supported', html)
        self.assertIn('Codex CLI becomes active when its local state is present', html)
        self.assertIn('Hermes becomes active when its local state is present', html)
        self.assertNotIn('OpenCode is the active source today', html)
        self.assertIn('Cost is an API-equivalent estimate from matched provider pricing when available', html)
        self.assertIn('not necessarily actual subscription billing', html)

    def test_settings_page_shows_configured_source_paths_and_supported_env_overrides(self):
        response = self.client.get('/settings')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        # shows actual configured OpenCode path (test DB), not a hardcoded default
        self.assertIn(display_like_app(self.db_path), html)
        self.assertIn('OPENCODE_DB_PATH', html)
        self.assertIn('DASHBOARD_CURSOR_STATE_PATH', html)
        # no misleading hardcoded-only path claim
        self.assertNotIn('~/.local/share/opencode/opencode.db</div>', html)
        # shows source labels/statuses from config
        self.assertIn('Configured Source Paths', html)
        self.assertIn('OpenCode', html)
        self.assertIn('Codex CLI', html)
        self.assertIn('Hermes', html)
        self.assertIn('Cursor', html)

    def test_opencode_db_path_env_override_is_respected(self):
        import importlib
        import os
        from dashboard import config as cfg
        old_env = os.environ.get('OPENCODE_DB_PATH')
        old_db_path = cfg.DB_PATH
        try:
            with tempfile.TemporaryDirectory() as td:
                custom = os.path.join(td, 'custom-opencode.db')
                os.environ['OPENCODE_DB_PATH'] = custom
                importlib.reload(cfg)
                self.assertEqual(cfg.DB_PATH, custom)
                # current_tool_sources reflects the overridden path
                sources = {s['id']: s for s in cfg.current_tool_sources()}
                self.assertEqual(sources['opencode']['source_path'], cfg.display_path(custom))
        finally:
            if old_env is None:
                os.environ.pop('OPENCODE_DB_PATH', None)
            else:
                os.environ['OPENCODE_DB_PATH'] = old_env
            # restore the module-level DB_PATH the test suite configured
            cfg.DB_PATH = old_db_path

    def test_settings_page_shows_unavailable_status_for_missing_opencode_db(self):
        missing = Path(self.tmpdir.name) / "missing-opencode.db"
        original = dashboard_config.DB_PATH
        try:
            dashboard_config.DB_PATH = str(missing)
            response = self.client.get('/settings')
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn(display_like_app(missing), html)
            self.assertIn('No local DB', html)
            # OpenCode row must not be labeled Active when DB is missing
            # (other sources remain Planned adapter in this fixture)
            self.assertNotIn('Active source', html)
        finally:
            dashboard_config.DB_PATH = original

    def test_settings_page_shows_unavailable_status_for_incompatible_opencode_schema(self):
        incompatible = Path(self.tmpdir.name) / "opencode-v2.db"
        build_incompatible_opencode_v2_db(incompatible)
        original = dashboard_config.DB_PATH
        try:
            dashboard_config.DB_PATH = str(incompatible)
            response = self.client.get('/settings')
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn(display_like_app(incompatible), html)
            self.assertIn('Unsupported schema', html)
            self.assertNotIn('Active source', html)
        finally:
            dashboard_config.DB_PATH = original

    def test_overview_page_includes_clickable_metric_tooltips(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('class="meta-info-wrap"', html)
        self.assertIn('class="meta-tooltip"', html)
        self.assertIn('aria-expanded="false"', html)
        self.assertIn('Input Tokens', html)
        self.assertIn('Top cards show full token volume', html)
        self.assertIn('Total token volume = input tokens + output tokens', html)
        self.assertIn('bindMetaInfoInteractions', html)
        self.assertIn('<link rel="icon" href="/favicon.ico" type="image/svg+xml">', html)

    def test_mobile_navigation_has_accessible_links_and_safe_area_spacing(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('<nav class="mobile-nav" aria-label="Primary navigation">', html)
        mobile_nav = html.split('<nav class="mobile-nav"', 1)[1].split('</nav>', 1)[0]
        for href, label in (
            ('#cost', 'Overview'),
            ('#models', 'Models'),
            ('#usage', 'Usage'),
            ('/settings', 'Settings'),
        ):
            self.assertIn(f'href="{href}"', mobile_nav)
            self.assertIn(f'<span>{label}</span>', mobile_nav)
        self.assertIn('position: fixed;', html)
        self.assertIn('display: flex;', html)
        self.assertIn('padding: 24px 16px calc(80px + env(safe-area-inset-bottom));', html)
        self.assertIn('scroll-padding-bottom: calc(80px + env(safe-area-inset-bottom));', html)
        self.assertIn('.nav-item:focus-visible', html)
        self.assertIn('function setActiveSectionNav(id)', html)
        self.assertIn("link.setAttribute('aria-current', 'location')", html)
        self.assertIn("link.removeAttribute('aria-current')", html)
        self.assertIn('let explicitlySelectedNavSectionId = null;', html)
        self.assertIn('function clearExplicitNavSelectionOnScrollGesture(event)', html)
        self.assertIn("window.addEventListener('touchmove', clearExplicitNavSelectionOnScrollGesture", html)
        self.assertIn('const horizontalDistance = Math.abs(touch.clientX - start.x);', html)
        self.assertIn('function syncExplicitNavSelectionFromHash()', html)
        self.assertIn('syncExplicitNavSelectionFromHash();', html)
        self.assertIn("window.addEventListener('hashchange', syncExplicitNavSelectionFromHash)", html)
        self.assertIn('const navSectionIds = new Set(', html)
        self.assertIn('function updateActiveSectionNavFromViewport()', html)
        self.assertIn('const rect = section.getBoundingClientRect();', html)
        self.assertIn('const atDocumentBottom = window.scrollY > 0', html)
        self.assertIn("window.addEventListener('scroll', updateActiveSectionNavFromViewport, { passive: true });", html)

    def test_favicon_route_returns_svg_icon(self):
        response = self.client.get('/favicon.ico')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/svg+xml')
        self.assertIn('<svg', response.get_data(as_text=True))

    def test_dashboard_template_uses_button_based_accessible_controls(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("document.createElement('button')", html)
        self.assertIn("className = 'chart-focus-button'", html)
        self.assertIn('item.className = `legend-item', html)
        self.assertIn('backgroundColor: m.color', html)
        self.assertIn('item.appendChild(createLegendDot(m.color))', html)
        self.assertIn("if (m.id === 'other') item.setAttribute('aria-disabled', 'true')", html)
        self.assertIn("if (m.id !== 'other') item.addEventListener('click'", html)
        self.assertIn("button.textContent = active ? 'Clear focus' : 'Focus chart'", html)
        self.assertIn('role="img" aria-label="Daily effective token volume by model (input + output + cache read + cache write)"', html)
        self.assertIn('role="group" aria-label="Usage date range"', html)
        self.assertIn('data-days="3"', html)
        self.assertLess(html.index('data-days="3"'), html.index('data-days="7"'))
        self.assertIn('class="pill active" data-days="7" aria-pressed="true"', html)
        self.assertIn('class="pill" data-days="30" aria-pressed="false"', html)
        self.assertIn('data-preset="week"', html)
        self.assertIn('let currentDays = 7;', html)
        self.assertNotIn('let currentDays = 30;', html)
        self.assertIn("fetch(`/api/overview?${query}", html)
        self.assertIn("fetch(`/api/models?${query}", html)
        self.assertIn("fetch(`/api/daily?${query}", html)
        self.assertIn("fetch(`/api/usage-history?${query}", html)
        self.assertIn('const refreshId = beginRangeRefresh();', html)
        self.assertIn('if (!isCurrentRangeRefresh(refreshId)) return;', html)
        self.assertIn('function rangeQuery()', html)
        self.assertIn('from=${encodeURIComponent(currentFromDate)}&to=${encodeURIComponent(currentToDate)}', html)
        self.assertIn('id="interval-from"', html)
        self.assertIn('id="interval-to"', html)
        self.assertIn('id="range-status"', html)
        self.assertIn('id="range-error" role="alert"', html)
        self.assertIn('function applyCustomInterval()', html)
        self.assertIn('Start date must be on or before end date.', html)

    def test_dashboard_range_refresh_captures_range_and_guards_late_responses(self):
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('const refreshId = beginRangeRefresh();', html)
        self.assertIn('const query = rangeQuery();', html)
        self.assertIn('loadAll(refreshId, query)', html)
        self.assertGreaterEqual(html.count('if (!isCurrentRangeRefresh(refreshId)) return;'), 4)
        for endpoint in ('overview', 'models', 'daily', 'usage-history'):
            self.assertIn(f'fetch(`/api/{endpoint}?${{query}}', html)
        self.assertIn('function updateRangeStatus()', html)
        self.assertIn('API-Equivalent Cost', html)
        self.assertLess(html.index('Total Tokens'), html.index('API-Equivalent Cost'))
        self.assertLess(html.index('API-Equivalent Cost'), html.index('Input Tokens'))
        self.assertLess(html.index('Output Tokens'), html.index('Sessions'))
        self.assertIn('Usage Summary', html)
        self.assertIn('usage-summary-primary', html)
        self.assertIn('pricingCoverageLabel', html)
        self.assertLess(html.index('Daily Tokens by Model'), html.index('Tool Sources'))
        self.assertIn('Peak day:', html)
        self.assertIn('Next: inspect', html)
        self.assertIn('Partial estimate', html)
        self.assertIn('estimate-badge', html)
        self.assertIn('partial', html)
        self.assertIn("keepTogether(fmtTokens(sessionTokens), 'direct')", html)
        self.assertIn('cacheShare(cacheTotal, totalTokens)', html)
        self.assertIn("keepTogether(fmtTokens(cacheRead), 'cache read')", html)
        self.assertIn('Direct/session tokens = non-cache input + output', html)
        self.assertIn('Rows show canonical totals: non-cache input + output. Ranking and chart use effective volume including cache. API-equivalent cost is priced from matched provider rates.', html)
        self.assertIn('Breakdown: input ${fmtCost(costParts.input)}', html)
        self.assertIn('cache write ${fmtCost(costParts.cacheWrite)}.${partialMeta}', html)
        self.assertIn("const partialMeta = partialTotal > 0 ?", html)
        self.assertIn("renderChart({ dates: [], models: [], data: {}, top_n: currentTopN, other_count: 0 });\n  renderLegend([]);\n  loadDaily();", html)
        self.assertNotIn("setStatLoading(true);\n  document.getElementById('chart-note').textContent = 'Loading…';\n  loadDaily(currentDays).finally(() => setStatLoading(false));", html)
        self.assertIn('<meta name="theme-color" content="#08090a">', html)
        self.assertIn('color-scheme: dark', html)
        self.assertIn('position: relative;\n    overflow: visible;\n    background: var(--bg-card);', html)
        self.assertIn('background-size: 200% 100%;', html)
        self.assertIn('0% { background-position: 100% 0; }', html)
        self.assertNotIn('transform: translateX(-100%)', html)
        self.assertIn('name="custom-days" type="number"', html)
        self.assertIn('inputmode="numeric" autocomplete="off" placeholder="e.g. 45…"', html)
        self.assertNotIn('transition: all', html)
        self.assertNotIn('Loading...', html)
        self.assertIn('Loading…', html)
        self.assertIn("button.setAttribute('aria-pressed', active ? 'true' : 'false')", html)
        self.assertIn("item.addEventListener('focus', () => setLegendHover(item.dataset.modelId))", html)
        self.assertIn("item.addEventListener('click', () => setChartModelFilter(item.dataset.modelId, item.dataset.modelLabel))", html)
        self.assertNotIn('toggleChartModel', html)
        self.assertIn("id: 'peakDayMarker'", html)
        self.assertIn('Daily total: ${fmtTokens(total)} effective tokens', html)
        self.assertIn('Top contributors:', html)
        self.assertIn('prefers-reduced-motion: reduce', html)
        self.assertIn('class="table-scroll" role="region" aria-label="Model breakdown table"', html)
        self.assertIn('class="table-scroll" role="region" aria-label="Usage history table"', html)
        self.assertNotIn('role="button" data-chart-model-id', html)
        self.assertIn('if (!r.ok)', html)
        self.assertIn("document.getElementById('chart-note').textContent = chartData.error", html)
        self.assertIn('active sources:', html)
        self.assertIn("document.getElementById('db-path-display').textContent = `${sourceLabel} · ${sourcePath}`", html)
        self.assertNotIn('OpenCode · ~/.local/share/opencode/opencode.db</span>', html)
        self.assertIn('App Update', html)
        self.assertIn('id="app-update-button"', html)
        self.assertIn("fetch('/api/app-version', {", html)
        self.assertIn("headers: { 'X-Dashboard-Update': '1' }", html)
        self.assertIn("fetch('/api/update', {", html)
        self.assertIn("method: 'POST'", html)
        self.assertIn("headers: { 'X-Dashboard-Update': '1' }", html)
        self.assertIn('Local changes detected. Update manually to avoid overwriting work.', html)
        self.assertIn('Update failed. Run: git pull --ff-only origin main && uv sync', html)
        self.assertIn('Updated to ${result.new_sha}. Restart required.', html)
        self.assertIn('function appUpdateButtonLabel(version)', html)
        self.assertIn("if (version.status === 'current') return 'Up to Date';", html)
        self.assertIn("if (version.status === 'update_available') return 'Update App';", html)
        self.assertNotIn('id="app-version-pill"', html)
        self.assertNotIn('id="app-update-copy-command"', html)
        self.assertIn('flex: 0 0 160px;', html)
        self.assertIn('min-height: 44px;', html)
        self.assertIn('data-update-status="update_available"', html)
        self.assertIn('background: var(--bg-secondary);', html)
        self.assertIn('font-size: 12px;', html)

    def test_range_refresh_discards_old_response_that_finishes_last(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required for the range-response ordering test')
        html = self.client.get('/').get_data(as_text=True)
        script = f"""
const vm = require('node:vm');
const source = {json.dumps(html)};
const start = source.indexOf('let rangeRefreshId = 0;');
const end = source.indexOf('function loadRange()', start);
if (start < 0 || end < 0) throw new Error('range refresh helpers not found');
const helpers = source.slice(start, end);
const test = `
let rendered = null;
let resolveOld;
let resolveNew;
async function applyResponse(id, response) {{
  const value = await response;
  if (!isCurrentRangeRefresh(id)) return;
  rendered = value;
}}
async function run() {{
  const oldId = beginRangeRefresh();
  const oldResponse = new Promise(resolve => {{ resolveOld = resolve; }});
  const oldRequest = applyResponse(oldId, oldResponse);
  const newId = beginRangeRefresh();
  const newResponse = new Promise(resolve => {{ resolveNew = resolve; }});
  const newRequest = applyResponse(newId, newResponse);
  resolveNew('new range');
  await newRequest;
  resolveOld('old range');
  await oldRequest;
  if (rendered !== 'new range') throw new Error('stale response overwrote current range');
}}
run().catch(error => {{ console.error(error); process.exitCode = 1; }});
`;
new vm.Script(helpers + test).runInThisContext();
"""
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dashboard_template_includes_cost_breakdown_tooltip_logic(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)

        self.assertIn("const breakdown = m.cost_breakdown || {};", html)
        self.assertIn("const breakdownTitle = m.cost_breakdown", html)
        self.assertIn("input ${fmtCost(breakdown.input)}, output ${fmtCost(breakdown.output)}, cache read ${fmtCost(breakdown.cache_read)}, cache write ${fmtCost(breakdown.cache_write)}", html)
        self.assertIn("const sessionAccounting = m.session_accounting_note ? `; ${m.session_accounting_note}` : '';", html)
        self.assertIn("const unpricedTitle = m.pricing_source || `No matched pricing for ${m.pricing_model_id || m.model_id}`;", html)
        self.assertIn("known subtotal ${fmtCost(m.partial_cost_usd)}", html)
        self.assertIn(": unpricedTitle;", html)
        self.assertIn("if (m.pricing_url && m.estimated_cost !== null && m.estimated_cost !== undefined)", html)
        self.assertIn("costLink.href = m.pricing_url;", html)
        self.assertIn("costLink.rel = 'noopener noreferrer';", html)
        self.assertIn("Open pricing reference for ${m.pricing_model_id || m.model_id}", html)

    def _fake_command_runner(self, command_results, calls):
        def runner(args, *, timeout=dashboard_app.APP_COMMAND_TIMEOUT_SECONDS):
            args = tuple(args)
            calls.append(args)
            if args not in command_results:
                raise AssertionError(f'unexpected command: {args!r}')
            result = command_results[args]
            if isinstance(result, list):
                if not result:
                    raise AssertionError(f'no command result left for {args!r}')
                result = result.pop(0)
            return subprocess.CompletedProcess(
                list(args),
                result.get('returncode', 0),
                stdout=result.get('stdout', ''),
                stderr=result.get('stderr', ''),
            )
        return runner

    def test_app_version_checks_origin_main_and_reports_blocked_dirty_update(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--abbrev-ref', 'HEAD'): {'stdout': 'main\n'},
            ('git', 'rev-parse', '--short', 'HEAD'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'def5678\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'def5678-full\n'},
            ('git', 'status', '--porcelain'): {'stdout': ' M app.py\n'},
            ('git', 'merge-base', '--is-ancestor', 'origin/main', 'HEAD'): {'returncode': 1},
            ('git', 'merge-base', '--is-ancestor', 'HEAD', 'origin/main'): {'returncode': 0},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.get('/api/app-version', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['branch'], 'main')
        self.assertEqual(payload['sha'], 'abc1234')
        self.assertEqual(payload['target_ref'], 'origin/main')
        self.assertEqual(payload['target_branch'], 'main')
        self.assertEqual(payload['target_sha'], 'def5678')
        self.assertEqual(payload['status'], 'blocked_dirty')
        self.assertTrue(payload['update_available'])
        self.assertTrue(payload['dirty'])
        self.assertIn('M app.py', payload['dirty_details'])
        self.assertEqual(payload['fallback_command'], 'git pull --ff-only origin main && uv sync')

    def test_app_version_reports_current_even_when_worktree_is_dirty(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--abbrev-ref', 'HEAD'): {'stdout': 'issue-34-update-app\n'},
            ('git', 'rev-parse', '--short', 'HEAD'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'abc1234-full\n'},
            ('git', 'status', '--porcelain'): {'stdout': ' M templates/index.html\n'},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.get('/api/app-version', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'current')
        self.assertFalse(payload['update_available'])
        self.assertTrue(payload['dirty'])
        self.assertEqual(payload['message'], 'Current version · abc1234')

    def test_app_version_rejects_non_local_requests_without_running_git(self):
        calls = []
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner({}, calls)):
            response = self.client.get('/api/app-version', environ_base={'REMOTE_ADDR': '192.0.2.10'})

        self.assertEqual(response.status_code, 403)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'forbidden')
        self.assertIn('localhost', payload['error'])
        self.assertEqual(calls, [])

    def test_app_version_rejects_missing_dashboard_header_without_running_git(self):
        calls = []
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner({}, calls)):
            response = self.client.get('/api/app-version')

        self.assertEqual(response.status_code, 403)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'forbidden')
        self.assertIn('dashboard UI request', payload['error'])
        self.assertEqual(calls, [])

    def test_update_rejects_missing_dashboard_header_without_running_git(self):
        calls = []
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner({}, calls)):
            response = self.client.post('/api/update')

        self.assertEqual(response.status_code, 403)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'forbidden')
        self.assertIn('dashboard UI request', payload['error'])
        self.assertEqual(calls, [])

    def test_update_refuses_dirty_worktree_when_main_update_is_available(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--short', 'HEAD'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'def5678\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'def5678-full\n'},
            ('git', 'merge-base', '--is-ancestor', 'origin/main', 'HEAD'): {'returncode': 1},
            ('git', 'status', '--porcelain'): {'stdout': ' M app.py\n'},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.post('/api/update', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 409)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'local_changes')
        self.assertEqual(payload['old_sha'], 'abc1234')
        self.assertEqual(payload['new_sha'], 'abc1234')
        self.assertIn('Local changes detected', payload['error'])
        self.assertNotIn(('git', 'pull', '--ff-only', 'origin', 'main'), calls)
        self.assertNotIn(('uv', 'sync'), calls)

    def test_update_refuses_checkout_that_cannot_fast_forward_to_main(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--short', 'HEAD'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'def5678\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'def5678-full\n'},
            ('git', 'merge-base', '--is-ancestor', 'origin/main', 'HEAD'): {'returncode': 1},
            ('git', 'status', '--porcelain'): {'stdout': ''},
            ('git', 'merge-base', '--is-ancestor', 'HEAD', 'origin/main'): {'returncode': 1},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.post('/api/update', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 409)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'manual_required')
        self.assertEqual(payload['old_sha'], 'abc1234')
        self.assertIn('cannot fast-forward to origin/main', payload['error'])
        self.assertNotIn(('git', 'pull', '--ff-only', 'origin', 'main'), calls)
        self.assertNotIn(('uv', 'sync'), calls)

    def test_update_runs_fast_forward_pull_then_uv_sync_success(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--short', 'HEAD'): [
                {'stdout': 'abc1234\n'},
                {'stdout': 'def5678\n'},
            ],
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'def5678\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'def5678-full\n'},
            ('git', 'merge-base', '--is-ancestor', 'origin/main', 'HEAD'): {'returncode': 1},
            ('git', 'status', '--porcelain'): {'stdout': ''},
            ('git', 'merge-base', '--is-ancestor', 'HEAD', 'origin/main'): {'returncode': 0},
            ('git', 'pull', '--ff-only', 'origin', 'main'): {'stdout': 'Fast-forward\n'},
            ('uv', 'sync'): {'stdout': 'Resolved 1 package\n'},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.post('/api/update', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'updated')
        self.assertEqual(payload['old_sha'], 'abc1234')
        self.assertEqual(payload['new_sha'], 'def5678')
        self.assertTrue(payload['restart_required'])
        self.assertLess(calls.index(('git', 'pull', '--ff-only', 'origin', 'main')), calls.index(('uv', 'sync')))

    def test_update_reports_already_current_without_running_pull_or_uv_sync(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--short', 'HEAD'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'abc1234-full\n'},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.post('/api/update', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'already_current')
        self.assertFalse(payload['restart_required'])
        self.assertNotIn(('git', 'pull', '--ff-only', 'origin', 'main'), calls)
        self.assertNotIn(('uv', 'sync'), calls)

    def test_update_reports_git_pull_failure_without_uv_sync(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--short', 'HEAD'): {'stdout': 'abc1234\n'},
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'def5678\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'def5678-full\n'},
            ('git', 'merge-base', '--is-ancestor', 'origin/main', 'HEAD'): {'returncode': 1},
            ('git', 'status', '--porcelain'): {'stdout': ''},
            ('git', 'merge-base', '--is-ancestor', 'HEAD', 'origin/main'): {'returncode': 0},
            ('git', 'pull', '--ff-only', 'origin', 'main'): {'returncode': 128, 'stderr': 'fatal: not possible to fast-forward\n'},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.post('/api/update', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 500)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'failure')
        self.assertIn('git pull --ff-only', payload['error'])
        self.assertIn('fatal: not possible to fast-forward', payload['output'])
        self.assertNotIn(('uv', 'sync'), calls)

    def test_update_reports_uv_sync_failure_after_successful_pull(self):
        calls = []
        command_results = {
            ('git', 'fetch', 'origin', 'main:refs/remotes/origin/main', '--quiet'): {'stdout': ''},
            ('git', 'rev-parse', '--short', 'HEAD'): [
                {'stdout': 'abc1234\n'},
                {'stdout': 'def5678\n'},
            ],
            ('git', 'rev-parse', 'HEAD'): {'stdout': 'abc1234-full\n'},
            ('git', 'rev-parse', '--short', 'origin/main'): {'stdout': 'def5678\n'},
            ('git', 'rev-parse', 'origin/main'): {'stdout': 'def5678-full\n'},
            ('git', 'merge-base', '--is-ancestor', 'origin/main', 'HEAD'): {'returncode': 1},
            ('git', 'status', '--porcelain'): {'stdout': ''},
            ('git', 'merge-base', '--is-ancestor', 'HEAD', 'origin/main'): {'returncode': 0},
            ('git', 'pull', '--ff-only', 'origin', 'main'): {'stdout': 'Fast-forward\n'},
            ('uv', 'sync'): {'returncode': 2, 'stderr': 'sync failed\n'},
        }
        with mock.patch.object(dashboard_app, 'run_app_command', self._fake_command_runner(command_results, calls)):
            response = self.client.post('/api/update', headers=UPDATE_HEADERS)

        self.assertEqual(response.status_code, 500)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'failure')
        self.assertEqual(payload['old_sha'], 'abc1234')
        self.assertEqual(payload['new_sha'], 'def5678')
        self.assertIn('uv sync', payload['error'])
        self.assertIn('sync failed', payload['output'])
        self.assertLess(calls.index(('git', 'pull', '--ff-only', 'origin', 'main')), calls.index(('uv', 'sync')))

    def test_update_rejects_non_local_requests(self):
        response = self.client.post('/api/update', headers=UPDATE_HEADERS, environ_base={'REMOTE_ADDR': '192.0.2.10'})

        self.assertEqual(response.status_code, 403)
        payload = response.get_json()
        self.assertEqual(payload['status'], 'forbidden')
        self.assertIn('localhost', payload['error'])

    def test_tool_source_render_moves_source_path_into_info_tooltip(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('className = \'tool-source-summary\'', html)
        self.assertIn('source details', html)
        self.assertIn('const sourceNote = source.metrics_note', html)
        self.assertIn('tooltip.textContent = `${sourceType} · Source: ${sourcePath}${sourceNote}`', html)
        self.assertIn('Included in totals', html)
        self.assertIn('No ${fmtPeriod()} token records', html)
        self.assertIn('Source detected · no chart data', html)
        self.assertIn('Focused', html)
        self.assertIn('Click to focus chart', html)
        self.assertIn('Showing chart + table for', html)
        self.assertIn('dataset.activeSource', html)
        self.assertIn("className = 'tool-source-focus'", html)
        self.assertIn("focus.textContent = selectedChartToolId === source.id ? 'Clear focus' : 'Focus chart →'", html)
        self.assertIn("focus.addEventListener('click', () => setChartToolFilter(source.id, source.label || source.id))", html)
        self.assertIn("repo.textContent = 'Repos →'", html)
        self.assertIn("const name = document.createElement('div')", html)
        self.assertIn('Use Focus chart to inspect a source', html)
        self.assertIn('.tool-source-focus:focus-visible', html)
        self.assertIn('outline: 2px solid var(--accent)', html)
        self.assertNotIn("name.addEventListener('click'", html)
        self.assertNotIn('Click a source name to focus the chart', html)
        self.assertNotIn('meta.textContent = `${sourceType} · Source: ${sourcePath}`', html)
        self.assertNotIn('card.addEventListener(\'click\'', html)

    def test_dashboard_template_synchronizes_chart_focus_with_table(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('function renderModelTable(models = currentModels)', html)
        self.assertIn('function modelsForCurrentFocus(models)', html)
        self.assertIn('model.tool_id === selectedChartToolId', html)
        self.assertIn('model.chart_model_id === selectedChartModelId', html)
        self.assertIn('renderModelTable(currentModels);', html)
        self.assertIn('chart-filter-detail', html)

    def test_mobile_usage_tables_keep_identity_and_expose_scroll_direction(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)

        self.assertIn('aria-describedby="model-table-scroll-hint"', html)
        self.assertIn('aria-describedby="history-table-scroll-hint"', html)
        self.assertIn('<span class="mobile-label">Tool / Model</span>', html)
        self.assertIn('<span class="mobile-label">Session</span>', html)
        self.assertIn('data-mobile-colspan="7"', html)
        self.assertIn('data-mobile-colspan="4"', html)
        self.assertIn("mobileToolPill.classList.add('mobile-identity-tool')", html)
        self.assertIn("mobileIdentity.className = 'mobile-session-identity'", html)
        self.assertIn("desktopToolPill.classList.add('desktop-session-tool')", html)
        self.assertIn('.data-table .session-identity-cell > .desktop-session-tool { display: none; }', html)
        self.assertIn('linear-gradient(rgb(33 150 243 / 0.1), rgb(33 150 243 / 0.1)), var(--bg-primary)', html)
        self.assertIn("mobileDate.textContent = s.created || '—'", html)
        self.assertIn("mobileModel.textContent = s.model || 'Unknown'", html)
        self.assertIn("mobileTitle.textContent = s.title || '(untitled)'", html)
        self.assertIn("modelLabel.append(document.createTextNode(` ${m.rank}. ${m.label}`))", html)
        self.assertIn('row.append(toolCell, createdCell, modelCell, titleCell, totalCell, inputCell, outputCell)', html)
        self.assertIn('.data-table .desktop-identity-column { display: none; }', html)
        self.assertIn('position: sticky;', html)
        self.assertIn('.table-scroll:focus-visible', html)
        self.assertIn('function updateTableScrollHint(scroller, hint)', html)
        self.assertIn("'Scroll right for more metrics →'", html)
        self.assertIn("'← Scroll left for more metrics'", html)
        self.assertIn("'← Scroll for more metrics →'", html)
        self.assertIn("scroller.setAttribute('aria-describedby', hint.id)", html)
        self.assertIn("scroller.removeAttribute('aria-describedby')", html)

    def test_dashboard_template_forwards_raw_simulate_flag_and_surfaces_invalid_mode_error(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)

        # F1: forward raw simulate/demo query value when present (including explicit false/empty).
        # No client-side truthy/falsey normalization; backend owns mode semantics and query-over-env precedence.
        self.assertIn("const raw = pageSearch.has('simulate') ? pageSearch.get('simulate') : pageSearch.get('demo');", html)
        self.assertIn("return raw === null ? '' : `&simulate=${encodeURIComponent(raw)}`;", html)
        self.assertNotIn('SIMULATE_TRUTHY_VALUES', html)
        self.assertNotIn('SIMULATE_FALSEY_VALUES', html)

        # F2: invalid simulate mode must surface a visible UI error before rendering overview data.
        self.assertIn("const d = await r.json().catch(() => ({}));", html)
        self.assertIn("if (!r.ok) {", html)
        self.assertIn("const message = (d && typeof d.error === 'string' && d.error) ? d.error : `Request failed (${r.status})`;", html)
        self.assertIn("setRangeError(message);", html)
        self.assertIn("document.getElementById('db-path-display').textContent = `Error: ${message}`;", html)
        # Ensure the error return happens before rendering counters/cards.
        overview_block = html.split('async function loadOverview', 1)[1].split('async function loadModels', 1)[0]
        self.assertLess(overview_block.index("setRangeError(message);"), overview_block.index("currentOverview = d;"))
        self.assertIn("setRangeError('');", overview_block)

        # Source-level emitted-request assertion (no browser dependency): explicit false/empty overrides are forwarded raw.
        script = r"""
const pageSearch = new URLSearchParams(process.argv[1]);
function simulateQuerySuffix() {
  const raw = pageSearch.has('simulate') ? pageSearch.get('simulate') : pageSearch.get('demo');
  return raw === null ? '' : `&simulate=${encodeURIComponent(raw)}`;
}
console.log(simulateQuerySuffix());
"""
        cases = [
            ('simulate=0&days=30', '&simulate=0'),
            ('simulate=false&days=30', '&simulate=false'),
            ('simulate=&days=30', '&simulate='),
            ('demo=0&days=30', '&simulate=0'),
            ('simulate=true&days=30', '&simulate=true'),
            ('days=30', ''),
        ]
        node = shutil.which('node') or shutil.which('nodejs')
        if not node:
            candidate = '/home/ubuntu/.local/bin/node'
            if Path(candidate).exists():
                node = candidate
        if node:
            for query, expected in cases:
                result = subprocess.run(
                    [node, '-e', script, query],
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(result.stdout.strip(), expected, query)
        else:
            self.skipTest('node not available for source-level request emission assertion')

    def test_simulated_mode_returns_synthetic_dashboard_data(self):
        overview = self.client.get('/api/overview?simulate=1&days=31')
        self.assertEqual(overview.status_code, 200)
        payload = overview.get_json()
        self.assertEqual(payload['active_tool_label'], 'OpenCode + Codex CLI + Hermes + Cursor (simulated)')
        self.assertEqual(payload['source_path'], 'simulated multi-source dataset')
        self.assertGreater(payload['total_tokens'], 0)
        sources = {item['id']: item for item in payload['tool_sources']}
        self.assertEqual(set(sources), {'opencode', 'codex', 'hermes', 'cursor'})
        for source in sources.values():
            self.assertEqual(source['status'], 'active')
            self.assertEqual(source['status_label'], 'Simulated')
            self.assertGreater(source['tokens_total'], 0)

        models = self.client.get('/api/models?simulate=1&days=31').get_json()
        self.assertTrue(models)
        self.assertEqual({'opencode', 'codex', 'hermes', 'cursor'}, {item['tool_id'] for item in models})

        daily = self.client.get('/api/daily?simulate=1&days=31&top_n=4').get_json()
        self.assertEqual(len(daily['dates']), 31)
        self.assertEqual(daily['date_axis'], 'calendar')
        self.assertLessEqual(len(daily['models']), 5)
        codex_daily = self.client.get('/api/daily?simulate=1&days=31&tool_id=codex').get_json()
        self.assertEqual(codex_daily['selected_tool_id'], 'codex')
        self.assertTrue(codex_daily['models'])
        self.assertTrue(all(model['id'].startswith('openai/') for model in codex_daily['models']))

        history = self.client.get('/api/usage-history?simulate=1&limit=5').get_json()
        self.assertEqual(len(history), 5)
        self.assertTrue(all(item['id'].startswith('sim-') for item in history))
        self.assertGreaterEqual(len({item['tool_id'] for item in history}), 2)

    def test_simulated_mode_accepts_truthy_aliases_across_endpoints(self):
        truthy = ['1', 'true', 'TRUE', 'yes', 'on', ' true ']
        for value in truthy:
            overview = self.client.get(f'/api/overview?simulate={value}&days=31')
            self.assertEqual(overview.status_code, 200, value)
            payload = overview.get_json()
            self.assertEqual(payload['source_path'], 'simulated multi-source dataset', value)

            daily = self.client.get(f'/api/daily?demo={value}&days=7&top_n=4')
            self.assertEqual(daily.status_code, 200, value)
            self.assertTrue(daily.get_json()['dates'], value)

            models = self.client.get(f'/api/models?simulate={value}&days=31')
            self.assertEqual(models.status_code, 200, value)
            self.assertTrue(models.get_json(), value)

            history = self.client.get(f'/api/usage-history?demo={value}&limit=3')
            self.assertEqual(history.status_code, 200, value)
            history_payload = history.get_json()
            self.assertEqual(len(history_payload), 3, value)
            self.assertTrue(all(item['id'].startswith('sim-') for item in history_payload), value)

            breakdown = self.client.get(f'/api/breakdown?simulate={value}&days=31')
            self.assertEqual(breakdown.status_code, 200, value)
            self.assertEqual(breakdown.get_json()['totals']['sessions'], payload['total_sessions'], value)

    def test_simulated_mode_falsey_values_do_not_enable_simulation(self):
        for value in ['0', 'false', 'no', 'off', '']:
            overview = self.client.get(f'/api/overview?simulate={value}&days=30')
            self.assertEqual(overview.status_code, 200, value)
            payload = overview.get_json()
            self.assertNotEqual(payload.get('source_path'), 'simulated multi-source dataset', value)

    def test_explicit_false_simulate_query_overrides_env_default(self):
        with mock.patch.dict('os.environ', {'DASHBOARD_SIMULATE': '1'}):
            overview = self.client.get('/api/overview?simulate=0&days=30')
            self.assertEqual(overview.status_code, 200)
            payload = overview.get_json()
            self.assertNotEqual(payload.get('source_path'), 'simulated multi-source dataset')

            # Explicit empty value also overrides env default (query-over-env precedence).
            overview_empty = self.client.get('/api/overview?simulate=&days=30')
            self.assertEqual(overview_empty.status_code, 200)
            self.assertNotEqual(
                overview_empty.get_json().get('source_path'),
                'simulated multi-source dataset',
            )

    def test_invalid_simulate_value_returns_explicit_error(self):
        response = self.client.get('/api/overview?simulate=maybe&days=30')
        self.assertEqual(response.status_code, 400)
        payload = response.get_json()
        self.assertIn('Invalid simulate value', payload['error'])

        demo = self.client.get('/api/daily?demo=wat&days=7')
        self.assertEqual(demo.status_code, 400)
        self.assertIn('Invalid simulate value', demo.get_json()['error'])

    def test_estimate_cost_marks_paid_cache_write_without_price_partial(self):
        original_cache = dict(dashboard_pricing.PRICING_CACHE)
        try:
            dashboard_pricing.PRICING_CACHE.update({
                "fetched_at": time.time(),
                "prices": {
                    "openai/gpt-5.5": {
                        "prompt": "5",
                        "completion": "30",
                        "input_cache_read": "0.5",
                        "input_cache_write": "0",
                    }
                },
            })

            result = dashboard_pricing.estimate_cost(
                "openai-codex",
                "gpt-5.5",
                tokens_input=1000,
                tokens_output=100,
                cache_read=50,
                cache_write=25,
            )
        finally:
            dashboard_pricing.PRICING_CACHE.clear()
            dashboard_pricing.PRICING_CACHE.update(original_cache)

        self.assertEqual(result["pricing_status"], "partial")
        self.assertIsNone(result["estimated_cost"])
        self.assertGreater(result["partial_cost_usd"], 0)
        self.assertIn("input_cache_write", result["missing_price_buckets"])

    def test_official_gpt_5_6_prices_override_stale_openrouter_rates(self):
        stale_openrouter_prices = {
            "openai/gpt-5.6-sol": {
                "prompt": "1",
                "completion": "2",
                "input_cache_read": "0.1",
                "input_cache_write": "0.2",
            },
            "openai/gpt-5.6-luna": {
                "prompt": "0.05",
                "completion": "0.1",
                "input_cache_read": "0.005",
                "input_cache_write": "0.01",
            },
        }
        official_fixture = {
            "openai/gpt-5.6-sol": {
                "prompt": "10",
                "completion": "20",
                "input_cache_read": "1",
                "input_cache_write": "2",
            },
            "openai/gpt-5.6-luna": {
                "prompt": "0.4",
                "completion": "0.8",
                "input_cache_read": "0.04",
                "input_cache_write": "0.1",
            },
        }
        with mock.patch.object(dashboard_pricing, 'openrouter_prices', return_value=stale_openrouter_prices), \
                mock.patch.object(dashboard_pricing, 'OFFICIAL_MODEL_PRICES', official_fixture):
            sol = dashboard_pricing.estimate_cost(
                "openai",
                "gpt-5.6-sol",
                tokens_input=1_000_000,
                tokens_output=1_000_000,
                cache_read=1_000_000,
                cache_write=1_000_000,
            )
            luna = dashboard_pricing.estimate_cost(
                "openai",
                "gpt-5.6-luna",
                tokens_input=1_000_000,
                tokens_output=1_000_000,
                cache_read=1_000_000,
                cache_write=1_000_000,
            )

        self.assertEqual(sol['pricing_status'], 'priced')
        self.assertEqual(sol['pricing_source'], 'OpenAI official API pricing')
        self.assertAlmostEqual(sol['estimated_cost'], 33.0)
        self.assertEqual(sol['input_price'], 10.0)
        self.assertEqual(sol['output_price'], 20.0)
        self.assertEqual(sol['cache_read_price'], 1.0)
        self.assertEqual(sol['cache_write_price'], 2.0)
        self.assertEqual(sol['price_unit'], 'USD per 1M tokens')

        self.assertEqual(luna['pricing_status'], 'priced')
        self.assertEqual(luna['pricing_source'], 'OpenAI official API pricing')
        self.assertAlmostEqual(luna['estimated_cost'], 1.34)
        self.assertEqual(luna['input_price'], 0.4)
        self.assertEqual(luna['output_price'], 0.8)
        self.assertEqual(luna['cache_read_price'], 0.04)
        self.assertEqual(luna['cache_write_price'], 0.1)
        self.assertEqual(luna['price_unit'], 'USD per 1M tokens')

    def test_openrouter_prices_are_normalized_to_per_million_tokens(self):
        original_cache = dict(dashboard_pricing.PRICING_CACHE)
        response = mock.MagicMock()
        response.__enter__.return_value = response
        payload = {
            "data": [{
                "id": "openai/gpt-5.6-sol",
                "pricing": {
                    "prompt": "0.000005",
                    "completion": "0.00003",
                    "input_cache_read": "0.0000005",
                    "input_cache_write": "0.00000625",
                    "overrides": [{"prompt": "0.00001"}],
                },
            }],
        }
        try:
            dashboard_pricing.PRICING_CACHE.clear()
            dashboard_pricing.PRICING_CACHE.update({"fetched_at": 0, "prices": {}})
            with mock.patch.object(dashboard_pricing.urllib.request, 'urlopen', return_value=response), \
                    mock.patch.object(dashboard_pricing.json, 'load', return_value=payload):
                prices = dashboard_pricing.openrouter_prices()
        finally:
            dashboard_pricing.PRICING_CACHE.clear()
            dashboard_pricing.PRICING_CACHE.update(original_cache)

        self.assertEqual(prices["openai/gpt-5.6-sol"]["prompt"], 5.0)
        self.assertEqual(prices["openai/gpt-5.6-sol"]["completion"], 30.0)
        self.assertEqual(prices["openai/gpt-5.6-sol"]["input_cache_read"], 0.5)
        self.assertEqual(prices["openai/gpt-5.6-sol"]["input_cache_write"], 6.25)
        self.assertNotIn("overrides", prices["openai/gpt-5.6-sol"])

    def test_supported_openai_models_prefer_official_pricing_over_openrouter(self):
        model_ids = (
            "gpt-5.3-codex-spark",
            "gpt-5.5",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
        )
        stale_prices = {
            f"openai/{model_id.removesuffix('-spark')}": {
                "prompt": "999",
                "completion": "999",
            }
            for model_id in model_ids
        }
        with mock.patch.object(dashboard_pricing, 'openrouter_prices', return_value=stale_prices):
            results = [
                dashboard_pricing.estimate_cost("openai", model_id, 1_000_000, 1_000_000)
                for model_id in model_ids
            ]

        self.assertTrue(all(result['pricing_status'] == 'priced' for result in results))
        self.assertTrue(all(result['pricing_source'].startswith('OpenAI official API pricing') for result in results))
        self.assertTrue(all(result['pricing_url'] == dashboard_pricing.OPENAI_PRICING_URL for result in results))
        self.assertTrue(all(result['input_price'] != 999.0 for result in results))
        self.assertTrue(all(result['output_price'] != 999.0 for result in results))

    def test_pricing_alias_registry_resolves_target_aliases(self):
        with mock.patch.object(dashboard_pricing, 'openrouter_prices', return_value={}):
            opencode_spark = dashboard_pricing.estimate_cost(
                "opencode-go",
                "gpt-5.3-codex-spark",
                tokens_input=1000,
                tokens_output=100,
            )
            codex_spark = dashboard_pricing.estimate_cost(
                "openai-codex",
                "gpt-5.3-codex-spark",
                tokens_input=1000,
                tokens_output=100,
            )
            codex_cli_spark = dashboard_pricing.estimate_cost(
                "openai",
                "gpt-5.3-codex-spark",
                tokens_input=1000,
                tokens_output=100,
            )
            unknown_provider_spark = dashboard_pricing.estimate_cost(
                "unknown",
                "gpt-5.3-codex-spark",
                tokens_input=1000,
                tokens_output=100,
            )
            antigravity_gemini = dashboard_pricing.estimate_cost(
                "antigravity",
                "gemini-3.1-pro",
                tokens_input=1000,
                tokens_output=100,
                cache_read=20,
                cache_write=10,
            )
            observed_antigravity_gemini = dashboard_pricing.estimate_cost(
                "google",
                "antigravity-gemini-3.1-pro",
                tokens_input=1000,
                tokens_output=100,
                cache_read=20,
                cache_write=10,
            )
            unresolved_free = dashboard_pricing.estimate_cost(
                "opencode-go",
                "qwen3.6-plus-free",
                tokens_input=1000,
                tokens_output=100,
            )

        self.assertEqual(opencode_spark["pricing_status"], "priced")
        self.assertEqual(opencode_spark["pricing_model_id"], "openai/gpt-5.3-codex")
        self.assertEqual(opencode_spark["pricing_url"], dashboard_pricing.OPENAI_PRICING_URL)
        self.assertIn("alias registry: opencode-go/gpt-5.3-codex-spark -> openai/gpt-5.3-codex", opencode_spark["pricing_source"])

        self.assertEqual(codex_spark["pricing_status"], "priced")
        self.assertEqual(codex_spark["pricing_model_id"], "openai/gpt-5.3-codex")
        self.assertIn("alias registry: openai-codex/gpt-5.3-codex-spark -> openai/gpt-5.3-codex", codex_spark["pricing_source"])

        self.assertEqual(codex_cli_spark["pricing_status"], "priced")
        self.assertEqual(codex_cli_spark["pricing_model_id"], "openai/gpt-5.3-codex")
        self.assertIn("alias registry: openai/gpt-5.3-codex-spark -> openai/gpt-5.3-codex", codex_cli_spark["pricing_source"])

        self.assertEqual(unknown_provider_spark["pricing_status"], "priced")
        self.assertEqual(unknown_provider_spark["pricing_model_id"], "openai/gpt-5.3-codex")
        self.assertIn("alias registry: unknown/gpt-5.3-codex-spark -> openai/gpt-5.3-codex", unknown_provider_spark["pricing_source"])

        self.assertEqual(antigravity_gemini["pricing_status"], "priced")
        self.assertEqual(antigravity_gemini["pricing_model_id"], "google/gemini-3.1-pro-preview")
        self.assertEqual(antigravity_gemini["pricing_url"], "https://openrouter.ai/google/gemini-3.1-pro-preview")
        self.assertIn("alias registry: antigravity/gemini-3.1-pro -> google/gemini-3.1-pro-preview", antigravity_gemini["pricing_source"])

        self.assertEqual(observed_antigravity_gemini["pricing_status"], "priced")
        self.assertEqual(observed_antigravity_gemini["pricing_model_id"], "google/gemini-3.1-pro-preview")
        self.assertIn("alias registry: google/antigravity-gemini-3.1-pro -> google/gemini-3.1-pro-preview", observed_antigravity_gemini["pricing_source"])

        self.assertEqual(unresolved_free["pricing_status"], "unpriced")
        self.assertIsNone(unresolved_free["pricing_model_id"])
        self.assertIsNone(unresolved_free["pricing_url"])
        self.assertEqual(
            unresolved_free["pricing_source"],
            "No matched pricing alias for free-suffixed model opencode-go/qwen3.6-plus-free",
        )


class ReviewScriptGuardTests(unittest.TestCase):
    def test_review_script_blocks_main_branch_in_full_mode(self):
        import os
        repo_root = Path(__file__).resolve().parents[1]
        script = repo_root / 'scripts' / 'review.sh'
        self.assertTrue(script.exists(), 'scripts/review.sh should exist')

        # Exercise the guard by faking the git binary with a shim that reports
        # the current branch as "main" no matter what. This keeps the test
        # self-contained and avoids recursing into scripts/review.sh from inside
        # the suite it is testing.
        with tempfile.TemporaryDirectory() as fake_bin:
            shim = Path(fake_bin) / 'git'
            shim.write_text('#!/usr/bin/env bash\necho main\nexit 0\n')
            shim.chmod(0o755)
            env = {**os.environ, 'PATH': f"{fake_bin}:{os.environ.get('PATH', '')}", 'REVIEW_MODE': 'full'}

            result = subprocess.run(
                ['bash', str(script)],
                cwd=str(repo_root),
                env=env,
                capture_output=True, text=True,
            )
            self.assertNotEqual(result.returncode, 0, msg=result.stdout)
            self.assertIn('must run from a feature branch, not main', result.stderr + result.stdout)
            self.assertIn('REVIEW_MODE=docs', result.stderr + result.stdout)

    def test_review_script_allows_main_branch_in_docs_mode(self):
        import os
        repo_root = Path(__file__).resolve().parents[1]
        script = repo_root / 'scripts' / 'review.sh'

        with tempfile.TemporaryDirectory() as fake_bin:
            shim = Path(fake_bin) / 'git'
            shim.write_text('#!/usr/bin/env bash\necho main\nexit 0\n')
            shim.chmod(0o755)
            env = {**os.environ, 'PATH': f"{fake_bin}:{os.environ.get('PATH', '')}", 'REVIEW_MODE': 'docs'}

            result = subprocess.run(
                ['bash', str(script)],
                cwd=str(repo_root),
                env=env,
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr or result.stdout)
            self.assertIn('Docs-only review mode complete', result.stdout)

    def test_review_script_guarding_logic_blocks_main_branch(self):
        repo_root = Path(__file__).resolve().parents[1]
        script = repo_root / 'scripts' / 'review.sh'
        content = script.read_text()
        self.assertIn('CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)', content)
        self.assertIn('[[ "$CURRENT_BRANCH" == "main" && "$MODE" != "docs" ]]', content)
        self.assertIn('must run from a feature branch, not main', content)
        self.assertIn('git worktree add ../worktrees/<branch-slug> -b <branch> origin/main', content)


class OpenCodeSchemaCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "opencode-v2.db"
        build_incompatible_opencode_v2_db(self.db_path)
        self.original_db_path = dashboard_config.DB_PATH
        self.original_codex_state_path = dashboard_config.CODEX_STATE_PATH
        self.original_codex_sessions_dir = dashboard_config.CODEX_SESSIONS_DIR
        self.original_codex_source_path = dashboard_config.CODEX_SOURCE_PATH
        self.original_hermes_state_path = dashboard_config.HERMES_STATE_PATH
        self.original_cursor_state_path = dashboard_config.CURSOR_STATE_PATH
        self.original_cursor_source_path = dashboard_config.CURSOR_SOURCE_PATH
        dashboard_config.DB_PATH = str(self.db_path)
        dashboard_config.CODEX_STATE_PATH = str(Path(self.tmpdir.name) / "missing-codex.sqlite")
        dashboard_config.CODEX_SESSIONS_DIR = str(Path(self.tmpdir.name) / "codex-sessions")
        dashboard_config.CODEX_SOURCE_PATH = dashboard_config.CODEX_STATE_PATH
        dashboard_config.HERMES_STATE_PATH = str(Path(self.tmpdir.name) / "missing-hermes.db")
        dashboard_config.CURSOR_STATE_PATH = str(Path(self.tmpdir.name) / "missing-cursor.vscdb")
        dashboard_config.CURSOR_SOURCE_PATH = dashboard_config.CURSOR_STATE_PATH
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        self.client = dashboard_app.app.test_client()

    def tearDown(self):
        dashboard_config.DB_PATH = self.original_db_path
        dashboard_config.CODEX_STATE_PATH = self.original_codex_state_path
        dashboard_config.CODEX_SESSIONS_DIR = self.original_codex_sessions_dir
        dashboard_config.CODEX_SOURCE_PATH = self.original_codex_source_path
        dashboard_config.HERMES_STATE_PATH = self.original_hermes_state_path
        dashboard_config.CURSOR_STATE_PATH = self.original_cursor_state_path
        dashboard_config.CURSOR_SOURCE_PATH = self.original_cursor_source_path
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        self.tmpdir.cleanup()

    def test_incompatible_schema_does_not_break_overview_and_is_not_counted(self):
        response = self.client.get('/api/overview?days=30')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()

        self.assertEqual(payload['total_sessions'], 0)
        self.assertEqual(payload['total_input'], 0)
        self.assertEqual(payload['total_output'], 0)
        self.assertEqual(payload['total_tokens'], 0)
        self.assertEqual(payload['session_tokens'], 0)
        self.assertEqual(payload['cache_read'], 0)
        self.assertEqual(payload['cache_write'], 0)
        sources = {item['id']: item for item in payload['tool_sources']}
        opencode = sources['opencode']
        self.assertEqual(opencode['status'], 'unavailable')
        self.assertEqual(opencode['status_label'], 'Unsupported schema')
        self.assertIn('session_v2 and session_message', opencode.get('metrics_note', ''))
        self.assertIn('verified v2 mapping', opencode.get('metrics_note', ''))
        self.assertIn('message counting', opencode.get('metrics_note', ''))
        self.assertIn('date filtering', opencode.get('metrics_note', ''))
        self.assertIn('model/provider', opencode.get('metrics_note', ''))
        self.assertIn('token/cache totals', opencode.get('metrics_note', ''))
        self.assertIn('totals are not guessed', opencode.get('metrics_note', ''))
        self.assertIsNone(opencode.get('sessions'))
        self.assertIsNone(opencode.get('tokens_total'))
        # other sources still present and unaffected
        self.assertEqual(sources['codex']['status'], 'placeholder')
        self.assertEqual(sources['hermes']['status'], 'placeholder')
        self.assertEqual(sources['cursor']['status'], 'placeholder')

    def test_incompatible_schema_models_daily_history_breakdown_safe(self):
        models = self.client.get('/api/models?days=30')
        self.assertEqual(models.status_code, 200)
        self.assertEqual(models.get_json(), [])

        daily = self.client.get('/api/daily?days=30&tool_id=opencode')
        self.assertEqual(daily.status_code, 200)
        daily_payload = daily.get_json()
        self.assertEqual(daily_payload['data'], {})
        self.assertIn('incompatible', daily_payload.get('error', '').lower())

        history = self.client.get('/api/history?offset=0&limit=20')
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.get_json(), [])

        breakdown = self.client.get('/api/breakdown?days=30')
        self.assertEqual(breakdown.status_code, 200)
        b = breakdown.get_json()
        self.assertEqual(b.get('totals', {}).get('sessions', 0), 0)
        self.assertEqual(b.get('totals', {}).get('session_tokens', 0), 0)
        harnesses = b.get('harnesses') or []
        opencode_rows = [row for row in harnesses if row.get('harness_id') == 'opencode']
        self.assertEqual(opencode_rows, [])

        refresh = self.client.get('/api/refresh')
        self.assertEqual(refresh.status_code, 200)
        refresh_payload = refresh.get_json()
        self.assertEqual(refresh_payload.get('last_updated'), 0)
        self.assertEqual(refresh_payload.get('status'), 'unavailable')
        self.assertEqual(refresh_payload.get('status_label'), 'Unsupported schema')
        self.assertIn('session_v2 and session_message', refresh_payload.get('reason', ''))
        self.assertIn('verified v2 mapping', refresh_payload.get('reason', ''))
        self.assertIn('totals are not guessed', refresh_payload.get('reason', ''))

    def test_incomplete_v2_schema_routes_remain_unavailable_without_500(self):
        incomplete_path = Path(self.tmpdir.name) / "incomplete-opencode-v2.db"
        build_incomplete_opencode_v2_db(incomplete_path)
        original_path = dashboard_config.DB_PATH
        dashboard_config.DB_PATH = str(incomplete_path)
        dashboard_snapshot.clear_dashboard_snapshot_cache()
        try:
            routes = (
                '/api/overview?days=30',
                '/api/models?days=30',
                '/api/daily?days=30&tool_id=opencode',
                '/api/history?offset=0&limit=20',
                '/api/breakdown?days=30',
                '/api/refresh',
            )
            responses = [self.client.get(route) for route in routes]
            self.assertEqual([response.status_code for response in responses], [200] * len(routes))
            overview = responses[0].get_json()
            source = next(item for item in overview['tool_sources'] if item['id'] == 'opencode')
            self.assertEqual(source['status'], 'unavailable')
            self.assertIsNone(source.get('tokens_total'))
            self.assertIn('session_v2 and session_message', source.get('metrics_note', ''))
            self.assertIn('totals are not guessed', source.get('metrics_note', ''))
        finally:
            dashboard_config.DB_PATH = original_path
            dashboard_snapshot.clear_dashboard_snapshot_cache()



if __name__ == '__main__':
    unittest.main()
