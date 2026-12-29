from __future__ import annotations

import asyncio
import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from backend import analytics
from backend.collector import TeslaCollector
from backend.config import AppConfig
from backend.database import (
    POSITION_EXTRA_COLUMNS,
    init_db,
    read_raw_archives,
    redact_telemetry_payload,
)


def _sample_vdata() -> dict[str, Any]:
    return {
        "vin": "TESTVIN0000000004",
        "id_s": "999999999999999",
        "access_token": "secret-access-token",
        "refresh_token": "secret-refresh-token",
        "tokens": ["tok-a", "tok-b"],
        "state": "online",
        "drive_state": {
            "timestamp": 1700000001000,
            "gps_as_of": 1700000001,
            "latitude": 41.8057,
            "longitude": 123.4315,
            "native_latitude": 41.8057,
            "native_longitude": 123.4315,
            "heading": 90,
            "speed": 30,
            "power": 12,
            "shift_state": "D",
            "elevation": 55,
            "active_route_destination": "示例商场",
            "active_route_energy_at_arrival": 62,
            "active_route_miles_to_arrival": 5.4,
        },
        "climate_state": {
            "outside_temp": -5.5,
            "inside_temp": 20.0,
            "driver_temp_setting": 22.0,
            "passenger_temp_setting": 22.0,
            "is_climate_on": True,
            "fan_status": 4,
            "climate_keeper_mode": "off",
            "is_preconditioning": True,
            "defrost_mode": 2,
            "cabin_overheat_protection": "Off",
            "seat_heater_left": 2,
            "seat_heater_right": 1,
            "seat_heater_rear_left": 0,
            "seat_heater_rear_center": 0,
            "seat_heater_rear_right": 0,
            "steering_wheel_heater": True,
            "auto_seat_climate_left": True,
            "auto_seat_climate_right": False,
        },
        "charge_state": {
            "battery_level": 78,
            "usable_battery_level": 76,
            "battery_range": 210.5,
            "est_battery_range": 190.2,
            "ideal_battery_range": 225.0,
            "battery_heater": False,
            "battery_heater_on": False,
            "battery_heater_no_power": False,
            "charging_state": "Disconnected",
            "charge_limit_soc": 100,
            "time_to_full_charge": 0.0,
            "charger_phases": 2,
            "preconditioning_enabled": True,
            "scheduled_charging_mode": "DepartBy",
            "off_peak_charging_enabled": True,
        },
        "vehicle_state": {
            "odometer": 12345.6,
            "car_version": "2026.26.300.12 abc123",
            "sentry_mode": True,
            "locked": True,
            "is_user_present": True,
            "valet_mode": False,
            "dashcam_state": "Recording",
            "feature_keep_accessory_power": False,
            "fd_window": 0,
            "fp_window": 0,
            "rd_window": 0,
            "rp_window": 0,
            "df": 0,
            "pf": 0,
            "dr": 0,
            "pr": 0,
            "ft": 0,
            "rt": 0,
            "tpms_pressure_fl": 2.9,
            "tpms_pressure_fr": 2.92,
            "tpms_pressure_rl": 2.88,
            "tpms_pressure_rr": 2.91,
        },
        "vehicle_config": {"car_type": "modely", "trim_badging": "sr"},
        "gui_settings": {"gui_distance_units": "km/hr"},
    }


