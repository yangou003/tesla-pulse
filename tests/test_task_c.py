from __future__ import annotations

import ast
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend import analytics
from backend.config import HAS_CRYPTOGRAPHY, AppConfig
from backend.database import init_db, rebuild_aggregates, set_setting

try:
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient

    HAS_FASTAPI_TESTCLIENT = True
except ImportError:
    HAS_FASTAPI_TESTCLIENT = False


def _seed_representative_db(db_path: Path) -> None:
    """Populate a temporary SQLite DB with realistic Model Y SR LFP data."""
    conn = init_db(db_path)
    try:
        # Car & settings (LFP, Stage 1 collector disabled)
        conn.execute(
            """
            INSERT INTO car_settings (
                id, suspend_min, suspend_after_idle_min, req_not_unlocked,
                free_supercharging, use_streaming_api, enabled, lfp_battery
            ) VALUES (1, 21, 15, 0, 0, 1, 0, 1)
            """
        )
        conn.execute(
            """
            INSERT INTO cars (
                id, eid, vid, model, efficiency, vin, name, trim_badging,
                settings_id, exterior_color, wheel_type, display_priority, marketing_name
            ) VALUES (
                1, 1001, 2001, 'Y', 0.153, 'TESTVIN0000000003', 'Model Y', '50',
                1, 'MidnightSilver', 'Gemini19', 1, 'Model Y SR'
            )
            """
        )

        # Addresses (Example cities)
        addresses = [
            (1, "示例省示例市新区示例路1号", 41.7350, 123.4550, "家-示例", "示例市", "新区", "示例省", "中国"),
            (2, "示例省示例市示范区示例大街288号", 41.7920, 123.4310, "商场超充", "示例市", "示范区", "示例省", "中国"),
            (3, "示例省示例市示例区示例大道262号", 41.8050, 123.4380, "公司-示例", "示例市", "示例区", "示例省", "中国"),
            (4, "示例省大连市沙河口区星海广场", 38.8820, 121.5890, "大连星海广场", "大连市", "沙河口区", "示例省", "中国"),
        ]
        conn.executemany(
            """
            INSERT INTO addresses (id, display_name, latitude, longitude, name, city, county, state, country)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            addresses,
        )

        # Geofences: 1 = Home (TOU), 2 = Supercharger (Flat + session fee)
        tou_cfg = json.dumps(
            {
                "default_rate": 0.52,
                "periods": [
                    {"start": "22:00", "end": "06:00", "rate": 0.35},
                    {"start": "06:00", "end": "22:00", "rate": 0.80},
                ],
            }
        )
        conn.execute(
            """
            INSERT INTO geofences (
                id, name, latitude, longitude, radius, cost_per_unit, session_fee,
                billing_type, tariff_mode, tou_config_json
            ) VALUES
                (1, '家充地库', 41.7350, 123.4550, 150, 0.52, 0.0, 'per_kwh', 'tou', ?),
                (2, '商场超充站', 41.7920, 123.4310, 150, 1.45, 2.0, 'per_kwh', 'flat', NULL)
            """,
            (tou_cfg,),
        )

        # Positions for drive 1 (50 points to verify downsampling) + boundary positions for other drives
        pos_rows: list[tuple] = []
        pid = 1
        for i in range(50):
            lat = 41.7350 + (41.8050 - 41.7350) * (i / 49.0)
            lng = 123.4550 + (123.4380 - 123.4550) * (i / 49.0)
            sec = i * 30
            mm, ss = divmod(sec, 60)
            ts = f"2026-12-10 00:{mm:02d}:{ss:02d}"
            pos_rows.append(
                (
                    pid, ts, lat, lng, 45 + (i % 25), 18 if i % 5 else -8, 12000.0 + i * 0.25,
                    300.0 - i * 0.35, 80 - (i // 10), -15.0, 50 + (i % 10), 1, 1, 21.0,
                    1, 1, 300.0 - i * 0.35, 2.85, 2.86, 2.84, 2.85,
                )
            )
            pid += 1

        # Drive 2 start/end (id 51, 52) -> after 12h parked drain (online)
        pos_rows.append(
            (51, "2026-12-10 12:30:00", 41.8050, 123.4380, 0, 0, 12012.5, 270.0, 72, -5.0, 55, 0, 0, 18.0, 1, 2, 270.0, 2.82, 2.83, 2.81, 2.82)
        )
        pos_rows.append(
            (52, "2026-12-10 13:00:00", 41.7350, 123.4550, 0, 0, 12032.5, 245.0, 66, -5.0, 50, 0, 0, 20.0, 1, 2, 245.0, 2.82, 2.83, 2.81, 2.82)
        )
        # Parked point during gap 2->3 with climate preheat on right as sleep ended (id 53)
        pos_rows.append(
            (53, "2026-12-11 02:50:00", 41.7350, 123.4550, 0, 5, 12032.5, 240.0, 64, -12.0, 50, 1, 1, 16.0, 1, None, 240.0, 2.80, 2.80, 2.80, 2.80)
        )
        # Drive 3 start/end (id 54, 55) - mild 5C
        pos_rows.append(
            (54, "2026-12-11 03:00:00", 41.7350, 123.4550, 0, 0, 12032.5, 232.0, 62, 5.0, 50, 0, 0, 20.0, 1, 3, 232.0, 2.85, 2.85, 2.85, 2.85)
        )
        pos_rows.append(
            (55, "2026-12-11 03:40:00", 41.7920, 123.4310, 0, 0, 12062.5, 198.0, 54, 5.0, 52, 0, 0, 21.0, 1, 3, 198.0, 2.85, 2.85, 2.85, 2.85)
        )
        # Charge position at Home (id 56) & Supercharger (id 57)
        pos_rows.append(
            (56, "2026-12-11 13:00:00", 41.7350, 123.4550, 0, 0, 12062.5, 198.0, 54, -8.0, 50, 0, 0, 10.0, 1, None, 198.0, 2.85, 2.85, 2.85, 2.85)
        )
        pos_rows.append(
            (57, "2026-12-15 04:00:00", 41.7920, 123.4310, 0, 0, 12200.0, 180.0, 45, 22.0, 52, 0, 0, 22.0, 1, None, 180.0, 2.90, 2.90, 2.90, 2.90)
        )
        # Latest position (id 58)
        pos_rows.append(
            (58, "2026-12-24 10:00:00", 41.7350, 123.4550, 0, 0, 12500.5, 340.2, 82, -11.5, 50, 0, 0, 5.0, 1, None, 340.2, 2.75, 2.76, 2.74, 2.75)
        )

        conn.executemany(
            """
            INSERT INTO positions (
                id, date, latitude, longitude, speed, power, odometer,
                ideal_battery_range_km, battery_level, outside_temp, elevation,
                is_climate_on, battery_heater_on, inside_temp, car_id, drive_id,
                rated_battery_range_km, tpms_pressure_fl, tpms_pressure_fr,
                tpms_pressure_rl, tpms_pressure_rr
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            pos_rows,
        )

        # Drives across all 6 temperature buckets
        # Format: (id, start, end, out_t, in_t, spd_max, p_max, p_min, dist, dur, s_km, e_km, s_rated, e_rated, s_addr, e_addr, s_pos, e_pos)
        drives = [
            (1, "2026-12-10 00:00:00", "2026-12-10 00:25:00", -15.0, 21.0, 72, 120, -45, 12.5, 25, 12000.0, 12012.5, 300.0, 279.0, 1, 3, 1, 50),
            (2, "2026-12-10 12:30:00", "2026-12-10 13:00:00", -5.0, 20.0, 80, 110, -40, 20.0, 30, 12012.5, 12032.5, 270.0, 245.0, 3, 1, 51, 52),
            (3, "2026-12-11 03:00:00", "2026-12-11 03:40:00", 5.0, 21.0, 88, 130, -50, 30.0, 40, 12032.5, 12062.5, 232.0, 198.0, 1, 2, 54, 55),
            (4, "2026-09-15 01:00:00", "2026-09-15 02:00:00", 15.0, 22.0, 110, 160, -55, 60.0, 60, 11500.0, 11560.0, 350.0, 290.0, 1, 3, None, None),
            (5, "2026-07-10 02:00:00", "2026-07-10 06:00:00", 25.0, 23.0, 125, 180, -60, 380.0, 240, 10800.0, 11180.0, 420.0, 45.0, 1, 4, None, None),
            (6, "2026-07-20 06:00:00", "2026-07-20 06:40:00", 33.0, 22.0, 95, 140, -45, 40.0, 40, 11200.0, 11240.0, 300.0, 255.0, 1, 3, None, None),
        ]
        conn.executemany(
            """
            INSERT INTO drives (
                id, start_date, end_date, outside_temp_avg, inside_temp_avg,
                speed_max, power_max, power_min, distance, duration_min,
                start_km, end_km, start_rated_range_km, end_rated_range_km,
                car_id, start_address_id, end_address_id, start_position_id, end_position_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            drives,
        )

        # Charging processes:
        # 1..4: warm LFP full-charge samples (>=95%) showing gentle degradation 435 -> 430 km
        # 5: extreme cold (-14C) LFP outlier (380 km at 100%) -> should be filtered as cold outlier!
        # 6: Home TOU cross-midnight charge: 2026-12-11 13:00 UTC (21:00 CST) -> 17:00 UTC (01:00 CST)
        #    1h in peak (21:00-22:00 @ 0.80) + 3h in valley (22:00-01:00 @ 0.35) => avg rate = (0.80 + 3*0.35)/4 = 0.4625
        #    40 kWh * 0.4625 = 18.50 CNY
        # 7: Supercharger flat charge: 30 kWh * 1.45 + 2.0 session fee = 45.50 CNY
        charging_procs = [
            (1, "2026-05-20 02:00:00", "2026-05-20 06:00:00", 30.0, 30.0, 150.0, 435.0, 35, 100, 240, 20.0, 1, 56, 1, None, 15.6),
            (2, "2026-07-05 02:00:00", "2026-07-05 06:00:00", 28.0, 28.0, 180.0, 433.0, 42, 100, 240, 26.0, 1, 56, 1, None, 14.56),
            (3, "2026-09-10 02:00:00", "2026-09-10 06:00:00", 32.0, 32.0, 140.0, 431.0, 33, 100, 240, 18.0, 1, 56, 1, None, 16.64),
            (4, "2026-10-15 02:00:00", "2026-10-15 06:00:00", 25.0, 25.0, 200.0, 430.0, 47, 100, 240, 12.0, 1, 56, 1, None, 13.0),
            (5, "2026-12-08 02:00:00", "2026-12-08 06:00:00", 25.0, 25.0, 160.0, 380.0, 42, 100, 240, -14.0, 1, 56, 1, None, 13.0),
            (6, "2026-12-11 13:00:00", "2026-12-11 17:00:00", 40.0, 40.0, 198.0, 390.0, 54, 92, 240, -8.0, 1, 56, 1, None, None),
            (7, "2026-12-15 04:00:00", "2026-12-15 04:30:00", 30.0, 30.0, 180.0, 360.0, 45, 88, 30, 2.0, 1, 57, 2, None, None),
        ]
        conn.executemany(
            """
            INSERT INTO charging_processes (
                id, start_date, end_date, charge_energy_added, charge_energy_used,
                start_rated_range_km, end_rated_range_km, start_battery_level, end_battery_level,
                duration_min, outside_temp_avg, car_id, position_id, address_id, geofence_id, cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            charging_procs,
        )

        # Charge curve samples: proc 6 (slow AC 7kW, 20 pts), proc 7 (fast DC 120kW, 15 pts)
        charge_samples: list[tuple] = []
        cid = 1
        for i in range(20):
            ts = f"2026-12-11 13:{i * 2:02d}:00"
            charge_samples.append((cid, ts, 0, 54 + i * 2, i * 2.0, 32, 1, 7, 220, 0, None, None, -8.0, 6, 198.0 + i * 9.0))
            cid += 1
        for i in range(15):
            ts = f"2026-12-15 04:{i * 2:02d}:00"
            charge_samples.append((cid, ts, 0, 45 + i * 3, i * 2.0, 300, 0, 120 - i * 3, 380, 1, "Tesla", "Supercharger", 2.0, 7, 180.0 + i * 12.0))
            cid += 1

        conn.executemany(
            """
            INSERT INTO charges (
                id, date, battery_heater_on, battery_level, charge_energy_added,
                charger_actual_current, charger_phases, charger_power, charger_voltage,
                fast_charger_present, fast_charger_brand, fast_charger_type,
                outside_temp, charging_process_id, rated_battery_range_km
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            charge_samples,
        )

        # States: gap 1->2 is mostly online; gap 3->6 is asleep; latest is asleep
        conn.executemany(
            "INSERT INTO states (id, state, start_date, end_date, car_id) VALUES (?, ?, ?, ?, 1)",
            [
                (1, "driving", "2026-12-10 00:00:00", "2026-12-10 00:25:00"),
                (2, "online", "2026-12-10 00:25:00", "2026-12-10 12:30:00"),
                (3, "asleep", "2026-12-10 13:00:00", "2026-12-11 02:50:00"),
                (4, "asleep", "2026-12-23 12:00:00", None),
            ],
        )

        # OTA Updates
        conn.executemany(
            "INSERT INTO updates (id, start_date, end_date, version, car_id) VALUES (?, ?, ?, ?, 1)",
            [
                (1, "2026-06-01 01:00:00", "2026-06-01 01:35:00", "2026.14.8"),
                (2, "2026-11-12 02:00:00", "2026-11-12 02:45:00", "2026.38.6"),
                (3, "2026-12-11 03:00:00", "2026-12-11 03:30:00", "2026.44.25"),
            ],
        )

        conn.commit()
        rebuild_aggregates(conn, car_id=1)
    finally:
        conn.close()


class TestAnalytics(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_tesla_pulse.db"
        _seed_representative_db(self.db_path)
        self.conn = init_db(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmpdir.cleanup()

    def test_overview(self) -> None:
        data = analytics.get_overview(self.conn, car_id=1, timezone="Asia/Shanghai", reference_date="2026-12-24")
        self.assertEqual(data["car"]["name"], "Model Y")
        self.assertEqual(data["car"]["marketing_name"], "Model Y SR")
        self.assertTrue(data["car"]["lfp_battery"])
        self.assertEqual(data["car"]["firmware_version"], "2026.44.25")
        self.assertEqual(data["latest_status"]["state"], "asleep")
        self.assertEqual(data["latest_status"]["battery_level"], 82)
        self.assertAlmostEqual(data["latest_status"]["odometer_km"], 12500.5, places=1)
        self.assertAlmostEqual(data["latest_status"]["tpms"]["fl"], 2.75, places=2)
        self.assertNotEqual(data["latest_status"]["latitude"], data["latest_status"]["gcj_latitude"])
        # Total distance = 12.5 + 20 + 30 + 60 + 380 + 40 = 542.5
        self.assertAlmostEqual(data["kpi"]["total"]["distance_km"], 542.5, places=1)
        self.assertEqual(data["kpi"]["total"]["drive_count"], 6)
        self.assertEqual(data["kpi"]["month"]["drive_count"], 3)
        self.assertGreater(data["kpi"]["total"]["savings_vs_ice"], 0)

    def test_drives_list_and_detail(self) -> None:
        res = analytics.list_drives(self.conn, car_id=1, page=1, page_size=2)
        self.assertEqual(res["total"], 6)
        self.assertEqual(len(res["items"]), 2)
        self.assertEqual(res["pages"], 3)

        filtered = analytics.list_drives(self.conn, car_id=1, keyword="大连", min_distance=100)
        self.assertEqual(filtered["total"], 1)
        self.assertAlmostEqual(filtered["items"][0]["distance_km"], 380.0, places=1)

        detail = analytics.get_drive_detail(self.conn, drive_id=1, max_points=10)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["summary"]["total_points"], 50)
        self.assertEqual(detail["summary"]["returned_points"], 10)
        # First & last points must be preserved
        self.assertEqual(detail["points"][0]["id"], 1)
        self.assertEqual(detail["points"][-1]["id"], 50)
        # Both WGS-84 and GCJ-02 coordinates present and distinct inside China
        pt0 = detail["points"][0]
        self.assertIn("gcj_latitude", pt0)
        self.assertNotAlmostEqual(pt0["latitude"], pt0["gcj_latitude"], places=4)
        self.assertGreater(detail["summary"]["climate_on_ratio_pct"], 0)

    def test_recalculate_geofence_costs_batched_and_tou(self) -> None:
        res = analytics.recalculate_geofence_costs(self.db_path, car_id=1, batch_size=2)
        self.assertEqual(res["batch_size"], 2)
        self.assertEqual(res["charges_processed"], 7)
        self.assertGreater(res["batches"], 1)

        # Verify charge 6 (Home TOU cross-midnight): 40 kWh * ((1*0.80 + 3*0.35)/4) = 18.50
        c6 = self.conn.execute("SELECT geofence_id, cost FROM charging_processes WHERE id = 6").fetchone()
        self.assertEqual(c6["geofence_id"], 1)
        self.assertAlmostEqual(c6["cost"], 18.50, places=2)

        # Verify charge 7 (Supercharger flat + session fee): 30 * 1.45 + 2.0 = 45.50
        c7 = self.conn.execute("SELECT geofence_id, cost FROM charging_processes WHERE id = 7").fetchone()
        self.assertEqual(c7["geofence_id"], 2)
        self.assertAlmostEqual(c7["cost"], 45.50, places=2)

        # Verify drive 1 start matched Home geofence
        d1 = self.conn.execute("SELECT start_geofence_id FROM drives WHERE id = 1").fetchone()
        self.assertEqual(d1["start_geofence_id"], 1)

    def test_charges_list_detail_and_stats(self) -> None:
        analytics.recalculate_geofence_costs(self.db_path, car_id=1, batch_size=50)

        fast = analytics.list_charges(self.conn, car_id=1, fast_only=True)
        self.assertEqual(fast["total"], 1)
        self.assertEqual(fast["items"][0]["id"], 7)
        self.assertTrue(fast["items"][0]["is_fast_charge"])

        slow = analytics.list_charges(self.conn, car_id=1, fast_only=False)
        self.assertEqual(slow["total"], 6)

        detail = analytics.get_charge_detail(self.conn, charge_id=7, max_points=5)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["summary"]["total_points"], 15)
        self.assertEqual(detail["summary"]["returned_points"], 5)
        self.assertEqual(detail["summary"]["max_power_kw"], 120.0)

        stats = analytics.get_charge_stats(self.conn, car_id=1, months=12)
        self.assertEqual(stats["fast_vs_slow"]["fast_count"], 1)
        self.assertEqual(stats["fast_vs_slow"]["slow_count"], 6)
        self.assertGreater(len(stats["by_geofence"]), 0)
        self.assertGreater(stats["ev_vs_ice"]["ice_cost"], stats["ev_vs_ice"]["ev_cost"])

    def test_battery_health_lfp_cold_filter(self) -> None:
        bh = analytics.get_battery_health(self.conn, car_id=1)
        self.assertTrue(bh["is_lfp"])
        self.assertEqual(bh["soc_threshold_used"], 95)
        self.assertEqual(bh["total_samples"], 5)
        self.assertEqual(bh["cold_outliers_count"], 1)
        self.assertEqual(bh["valid_samples_count"], 4)
        # Reference new range = 435.0; current = avg(433, 431, 430) = 431.33 -> degradation ~0.84% (NOT skewed by 380 km cold outlier!)
        self.assertAlmostEqual(bh["reference_new_range_km"], 435.0, places=1)
        self.assertAlmostEqual(bh["current_estimated_range_km"], 431.33, places=1)
        self.assertLess(bh["degradation_pct"], 2.0)

    def test_temperature_efficiency_shenyang_buckets(self) -> None:
        te = analytics.get_temperature_efficiency(self.conn, car_id=1)
        self.assertEqual(te["total_drives_analyzed"], 6)
        bucket_map = {b["bucket"]: b for b in te["buckets"]}
        self.assertEqual(set(bucket_map.keys()), {"<-10°C", "-10~0°C", "0~10°C", "10~20°C", "20~30°C", ">30°C"})
        # <-10°C drive: dist=12.5, range_used=21 -> Wh/km = 21*153/12.5 = 257.0, achievement = 59.5%, temp_diff = 36.0
        cold = bucket_map["<-10°C"]
        warm = bucket_map["20~30°C"]
        self.assertEqual(cold["drive_count"], 1)
        self.assertAlmostEqual(cold["avg_temp_diff_c"], 36.0, places=1)
        self.assertGreater(cold["avg_wh_per_km"], warm["avg_wh_per_km"])
        self.assertLess(cold["range_achievement_pct"], warm["range_achievement_pct"])

    def test_footprint_heatmap_and_places(self) -> None:
        hm = analytics.get_footprint_heatmap(self.conn, max_cells=100)
        self.assertGreater(hm["total_cells"], 0)
        self.assertIn("gcj_latitude", hm["cells"][0])
        self.assertGreater(hm["cells"][0]["weight"], 0)

        places = analytics.get_footprint_places(self.conn, car_id=1, limit=10)
        self.assertGreater(len(places["top_places"]), 0)
        self.assertEqual(places["top_places"][0]["name"], "公司-示例")
        self.assertEqual(places["top_places"][0]["visit_count"], 3)
        self.assertEqual(places["total_cities"], 2)

    def test_parked_drain_categories(self) -> None:
        drain = analytics.get_parked_drain(self.conn, car_id=1, limit=20)
        self.assertGreaterEqual(drain["summary"]["total_events"], 2)
        cats = {e["category"] for e in drain["events"]}
        # Gap 1->2 was online (sentry), Gap 2->3 had climate preheat on
        self.assertIn("online", cats)
        self.assertIn("climate", cats)

    def test_summary_report_and_updates(self) -> None:
        rep = analytics.get_summary_report(self.conn, car_id=1, year=2026)
        self.assertEqual(rep["period"], "2026")
        self.assertAlmostEqual(rep["total_distance_km"], 542.5, places=1)
        self.assertEqual(rep["longest_drive"]["drive_id"], 5)
        self.assertEqual(rep["coldest_drive"]["drive_id"], 1)
        self.assertEqual(rep["coldest_drive"]["outside_temp_avg"], -15.0)
        self.assertEqual(rep["max_speed_drive"]["speed_max"], 125)
        self.assertEqual(rep["most_visited_place"]["name"], "公司-示例")
        self.assertIsNotNone(rep["sleep_ratio_pct"])

        upd = analytics.get_updates_timeline(self.conn, car_id=1)
        self.assertEqual(upd["total_updates"], 3)
        self.assertEqual(upd["current_version"], "2026.44.25")
        self.assertEqual(upd["items"][0]["duration_min"], 30)


class TestMainStaticChecks(unittest.TestCase):
    def test_main_syntax_and_backup_constraint(self) -> None:
        main_file = Path(__file__).resolve().parent.parent / "backend" / "main.py"
        src = main_file.read_text(encoding="utf-8")
        # Must parse cleanly as valid Python AST
        ast.parse(src, filename=str(main_file))
        # Must use online_backup and NEVER shutil.copy
        self.assertIn("online_backup", src)
        self.assertNotIn("shutil.copy", src)
        self.assertNotIn("shutil.copy2", src)


@unittest.skipUnless(HAS_FASTAPI_TESTCLIENT, "FastAPI/httpx not installed in current Python environment")
class TestFastAPIRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "api_test.db"
        _seed_representative_db(self.db_path)

        from backend.main import create_app

        cfg = AppConfig(
            db_path=str(self.db_path),
            auth_username="admin",
            auth_password="secret-test-password",
            jwt_secret="unit-test-jwt-secret-key",
            timezone="Asia/Shanghai",
            collector_default_enabled=False,
        )
        self.app = create_app(cfg)
        self.client_cm = TestClient(self.app)
        self.client = self.client_cm.__enter__()

    def tearDown(self) -> None:
        self.client_cm.__exit__(None, None, None)
        self._tmpdir.cleanup()

    def _login(self) -> None:
        resp = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "secret-test-password"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["authenticated"])

    def test_health_and_auth_enforcement(self) -> None:
        # Health is public and collector defaults to disabled
        h = self.client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        self.assertFalse(h.json()["collector_enabled"])

        # Protected endpoints reject unauthenticated calls with 401
        for path in ("/api/overview", "/api/drives", "/api/settings", "/api/auth/me"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 401, f"Expected 401 for {path}")

        # Wrong password -> 401
        bad = self.client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        self.assertEqual(bad.status_code, 401)

        # Correct login -> 200 + cookie
        self._login()
        me = self.client.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["username"], "admin")

    def test_core_endpoints_export_whitelist_and_backup(self) -> None:
        self._login()

        # Core analytics routes
        self.assertEqual(self.client.get("/api/overview").status_code, 200)
        self.assertEqual(self.client.get("/api/drives").status_code, 200)
        self.assertEqual(self.client.get("/api/drives/1").status_code, 200)
        self.assertEqual(self.client.get("/api/charges/stats").status_code, 200)
        self.assertEqual(self.client.get("/api/charges").status_code, 200)
        self.assertEqual(self.client.get("/api/charges/7").status_code, 200)
        self.assertEqual(self.client.get("/api/battery/health").status_code, 200)
        self.assertEqual(self.client.get("/api/efficiency/temperature").status_code, 200)
        self.assertEqual(self.client.get("/api/footprint/heatmap").status_code, 200)
        self.assertEqual(self.client.get("/api/footprint/places").status_code, 200)
        self.assertEqual(self.client.get("/api/drain/parked").status_code, 200)
        self.assertEqual(self.client.get("/api/reports/summary?year=2026").status_code, 200)
        self.assertEqual(self.client.get("/api/updates").status_code, 200)

        # Recalculate geofences
        rec = self.client.post("/api/geofences/recalculate?batch_size=10")
        self.assertEqual(rec.status_code, 200)
        self.assertEqual(rec.json()["charges_processed"], 7)

        # Settings (AMap key + securityJsCode + Mapbox) if cryptography available
        if HAS_CRYPTOGRAPHY:
            put_r = self.client.put(
                "/api/settings",
                json={
                    "map_provider": "amap",
                    "amap_key": "test-amap-js-key",
                    "amap_security_code": "test-amap-sec-code",
                    "amap_web_key": "test-amap-web-key",
                    "mapbox_token": "pk.test-mapbox",
                },
            )
            self.assertEqual(put_r.status_code, 200)
            body = put_r.json()
            self.assertTrue(body["has_amap_key"])
            self.assertTrue(body["has_amap_security_code"])
            self.assertNotIn("amap_key", body)

            map_r = self.client.get("/api/settings/map")
            self.assertEqual(map_r.status_code, 200)
            self.assertEqual(map_r.json()["amap_key"], "test-amap-js-key")
            self.assertEqual(map_r.json()["amap_security_code"], "test-amap-sec-code")

        # Export whitelist & SQL injection defense
        ok_csv = self.client.get("/api/data/export/drives?format=csv")
        self.assertEqual(ok_csv.status_code, 200)
        self.assertIn("start_date", ok_csv.text)

        bad_tbl = self.client.get("/api/data/export/app_settings")
        self.assertEqual(bad_tbl.status_code, 400)

        sqli = self.client.get("/api/data/export/drives;DROP TABLE cars")
        self.assertEqual(sqli.status_code, 400)

        # Safe online backup
        bkp = self.client.post("/api/data/backup")
        self.assertEqual(bkp.status_code, 200)
        bkp_path = Path(bkp.json()["dst"])
        self.assertTrue(bkp_path.exists())
        self.assertGreater(bkp.json()["bytes"], 0)
        check_conn = sqlite3.connect(str(bkp_path))
        try:
            cnt = check_conn.execute("SELECT COUNT(*) FROM drives").fetchone()[0]
            self.assertEqual(cnt, 6)
        finally:
            check_conn.close()


if __name__ == "__main__":
    unittest.main()
