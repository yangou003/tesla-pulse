from __future__ import annotations

import ast
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from backend import analytics, ota_notes
from backend.config import AppConfig
from backend.database import init_db, set_setting

try:
    from fastapi.testclient import TestClient  # type: ignore[import-untyped]
    from backend.main import create_app

    HAS_FASTAPI = True
except Exception:
    HAS_FASTAPI = False
    TestClient = None  # type: ignore[assignment]
    create_app = None  # type: ignore[assignment]


class IterPass1AnalyticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_iter_pass1.db"
        self.conn = init_db(self.db_path)
        self.conn.execute(
            "INSERT INTO car_settings (id, suspend_min, suspend_after_idle_min, lfp_battery) VALUES (1, 21, 15, 1)"
        )
        self.conn.execute(
            "INSERT INTO cars (id, name, model, efficiency, settings_id) VALUES (1, 'Model Y', 'Y', 0.15, 1)"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
        self._tmpdir.cleanup()

    # ------------------------------------------------------------------
    # 1. Schema & Cleaning Helpers
    # ------------------------------------------------------------------

    def test_ota_release_notes_table_idempotent(self) -> None:
        c2 = init_db(self.db_path)
        try:
            tables = {
                r[0]
                for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertIn("ota_release_notes", tables)
            cols = {r[1] for r in c2.execute("PRAGMA table_info(ota_release_notes)").fetchall()}
            self.assertEqual(
                cols,
                {
                    "version",
                    "title",
                    "release_date",
                    "highlights_json",
                    "source_url",
                    "fetched_at",
                    "is_fallback",
                    "custom_note",
                },
            )
        finally:
            c2.close()

    def test_clean_ota_version_and_shorten_address(self) -> None:
        self.assertEqual(analytics.clean_ota_version("2025.38.11 18a09ea0cf3d"), "2025.38.11")
        self.assertEqual(analytics.clean_ota_version("v2026.26.300.12 abcdef"), "2026.26.300.12")
        self.assertEqual(analytics.clean_ota_version("  "), "")
        self.assertEqual(analytics.clean_ota_version(None), "")

        # Nominatim comma format
        short_nom = analytics.shorten_address("示例商场, 示例大街, 中心区, 示例市, 示例省, 100000, 中国")
        self.assertEqual(short_nom, "示例商场 · 中心区")
        self.assertNotIn("示例省", short_nom)
        self.assertNotIn("110847", short_nom)
        self.assertNotIn("中国", short_nom)

        # AMap continuous Chinese format
        short_amap = analytics.shorten_address("中国示例省示例市东城区示例路100号")
        self.assertEqual(short_amap, "东城区示例路100号")
        self.assertEqual(analytics.shorten_address(None), "")

    # ------------------------------------------------------------------
    # 2. Summary Report: Sleep Ratio (asleep + offline) & Monthly Breakdown
    # ------------------------------------------------------------------

    def test_summary_report_sleep_ratio_includes_offline_and_monthly_breakdown(self) -> None:
        # 2026 states: 6h asleep + 6h offline + 4h online + 4h driving = 20h tracked -> sleep = 12/20 = 60.0%
        self.conn.execute(
            "INSERT INTO states (state, start_date, end_date, car_id) VALUES "
            "('asleep', '2026-03-01 00:00:00', '2026-03-01 06:00:00', 1), "
            "('offline', '2026-03-01 06:00:00', '2026-03-01 12:00:00', 1), "
            "('online', '2026-03-01 12:00:00', '2026-03-01 16:00:00', 1), "
            "('driving', '2026-03-01 16:00:00', '2026-03-01 20:00:00', 1)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, outside_temp_avg, "
            "start_rated_range_km, end_rated_range_km, car_id) VALUES "
            "(1, '2026-01-15 02:00:00', '2026-01-15 02:30:00', 20.0, 30, -10.0, 300.0, 270.0, 1), "
            "(2, '2026-06-15 02:00:00', '2026-06-15 02:30:00', 30.0, 30, 25.0, 300.0, 270.0, 1)"
        )
        self.conn.execute(
            "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, cost, duration_min, car_id) VALUES "
            "(1, '2026-01-15 05:00:00', '2026-01-15 06:00:00', 25.0, 15.0, 60, 1)"
        )
        self.conn.execute(
            "INSERT INTO updates (id, start_date, end_date, version, car_id) VALUES "
            "(1, '2026-03-01 00:00:00', '2026-03-01 00:30:00', '2026.8.1 deadbeef1234', 1)"
        )
        self.conn.commit()

        rep = analytics.get_summary_report(self.conn, car_id=1, year=2026)
        self.assertEqual(rep["sleep_ratio_pct"], 60.0)
        self.assertEqual(rep["sleep_rate_pct"], 60.0)
        self.assertEqual(rep["asleep_pct"], 30.0)
        self.assertEqual(rep["offline_pct"], 30.0)
        self.assertEqual(rep["asleep_hours"], 6.0)
        self.assertEqual(rep["offline_hours"], 6.0)
        self.assertEqual(rep["latest_firmware_version"], "2026.8.1")
        self.assertEqual(rep["raw_firmware_version"], "2026.8.1 deadbeef1234")

        mb = rep["monthly_breakdown"]
        self.assertEqual(len(mb), 12)
        self.assertEqual(mb[0]["month"], 1)
        self.assertEqual(mb[0]["distance_km"], 20.0)
        self.assertEqual(mb[0]["energy_added_kwh"], 25.0)
        self.assertEqual(mb[0]["charge_cost"], 15.0)
        self.assertEqual(mb[5]["month"], 6)
        self.assertEqual(mb[5]["distance_km"], 30.0)
        self.assertEqual(mb[2]["distance_km"], 0.0)

    # ------------------------------------------------------------------
    # 3. Overview Estimated Range Fallback, 24h Status & TPMS History
    # ------------------------------------------------------------------

    def test_overview_est_range_fallback_status_24h_and_tpms_history(self) -> None:
        now_utc = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        set_setting(self.conn, "new_car_usable_kwh", 60.0, is_secret=False, db_path=self.db_path)

        # Recent valid drive: 20 km, rated range delta 20 km * 0.15 kWh/km = 3.0 kWh -> 150 Wh/km
        self.conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, start_rated_range_km, end_rated_range_km, car_id) "
            "VALUES (1, '2026-12-26 08:00:00', '2026-12-26 08:30:00', 20.0, 30, 300.0, 280.0, 1)"
        )
        # Latest position has est_battery_range_km = NULL, usable_battery_level = 50 -> rem_kwh = 30 -> 30000/150 = 200.0 km
        self.conn.execute(
            "INSERT INTO positions (id, date, latitude, longitude, battery_level, usable_battery_level, "
            "rated_battery_range_km, est_battery_range_km, odometer, tpms_pressure_fl, tpms_pressure_fr, "
            "tpms_pressure_rl, tpms_pressure_rr, car_id) VALUES "
            "(1, '2026-12-25 10:00:00', 41.8, 123.4, 60, 60, 240.0, NULL, 10000.0, 2.9, 2.8, 2.9, 9.9, 1), "
            "(2, '2026-12-26 10:00:00', 41.8, 123.4, 52, 50, 200.0, NULL, 10020.0, 2.7, 2.7, 2.6, 2.6, 1)"
        )
        self.conn.execute(
            "INSERT INTO states (state, start_date, end_date, car_id) VALUES "
            "('offline', '2026-12-25 12:00:00', '2026-12-26 00:00:00', 1), "
            "('asleep', '2026-12-26 00:00:00', '2026-12-26 06:00:00', 1), "
            "('driving', '2026-12-26 06:00:00', '2026-12-26 12:00:00', 1)"
        )
        self.conn.execute(
            "INSERT INTO updates (id, start_date, end_date, version, car_id) VALUES "
            "(1, '2026-12-20 00:00:00', '2026-12-20 00:30:00', '2025.38.11 18a09ea0cf3d', 1)"
        )
        self.conn.commit()

        ov = analytics.get_overview(self.conn, car_id=1, now_utc=now_utc)
        self.assertEqual(ov["car"]["firmware_version"], "2025.38.11")
        self.assertEqual(ov["car"]["raw_version"], "2025.38.11 18a09ea0cf3d")
        # Decoupled from new_car_usable_kwh=60.0: telemetry capacity = (200 / 0.52) * 0.15 = 57.69 kWh -> 50% usable = 192.3 km
        self.assertEqual(ov["latest_status"]["est_battery_range_km"], 192.3)
        self.assertEqual(ov["latest_status"]["est_range_source"], "estimated")

        st24 = {x["state"]: x for x in ov["status_24h"]}
        self.assertEqual(st24["offline"]["pct"], 50.0)
        self.assertEqual(st24["asleep"]["pct"], 25.0)
        self.assertEqual(st24["driving"]["pct"], 25.0)

        tpms = analytics.get_tpms_history(self.conn, days=30, car_id=1)
        self.assertEqual(tpms["low_warning_bar"], 2.4)
        self.assertEqual(len(tpms["points"]), 2)
        # Out-of-range 9.9 bar on day 1 must be filtered out -> None
        self.assertIsNone(tpms["points"][0]["rr"])
        self.assertEqual(tpms["points"][0]["fl"], 2.9)
        self.assertEqual(tpms["points"][1]["rr"], 2.6)

    # ------------------------------------------------------------------
    # 4. Drives/Charges Filters, Detail Heater, Timeline, Cycles & Stations
    # ------------------------------------------------------------------

    def test_drives_charges_filters_timeline_cycles_and_stations(self) -> None:
        self.conn.execute(
            "INSERT INTO addresses (id, name, display_name, city, county, state, latitude, longitude) VALUES "
            "(1, '示例商场', '示例商场, 示例大街, 中心区, 示例市, 示例省, 100001, 中国', '示例市', '中心区', '示例省', 41.78, 123.43), "
            "(2, '示例北站', '示例北站, 示例区, 示例市, 示例省, 100002, 中国', '示例市', '示例区', '示例省', 41.81, 123.44)"
        )
        self.conn.execute(
            "INSERT INTO geofences (id, name, latitude, longitude, radius) VALUES (1, '示例商场超充', 41.78, 123.43, 100)"
        )
        # Positions for drive 1 (start_pos=1, end_pos=2) with battery_heater_on=1
        self.conn.execute(
            "INSERT INTO positions (id, date, latitude, longitude, battery_level, battery_heater_on, drive_id, car_id) VALUES "
            "(1, '2026-12-20 08:00:00', 41.78, 123.43, 80, 1, 1, 1), "
            "(2, '2026-12-20 08:30:00', 41.81, 123.44, 70, 0, 1, 1)"
        )
        # Drive 1 (valid 25 km) + Drive 2 (short reposition 0.05 km)
        self.conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, start_km, end_km, "
            "start_rated_range_km, end_rated_range_km, start_position_id, end_position_id, "
            "start_address_id, end_address_id, car_id) VALUES "
            "(1, '2026-12-20 08:00:00', '2026-12-20 08:30:00', 25.0, 30, 1000.0, 1025.0, 320.0, 290.0, 1, 2, 1, 2, 1), "
            "(2, '2026-12-20 09:00:00', '2026-12-20 09:02:00', 0.05, 2, 1025.0, 1025.05, 290.0, 290.0, NULL, NULL, 2, 2, 1)"
        )
        # Charge 1 (valid before drive), Charge 2 (invalid 0 kWh, 1 min), Charge 3 (valid after drive)
        self.conn.execute(
            "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, charge_energy_used, "
            "start_battery_level, end_battery_level, start_rated_range_km, end_rated_range_km, "
            "duration_min, outside_temp_avg, cost, address_id, geofence_id, car_id) VALUES "
            "(1, '2026-12-20 06:00:00', '2026-12-20 07:00:00', 20.0, 22.0, 40, 80, 160.0, 320.0, 60, -5.0, 20.0, 1, 1, 1), "
            "(2, '2026-12-20 09:10:00', '2026-12-20 09:11:00', 0.0, 0.0, 70, 70, 290.0, 290.0, 1, -5.0, 0.0, 1, 1, 1), "
            "(3, '2026-12-20 12:00:00', '2026-12-20 12:30:00', 10.0, 11.0, 70, 90, 290.0, 365.0, 30, -4.0, 12.0, 1, 1, 1)"
        )
        self.conn.execute(
            "INSERT INTO charges (charging_process_id, date, charger_power, fast_charger_present) VALUES "
            "(1, '2026-12-20 06:10:00', 80, 1), (3, '2026-12-20 12:10:00', 100, 1)"
        )
        self.conn.execute(
            "INSERT INTO states (id, state, start_date, end_date, car_id) VALUES "
            "(1, 'asleep', '2026-12-20 09:30:00', '2026-12-20 11:30:00', 1)"
        )
        self.conn.commit()

        # list_drives hide_short toggle
        d_hidden = analytics.list_drives(self.conn, car_id=1, hide_short=True)
        self.assertEqual(d_hidden["total"], 1)
        self.assertEqual(d_hidden["hidden_short_count"], 1)
        item = d_hidden["items"][0]
        self.assertEqual(item["start_battery_level"], 80)
        self.assertEqual(item["end_battery_level"], 70)
        self.assertEqual(item["energy_used_kwh"], 4.5)  # (320-290)*0.15
        self.assertEqual(item["end_address_short"], "示例北站")

        d_all = analytics.list_drives(self.conn, car_id=1, hide_short=False)
        self.assertEqual(d_all["total"], 2)

        # get_drive_detail battery_heater_on (0/1)
        detail = analytics.get_drive_detail(self.conn, drive_id=1)
        assert detail is not None
        self.assertEqual(detail["points"][0]["battery_heater_on"], 1)
        self.assertEqual(detail["points"][1]["battery_heater_on"], 0)

        # list_charges hide_invalid toggle + new metrics
        c_hidden = analytics.list_charges(self.conn, car_id=1, hide_invalid=True)
        self.assertEqual(c_hidden["total"], 2)
        self.assertEqual(c_hidden["hidden_invalid_count"], 1)
        c3 = next(x for x in c_hidden["items"] if x["id"] == 3)
        self.assertAlmostEqual(c3["efficiency_pct"], 90.9, places=1)
        self.assertEqual(c3["charge_rate_kmh"], 150.0)  # (365-290)/0.5h
        self.assertEqual(c3["distance_since_last_charge_km"], 25.05)

        c_all = analytics.list_charges(self.conn, car_id=1, hide_invalid=False)
        self.assertEqual(c_all["total"], 3)

        # Unified timeline
        tl = analytics.get_unified_timeline(self.conn, limit=20, hide_short=True, hide_invalid=True, car_id=1)
        types = [x["type"] for x in tl["items"]]
        self.assertEqual(types, ["charge", "park", "drive", "charge"])

        # Charge cycles ("一箱电实跑")
        cyc = analytics.get_charge_cycles(self.conn, limit=10, car_id=1)
        self.assertEqual(cyc["total_cycles"], 1)
        c_item = cyc["items"][0]
        self.assertEqual(c_item["start_soc"], 80)
        self.assertEqual(c_item["end_soc"], 70)
        self.assertEqual(c_item["soc_used"], 10)
        self.assertEqual(c_item["distance_km"], 25.0)
        self.assertEqual(c_item["drive_count"], 1)
        self.assertEqual(c_item["energy_used_kwh"], 4.5)
        self.assertEqual(c_item["wh_per_km"], 180.0)
        self.assertAlmostEqual(c_item["range_achievement_pct"], 83.3, places=1)

        # Fast charge stations
        st = analytics.get_fast_charge_stations(self.conn, car_id=1)
        self.assertEqual(st["total_stations"], 1)
        s0 = st["stations"][0]
        self.assertEqual(s0["name"], "示例商场超充")
        self.assertEqual(s0["count"], 2)
        self.assertEqual(s0["max_power_kw"], 100.0)
        self.assertEqual(s0["total_energy_added_kwh"], 30.0)
        self.assertEqual(s0["total_cost"], 32.0)

    # ------------------------------------------------------------------
    # 5. Speed Efficiency Instant Sampling (6 buckets incl. 120+)
    # ------------------------------------------------------------------

    def test_speed_efficiency_instant_sampling_6_buckets(self) -> None:
        samples = [
            (1, "2026-12-20 08:01:00", 30, 4, 101),   # 20-40: 133.3 Wh/km
            (2, "2026-12-20 08:02:00", 50, 7, 101),   # 40-60: 140.0 Wh/km
            (3, "2026-12-20 08:03:00", 70, 10, 101),  # 60-80: 142.9 Wh/km
            (4, "2026-12-20 08:04:00", 90, 15, 101),  # 80-100: 166.7 Wh/km
            (5, "2026-12-20 08:05:00", 110, 22, 101), # 100-120: 200.0 Wh/km
            (6, "2026-12-20 08:06:00", 130, 32, 102), # 120+: 246.2 Wh/km
            (7, "2026-12-20 08:07:00", 10, 2, 102),   # < 20 -> filtered out
            (8, "2026-12-20 08:08:00", 120, 300, 102),# power >= 250 -> filtered out
        ]
        for pid, dt, spd, pwr, did in samples:
            self.conn.execute(
                "INSERT INTO positions (id, date, latitude, longitude, speed, power, drive_id, car_id) "
                "VALUES (?, ?, 41.8, 123.4, ?, ?, ?, 1)",
                (pid, dt, spd, pwr, did),
            )
        self.conn.commit()

        res = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(res["method"], "instant_sampling")
        self.assertEqual(res["total_samples"], 6)
        self.assertEqual(len(res["buckets"]), 6)
        b_map = {b["bucket"]: b for b in res["buckets"]}
        for k in ("20-40", "40-60", "60-80", "80-100", "100-120", "120+"):
            self.assertEqual(b_map[k]["sample_count"], 1)
            self.assertIsNotNone(b_map[k]["avg_wh_per_km"])
        self.assertAlmostEqual(b_map["120+"]["avg_wh_per_km"], 246.2, places=1)
        self.assertEqual(b_map["120+"]["avg_speed_kmh"], 130.0)
        self.assertEqual(b_map["120+"]["avg_power_kw"], 32.0)

    # ------------------------------------------------------------------
    # 6. Battery Health Extensions, SOC Comparison, Drain, Footprint & OTA
    # ------------------------------------------------------------------

    def test_battery_soc_drain_footprint_and_ota_extensions(self) -> None:
        set_setting(self.conn, "new_car_usable_kwh", 60.0, is_secret=False, db_path=self.db_path)

        # Battery cycles & unrecorded distance: odo 1000->1120 (120km), recorded drives = 100km -> unrecorded = 20km
        self.conn.execute(
            "INSERT INTO addresses (id, name, display_name, city, county, state, latitude, longitude) VALUES "
            "(1, '示例站', '示例站, 中心区, 示例市, 示例省, 100003, 中国', '示例市', '中心区', '示例省', 41.79, 123.39), "
            "(2, '示例广场', '示例广场, 新区, 示例市, 示例省, 100004, 中国', '示例市', '新区', '示例省', 41.73, 123.45)"
        )
        self.conn.execute(
            "INSERT INTO positions (id, date, latitude, longitude, battery_level, usable_battery_level, "
            "rated_battery_range_km, odometer, outside_temp, car_id) VALUES "
            "(1, '2026-12-24 08:00:00', 41.79, 123.39, 80, 74, 320.0, 1000.0, -15.0, 1), "
            "(2, '2026-12-24 18:00:00', 41.79, 123.39, 76, 70, 304.0, 1000.0, -14.0, 1), "
            "(3, '2026-12-25 08:00:00', 41.73, 123.45, 70, 68, 280.0, 1120.0, -8.0, 1)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, start_date, end_date, start_position_id, end_position_id, "
            "start_km, end_km, distance, duration_min, start_rated_range_km, end_rated_range_km, "
            "start_address_id, end_address_id, car_id) VALUES "
            "(1, '2026-12-24 07:00:00', '2026-12-24 08:00:00', 1, 1, 1000.0, 1050.0, 50.0, 60, 340.0, 320.0, 1, 2, 1), "
            "(2, '2026-12-24 18:00:00', '2026-12-24 19:00:00', 2, 3, 1070.0, 1120.0, 50.0, 60, 304.0, 280.0, 2, 1, 1)"
        )
        # States during parked gap [08:00, 18:00] (10h): 5h asleep + 3h offline + 2h online -> sleep_ratio_pct = 80.0%
        self.conn.execute(
            "INSERT INTO states (state, start_date, end_date, car_id) VALUES "
            "('asleep', '2026-12-24 08:00:00', '2026-12-24 13:00:00', 1), "
            "('offline', '2026-12-24 13:00:00', '2026-12-24 16:00:00', 1), "
            "('online', '2026-12-24 16:00:00', '2026-12-24 18:00:00', 1)"
        )
        # Charges: 120 kWh total; current usable capacity = avg(420, 410) * 0.15 = 62.25 kWh
        # (decoupled from new_car_usable_kwh=60.0) -> 120 / 62.25 = 1.9 equivalent_cycles
        self.conn.execute(
            "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, "
            "end_battery_level, end_rated_range_km, outside_temp_avg, car_id) VALUES "
            "(1, '2026-12-20 10:00:00', '2026-12-20 12:00:00', 60.0, 100, 420.0, 10.0, 1), "
            "(2, '2026-12-25 10:00:00', '2026-12-25 12:00:00', 60.0, 100, 410.0, 10.0, 1)"
        )
        self.conn.execute(
            "INSERT INTO updates (id, start_date, end_date, version, car_id) VALUES "
            "(1, '2026-12-19 00:00:00', '2026-12-19 00:30:00', '2025.38.11 aabbcc', 1), "
            "(2, '2026-12-24 00:00:00', '2026-12-24 00:30:00', '2025.44.25 ddeeff', 1)"
        )
        self.conn.commit()

        bh = analytics.get_battery_health(self.conn, car_id=1)
        self.assertEqual(bh["equivalent_cycles"], 1.9)
        self.assertEqual(bh["unrecorded_distance_km"], 20.0)

        soc = analytics.get_soc_comparison(self.conn, days=7, car_id=1)
        self.assertGreaterEqual(len(soc["points"]), 2)
        self.assertEqual(soc["points"][0]["lock_diff"], 6.0)

        drain = analytics.get_parked_drain(self.conn, car_id=1)
        self.assertGreaterEqual(len(drain["events"]), 1)
        ev = next(e for e in drain["events"] if e["start_date"] == "2026-12-24 08:00:00")
        self.assertEqual(ev["sleep_ratio_pct"], 80.0)
        self.assertAlmostEqual(ev["avg_drain_watts"], 240.0, places=1)  # 16km * 0.15 = 2.4kWh / 10h = 240W

        fp = analytics.get_footprint_places(self.conn, car_id=1)
        self.assertEqual(len(fp["top_destinations"]), 2)
        self.assertEqual(fp["district_summary"]["total_addresses"], 2)
        d_names = {d["name"] for d in fp["district_summary"]["districts"]}
        self.assertEqual(d_names, {"中心区", "新区"})

        ota = analytics.get_updates_timeline(self.conn, car_id=1)
        self.assertEqual(ota["current_version"], "2025.44.25")
        self.assertEqual(ota["items"][0]["version"], "2025.44.25")
        self.assertEqual(ota["items"][0]["raw_version"], "2025.44.25 ddeeff")
        self.assertEqual(ota["items"][0]["avg_full_rated_range_km"], 410.0)
        self.assertEqual(ota["items"][0]["charge_count"], 1)
        self.assertEqual(ota["items"][1]["avg_full_rated_range_km"], 420.0)
        self.assertEqual(ota["items"][1]["charge_count"], 1)

    # ------------------------------------------------------------------
    # 7. OTA Notes Cache, Fallback, Custom Note Preservation & Degradation
    # ------------------------------------------------------------------

    def test_ota_notes_cache_fallback_custom_note_and_degradation(self) -> None:
        exact_html = """
        <html lang="zh"><head><title>2026.14.13 版本更新说明与统计数据</title></head>
        <body>
            <p>发布于2026年8月1日</p>
            <div class="release-note mb-5">
              <img src="https://assets.tessie.com/release-notes/minor-fixes-image.png" class="mb-4">
              <h3 class="mb-1"> 小修小补 </h3>
              <p class="text-muted"> 包括 <span class="exclude-translation">2026.14.13</span> </p>
              <p class="mb-0">此版本包含小修复和改进</p>
            </div>
            <div class="release-note mb-5">
              <img src="https://assets.tessie.com/release-notes/doubao.png" class="mb-4">
              <h3 class="mb-1"> DOUBAO 伴您畅行特斯拉 </h3>
              <p class="text-muted"> 包括 <span class="exclude-translation">2026.14.12</span> </p>
              <p class="">DOUBAO 是一款由人工智能驱动的助手。</p>
              <p class="mb-0">您可以从多种声音中进行选择。</p>
            </div>
        </body></html>
        """
        unpublished_html = """
        <html lang="zh"><head><title>2026.26.300.12 版本说明与统计数据</title></head>
        <body>
            <p>发布于2026年11月5日</p>
            <div class="col-lg-8 mx-auto p-4 rounded bg-dark text-center">
              版本说明尚未发布。稍后再查看。
            </div>
        </body></html>
        """
        parent_html = """
        <html lang="zh"><head><title>2026.26 版本说明与统计数据</title></head>
        <body>
            <p>发布于2026年7月26日</p>
            <div class="release-note mb-5">
              <h3 class="mb-1"> 推荐路线 </h3>
              <p class="text-muted"> 包括 <span class="exclude-translation">2026.26</span> </p>
              <p class="mb-0">导航系统现优先推荐您曾走过的路线。</p>
            </div>
        </body></html>
        """

        # 1) First fetch -> parses Tessie zh HTML, included_in & Chinese release_date, stores in cache
        with mock.patch("backend.ota_notes._http_get_text", return_value=(200, exact_html)) as m_get:
            r1 = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.14.13 18a09ea0cf3d", refresh=False)
            self.assertFalse(r1["cached"])
            self.assertEqual(r1["version"], "2026.14.13")
            self.assertEqual(r1["release_date"], "2026年8月1日")
            self.assertIn("zh.stats.tessie.com/versions/2026.14.13", r1["source_url"])
            self.assertEqual(len(r1["highlights"]), 2)
            self.assertEqual(r1["highlights"][0]["title"], "小修小补")
            self.assertEqual(r1["highlights"][0]["included_in"], "2026.14.13")
            self.assertEqual(r1["highlights"][1]["included_in"], "2026.14.12")
            self.assertIn("\n", r1["highlights"][1]["description"])
            self.assertEqual(m_get.call_count, 1)

        # 2) Cache hit -> does NOT call HTTP
        with mock.patch("backend.ota_notes._http_get_text", side_effect=AssertionError("Should hit cache")):
            r2 = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.14.13", refresh=False)
            self.assertTrue(r2["cached"])
            self.assertEqual(len(r2["highlights"]), 2)

        # 3) Save custom note & refresh -> custom_note MUST be preserved
        saved = ota_notes.save_ota_custom_note(self.conn, "2026.14.13", "实测冬天耗电更稳")
        self.assertEqual(saved["custom_note"], "实测冬天耗电更稳")

        with mock.patch("backend.ota_notes._http_get_text", return_value=(200, exact_html)):
            r3 = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.14.13", refresh=True)
            self.assertFalse(r3["cached"])
            self.assertEqual(r3["custom_note"], "实测冬天耗电更稳")

        # 4) Unpublished sub-version -> maintenance branch has only 1 "小修小补"
        #    -> continues descending to 2026.26 and prepends "小修小补" at top, preserving exact release_date
        minor_only_html = """
        <html lang="zh"><head><title>2026.26.300 版本说明与统计数据</title></head>
        <body>
            <p>发布于2026年10月1日</p>
            <div class="release-note mb-5">
              <h3 class="mb-1"> 小修小补 </h3>
              <p class="text-muted"> 包括 <span class="exclude-translation">2026.26.300</span> </p>
              <p class="mb-0">此版本包含小修复和改进</p>
            </div>
        </body></html>
        """
        called_urls = []
        def _fake_fallback(url: str, timeout: int = 8):
            called_urls.append(url)
            if url.endswith("/2026.26.300.12"):
                return 200, unpublished_html
            if url.endswith("/2026.26.300"):
                return 200, minor_only_html
            return 200, parent_html

        with mock.patch("backend.ota_notes._http_get_text", side_effect=_fake_fallback):
            fb = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.26.300.12", refresh=False)
            self.assertTrue(fb["is_fallback"])
            self.assertEqual(fb["fallback_version"], "2026.26")
            self.assertEqual(fb["release_date"], "2026年11月5日")
            self.assertIn("2026.26", fb["source_url"])
            self.assertIn("2026.26.300", fb["fallback_note"])
            self.assertIn("2026.26", fb["fallback_note"])
            self.assertEqual(len(fb["highlights"]), 2)
            self.assertEqual(fb["highlights"][0]["title"], "小修小补")
            self.assertEqual(fb["highlights"][0]["included_in"], "2026.26.300")
            self.assertEqual(fb["highlights"][1]["title"], "推荐路线")
            self.assertEqual(len(called_urls), 3)

        # 5) Empty result MUST NOT be cached; stale empty cache MUST be treated as miss
        with mock.patch("backend.ota_notes._http_get_text", return_value=(200, unpublished_html)):
            empty_res = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.88.1", refresh=False)
            self.assertFalse(empty_res["fetched"])
            self.assertEqual(empty_res["highlights"], [])
            row = self.conn.execute("SELECT 1 FROM ota_release_notes WHERE version = '2026.88.1'").fetchone()
            self.assertIsNone(row)

        self.conn.execute(
            "INSERT INTO ota_release_notes (version, title, highlights_json, source_url, fetched_at, is_fallback) "
            "VALUES ('2026.77.1', 'old', '[]', 'https://zh.stats.tessie.com/versions/2026.77.1', '2026-01-01 00:00:00', 0)"
        )
        self.conn.commit()
        with mock.patch("backend.ota_notes._http_get_text", return_value=(200, exact_html)):
            refetched = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.77.1", refresh=False)
            self.assertFalse(refetched["cached"])
            self.assertEqual(len(refetched["highlights"]), 2)

        # 6) Network failure -> graceful degradation, never raises
        with mock.patch("backend.ota_notes._http_get_text", side_effect=OSError("Connection timed out")):
            err_res = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.99.1", refresh=False)
            self.assertFalse(err_res["fetched"])
            self.assertEqual(err_res["highlights"], [])
            self.assertIn("tesla.cn", err_res["official_urls"]["cn"])
            self.assertIn("tesla.com", err_res["official_urls"]["us"])
            self.assertTrue(err_res["error"])

    def test_ota_official_sync_and_image_archival(self) -> None:
        img_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 200
        images_dir = Path(self.db_path).parent / "ota_images"
        url1 = "https://vehicle-files.prd.cnn1.vn.cloud.tesla.cn/release_notes/abc123?__gda__=exp=111"
        url2 = "https://vehicle-files.prd.cnn1.vn.cloud.tesla.cn/release_notes/abc123?__gda__=exp=999"

        with mock.patch("backend.ota_notes._download_binary", return_value=(img_bytes, "image/png")) as m_dl:
            p1 = ota_notes.archive_image_locally(url1, images_dir)
            p2 = ota_notes.archive_image_locally(url2, images_dir)
            self.assertIsNotNone(p1)
            self.assertEqual(p1, p2)  # Different expiring signature reuses same local file
            self.assertEqual(m_dl.call_count, 1)
            fname = p1.split("/")[-1]
            self.assertIsNotNone(ota_notes.resolve_safe_local_image(fname, images_dir))
            self.assertIsNone(ota_notes.resolve_safe_local_image("../secret.png", images_dir))

        fake_official_payload = {
            "response": {
                "deployed_version": "2026.26.300.12",
                "release_notes": [
                    {
                        "title": "安全改进",
                        "subtitle": "",
                        "description": "本次更新包括重要的安全修复。",
                        "customer_version": "2026.26.300.12",
                        "image_url": url1,
                        "light_image_url": url1,
                    },
                    {
                        "title": "智能导航",
                        "subtitle": "",
                        "description": "智能导航现可适应您的日常习惯。",
                        "customer_version": "2026.26.6",
                        "image_url": url1,
                        "light_image_url": url1,
                    },
                ],
            }
        }
        # Pre-seed user custom_note on 2026.26.300.12 (legacy row without image_url)
        ota_notes.save_ota_custom_note(self.conn, "2026.26.300.12", "保留我的个人备注")
        self.conn.execute("UPDATE cars SET eid = 123456 WHERE id = 1")
        self.conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value, is_secret) VALUES ('tesla_refresh_token', 'enc', 1)"
        )
        self.conn.commit()

        with mock.patch("backend.ota_notes.decrypt_secret", return_value="fake_rt"), \
             mock.patch("backend.ota_notes._exchange_refresh_token", return_value="fake_at"), \
             mock.patch("backend.ota_notes._fetch_official_release_notes_json", return_value=(200, fake_official_payload)), \
             mock.patch("backend.ota_notes._download_binary", return_value=(img_bytes, "image/png")):
            sync_res = ota_notes.sync_official_release_notes(self.conn, db_path=self.db_path, car_id=1)
            self.assertTrue(sync_res["ok"])
            self.assertIn("2026.26.300.12", sync_res["versions"])
            self.assertIn("2026.26.6", sync_res["versions"])

            notes = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.26.300.12", refresh=False, db_path=self.db_path)
            self.assertEqual(notes["source"], "tesla_official")
            self.assertEqual(notes["custom_note"], "保留我的个人备注")
            self.assertEqual(len(notes["highlights"]), 2)
            self.assertTrue(notes["highlights"][0]["image_url"].startswith("/api/ota/local-image/"))

    def test_ota_official_split_and_add_only_protection(self) -> None:
        img_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 200
        url1 = "https://vehicle-files.prd.cnn1.vn.cloud.tesla.cn/release_notes/split1?__gda__=exp=1"

        self.conn.execute("DELETE FROM updates")
        self.conn.executemany(
            "INSERT INTO updates (id, car_id, start_date, end_date, version) VALUES (?, 1, ?, ?, ?)",
            [
                (1, "2026-08-07 11:37:52", "2026-08-07 11:51:17", "2026.14.13"),
                (2, "2026-10-16 19:34:47", "2026-10-16 19:34:47", "2026.26.200.11"),
                (3, "2026-12-11 12:52:07", "2026-12-11 13:14:44", "2026.26.300.12"),
            ],
        )
        self.conn.execute("UPDATE cars SET eid = 123456 WHERE id = 1")
        self.conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value, is_secret) VALUES ('tesla_refresh_token', 'enc', 1)"
        )
        self.conn.commit()

        payload_v1 = {
            "response": {
                "deployed_version": "2026.26.300.12",
                "release_notes": [
                    {"title": "安全改进", "description": "安全修复", "customer_version": "2026.26.300.12", "image_url": url1, "light_image_url": url1},
                    {"title": "智能导航", "description": "26.6 新功能", "customer_version": "2026.26.6", "image_url": url1, "light_image_url": url1},
                    {"title": "豆包助手", "description": "14.12 新功能", "customer_version": "2026.14.12", "image_url": url1, "light_image_url": url1},
                    {"title": "宠物模式", "description": "14.3 新功能", "customer_version": "2026.14.3", "image_url": url1, "light_image_url": url1},
                ],
            }
        }

        with mock.patch("backend.ota_notes.decrypt_secret", return_value="fake_rt"), \
             mock.patch("backend.ota_notes._exchange_refresh_token", return_value="fake_at"), \
             mock.patch("backend.ota_notes._fetch_official_release_notes_json", return_value=(200, payload_v1)), \
             mock.patch("backend.ota_notes._download_binary", return_value=(img_bytes, "image/png")):
            res = ota_notes.sync_official_release_notes(self.conn, db_path=self.db_path, car_id=1, overwrite_existing_official=False)
            self.assertTrue(res["ok"])
            self.assertIn("2026.14.13", res["versions"])
            self.assertIn("2026.26.200.11", res["versions"])

        n_14 = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.14.13", refresh=False, db_path=self.db_path)
        self.assertEqual(n_14["source"], "tesla_official")
        self.assertEqual([h["title"] for h in n_14["highlights"]], ["豆包助手", "宠物模式"])

        n_26_200 = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.26.200.11", refresh=False, db_path=self.db_path)
        self.assertEqual(n_26_200["source"], "tesla_official")
        self.assertEqual([h["title"] for h in n_26_200["highlights"]], ["智能导航"])

        n_26_300 = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.26.300.12", refresh=False, db_path=self.db_path)
        self.assertEqual(n_26_300["prev_version"], "2026.26.200.11")
        # Interval (2026.26.200.11, 2026.26.300.12]: only 2026.26.300.12 is strictly newer; 2026.26.6 & 2026.14.* collapse
        self.assertEqual(
            [h["title"] for h in n_26_300["highlights"] if not h.get("is_earlier_bundle")],
            ["安全改进"],
        )
        self.assertEqual(
            [h["title"] for h in n_26_300["highlights"] if h.get("is_earlier_bundle")],
            ["智能导航", "豆包助手", "宠物模式"],
        )

        # Permanent add-only check: future sync must NOT overwrite already-archived 2026.14.13
        payload_v2 = {
            "response": {
                "deployed_version": "2026.32.1",
                "release_notes": [
                    {"title": "豆包助手(被篡改)", "description": "新描述", "customer_version": "2026.14.12", "image_url": url1, "light_image_url": url1},
                ],
            }
        }
        with mock.patch("backend.ota_notes.decrypt_secret", return_value="fake_rt"), \
             mock.patch("backend.ota_notes._exchange_refresh_token", return_value="fake_at"), \
             mock.patch("backend.ota_notes._fetch_official_release_notes_json", return_value=(200, payload_v2)), \
             mock.patch("backend.ota_notes._download_binary", return_value=(img_bytes, "image/png")):
            ota_notes.sync_official_release_notes(self.conn, db_path=self.db_path, car_id=1, overwrite_existing_official=False)

        n_14_after = ota_notes.fetch_or_get_ota_notes(self.conn, "2026.14.13", refresh=False, db_path=self.db_path)
        self.assertEqual([h["title"] for h in n_14_after["highlights"]], ["豆包助手", "宠物模式"])

        # Tessie fallback returns proxied image URL immediately without calling _download_binary
        tessie_html = """
        <title>2025.45.32.1 - Tessie</title>
        <div class="release-note mb-5">
          <img src="https://assets.tessie.com/test.png" />
          <h3 class="mb-1">测试功能</h3>
          <p class="text-muted">包括 <span>2025.45.32.1</span></p>
          <p>说明正文</p>
        </div>
        """
        with mock.patch("backend.ota_notes._http_get_text", return_value=(200, tessie_html)), \
             mock.patch("backend.ota_notes._download_binary") as m_dl:
            t_res = ota_notes.fetch_or_get_ota_notes(self.conn, "2025.45.32.1", refresh=False, db_path=self.db_path)
            self.assertEqual(m_dl.call_count, 0)
            self.assertTrue(t_res["highlights"][0]["image_url"].startswith("/api/ota/image?url="))

    def test_ota_image_allowlist_and_ssrf_guard(self) -> None:
        self.assertTrue(ota_notes.is_allowed_image_url("https://assets.tessie.com/release-notes/abc.png"))
        self.assertTrue(ota_notes.is_allowed_image_url("https://stats.tessie.com/img/a.png"))
        self.assertTrue(ota_notes.is_allowed_image_url("https://d123.cloudfront.net/a.webp"))
        self.assertTrue(ota_notes.is_allowed_image_url("https://storage.googleapis.com/bucket/a.png"))
        self.assertTrue(ota_notes.is_allowed_image_url("https://imagedelivery.net/x/y/public"))
        # Strict SSRF rejections
        self.assertFalse(ota_notes.is_allowed_image_url("http://127.0.0.1/secret.png"))
        self.assertFalse(ota_notes.is_allowed_image_url("http://10.0.0.1/a.png"))
        self.assertFalse(ota_notes.is_allowed_image_url("http://172.16.0.5/a.png"))
        self.assertFalse(ota_notes.is_allowed_image_url("http://192.168.1.100/a.png"))
        self.assertFalse(ota_notes.is_allowed_image_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(ota_notes.is_allowed_image_url("http://localhost/a.png"))
        self.assertFalse(ota_notes.is_allowed_image_url("https://evil.example.com/a.png"))
        self.assertFalse(ota_notes.is_allowed_image_url("file:///etc/passwd"))

    def test_states_repair_and_timeline_overlap_clipping(self) -> None:
        from datetime import datetime, timezone
        from backend.collector import repair_states_table

        # Seed overlapping + multiple unclosed zombie rows matching the real NAS bug
        self.conn.execute("DELETE FROM states")
        self.conn.executemany(
            "INSERT INTO states (id, car_id, state, start_date, end_date) VALUES (?, 1, ?, ?, ?)",
            [
                (100, "offline", "2026-12-26 05:05:04", None),
                (101, "online", "2026-12-26 11:27:28", None),
                (102, "online", "2026-12-26 11:32:35", None),
                (103, "online", "2026-12-26 11:42:26", None),
                (104, "offline", "2026-12-26 11:50:14", None),
            ],
        )
        self.conn.commit()

        # Before repair: 5 open rows and 24h timeline still <= 24h thanks to sweep line
        now_dt = datetime(2026, 12, 26, 12, 50, 0, tzinfo=timezone.utc)
        tl_before = analytics.get_state_timeline(self.conn, hours=24, car_id=1, now_utc=now_dt)
        self.assertLessEqual(tl_before["summary"]["total_minutes"], 1440.0)
        s24 = analytics._compute_status_24h(self.conn, car_id=1, now_utc=now_dt)
        self.assertLessEqual(sum(x["seconds"] for x in s24), 86400.1)

        # Repair states table -> strictly 1 open row (id=104, offline)
        repaired = repair_states_table(self.conn, car_id=1)
        self.assertGreaterEqual(repaired, 4)
        open_rows = self.conn.execute(
            "SELECT id, state, start_date FROM states WHERE car_id = 1 AND end_date IS NULL"
        ).fetchall()
        self.assertEqual(len(open_rows), 1)
        self.assertEqual(open_rows[0]["id"], 104)
        self.assertEqual(open_rows[0]["state"], "offline")

        # Idempotent second run makes 0 changes
        self.assertEqual(repair_states_table(self.conn, car_id=1), 0)

        # After repair, latest interval in 24h timeline is offline & total <= 24h
        tl_after = analytics.get_state_timeline(self.conn, hours=24, car_id=1, now_utc=now_dt)
        self.assertLessEqual(tl_after["summary"]["total_minutes"], 1440.0)
        base_ivs = [iv for iv in tl_after["intervals"] if iv["category"] != "external_wake"]
        self.assertEqual(base_ivs[-1]["category"], "offline")

    # ------------------------------------------------------------------
    # 8. Static Route Registration & Ordering Verification (always runs)
    # ------------------------------------------------------------------

    def test_main_routes_registered_and_ordered(self) -> None:
        main_src = (Path(__file__).resolve().parent.parent / "backend" / "main.py").read_text(encoding="utf-8")
        ast.parse(main_src)
        for route in (
            "/api/overview/tpms-history",
            "/api/timeline",
            "/api/drives/cycles",
            "/api/charges/stations",
            "/api/battery/soc-comparison",
            "/api/ota/{version:path}/notes",
        ):
            self.assertIn(route, main_src)
        self.assertLess(main_src.index('"/api/drives/cycles"'), main_src.index('"/api/drives/{drive_id}"'))
        self.assertLess(main_src.index('"/api/charges/stations"'), main_src.index('"/api/charges/{charge_id}"'))
        self.assertIn("hide_short: bool", main_src)
        self.assertIn("hide_invalid: bool", main_src)

    # ------------------------------------------------------------------
    # 9. FastAPI Routes & Precedence Integration Test (when FastAPI installed)
    # ------------------------------------------------------------------

    @unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx not installed in current Python environment")
    def test_fastapi_routes_and_precedence(self) -> None:
        cfg = AppConfig(
            db_path=str(self.db_path),
            auth_username="admin",
            auth_password="password123",
            collector_default_enabled=False,
        )
        app = create_app(cfg)
        with TestClient(app) as client:
            login = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
            self.assertEqual(login.status_code, 200)

            # Route precedence checks (/drives/cycles vs /drives/{id}, /charges/stations vs /charges/{id})
            r_cyc = client.get("/api/drives/cycles")
            self.assertEqual(r_cyc.status_code, 200)
            self.assertIn("items", r_cyc.json())

            r_sta = client.get("/api/charges/stations")
            self.assertEqual(r_sta.status_code, 200)
            self.assertIn("stations", r_sta.json())

            r_tpms = client.get("/api/overview/tpms-history?days=30")
            self.assertEqual(r_tpms.status_code, 200)
            self.assertEqual(r_tpms.json()["low_warning_bar"], 2.4)

            r_tl = client.get("/api/timeline?limit=20&hide_short=true&hide_invalid=true")
            self.assertEqual(r_tl.status_code, 200)
            self.assertIn("items", r_tl.json())

            r_soc = client.get("/api/battery/soc-comparison?days=7")
            self.assertEqual(r_soc.status_code, 200)
            self.assertIn("points", r_soc.json())

            r_drv = client.get("/api/drives?hide_short=false")
            self.assertEqual(r_drv.status_code, 200)
            self.assertFalse(r_drv.json()["hide_short"])

            r_chg = client.get("/api/charges?hide_invalid=false")
            self.assertEqual(r_chg.status_code, 200)
            self.assertFalse(r_chg.json()["hide_invalid"])

            # OTA notes GET/PUT
            r_put = client.put("/api/ota/2025.38.11%20abc123/notes", json={"custom_note": "升级顺利"})
            self.assertEqual(r_put.status_code, 200)
            self.assertEqual(r_put.json()["version"], "2025.38.11")
            self.assertEqual(r_put.json()["custom_note"], "升级顺利")

            with mock.patch("backend.ota_notes._http_get_text", side_effect=OSError("offline")):
                r_get = client.get("/api/ota/2025.38.11/notes")
                self.assertEqual(r_get.status_code, 200)
                self.assertEqual(r_get.json()["custom_note"], "升级顺利")

    # ------------------------------------------------------------------
    # Charge Reconciliation: Invalid Filter, Weighted Eff, Dual Unit Cost & Coords
    # ------------------------------------------------------------------

    def test_charge_reconciliation_weighted_efficiency_and_coords(self) -> None:
        self.conn.execute(
            "INSERT INTO addresses (id, display_name, name, latitude, longitude) VALUES "
            "(10, '示例市示例区示例一路充电站', '示例一路充电站', 39.8900, 116.3600)"
        )
        self.conn.execute(
            "INSERT INTO geofences (id, name, latitude, longitude, radius, cost_per_unit) VALUES "
            "(5, '测试围栏站', 39.9100, 116.4200, 100, 0.75)"
        )
        self.conn.execute(
            "INSERT INTO positions (id, date, latitude, longitude, car_id) VALUES "
            "(5001, '2026-12-20 08:00:00', 39.8950, 116.3650, 1)"
        )
        # Station A (示例一路): one tiny low-eff session (2/4 = 50%) + one big high-eff session (38/40 = 95%)
        # Arithmetic mean = 72.5%, Energy-weighted = 40/44 = 90.9%!
        self.conn.execute(
            "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, charge_energy_used, "
            "start_battery_level, end_battery_level, duration_min, cost, cost_locked, address_id, geofence_id, position_id, car_id) VALUES "
            "(1, '2026-12-10 10:00:00', '2026-12-10 10:15:00', 2.0, 4.0, 50, 54, 15, 3.20, 0, 10, NULL, NULL, 1), "
            "(2, '2026-12-11 10:00:00', '2026-12-11 11:00:00', 38.0, 40.0, 20, 96, 60, 32.00, 0, 10, NULL, NULL, 1), "
            # Station B (geofenced, manual locked cost)
            "(3, '2026-12-12 10:00:00', '2026-12-12 11:00:00', 18.0, 20.0, 40, 100, 60, 12.00, 1, NULL, 5, NULL, 1), "
            # Invalid session (0 kWh, 1 min) -> must be excluded everywhere
            "(4, '2026-12-13 10:00:00', '2026-12-13 10:01:00', 0.0, 0.0, 30, 30, 1, 0.00, 0, 10, NULL, NULL, 1), "
            # Valid session using position fallback coords and geofence cost source (unlocked)
            "(5, '2026-12-14 10:00:00', '2026-12-14 10:30:00', 9.0, 10.0, 60, 80, 30, 7.50, 0, NULL, 5, 5001, 1)"
        )
        self.conn.execute(
            "INSERT INTO charges (charging_process_id, date, charger_power, fast_charger_present) VALUES "
            "(1, '2026-12-10 10:05:00', 20, 0), "
            "(2, '2026-12-11 10:15:00', 60, 1), "
            "(3, '2026-12-12 10:15:00', 50, 1), "
            "(4, '2026-12-13 10:00:30', 50, 1), "
            "(5, '2026-12-14 10:10:00', 30, 1)"
        )
        self.conn.commit()

        listed = analytics.list_charges(self.conn, car_id=1, hide_invalid=True)
        self.assertEqual(listed["total"], 4)
        self.assertEqual(listed["hidden_invalid_count"], 1)
        by_id = {x["id"]: x for x in listed["items"]}
        self.assertEqual(by_id[1]["cost_source"], "default")
        self.assertAlmostEqual(by_id[1]["billed_unit_cost"], 0.80, places=2)
        self.assertEqual(by_id[3]["cost_source"], "manual")
        self.assertAlmostEqual(by_id[3]["billed_unit_cost"], 0.60, places=2)
        self.assertEqual(by_id[5]["cost_source"], "geofence")
        self.assertAlmostEqual(by_id[5]["billed_unit_cost"], 0.75, places=2)

        stats = analytics.get_charge_stats(self.conn, car_id=1, months=12)
        self.assertEqual(stats["invalid_sessions_filtered"], 1)
        self.assertEqual(stats["summary"]["total_charge_count"], 4)
        self.assertEqual(stats["fast_vs_slow"]["fast_count"], 3)  # invalid fast session excluded
        self.assertEqual(stats["fast_vs_slow"]["slow_count"], 1)
        self.assertEqual(stats["summary"]["manual_locked_count"], 1)
        self.assertAlmostEqual(stats["summary"]["total_energy_added_kwh"], 67.0, places=2)
        self.assertAlmostEqual(stats["summary"]["total_energy_used_kwh"], 74.0, places=2)
        self.assertAlmostEqual(stats["summary"]["total_loss_kwh"], 7.0, places=2)
        self.assertAlmostEqual(stats["summary"]["weighted_efficiency_pct"], 90.5, places=1)
        self.assertAlmostEqual(stats["summary"]["loss_ratio_pct"], 9.5, places=1)
        self.assertAlmostEqual(stats["summary"]["avg_billed_unit_cost"], 0.739, places=3)
        self.assertAlmostEqual(stats["summary"]["avg_added_unit_cost"], 0.816, places=3)
        self.assertEqual(stats["month_range"]["count"], 1)

        soc = analytics.get_charge_soc_distribution(self.conn, car_id=1)
        self.assertEqual(soc["total_charges"], 4)
        self.assertEqual(soc["invalid_sessions_filtered"], 1)
        self.assertEqual(soc["full_charge_count"], 2)  # 96% and 100%
        self.assertAlmostEqual(soc["full_charge_ratio_pct"], 50.0, places=1)

        st = analytics.get_fast_charge_stations(self.conn, car_id=1)
        self.assertEqual(st["total_stations"], 2)
        st_map = {s["name"]: s for s in st["stations"]}
        s_a = st_map["示例一路充电站"]
        self.assertEqual(s_a["count"], 2)
        self.assertAlmostEqual(s_a["avg_efficiency_pct"], 90.9, places=1)  # 40/44 weighted, NOT 72.5 arithmetic
        self.assertAlmostEqual(s_a["total_energy_used_kwh"], 44.0, places=2)
        self.assertAlmostEqual(s_a["latitude"], 39.8900, places=4)
        self.assertAlmostEqual(s_a["longitude"], 116.3600, places=4)
        s_b = st_map["测试围栏站"]
        self.assertEqual(s_b["geofence_id"], 5)
        self.assertAlmostEqual(s_b["latitude"], 39.9100, places=4)
        self.assertEqual(st["summary"]["total_charges"], 4)
        self.assertAlmostEqual(st["summary"]["total_energy_added_kwh"], 67.0, places=2)
        self.assertAlmostEqual(st["summary"]["total_energy_used_kwh"], 74.0, places=2)
        self.assertAlmostEqual(st["summary"]["weighted_efficiency_pct"], 90.5, places=1)
        self.assertAlmostEqual(st["summary"]["total_cost"], 54.70, places=2)

    def test_charge_detail_recon_geofence_names_and_matched_count(self) -> None:
        self.conn.execute(
            "INSERT INTO addresses (id, display_name, name, latitude, longitude) VALUES "
            "(21, '示例市铁西区示例一路1号', '示例一路1号', 39.8972, 116.3452), "
            "(22, '示例市示例区示例二街2号', '示例二街2号', 39.8977, 116.3450)"
        )
        self.conn.execute(
            "INSERT INTO geofences (id, name, latitude, longitude, radius, cost_per_unit) VALUES "
            "(7, '示例家居充电站', 39.8976, 116.3458, 90, 0.89), "
            "(8, '未命中围栏', 41.9000, 123.5000, 100, 0.80)"
        )
        # DC fast charge (2V/0A -> has_ac_telemetry False), with loss & battery_heater_on
        self.conn.execute(
            "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, charge_energy_used, "
            "start_battery_level, end_battery_level, start_rated_range_km, end_rated_range_km, "
            "duration_min, outside_temp_avg, cost, cost_locked, address_id, geofence_id, car_id) VALUES "
            "(101, '2026-12-20 10:00:00', '2026-12-20 10:40:00', 17.14, 24.09, 72, 100, 290.0, 405.0, 40, -17.5, 19.27, 0, 21, 7, 1), "
            # AC slow charge (220V/16A -> has_ac_telemetry True)
            "(102, '2026-12-21 10:00:00', '2026-12-21 12:00:00', 6.4, 7.0, 50, 62, 200.0, 250.0, 120, 5.0, 3.64, 0, 22, 7, 1), "
            # Invalid session under geofence 7 -> must NOT count toward matched_charge_count
            "(103, '2026-12-22 10:00:00', '2026-12-22 10:01:00', 0.0, 0.0, 60, 60, 240.0, 240.0, 1, 0.0, 0.0, 0, 21, 7, 1)"
        )
        self.conn.execute(
            "INSERT INTO charges (charging_process_id, date, charger_power, charger_voltage, charger_actual_current, fast_charger_present, battery_heater_on, outside_temp) VALUES "
            "(101, '2026-12-20 10:05:00', 25, 2, 0, 1, 1, -17.5), "
            "(101, '2026-12-20 10:25:00', 20, 2, 0, 1, 1, -17.0), "
            "(102, '2026-12-21 10:30:00', 3.5, 220, 16, 0, 0, 5.0)"
        )
        self.conn.commit()

        # 1) Stations merge 2 addresses under 1 geofence name
        st = analytics.get_fast_charge_stations(self.conn, car_id=1)
        self.assertEqual(st["total_stations"], 1)
        s0 = st["stations"][0]
        self.assertEqual(s0["name"], "示例家居充电站")
        self.assertEqual(s0["geofence_name"], "示例家居充电站")
        self.assertEqual(sorted(s0["address_names"]), sorted(["示例一路1号", "示例二街2号"]))

        # 2) list_charges exposes loss and raw address name
        lc = analytics.list_charges(self.conn, car_id=1, hide_invalid=True)
        by_id = {x["id"]: x for x in lc["items"]}
        self.assertEqual(by_id[101]["geofence_name"], "示例家居充电站")
        self.assertEqual(by_id[101]["address_name"], "示例一路1号")
        self.assertAlmostEqual(by_id[101]["energy_loss_kwh"], 6.95, places=2)
        self.assertAlmostEqual(by_id[101]["energy_loss_cost_cny"], 5.56, places=2)

        # 3) get_charge_detail DC vs AC telemetry + 3-way reconciliation
        d101 = analytics.get_charge_detail(self.conn, charge_id=101)
        assert d101 is not None
        c101 = d101["charge"]
        self.assertEqual(c101["geofence_name"], "示例家居充电站")
        self.assertEqual(c101["charge_type"], "直流快充")
        self.assertFalse(c101["has_ac_telemetry"])
        self.assertAlmostEqual(c101["energy_loss_kwh"], 6.95, places=2)
        self.assertAlmostEqual(c101["efficiency_pct"], 71.1, places=1)
        self.assertAlmostEqual(c101["loss_ratio_pct"], 28.9, places=1)
        self.assertAlmostEqual(c101["billed_unit_cost"], 0.80, places=2)
        self.assertAlmostEqual(c101["added_unit_cost"], 1.124, places=3)
        self.assertAlmostEqual(c101["added_cost_cny"], 13.71, places=2)
        self.assertAlmostEqual(c101["energy_loss_cost_cny"], 5.56, places=2)
        self.assertTrue(c101["battery_heater_active"])
        self.assertIsNone(c101["inside_temp_avg"])

        d102 = analytics.get_charge_detail(self.conn, charge_id=102)
        assert d102 is not None
        self.assertTrue(d102["charge"]["has_ac_telemetry"])
        self.assertEqual(d102["charge"]["charge_type"], "交流慢充")
        self.assertFalse(d102["charge"]["battery_heater_active"])

        # 4) GET /api/geofences returns matched_charge_count (excluding invalid session 103)
        if HAS_FASTAPI:
            cfg = AppConfig(
                db_path=str(self.db_path),
                auth_username="admin",
                auth_password="password123",
                collector_default_enabled=False,
            )
            app = create_app(cfg)
            with TestClient(app) as client:
                self.assertEqual(
                    client.post("/api/auth/login", json={"username": "admin", "password": "password123"}).status_code,
                    200,
                )
                r_gf = client.get("/api/geofences")
                self.assertEqual(r_gf.status_code, 200)
                gf_map = {g["id"]: g for g in r_gf.json()["items"]}
                self.assertEqual(gf_map[7]["matched_charge_count"], 2)
                self.assertEqual(gf_map[8]["matched_charge_count"], 0)

    def test_timeline_uses_charges_anchor_no_ghost_soc_jump(self) -> None:
        from datetime import datetime, timezone
        # Before charging: drive ended at 07:44:21 UTC with 48% SOC / 188.92 km
        self.conn.execute(
            """
            INSERT INTO positions (id, date, battery_level, usable_battery_level, rated_battery_range_km, car_id)
            VALUES (5001, '2026-12-27 07:44:21', 48, 46, 188.92, 1),
                   (5002, '2026-12-27 09:37:41', 100, 100, 407.16, 1)
            """
        )
        # States: online -> charging -> online -> offline (no positions during 07:45~09:37)
        self.conn.execute(
            """
            INSERT INTO states (state, start_date, end_date, car_id)
            VALUES ('online', '2026-12-27 07:44:21', '2026-12-27 07:45:54', 1),
                   ('charging', '2026-12-27 07:45:54', '2026-12-27 09:02:10', 1),
                   ('online', '2026-12-27 09:02:10', '2026-12-27 09:12:22', 1),
                   ('offline', '2026-12-27 09:12:22', '2026-12-27 09:37:26', 1)
            """
        )
        self.conn.execute(
            """
            INSERT INTO charging_processes (
                id, start_date, end_date, charge_energy_added, charge_energy_used,
                start_battery_level, end_battery_level, start_rated_range_km, end_rated_range_km,
                duration_min, car_id
            ) VALUES (
                218, '2026-12-27 07:45:54', '2026-12-27 09:02:10', 30.12, 36.51,
                48, 100, 188.92, 406.78, 76, 1
            )
            """
        )
        self.conn.execute(
            """
            INSERT INTO charges (
                date, battery_level, usable_battery_level, rated_battery_range_km,
                charge_energy_added, charging_process_id
            ) VALUES (
                '2026-12-27 07:45:54', 48, 46, 188.92, 0.0, 218
            ), (
                '2026-12-27 09:02:10', 100, 100, 406.78, 30.12, 218
            )
            """
        )
        self.conn.commit()

        tl = analytics.get_state_timeline(
            self.conn,
            hours=6,
            car_id=1,
            now_utc=datetime(2026, 12, 27, 9, 40, 0, tzinfo=timezone.utc),
        )
        by_cat_segs = [iv for iv in tl["intervals"] if iv["start"] >= "2026-12-27T07:45:00Z"]
        chg_seg = next(iv for iv in by_cat_segs if iv["category"] == "charging")
        onl_seg = next(iv for iv in by_cat_segs if iv["category"] == "online")
        off_seg = next(iv for iv in by_cat_segs if iv["category"] == "offline")

        self.assertEqual((chg_seg["start_battery_level"], chg_seg["end_battery_level"], chg_seg["battery_delta"]), (48, 100, 52))
        self.assertAlmostEqual(chg_seg["range_delta"], 217.86, places=2)
        self.assertEqual((onl_seg["start_battery_level"], onl_seg["end_battery_level"], onl_seg["battery_delta"]), (100, 100, 0))
        self.assertEqual((off_seg["start_battery_level"], off_seg["end_battery_level"], off_seg["battery_delta"]), (100, 100, 0))

    def test_preheat_prep_wake_exempt_from_severe_and_no_deduction(self) -> None:
        from datetime import datetime, timezone
        self.conn.execute(
            """
            INSERT INTO states (state, start_date, end_date, car_id)
            VALUES ('offline', '2026-12-26 11:50:14', '2026-12-27 07:27:16', 1),
                   ('online', '2026-12-27 07:27:16', '2026-12-27 07:33:24', 1)
            """
        )
        self.conn.execute(
            """
            INSERT INTO wake_audit_events (
                car_id, event_type, start_time, end_time, duration_min,
                start_battery_level, end_battery_level,
                start_usable_battery_level, end_usable_battery_level,
                block_reasons, is_suspected_external, summary
            ) VALUES (
                1, 'external_wake', '2026-12-27 07:27:16', '2026-12-27 07:33:24', 6.13,
                50, 49, 48, 48,
                '["is_climate_on", "is_preconditioning"]', 1,
                '休眠/静默期轻检发现车辆异常上线（结束原因: started_driving）'
            )
            """
        )
        self.conn.commit()
        now = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)

        tl = analytics.get_state_timeline(self.conn, hours=24, car_id=1, now_utc=now)
        self.assertEqual(tl["summary"]["external_wake_count"], 0)
        self.assertEqual(tl["summary"]["preheat_prep_count"], 1)
        prep_iv = next(iv for iv in tl["intervals"] if iv["category"] == "preheat_prep")
        self.assertFalse(prep_iv["is_suspected_external"])
        self.assertTrue(prep_iv["is_preheat_prep"])

        # Same-day window regression: space-separated wake_audit_events timestamps must match
        tl_same_day = analytics.get_state_timeline(self.conn, hours=6, car_id=1, now_utc=now)
        self.assertEqual(tl_same_day["summary"]["preheat_prep_count"], 1)
        self.assertEqual(tl_same_day["summary"]["external_wake_count"], 0)

        diag = analytics.get_drain_diagnostics(self.conn, days=7, car_id=1, now_utc=now)
        self.assertEqual(diag["score"], 100)
        self.assertEqual(diag["metrics"]["severe_external_wake_count"], 0)
        self.assertEqual(diag["metrics"]["preheat_prep_wake_count"], 1)

    def test_recalculate_geofence_costs_backfills_missing_pos_and_uses_energy_used(self) -> None:
        self.conn.execute(
            """
            INSERT INTO geofences (id, name, latitude, longitude, radius, cost_per_unit, session_fee, billing_type, tariff_mode)
            VALUES (2, '示例广场充电站', 39.910283, 116.410014, 120.0, 0.84, 0.0, 'per_kwh', 'flat')
            """
        )
        # Nearby streaming position 1.5 min before charge start (within 120m of geofence)
        self.conn.execute(
            """
            INSERT INTO positions (id, date, latitude, longitude, battery_level, car_id)
            VALUES (9001, '2026-12-27 07:44:18', 39.911126, 116.410464, 48, 1)
            """
        )
        # Charge with missing position_id/address_id/geofence_id
        self.conn.execute(
            """
            INSERT INTO charging_processes (
                id, start_date, end_date, position_id, address_id, geofence_id,
                charge_energy_added, charge_energy_used, cost, cost_locked, car_id
            ) VALUES (
                218, '2026-12-27 07:45:54', '2026-12-27 09:02:10', NULL, NULL, NULL,
                30.12, 36.50, 24.10, 0, 1
            )
            """
        )
        # Distant charge with no geofence match -> default rate 0.80 * charge_energy_used (20.0) = 16.0
        self.conn.execute(
            """
            INSERT INTO charging_processes (
                id, start_date, end_date, position_id, address_id, geofence_id,
                charge_energy_added, charge_energy_used, cost, cost_locked, car_id
            ) VALUES (
                219, '2026-12-28 01:00:00', '2026-12-28 02:00:00', NULL, NULL, NULL,
                15.0, 20.0, 12.0, 0, 1
            )
            """
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('default_electricity_rate', '0.80')"
        )
        self.conn.commit()

        res = analytics.recalculate_geofence_costs(self.db_path, car_id=1)
        self.assertGreaterEqual(res["positions_backfilled"], 1)

        r218 = self.conn.execute("SELECT geofence_id, position_id, cost FROM charging_processes WHERE id=218").fetchone()
        self.assertEqual(r218["geofence_id"], 2)
        self.assertEqual(r218["position_id"], 9001)
        self.assertAlmostEqual(r218["cost"], round(36.50 * 0.84, 4), places=2)

        r219 = self.conn.execute("SELECT geofence_id, cost FROM charging_processes WHERE id=219").fetchone()
        self.assertIsNone(r219["geofence_id"])
        self.assertAlmostEqual(r219["cost"], round(20.0 * 0.80, 4), places=2)

    def test_collector_finish_charge_bills_by_energy_used(self) -> None:
        import asyncio
        from backend.collector import TeslaCollector
        cfg = AppConfig(
            db_path=str(self.db_path),
            auth_username="admin",
            auth_password="password123",
            collector_default_enabled=False,
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('default_electricity_rate', '0.80')"
        )
        # Seed a charging_process and charges samples yielding ~36 kWh used vs 30.12 kWh added
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, start_date, car_id, start_battery_level)
            VALUES (300, '2026-12-27 07:45:54', 1, 48)
            """
        )
        self.conn.execute(
            """
            INSERT INTO charges (date, charger_voltage, charger_actual_current, charger_power, fast_charger_present, charging_process_id, charge_energy_added)
            VALUES ('2026-12-27 07:45:54', 2, 0, 36, 1, 300, 0.0),
                   ('2026-12-27 08:45:54', 2, 0, 36, 1, 300, 30.12)
            """
        )
        self.conn.commit()

        async def _run() -> float:
            collector = TeslaCollector(cfg)
            collector._conn = self.conn
            collector._car_id = 1
            collector._active_charge = {
                "id": 300,
                "start_date": "2026-12-27 07:45:54",
                "lat": None,
                "lng": None,
                "position_id": None,
                "geofence": None,
                "energy_added": 30.12,
                "fast_charger": True,
                "outside_temps": [-3.0],
                "end_battery_level": 100,
                "end_ideal_range_km": 406.78,
                "end_rated_range_km": 406.78,
            }
            return await collector._finish_charge(end_date_override="2026-12-27 08:45:54")

        cost = asyncio.run(_run())
        row = self.conn.execute("SELECT charge_energy_added, charge_energy_used, cost FROM charging_processes WHERE id=300").fetchone()
        self.assertGreater(float(row["charge_energy_used"]), float(row["charge_energy_added"]))
        self.assertAlmostEqual(cost, round(float(row["charge_energy_used"]) * 0.80, 4), places=2)

    def test_overview_falls_back_to_latest_valid_gps(self) -> None:
        self.conn.execute(
            """
            INSERT INTO positions (id, date, latitude, longitude, battery_level, car_id)
            VALUES (8001, '2026-12-27 09:58:32', 39.92299, 116.40272, 99, 1),
                   (8002, '2026-12-27 09:58:33', NULL, NULL, 99, 1)
            """
        )
        self.conn.commit()
        ov = analytics.get_overview(self.conn, car_id=1)
        st = ov["latest_status"]
        self.assertAlmostEqual(st["latitude"], 39.92299, places=4)
        self.assertAlmostEqual(st["longitude"], 116.40272, places=4)

    def test_list_drives_and_timeline_fallback_start_addr_and_snowflake(self) -> None:
        self.conn.execute(
            """
            INSERT INTO addresses (id, name, display_name, city, latitude, longitude)
            VALUES (501, '示例路', '示例路, 示例街道, 示例北区, 示例市, 示例省, 100005, 中国', '示例市', 39.92352, 116.40311)
            """
        )
        self.conn.execute(
            """
            INSERT INTO drives (id, start_date, end_date, start_address_id, end_address_id, distance, duration_min, outside_temp_avg, car_id)
            VALUES (701, '2026-12-27 07:33:24', '2026-12-27 07:44:21', NULL, NULL, 2.0, 11, -3.0, 1)
            """
        )
        self.conn.execute(
            """
            INSERT INTO positions (id, date, drive_id, latitude, longitude, is_climate_on, battery_heater_on, car_id)
            VALUES (8101, '2026-12-27 07:33:25', 701, 39.923525, 116.403116, 1, 0, 1)
            """
        )
        self.conn.commit()
        res = analytics.list_drives(self.conn, car_id=1)
        d = next(it for it in res["items"] if it["id"] == 701)
        self.assertEqual(d["start_address_short"], "示例路")
        # Cabin AC alone must NOT show cold-lock snowflake badge
        self.assertFalse(d["show_snowflake"])
        self.assertFalse(d["has_cold_lock"])
        self.assertTrue(d["has_climate"])
        self.assertFalse(d["has_battery_heating"])
        self.assertIn("空调", d["hvac_reason"])

        tl = analytics.get_unified_timeline(self.conn, limit=50, car_id=1)
        tl_d = next(it for it in tl["items"] if it["type"] == "drive" and it["ref_id"] == 701)
        self.assertIn("示例路", tl_d["label"])

    def test_charge_cycles_skips_pseudo_and_no_charge_energy_confusion(self) -> None:
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, start_battery_level, end_battery_level, start_rated_range_km, end_rated_range_km, car_id)
            VALUES (601, '2026-12-20 01:00:00', '2026-12-20 02:00:00', 25.0, 40, 100, 160.0, 410.0, 1),
                   (602, '2026-12-21 01:00:00', '2026-12-21 01:30:00', 10.0, 50, 70, 200.0, 280.0, 1),
                   (603, '2026-12-21 01:31:00', '2026-12-21 02:00:00', 18.98, 70, 100, 280.0, 410.0, 1)
            """
        )
        self.conn.execute(
            """
            INSERT INTO drives (id, start_date, end_date, distance, duration_min, outside_temp_avg, start_rated_range_km, end_rated_range_km, car_id)
            VALUES (751, '2026-12-20 05:00:00', '2026-12-20 06:00:00', 120.0, 60, -5.0, 410.0, 200.0, 1)
            """
        )
        self.conn.commit()
        cyc = analytics.get_charge_cycles(self.conn, limit=20, car_id=1)
        self.assertEqual(cyc["skipped_pseudo_cycles"], 1)
        # No cycle should have distance_km == 0 and energy_used_kwh == 18.98
        for it in cyc["items"]:
            self.assertGreater(it["distance_km"], 0.1)
        real_c = next(it for it in cyc["items"] if it["start_charge_id"] == 601)
        self.assertEqual(real_c["total_duration_min"], 60)
        self.assertEqual(real_c["avg_outside_temp"], -5.0)

    def test_footprint_cleans_admin_districts_and_merges_duplicate_places(self) -> None:
        self.conn.execute(
            """
            INSERT INTO addresses (id, name, display_name, city, county, state, latitude, longitude)
            VALUES
              (910, '示范街道, 示例新区, 示例省, 100006, 中国', '示范街道, 示例新区, 示例省, 100006, 中国', '示例新区', NULL, '示例省', 41.92, 123.51),
              (911, '示范街道, 示例新区, 示例省, 100006, 中国', '示范街道, 示例新区, 示例省, 100006, 中国', '示例新区', NULL, '示例省', 41.92, 123.51),
              (912, '示例服务区', '示例服务区, 示例自治县, 示例二市, 示例省, 中国', '示例二市', NULL, '示例省', 41.30, 124.08),
              (913, '示例小区', '示例小区, 示例市, 示例省, 中国', '示例市', NULL, '示例省', 41.80, 123.43)
            """
        )
        self.conn.execute(
            """
            INSERT INTO drives (id, start_date, end_date, end_address_id, distance, car_id)
            VALUES
              (801, '2026-12-10 01:00:00', '2026-12-10 01:20:00', 910, 5.0, 1),
              (802, '2026-12-11 01:00:00', '2026-12-11 01:20:00', 911, 6.0, 1),
              (803, '2026-12-12 01:00:00', '2026-12-12 01:20:00', 912, 8.0, 1),
              (804, '2026-12-13 01:00:00', '2026-12-13 01:20:00', 913, 3.0, 1)
            """
        )
        self.conn.commit()
        fp = analytics.get_footprint_places(self.conn, car_id=1, limit=20)
        dist_names = [d["name"] for d in fp["district_summary"]["districts"]]
        self.assertIn("示例新区", dist_names)
        self.assertIn("示例自治县", dist_names)
        self.assertNotIn("示例服务区", dist_names)
        self.assertNotIn("示例小区", dist_names)
        hushitai = [p for p in fp["top_places"] if "示范街道" in (p.get("address_short") or "")]
        self.assertEqual(len(hushitai), 1)
        self.assertEqual(hushitai[0]["visit_count"], 2)

    def test_summary_report_returns_highlight_drive_ids(self) -> None:
        self.conn.execute(
            """
            INSERT INTO drives (id, start_date, end_date, distance, duration_min, outside_temp_avg, speed_max, car_id)
            VALUES (951, '2026-06-01 01:00:00', '2026-06-01 02:30:00', 120.5, 90, 22.0, 118, 1),
                   (952, '2026-01-15 01:00:00', '2026-01-15 01:20:00', 15.0, 20, -21.5, 80, 1),
                   (953, '2026-08-10 01:00:00', '2026-08-10 01:40:00', 60.0, 40, 28.0, 132, 1)
            """
        )
        self.conn.commit()
        rep = analytics.get_summary_report(self.conn, car_id=1, year=2026)
        self.assertEqual(rep["longest_drive"]["drive_id"], 951)
        self.assertEqual(rep["coldest_drive"]["drive_id"], 952)
        self.assertEqual(rep["max_speed_drive"]["drive_id"], 953)

    def test_list_drives_returns_summary_and_normalized_route_points(self) -> None:
        self.conn.execute(
            """
            INSERT INTO drives (id, start_date, end_date, distance, duration_min, start_rated_range_km, end_rated_range_km, car_id)
            VALUES (960, '2026-12-26 01:00:00', '2026-12-26 01:30:00', 12.0, 30, 300.0, 285.0, 1),
                   (961, '2026-12-26 02:00:00', '2026-12-26 02:10:00', 3.0, 10, 285.0, 280.0, 1)
            """
        )
        pts = [
            (960, f"2026-12-26 01:{i:02d}:00", 41.80 + i * 0.002, 123.40 + i * 0.003)
            for i in range(30)
        ]
        self.conn.executemany(
            "INSERT INTO positions (drive_id, date, latitude, longitude, car_id) VALUES (?, ?, ?, ?, 1)",
            pts,
        )
        # Drive 961 has only 1 point -> should yield empty route_points
        self.conn.execute(
            "INSERT INTO positions (drive_id, date, latitude, longitude, car_id) VALUES (961, '2026-12-26 02:00:00', 41.85, 123.45, 1)"
        )
        self.conn.commit()
        res = analytics.list_drives(self.conn, car_id=1, page=1, page_size=25, start_date="2026-12-26", end_date="2026-12-26")
        self.assertIn("summary", res)
        self.assertEqual(res["summary"]["total_drives"], 2)
        self.assertAlmostEqual(res["summary"]["total_distance_km"], 15.0, places=2)
        self.assertGreater(res["summary"]["total_energy_kwh"], 0.0)
        self.assertIsNotNone(res["summary"]["avg_consumption_kwh_per_100km"])
        self.assertIsNotNone(res["summary"]["avg_efficiency_pct"])

        d960 = next(it for it in res["items"] if it["id"] == 960)
        d961 = next(it for it in res["items"] if it["id"] == 961)
        rp = d960["route_points"]
        self.assertEqual(len(rp), 20)
        for x, y in rp:
            self.assertGreaterEqual(x, 0.0)
            self.assertLessEqual(x, 100.0)
            self.assertGreaterEqual(y, 0.0)
            self.assertLessEqual(y, 100.0)
        self.assertEqual(d961["route_points"], [])

    def test_summary_report_top_place_coords_fallback(self) -> None:
        self.conn.execute(
            """
            INSERT INTO addresses (id, name, display_name, latitude, longitude)
            VALUES (970, '示例北站', '示例北站, 示例区, 示例市, 示例省, 中国', NULL, NULL)
            """
        )
        self.conn.execute(
            """
            INSERT INTO drives (id, start_date, end_date, end_address_id, distance, car_id)
            VALUES (971, '2026-09-01 01:00:00', '2026-09-01 01:20:00', 970, 5.0, 1),
                   (972, '2026-09-02 01:00:00', '2026-09-02 01:20:00', 970, 6.0, 1),
                   (973, '2026-09-03 01:00:00', '2026-09-03 01:20:00', 970, 7.0, 1),
                   (974, '2026-09-04 01:00:00', '2026-09-04 01:20:00', 970, 8.0, 1)
            """
        )
        self.conn.execute(
            """
            INSERT INTO positions (drive_id, date, latitude, longitude, car_id)
            VALUES (974, '2026-09-04 01:20:00', 39.9172, 116.4345, 1)
            """
        )
        self.conn.commit()
        rep = analytics.get_summary_report(self.conn, car_id=1, year=2026, month=9)
        tp = rep.get("top_place")
        self.assertIsNotNone(tp)
        self.assertEqual(tp["visit_count"], 4)
        self.assertAlmostEqual(tp["latitude"], 39.9172, places=4)
        self.assertAlmostEqual(tp["longitude"], 116.4345, places=4)
        self.assertIn("示例区", tp["full_address"])
        self.assertIsNotNone(tp["last_visit_date"])
        self.assertEqual(rep["most_visited_place"], tp)

    def test_charge_cycles_returns_summary(self) -> None:
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, start_battery_level, end_battery_level, start_rated_range_km, end_rated_range_km, car_id)
            VALUES
              (980, '2026-10-01 00:00:00', '2026-10-01 01:00:00', 30.0, 20, 90, 80.0, 380.0, 1),
              (981, '2026-10-05 00:00:00', '2026-10-05 01:00:00', 25.0, 30, 85, 120.0, 360.0, 1),
              (982, '2026-10-12 00:00:00', '2026-10-12 01:00:00', 35.0, 15, 95, 60.0, 400.0, 1)
            """
        )
        self.conn.execute(
            """
            INSERT INTO drives (id, start_date, end_date, distance, duration_min, start_rated_range_km, end_rated_range_km, car_id)
            VALUES
              (985, '2026-10-02 01:00:00', '2026-10-02 02:00:00', 180.0, 60, 380.0, 120.0, 1),
              (986, '2026-10-08 01:00:00', '2026-10-08 02:00:00', 250.0, 90, 360.0, 60.0, 1)
            """
        )
        self.conn.commit()
        cyc = analytics.get_charge_cycles(self.conn, limit=1, car_id=1)
        s = cyc.get("summary")
        self.assertIsNotNone(s)
        self.assertEqual(s["total_cycles"], 2)
        self.assertAlmostEqual(s["max_distance_km"], 250.0, places=1)
        self.assertEqual(s["max_distance_period"], "2026-10")
        self.assertAlmostEqual(s["avg_distance_km"], 215.0, places=1)
        self.assertIsNotNone(s["weighted_efficiency_pct"])


if __name__ == "__main__":
    unittest.main()
