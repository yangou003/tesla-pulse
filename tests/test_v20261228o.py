from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend import analytics, database

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


class TestV20261228oFeatures(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test.db"
        self.conn = database.init_db(self.db_path)
        self.conn.execute(
            "INSERT INTO cars (id, name, efficiency, model, vin) VALUES (1, 'Model Y', 0.138, 'Model Y', 'TESTVIN123')"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        try:
            self.conn.close()
        finally:
            self._tmpdir.cleanup()

    def test_tpms_drive_history_and_diagnostics(self) -> None:
        # Drive 1: balanced normal pressure
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, outside_temp_avg)
            VALUES (1, 1, '2026-12-10 08:00:00', '2026-12-10 08:30:00', 15.0, -5.0)
            """
        )
        self.conn.execute(
            """
            INSERT INTO positions (car_id, drive_id, date, latitude, longitude, tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr)
            VALUES (1, 1, '2026-12-10 08:29:00', 41.80, 123.40, 2.70, 2.70, 2.65, 2.65)
            """
        )
        # Drive 2: low FL + imbalance >= 0.2
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, outside_temp_avg)
            VALUES (2, 1, '2026-12-20 09:00:00', '2026-12-20 09:20:00', 10.0, -10.0)
            """
        )
        self.conn.execute(
            """
            INSERT INTO positions (car_id, drive_id, date, latitude, longitude, tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr)
            VALUES (1, 2, '2026-12-20 09:19:00', 41.81, 123.41, 2.15, 2.65, 2.60, 2.60)
            """
        )
        self.conn.commit()

        res = analytics.get_tpms_drive_history(self.conn, days=90, car_id=1)
        self.assertEqual(res["low_warning_bar"], 2.3)
        self.assertEqual(res["diff_warning_bar"], 0.2)
        self.assertEqual(res["drive_count"], 2)
        self.assertEqual(res["diagnostics"]["status"], "alert")
        self.assertEqual(len(res["diagnostics"]["low_wheels"]), 1)
        self.assertEqual(res["diagnostics"]["low_wheels"][0]["wheel"], "fl")
        self.assertAlmostEqual(res["diagnostics"]["front_diff"], 0.50, places=2)
        self.assertTrue(len(res["diagnostics"]["imbalance_alerts"]) >= 1)
        # points ASC, recent_drives DESC
        self.assertEqual(res["points"][0]["drive_id"], 1)
        self.assertEqual(res["recent_drives"][0]["drive_id"], 2)

        # Diff-only warning (>= 0.2 bar, none < 2.3)
        diff_diag = analytics._evaluate_tpms_diagnostics({"fl": 2.40, "fr": 2.65, "rl": 2.60, "rr": 2.60})
        self.assertEqual(diff_diag["status"], "warn")
        self.assertEqual(diff_diag["low_wheels"], [])
        self.assertAlmostEqual(diff_diag["front_diff"], 0.25, places=2)

    def test_ota_updates_interval_range_and_temp(self) -> None:
        self.conn.executemany(
            "INSERT INTO updates (id, car_id, version, start_date, end_date) VALUES (?, 1, ?, ?, ?)",
            [
                (1, "2026.20.1 abc123", "2026-09-01 01:00:00", "2026-09-01 01:35:00"),
                (2, "2026.26.4 def456", "2026-10-08 01:00:00", "2026-10-08 01:40:00"),
                (3, "2026.32.2 ghi789", "2026-11-15 01:00:00", "2026-11-15 01:30:00"),
            ],
        )
        self.conn.executemany(
            "INSERT INTO drives (id, car_id, start_date, end_date, distance, outside_temp_avg) VALUES (?, 1, ?, ?, 10.0, ?)",
            [
                (1, "2026-09-10 02:00:00", "2026-09-10 02:30:00", 20.0),
                (2, "2026-10-20 02:00:00", "2026-10-20 02:30:00", 5.0),
                (3, "2026-11-25 02:00:00", "2026-11-25 02:30:00", -8.0),
            ],
        )
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, car_id, start_date, end_date, duration_min, end_battery_level, end_rated_range_km, charge_energy_added, outside_temp_avg)
            VALUES (1, 1, '2026-11-26 02:00:00', '2026-11-26 03:00:00', 60, 100, 412.0, 20.0, -7.0)
            """
        )
        self.conn.commit()

        ota = analytics.get_updates_timeline(self.conn, car_id=1)
        self.assertEqual(ota["total_updates"], 3)
        self.assertIsNotNone(ota["median_interval_days"])
        self.assertAlmostEqual(ota["median_interval_days"], 37.5, places=1)
        self.assertIn("个月", ota["median_interval_label"])
        latest = ota["items"][0]
        self.assertEqual(latest["version"], "2026.32.2")
        self.assertAlmostEqual(latest["avg_outside_temp"], -8.0, places=1)
        self.assertAlmostEqual(latest["avg_full_rated_range_km"], 412.0, places=1)
        self.assertIn("2026.32.2/release-notes", latest["release_notes_url"])

    def test_footprint_tracks_simplify_and_billing_summary(self) -> None:
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance)
            VALUES (1, 1, '2026-12-20 08:00:00', '2026-12-20 08:30:00', 12.5)
            """
        )
        # Straight line with a sharp corner: DP should preserve endpoints and the turn
        pts = [
            (41.8000 + i * 0.0005, 123.4000) for i in range(10)
        ] + [
            (41.8045, 123.4000 + i * 0.0005) for i in range(1, 10)
        ]
        for idx, (lat, lng) in enumerate(pts):
            self.conn.execute(
                "INSERT INTO positions (car_id, drive_id, date, latitude, longitude) VALUES (1, 1, ?, ?, ?)",
                (f"2026-12-20 08:{idx:02d}:00", lat, lng),
            )
        # Valid charge + invalid 0 kWh <3m charge (must be excluded!)
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, car_id, start_date, end_date, duration_min, charge_energy_added, charge_energy_used, cost)
            VALUES (1, 1, '2026-12-21 10:00:00', '2026-12-21 11:00:00', 60, 40.0, 45.0, 36.0)
            """
        )
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, car_id, start_date, end_date, duration_min, charge_energy_added, charge_energy_used, cost)
            VALUES (2, 1, '2026-12-22 10:00:00', '2026-12-22 10:01:00', 1, 0.0, 0.0, 0.0)
            """
        )
        self.conn.commit()

        res = analytics.get_footprint_tracks(self.conn, car_id=1, days=90, max_points_total=500)
        self.assertEqual(res["coord_system"], "gcj02")
        self.assertEqual(res["rendered_tracks"], 1)
        self.assertLess(len(res["tracks"][0]["p"]), len(pts))
        self.assertGreaterEqual(len(res["tracks"][0]["p"]), 3)
        sm = res["summary"]
        self.assertAlmostEqual(sm["total_distance_km"], 12.5, places=1)
        self.assertEqual(sm["charge_count"], 1)
        self.assertAlmostEqual(sm["total_energy_added_kwh"], 40.0, places=1)
        self.assertAlmostEqual(sm["total_energy_used_kwh"], 45.0, places=1)
        self.assertAlmostEqual(sm["charging_efficiency_pct"], 88.9, places=1)
        self.assertAlmostEqual(sm["total_charge_cost"], 36.0, places=2)

    def test_sleep_subsegment_app_wake_rename_and_palette(self) -> None:
        charts_js = (FRONTEND / "charts.js").read_text(encoding="utf-8")
        styles_css = (FRONTEND / "styles.css").read_text(encoding="utf-8")
        app_js = (FRONTEND / "app.js").read_text(encoding="utf-8")
        analytics_py = (ROOT / "backend" / "analytics.py").read_text(encoding="utf-8")

        self.assertIn("app_wake: '#84cc16'", charts_js)
        self.assertIn("--sem-app-wake: #65a30d;", styles_css)
        self.assertIn("--sem-app-wake: #a3e635;", styles_css)
        self.assertIn("App/偶发唤醒", analytics_py)
        self.assertIn("#84CC16", analytics_py)
        self.assertIn("在线待机 · 零掉电", analytics_py)
        self.assertIn("在线待机 · 主耗电", analytics_py)
        self.assertIn("在列表页中定位 ↗", app_js)
        self.assertIn("v20261228o", app_js)
        # Ensure jumpToColdLockRelease no longer switches tabs automatically
        idx = app_js.index("async function jumpToColdLockRelease(")
        snippet = app_js[idx : idx + 600]
        self.assertNotIn("switchView(", snippet)


if __name__ == "__main__":
    unittest.main()