class V2RawArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_v2.db"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    # 1. Idempotent migration on legacy positions table
    def test_idempotent_legacy_positions_migration(self) -> None:
        legacy_path = Path(self._tmpdir.name) / "legacy_v1.db"
        raw_conn = sqlite3.connect(str(legacy_path))
        raw_conn.execute(
            """
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY,
                date TEXT,
                latitude REAL,
                longitude REAL,
                battery_level INTEGER,
                car_id INTEGER,
                drive_id INTEGER
            )
            """
        )
        raw_conn.execute(
            "INSERT INTO positions (id, date, latitude, longitude, battery_level, car_id) "
            "VALUES (1, '2025-05-01 08:00:00', 41.8, 123.4, 88, 1)"
        )
        raw_conn.commit()
        raw_conn.close()

        # Run init_db twice to verify idempotency and zero data loss
        c1 = init_db(legacy_path)
        c1.close()
        c2 = init_db(legacy_path)
        try:
            cols = {r[1] for r in c2.execute("PRAGMA table_info(positions)").fetchall()}
            for col_name, _ in POSITION_EXTRA_COLUMNS:
                self.assertIn(col_name, cols)

            old_row = c2.execute("SELECT id, date, battery_level FROM positions WHERE id = 1").fetchone()
            self.assertEqual(tuple(old_row), (1, "2025-05-01 08:00:00", 88))

            tables = {
                r[0] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertIn("telemetry_raw_archives", tables)

            idxs = {
                r[0] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("idx_raw_archives_car_date", idxs)
            self.assertIn("idx_raw_archives_car_reason_date", idxs)
        finally:
            c2.close()

    # 2. Redaction, zlib roundtrip, unknown OTA diff capture & volatile anti-bloat
    def test_raw_archive_redaction_diff_and_antibloat(self) -> None:
        async def _run() -> None:
            conn = init_db(self.db_path)
            cfg = AppConfig(db_path=str(self.db_path), collector_default_enabled=False)
            collector = TeslaCollector(cfg)
            try:
                v1 = _sample_vdata()
                # Nested sensitive key check
                v1["vehicle_state"]["tokens"] = ["nested-secret"]
                rec1 = collector._maybe_archive_raw_telemetry(v1, trigger_reason="drive_start", ts="2026-12-27 00:00:00", now_mono=100.0)
                self.assertIsNotNone(rec1)

                # Pure volatile displacement changes MUST NOT trigger a second archive
                v2 = copy.deepcopy(v1)
                v2["drive_state"]["timestamp"] = 1700000099000
                v2["drive_state"]["gps_as_of"] = 1700000099
                v2["drive_state"]["latitude"] = 41.8123
                v2["drive_state"]["longitude"] = 123.4456
                v2["drive_state"]["native_latitude"] = 41.8123
                v2["drive_state"]["native_longitude"] = 123.4456
                v2["drive_state"]["heading"] = 180
                v2["drive_state"]["speed"] = 55
                v2["drive_state"]["power"] = 42
                v2["vehicle_state"]["odometer"] = 12349.8
                rec2 = collector._maybe_archive_raw_telemetry(v2, trigger_reason=None, ts="2026-12-27 00:00:10", now_mono=110.0)
                self.assertIsNone(rec2)

                # Unknown future OTA field MUST trigger field_diff with dotted key recorded
                v3 = copy.deepcopy(v2)
                v3["climate_state"]["future_ota_heatpump_mode"] = "eco_winter"
                rec3 = collector._maybe_archive_raw_telemetry(v3, trigger_reason=None, ts="2026-12-27 00:00:20", now_mono=120.0)
                self.assertIsNotNone(rec3)
                assert rec3 is not None
                self.assertEqual(rec3["trigger_reason"], "field_diff")

                # Periodic 30m snapshot MUST fire after 1800s with zero diffs
                rec4 = collector._maybe_archive_raw_telemetry(v3, trigger_reason=None, ts="2026-12-27 00:31:00", now_mono=1930.0)
                self.assertIsNotNone(rec4)
                assert rec4 is not None
                self.assertEqual(rec4["trigger_reason"], "periodic_30m")

                # Verify extracted V2 scalar columns in _extract_position
                pos = collector._extract_position(v3, drive_id=1)
                self.assertEqual(pos["climate_keeper_mode"], "off")
                self.assertEqual(pos["defrost_mode"], 2)
                self.assertEqual(pos["seat_heater_left"], 2)
                self.assertEqual(pos["steering_wheel_heater"], 1)
                self.assertEqual(pos["sentry_mode"], 1)
                self.assertEqual(pos["dashcam_state"], "Recording")
                self.assertEqual(pos["feature_keep_accessory_power"], 0)
                self.assertEqual(pos["charge_limit_soc"], 100)
                self.assertEqual(pos["active_route_destination"], "示例商场")
                collector.enqueue_position(pos)

                # Flush both positions and raw archives together
                await collector.flush_positions()

                # Read back and verify 100% roundtrip + strict redaction
                archives = read_raw_archives(conn, car_id=1, limit=10)
                self.assertEqual(len(archives), 3)
                newest = archives[0]
                self.assertEqual(newest["trigger_reason"], "periodic_30m")
                diff_rec = archives[1]
                self.assertEqual(diff_rec["trigger_reason"], "field_diff")
                self.assertIn("climate_state.future_ota_heatpump_mode", diff_rec["changed_keys"])
                self.assertEqual(diff_rec["payload"]["climate_state"]["future_ota_heatpump_mode"], "eco_winter")
                # Volatile keys must still be preserved inside payload_zlib!
                self.assertAlmostEqual(diff_rec["payload"]["drive_state"]["latitude"], 41.8123, places=4)
                self.assertAlmostEqual(diff_rec["payload"]["vehicle_state"]["odometer"], 12349.8, places=1)
                # Sensitive keys stripped recursively
                for arc in archives:
                    p = arc["payload"]
                    self.assertNotIn("vin", p)
                    self.assertNotIn("id_s", p)
                    self.assertNotIn("access_token", p)
                    self.assertNotIn("refresh_token", p)
                    self.assertNotIn("tokens", p)
                    self.assertNotIn("tokens", p.get("vehicle_state", {}))

                # Database stats reports raw archive stats accurately
                stats = analytics.get_database_stats(conn, db_path=self.db_path)
                ra = stats["raw_archive_stats"]
                self.assertEqual(ra["row_count"], 3)
                self.assertGreater(ra["raw_bytes"], ra["compressed_bytes"])
                self.assertGreater(ra["compression_ratio_pct"], 0.0)

                # Fault isolation: non-mapping object logs warning and returns None without raising
                self.assertIsNone(collector._maybe_archive_raw_telemetry(None))  # type: ignore[arg-type]
            finally:
                collector.close()
                conn.close()

        asyncio.run(_run())

    # 3. Climate sub-badges & historical NULL compatibility
    def test_climate_sub_badges_and_null_compat(self) -> None:
        conn = init_db(self.db_path)
        try:
            conn.execute("INSERT INTO cars (id, name, model, efficiency) VALUES (1, 'Model Y', 'Y', 0.15)")
            # Gap 1: dog + defrost
            conn.execute(
                "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, climate_keeper_mode, defrost_mode, battery_heater) VALUES "
                "(101, 1, '2026-12-20 08:00:00', 80, 80, 320.0, 0, NULL, NULL, 0), "
                "(102, 1, '2026-12-20 09:00:00', 80, 80, 319.8, 1, 'dog', 2, 0), "
                "(103, 1, '2026-12-20 09:30:00', 78, 78, 312.0, 1, 'dog', 0, 0)"
            )
            conn.execute(
                "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
                "(1, 1, '2026-12-20 07:30:00', '2026-12-20 08:00:00', 101, 101, 330.0, 320.0), "
                "(2, 1, '2026-12-20 09:30:00', '2026-12-20 09:50:00', 103, 103, 312.0, 305.0)"
            )
            # Gap 2: camp + pure battery heater (heater=1 while is_climate_on=0) + keep on
            conn.execute(
                "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, climate_keeper_mode, defrost_mode, battery_heater) VALUES "
                "(104, 1, '2026-12-21 08:00:00', 78, 78, 305.0, 0, NULL, NULL, 0), "
                "(105, 1, '2026-12-21 09:00:00', 78, 78, 304.8, 0, 'camp', 0, 1), "
                "(106, 1, '2026-12-21 09:20:00', 77, 77, 300.0, 1, 'on', 0, 0)"
            )
            conn.execute(
                "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
                "(3, 1, '2026-12-21 07:30:00', '2026-12-21 08:00:00', 104, 104, 310.0, 305.0), "
                "(4, 1, '2026-12-21 09:20:00', '2026-12-21 09:40:00', 106, 106, 300.0, 295.0)"
            )
            # Gap 3: historical NULL new columns (only legacy is_climate_on=1 inside the gap)
            conn.execute(
                "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, climate_keeper_mode, defrost_mode, battery_heater) VALUES "
                "(107, 1, '2026-12-22 08:00:00', 75, 75, 290.0, 0, NULL, NULL, NULL), "
                "(108, 1, '2026-12-22 08:50:00', 75, 75, 289.8, 1, NULL, NULL, NULL), "
                "(109, 1, '2026-12-22 09:00:00', 74, 74, 285.0, 1, NULL, NULL, NULL)"
            )
            conn.execute(
                "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
                "(5, 1, '2026-12-22 07:30:00', '2026-12-22 08:00:00', 107, 107, 295.0, 290.0), "
                "(6, 1, '2026-12-22 09:00:00', '2026-12-22 09:20:00', 109, 109, 285.0, 280.0)"
            )
            conn.commit()

            res = analytics.get_parked_drain(conn, car_id=1, days=30, limit=0)
            pre_rows = [e for e in res["events"] if e["breakdown_cause"] == "climate_precond"]
            self.assertEqual(len(pre_rows), 3)

            by_start = {e["start_date"]: [b["label"] for b in e["climate_sub_badges"]] for e in pre_rows}
            self.assertEqual(set(by_start["2026-12-20 08:00:00"]), {"宠物模式", "强力除霜"})
            self.assertEqual(set(by_start["2026-12-21 09:00:00"]), {"露营模式", "保持空调", "纯电池加热"})
            self.assertEqual(by_start["2026-12-22 08:50:00"], [])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
