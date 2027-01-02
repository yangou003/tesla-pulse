from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path

from backend import analytics, ota_notes
from backend.collector import TeslaCollector, _is_transient_network_error
from backend.config import AppConfig
from backend.database import get_conn, init_db


class SettingsDbStatsSpeedGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_stats.db"
        init_db(self.db_path)
        analytics._clear_analytics_caches()

    def tearDown(self) -> None:
        analytics._clear_analytics_caches()
        self._tmp.cleanup()

    def test_large_positions_span_avoids_full_count_scan(self) -> None:
        conn = get_conn(self.db_path)
        try:
            conn.execute("INSERT INTO cars (id, name, model, efficiency) VALUES (1, 'DemoCar', 'Y', 0.14)")
            # Simulate a multi-million-row span with sparse PK endpoints (>20,000 span)
            conn.execute(
                "INSERT INTO positions (id, car_id, date, latitude, longitude) VALUES (1, 1, '2025-01-01 00:00:00', 31.2, 121.4)"
            )
            conn.execute(
                "INSERT INTO positions (id, car_id, date, latitude, longitude) VALUES (500000, 1, '2025-06-01 00:00:00', 31.2, 121.4)"
            )
            conn.commit()

            traced_sql: list[str] = []
            conn.set_trace_callback(traced_sql.append)
            stats = analytics.get_database_stats(conn, db_path=self.db_path)
            conn.set_trace_callback(None)

            self.assertEqual(stats["counts"]["positions"], 500000)
            pos_entry = next(t for t in stats["tables"] if t["table"] == "positions")
            self.assertTrue(pos_entry.get("estimated"))
            # Guard: must NEVER execute SELECT COUNT(*) FROM positions on large spans
            bad_scans = [
                q for q in traced_sql
                if "COUNT(*)" in q.upper() and "FROM POSITIONS" in q.upper()
            ]
            self.assertEqual(bad_scans, [], f"Unexpected full COUNT(*) on positions: {bad_scans}")
        finally:
            conn.close()

    def test_small_db_keeps_exact_counts_and_incremental_archive_stats(self) -> None:
        conn = get_conn(self.db_path)
        try:
            conn.execute("INSERT INTO cars (id, name, model, efficiency) VALUES (1, 'DemoCar', 'Y', 0.14)")
            conn.execute(
                "INSERT INTO positions (id, car_id, date, latitude, longitude) VALUES (10, 1, '2025-01-01 00:00:00', 31.2, 121.4)"
            )
            conn.execute(
                "INSERT INTO positions (id, car_id, date, latitude, longitude) VALUES (20, 1, '2025-01-01 00:01:00', 31.2, 121.4)"
            )
            conn.execute(
                """
                INSERT INTO telemetry_raw_archives (car_id, date, trigger_reason, payload_sha256, raw_bytes, compressed_bytes, payload_zlib)
                VALUES (1, '2025-01-01 00:00:00', 'online', 'hash1', 1000, 200, X'789c')
                """
            )
            conn.commit()

            st1 = analytics.get_database_stats(conn, db_path=self.db_path)
            self.assertEqual(st1["counts"]["positions"], 2)
            self.assertEqual(st1["raw_archive_stats"]["row_count"], 1)
            self.assertEqual(st1["raw_archive_stats"]["raw_bytes"], 1000)
            self.assertEqual(st1["raw_archive_stats"]["compressed_bytes"], 200)

            # Append a second archive row and verify incremental watermark picks it up
            conn.execute(
                """
                INSERT INTO telemetry_raw_archives (car_id, date, trigger_reason, payload_sha256, raw_bytes, compressed_bytes, payload_zlib)
                VALUES (1, '2025-01-01 00:05:00', 'online', 'hash2', 2000, 400, X'789c')
                """
            )
            conn.commit()

            st2 = analytics.get_database_stats(conn, db_path=self.db_path)
            self.assertEqual(st2["raw_archive_stats"]["row_count"], 2)
            self.assertEqual(st2["raw_archive_stats"]["raw_bytes"], 3000)
            self.assertEqual(st2["raw_archive_stats"]["compressed_bytes"], 600)
        finally:
            conn.close()

    def test_frontend_settings_view_is_non_blocking(self) -> None:
        app_js = (Path(__file__).resolve().parent.parent / "frontend" / "app.js").read_text(encoding="utf-8")
        idx = app_js.index("async function loadSettingsView()")
        snippet = app_js[idx : idx + 2500]
        # Phase 1 Promise.all must NOT block on /api/system/db-stats or /api/collector/logs
        first_all_start = snippet.index("Promise.all([")
        first_all_end = snippet.index("]);", first_all_start)
        first_all_block = snippet[first_all_start:first_all_end]
        self.assertNotIn("/api/system/db-stats", first_all_block)
        self.assertNotIn("/api/collector/logs", first_all_block)
        self.assertNotIn("/api/push/config", first_all_block)
        self.assertNotIn("/api/backup/config", first_all_block)
        # Async hydrators exist
        end_idx = app_js.index("async function refreshMapConfig()", idx)
        full_fn = app_js[idx:end_idx]
        for helper in ("hydrateLogs", "hydratePush", "hydrateDbStats", "hydrateBackup"):
            self.assertIn(helper, full_fn)


class CollectorDnsJitterLoggingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_collector.db"
        init_db(self.db_path)
        self.cfg = AppConfig(
            db_path=str(self.db_path),
            auth_username="demo",
            auth_password="demo_password",
            jwt_secret="demo_jwt_secret_key_for_unit_test_only",
            encryption_key="",
        )
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self.collector = TeslaCollector(self.cfg)
        self.collector._state = "asleep"

    def tearDown(self) -> None:
        self.collector._conn.close()
        asyncio.set_event_loop(None)
        self._loop.close()
        self._tmp.cleanup()

    def test_transient_dns_downgrades_to_warning_then_escalates_on_third(self) -> None:
        notified: list[tuple[str, dict]] = []

        def _fake_emit(method_name: str, **kwargs):
            notified.append((method_name, kwargs))

        self.collector._emit_notify = _fake_emit  # type: ignore[method-assign]
        dns_err = socket.gaierror(-3, "Temporary failure in name resolution")
        self.assertTrue(_is_transient_network_error(dns_err))

        # 1st transient failure -> WARNING, no _last_error, no push, stays asleep
        w1 = self.collector._handle_poll_exception(dns_err)
        self.assertEqual(w1, self.collector.asleep_poll_interval)
        self.assertEqual(self.collector._state, "asleep")
        self.assertIsNone(self.collector._last_error)
        self.assertEqual(len(notified), 0)

        # 2nd transient failure -> still WARNING, no push
        w2 = self.collector._handle_poll_exception(dns_err)
        self.assertEqual(w2, self.collector.asleep_poll_interval)
        self.assertIsNone(self.collector._last_error)
        self.assertEqual(len(notified), 0)

        # 3rd consecutive failure -> escalates to ERROR + emits alert, still asleep (zero wake)
        w3 = self.collector._handle_poll_exception(dns_err)
        self.assertEqual(w3, self.collector.asleep_poll_interval)
        self.assertEqual(self.collector._state, "asleep")
        self.assertIsNotNone(self.collector._last_error)
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0][0], "on_collector_error")
        self.assertEqual(notified[0][1]["count"], 3)

        logs = self.collector.get_logs(limit=10, category="all")
        levels_chrono = [r["level"] for r in reversed(logs[-3:])]
        self.assertEqual(levels_chrono, ["WARNING", "WARNING", "ERROR"])

    def test_non_transient_error_logs_error_immediately(self) -> None:
        err = RuntimeError("unexpected schema mismatch")
        self.assertFalse(_is_transient_network_error(err))
        self.collector._handle_poll_exception(err)
        self.assertIsNotNone(self.collector._last_error)
        logs = self.collector.get_logs(limit=5, category="errors")
        self.assertEqual(logs[0]["level"], "ERROR")


