from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import unittest
import zlib
from datetime import datetime, timezone
from pathlib import Path

from backend import analytics
from backend.database import init_db

ROOT = Path(__file__).resolve().parent.parent


class TestOverviewV20261229g(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.conn = init_db(self.db_path)
        self.conn.execute(
            "INSERT INTO cars (id, name, model, marketing_name, efficiency) VALUES (1, 'Model Y', 'Y', 'Model Y SR', 0.14)"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_empty_db_fallback(self) -> None:
        now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
        res = analytics.get_overview(self.conn, car_id=1, timezone="Asia/Shanghai", now_utc=now)
        self.assertEqual(res["today_distance_km"], 0.0)
        self.assertEqual(res["month_distance_km"], 0.0)
        self.assertEqual(res["current_cycle_distance_km"], 0.0)
        self.assertIsNone(res["days_since_last_charge"])
        self.assertIsNone(res["days_since_last_full_charge"])
        self.assertIsNone(res["current_cycle_kwh_per_100km"])
        self.assertIsNone(res["parked_duration_min"])
        self.assertFalse(res["parked_cold_lock"])

    def test_parked_metrics_today_month_cycle_and_cold_lock(self) -> None:
        # Full charge finished 2 days ago (2026-12-27 08:00 UTC)
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, car_id, start_date, end_date, charge_energy_added,
                start_battery_level, end_battery_level, start_rated_range_km, end_rated_range_km, duration_min)
            VALUES (1, 1, '2026-12-27 07:00:00', '2026-12-27 08:00:00', 30.0, 40, 100, 170.0, 420.0, 60)
            """
        )
        # Earlier month drive (2026-12-28 BJT)
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min,
                start_km, end_km, start_rated_range_km, end_rated_range_km, end_position_id)
            VALUES (1, 1, '2026-12-28 02:00:00', '2026-12-28 02:30:00', 25.4, 30,
                71400.0, 71425.4, 420.0, 390.0, 1)
            """
        )
        # Today drive (2026-12-29 01:00 UTC = 2026-12-29 09:00 BJT)
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min,
                start_km, end_km, start_rated_range_km, end_rated_range_km, end_position_id)
            VALUES (2, 1, '2026-12-29 01:00:00', '2026-12-29 01:30:00', 14.6, 30,
                71425.4, 71440.0, 390.0, 370.0, 2)
            """
        )
        # Drive end position had SOC 85, usable 85 (no cold lock)
        self.conn.execute(
            """
            INSERT INTO positions (id, car_id, date, odometer, battery_level, usable_battery_level,
                rated_battery_range_km, outside_temp, inside_temp, is_climate_on)
            VALUES (2, 1, '2026-12-29 01:30:00', 71440.0, 85, 85, 370.0, -3.0, 12.0, 0)
            """
        )
        # Current latest position after parking 3h 15m -> SOC 84 (-1%), usable 82 (cold lock 2%)
        self.conn.execute(
            """
            INSERT INTO positions (id, car_id, date, odometer, battery_level, usable_battery_level,
                rated_battery_range_km, outside_temp, inside_temp, is_climate_on)
            VALUES (3, 1, '2026-12-29 04:45:00', 71440.0, 84, 82, 365.0, -5.0, -1.0, 0)
            """
        )
        self.conn.execute(
            "INSERT INTO states (id, car_id, state, start_date, end_date) VALUES (1, 1, 'offline', '2026-12-29 01:35:00', NULL)"
        )
        self.conn.commit()

        now = datetime(2026, 12, 29, 4, 45, 0, tzinfo=timezone.utc)
        res = analytics.get_overview(
            self.conn, car_id=1, timezone="Asia/Shanghai", reference_date="2026-12-29", now_utc=now
        )
        self.assertEqual(res["today_distance_km"], 14.6)
        self.assertEqual(res["month_distance_km"], 40.0)
        self.assertEqual(res["current_cycle_distance_km"], 40.0)
        self.assertEqual(res["days_since_last_charge"], 1)  # 44.75h // 24 = 1
        self.assertEqual(res["days_since_last_full_charge"], 1)
        # rated_diff = 420 - 365 = 55 km -> 55 * 0.14 = 7.7 kWh -> 192.5 Wh/km -> round(19.25, 1) = 19.2
        self.assertAlmostEqual(res["current_cycle_avg_wh_per_km"], 192.5, places=1)
        self.assertAlmostEqual(res["current_cycle_kwh_per_100km"], 19.2, places=1)
        self.assertEqual(res["parked_duration_min"], 195)  # 3h15m
        self.assertEqual(res["parked_soc_delta_pct"], -1)
        self.assertTrue(res["parked_cold_lock"])
        self.assertEqual(res["parked_cold_lock_pct"], 2)

    def test_charging_state_metrics(self) -> None:
        self.conn.execute(
            "INSERT INTO states (id, car_id, state, start_date, end_date) VALUES (1, 1, 'charging', '2026-12-29 10:00:00', NULL)"
        )
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, car_id, start_date, end_date, charge_energy_added, start_battery_level)
            VALUES (10, 1, '2026-12-29 10:00:00', NULL, 12.5, 45)
            """
        )
        self.conn.execute(
            """
            INSERT INTO charges (id, charging_process_id, date, charger_power, charge_energy_added, battery_level)
            VALUES (100, 10, '2026-12-29 10:20:00', 88, 18.4, 72)
            """
        )
        self.conn.execute(
            """
            INSERT INTO positions (id, car_id, date, odometer, battery_level, usable_battery_level,
                rated_battery_range_km, charge_limit_soc, time_to_full_charge)
            VALUES (1, 1, '2026-12-29 10:20:00', 71440.0, 72, 72, 300.0, 100, 0.75)
            """
        )
        self.conn.commit()
        now = datetime(2026, 12, 29, 10, 20, 0, tzinfo=timezone.utc)
        res = analytics.get_overview(self.conn, car_id=1, timezone="Asia/Shanghai", now_utc=now)
        self.assertEqual(res["charger_power_kw"], 88.0)
        self.assertEqual(res["charge_energy_added_kwh"], 18.4)
        self.assertEqual(res["charge_limit_soc"], 100)
        self.assertEqual(res["time_to_full_charge_min"], 45)

    def test_charging_live_merge_raw_archive_isolation_and_indexed_plans(self) -> None:
        self.conn.execute(
            "INSERT INTO states (id, car_id, state, start_date, end_date) VALUES (1, 1, 'charging', '2026-12-30 10:43:28', NULL)"
        )
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, car_id, start_date, end_date, charge_energy_added)
            VALUES (219, 1, '2026-12-30 10:43:28', NULL, NULL)
            """
        )
        # Pre-plug-in position at 10:42:11 (SOC 30%, usable 29%, rated 119.1, outside_temp 2.5, ttf=0.0)
        self.conn.execute(
            """
            INSERT INTO positions (id, car_id, date, odometer, battery_level, usable_battery_level,
                rated_battery_range_km, ideal_battery_range_km, outside_temp, charge_limit_soc, time_to_full_charge)
            VALUES (1, 1, '2026-12-30 10:42:11', 71499.7, 30, 29, 119.1, 119.1, 2.5, 90, 0.0)
            """
        )
        # Live charge sample at 11:05:12 (SOC 46%, rated 184.0; ideal_battery_range_km & outside_temp NULL -> preserve!)
        self.conn.execute(
            """
            INSERT INTO charges (id, charging_process_id, date, charger_power, charge_energy_added,
                battery_level, usable_battery_level, rated_battery_range_km, ideal_battery_range_km, outside_temp, battery_heater_on)
            VALUES (100, 219, '2026-12-30 11:05:12', 53, 9.58, 46, 46, 184.0, NULL, NULL, 1)
            """
        )
        stale_blob = zlib.compress(json.dumps({"charge_state": {"charge_limit_soc": 80, "time_to_full_charge": 3.5}}).encode())
        other_car_blob = zlib.compress(json.dumps({"charge_state": {"charge_limit_soc": 70, "time_to_full_charge": 4.0}}).encode())
        cur_blob = zlib.compress(json.dumps({"charge_state": {"charge_limit_soc": 100, "time_to_full_charge": 0.92}}).encode())
        self.conn.executemany(
            """
            INSERT INTO telemetry_raw_archives
                (car_id, date, trigger_reason, payload_sha256, raw_bytes, compressed_bytes, payload_zlib)
            VALUES (?, ?, 'field_diff', 'sha', 100, 50, ?)
            """,
            [
                (1, "2026-12-30 09:00:00", stale_blob),
                (2, "2026-12-30 11:06:00", other_car_blob),
                (1, "2026-12-30 11:05:58", cur_blob),
            ],
        )
        self.conn.commit()

        now = datetime(2026, 12, 30, 11, 6, 0, tzinfo=timezone.utc)
        res = analytics.get_overview(self.conn, car_id=1, timezone="Asia/Shanghai", now_utc=now)
        st = res["latest_status"]
        self.assertEqual(st["battery_level"], 46)
        self.assertEqual(st["usable_battery_level"], 46)
        self.assertEqual(st["rated_battery_range_km"], 184.0)
        self.assertEqual(st["ideal_battery_range_km"], 119.1)
        self.assertEqual(st["outside_temp"], 2.5)
        self.assertTrue(st["battery_heater_on"])
        self.assertEqual(st["date"], "2026-12-30 11:05:12")
        self.assertEqual(res["charger_power_kw"], 53.0)
        self.assertEqual(res["charge_energy_added_kwh"], 9.58)
        self.assertEqual(res["charge_limit_soc"], 100)
        self.assertEqual(res["time_to_full_charge_min"], 55)

        for sql, params, expected_idx in (
            (
                "SELECT date, payload_zlib FROM telemetry_raw_archives WHERE car_id = ? AND date >= ? ORDER BY date DESC LIMIT 1",
                (1, "2026-12-30 10:43:28"),
                "idx_raw_archives_car_date",
            ),
            (
                "SELECT time_to_full_charge FROM positions WHERE car_id = ? AND date >= ? AND time_to_full_charge IS NOT NULL AND time_to_full_charge > 0 ORDER BY date DESC LIMIT 1",
                (1, "2026-12-29 10:42:11"),
                "idx_positions_car_date",
            ),
        ):
            plan = " ".join(r["detail"] for r in self.conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())
            self.assertIn(expected_idx, plan)
            self.assertNotIn("SCAN", plan)

    def test_driving_state_metrics(self) -> None:
        self.conn.execute(
            "INSERT INTO states (id, car_id, state, start_date, end_date) VALUES (1, 1, 'driving', '2026-12-29 10:00:00', NULL)"
        )
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, start_km, distance, duration_min)
            VALUES (5, 1, '2026-12-29 10:00:00', NULL, 71440.0, NULL, NULL)
            """
        )
        self.conn.execute(
            """
            INSERT INTO positions (id, car_id, date, speed, odometer, battery_level, usable_battery_level)
            VALUES (1, 1, '2026-12-29 10:12:00', 64, 71449.5, 68, 68)
            """
        )
        self.conn.commit()
        now = datetime(2026, 12, 29, 10, 12, 0, tzinfo=timezone.utc)
        res = analytics.get_overview(self.conn, car_id=1, timezone="Asia/Shanghai", now_utc=now)
        self.assertEqual(res["speed_kmh"], 64.0)
        self.assertEqual(res["active_drive_distance_km"], 9.5)
        self.assertEqual(res["active_drive_duration_min"], 12)

    def test_frontend_drives_filter_clean_css_and_no_legacy_class(self) -> None:
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
        self.assertIn('id="drives-filter-form" class="drives-filter-bar"', html)
        self.assertNotIn('class="filter-bar drives-filter-bar"', html)
        # Exactly 1 base .drives-filter-bar declaration outside media queries (inside v20261229g section)
        occurrences = len(re.findall(r"^\.drives-filter-bar\s*\{", css, flags=re.MULTILINE))
        self.assertEqual(occurrences, 1, f"Expected single base .drives-filter-bar rule, got {occurrences}")
        # Ensure backup select still has no shorthand background:
        for m in re.finditer(r"\.backup-sched-field[^{]*select[^{]*\{([^}]*)\}", css):
            self.assertIsNone(re.search(r"(?<!-)\bbackground\s*:", m.group(1)))


if __name__ == "__main__":
    unittest.main()