class OtaCrossVersionRangeExpansionTest(unittest.TestCase):
    def _mk_items(self, specs: list[tuple[str, str]]) -> list[dict]:
        return [
            {
                "title": title,
                "subtitle": "",
                "included_in": ver,
                "description": "demo description",
                "image_url": "",
                "light_image_url": "",
                "dark_image_url": "",
            }
            for ver, title in specs
        ]

    def test_version_parsing_and_comparison(self) -> None:
        self.assertEqual(ota_notes.parse_tesla_version("2026.38.100.13 abc123"), (2026, 38, 100, 13))
        self.assertEqual(ota_notes.parse_tesla_version("v2026.32"), (2026, 32))
        self.assertEqual(ota_notes.compare_tesla_versions("2026.32", "2026.26.300.12"), 1)
        self.assertEqual(ota_notes.compare_tesla_versions("2026.32.3", "2026.32"), 1)
        self.assertEqual(ota_notes.compare_tesla_versions("2026.26.6", "2026.26.300.12"), -1)
        self.assertEqual(ota_notes.compare_tesla_versions("2026.38.100.13 abc", "2026.38.100.13"), 0)

    def test_scenario1_cross_major_upgrade_expands_intermediate_versions(self) -> None:
        items = self._mk_items(
            [
                ("2026.38.100.13", "Feature A"),
                ("2026.38.6", "Feature B"),
                ("2026.38", "Feature C"),
                ("2026.32.3", "Wheel Selection"),
                ("2026.32", "Music Update"),
                ("2026.26.6", "Summer Update"),
                ("2026.26", "Old Base"),
            ]
        )
        res = ota_notes.classify_ota_highlights(items, "2026.38.100.13", "2026.26.300.12")
        expanded = [x["included_in"] for x in res if not x["is_earlier_bundle"]]
        collapsed = [x["included_in"] for x in res if x["is_earlier_bundle"]]
        self.assertEqual(expanded, ["2026.38.100.13", "2026.38.6", "2026.38", "2026.32.3", "2026.32"])
        self.assertEqual(collapsed, ["2026.26.6", "2026.26"])

    def test_scenario2_same_branch_minor_upgrade_fallback_never_blank(self) -> None:
        items = self._mk_items(
            [
                ("2026.26.6", "Summer Feature 1"),
                ("2026.26.6", "Summer Feature 2"),
                ("2026.26", "Base 26"),
                ("2026.20", "Older 20"),
            ]
        )
        # Strict (2026.26.200.11, 2026.26.300.12] has no section -> falls back to closest 2026.26.6
        res = ota_notes.classify_ota_highlights(items, "2026.26.300.12", "2026.26.200.11")
        expanded = [x["included_in"] for x in res if not x["is_earlier_bundle"]]
        collapsed = [x["included_in"] for x in res if x["is_earlier_bundle"]]
        self.assertEqual(expanded, ["2026.26.6", "2026.26.6"])
        self.assertEqual(collapsed, ["2026.26", "2026.20"])

    def test_scenario3_first_install_without_prev_version(self) -> None:
        items = self._mk_items(
            [
                ("2026.38.6", "New Branch"),
                ("2026.38", "Branch Base"),
                ("2026.32.3", "Older 32"),
                ("2026.26.6", "Older 26"),
            ]
        )
        res = ota_notes.classify_ota_highlights(items, "2026.38.100.13", None)
        expanded = [x["included_in"] for x in res if not x["is_earlier_bundle"]]
        collapsed = [x["included_in"] for x in res if x["is_earlier_bundle"]]
        self.assertEqual(expanded, ["2026.38.6", "2026.38"])
        self.assertEqual(collapsed, ["2026.32.3", "2026.26.6"])

    def test_scenario4_hash_suffixed_versions(self) -> None:
        items = self._mk_items(
            [
                ("2026.38.100.13 deadbeef", "Hash Current"),
                ("2026.32.3 11223344", "Hash Mid"),
                ("2026.26.6 aabbccdd", "Hash Old"),
            ]
        )
        res = ota_notes.classify_ota_highlights(
            items,
            "2026.38.100.13 ffeeddcc",
            "2026.26.300.12 99887766",
        )
        expanded = [x["title"] for x in res if not x["is_earlier_bundle"]]
        collapsed = [x["title"] for x in res if x["is_earlier_bundle"]]
        self.assertEqual(expanded, ["Hash Current", "Hash Mid"])
        self.assertEqual(collapsed, ["Hash Old"])

    def test_scenario5_out_of_order_and_non_standard_headings(self) -> None:
        items = self._mk_items(
            [
                ("2026.26.6", "Old First"),
                ("通用安全说明", "Non Standard"),
                ("2026.32", "Mid Out Of Order"),
                ("", "Empty Version"),
                ("2026.38", "Current Branch"),
            ]
        )
        res = ota_notes.classify_ota_highlights(items, "2026.38.100.13", "2026.26.300.12")
        expanded = [x["title"] for x in res if not x["is_earlier_bundle"]]
        collapsed = [x["title"] for x in res if x["is_earlier_bundle"]]
        self.assertEqual(expanded, ["Non Standard", "Mid Out Of Order", "Empty Version", "Current Branch"])
        self.assertEqual(collapsed, ["Old First"])

    def test_db_integration_prev_version_resolution_and_cached_reclassification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test_ota.db"
            init_db(db_path)
            conn = get_conn(db_path)
            try:
                conn.execute("INSERT INTO cars (id, name, model, efficiency) VALUES (1, 'DemoCar', 'Y', 0.14)")
                conn.execute(
                    "INSERT INTO updates (id, car_id, version, start_date, end_date) VALUES (1, 1, '2026.26.200.11', '2026-01-10 08:00:00', '2026-01-10 08:30:00')"
                )
                conn.execute(
                    "INSERT INTO updates (id, car_id, version, start_date, end_date) VALUES (2, 1, '2026.26.300.12', '2026-02-10 08:00:00', '2026-02-10 08:30:00')"
                )
                conn.execute(
                    "INSERT INTO updates (id, car_id, version, start_date, end_date) VALUES (3, 1, '2026.38.100.13', '2026-03-10 08:00:00', '2026-03-10 08:30:00')"
                )
                # Cached official row with old static is_earlier_bundle=True on 2026.32.3
                cached_hl = self._mk_items(
                    [
                        ("2026.38.100.13", "New A"),
                        ("2026.32.3", "Mid B"),
                        ("2026.26.6", "Old C"),
                    ]
                )
                cached_hl[1]["is_earlier_bundle"] = True
                cached_hl[2]["is_earlier_bundle"] = True
                ota_notes._upsert_ota_cache_row(
                    conn,
                    version="2026.38.100.13",
                    title="2026.38.100.13 官方发行说明",
                    release_date=None,
                    highlights=cached_hl,
                    source_url=ota_notes.TESLA_OFFICIAL_CN_URL,
                    source="tesla_official",
                    is_fallback=False,
                    fallback_version=None,
                )

                # Verify get_updates_timeline attaches prev_version
                upd = analytics.get_updates_timeline(conn, car_id=1)
                by_ver = {it["version"]: it["prev_version"] for it in upd["items"]}
                self.assertEqual(by_ver["2026.38.100.13"], "2026.26.300.12")
                self.assertEqual(by_ver["2026.26.300.12"], "2026.26.200.11")
                self.assertIsNone(by_ver["2026.26.200.11"])

                # Verify fetch_or_get_ota_notes dynamically reclassifies cached row
                notes = ota_notes.fetch_or_get_ota_notes(conn, "2026.38.100.13", car_id=1)
                self.assertEqual(notes["prev_version"], "2026.26.300.12")
                expanded = [h["included_in"] for h in notes["highlights"] if not h["is_earlier_bundle"]]
                collapsed = [h["included_in"] for h in notes["highlights"] if h["is_earlier_bundle"]]
                self.assertEqual(expanded, ["2026.38.100.13", "2026.32.3"])
                self.assertEqual(collapsed, ["2026.26.6"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
