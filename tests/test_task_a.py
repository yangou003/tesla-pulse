from __future__ import annotations

import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.config import (
    HAS_CRYPTOGRAPHY,
    AppConfig,
    decrypt_secret,
    encrypt_secret,
    get_default_runtime_settings,
    get_or_create_encryption_key,
)
from backend.database import (
    get_conn,
    get_setting,
    init_db,
    log_collector_event,
    online_backup,
    set_setting,
)
from backend.geo import (
    calc_tou_cost,
    gcj02_to_wgs84,
    haversine_m,
    match_geofence,
    reverse_geocode,
    wgs84_to_gcj02,
)
from backend.importer import import_teslamate_dump


class TestGeoAndTariff(unittest.TestCase):
    def test_wgs84_gcj02_shenyang_roundtrip(self) -> None:
        # Example District (WGS-84)
        wgs_lat, wgs_lng = 41.805698, 123.431472
        gcj_lat, gcj_lng = wgs84_to_gcj02(wgs_lat, wgs_lng)

        # Inside China, GCJ-02 must be offset from WGS-84
        offset_m = haversine_m(wgs_lat, wgs_lng, gcj_lat, gcj_lng)
        self.assertGreater(offset_m, 50.0)
        self.assertLess(offset_m, 1000.0)

        # Round-trip back to WGS-84 must have error < 5m
        back_lat, back_lng = gcj02_to_wgs84(gcj_lat, gcj_lng)
        err_m = haversine_m(wgs_lat, wgs_lng, back_lat, back_lng)
        self.assertLess(err_m, 5.0)

    def test_outside_china_no_offset(self) -> None:
        lat, lng = 34.052235, -118.243683  # Los Angeles
        self.assertEqual(wgs84_to_gcj02(lat, lng), (lat, lng))
        self.assertEqual(gcj02_to_wgs84(lat, lng), (lat, lng))

    def test_match_geofence(self) -> None:
        geofences = [
            {"id": 1, "name": "Home", "latitude": 41.8057, "longitude": 123.4315, "radius": 100},
            {"id": 2, "name": "Office", "latitude": 41.7800, "longitude": 123.4100, "radius": 150},
        ]
        hit = match_geofence(41.8058, 123.4316, geofences)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["id"], 1)
        self.assertIsNone(match_geofence(41.9000, 123.5000, geofences))

    def test_calc_tou_cost_flat_and_cross_midnight(self) -> None:
        # 1. Flat rate + session fee
        flat_gf = {
            "tariff_mode": "flat",
            "cost_per_unit": 0.55,
            "session_fee": 1.5,
        }
        flat_cost = calc_tou_cost(
            "2025-12-01 12:00:00",
            "2025-12-01 14:00:00",
            20.0,
            flat_gf,
            default_rate=0.52,
        )
        self.assertAlmostEqual(flat_cost, 12.5, places=4)

        # 2. Cross-midnight TOU in Asia/Shanghai (UTC+8):
        # UTC 13:00 -> 17:00 == Asia/Shanghai 21:00 -> 01:00 (4 hours total)
        # 21:00-22:00 (1h, 25%) @ 0.60 CNY/kWh
        # 22:00-01:00 (3h, 75%) @ 0.30 CNY/kWh (cross-midnight slot 22:00-06:00)
        # Energy = 40 kWh => 10 * 0.60 + 30 * 0.30 = 6.0 + 9.0 = 15.0 CNY
        tou_gf = {
            "tariff_mode": "tou",
            "cost_per_unit": 0.52,
            "session_fee": 0.0,
            "tou_config_json": json.dumps(
                {
                    "default_rate": 0.60,
                    "periods": [
                        {"start": "22:00", "end": "06:00", "rate": 0.30},
                        {"start": "06:00", "end": "22:00", "rate": 0.60},
                    ],
                }
            ),
        }
        tou_cost = calc_tou_cost(
            "2025-12-01 13:00:00",
            "2025-12-01 17:00:00",
            40.0,
            tou_gf,
            default_rate=0.52,
        )
        self.assertAlmostEqual(tou_cost, 15.0, places=4)


class TestConfigAndDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "tesla_pulse.db"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_stage1_collector_defaults_off(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COLLECTOR_DEFAULT_ENABLED", None)
            cfg = AppConfig.from_env()
            self.assertFalse(cfg.collector_default_enabled)
        defaults = get_default_runtime_settings()
        self.assertFalse(defaults["collector_enabled"])
        self.assertIn("amap_key", defaults)
        self.assertIn("amap_security_code", defaults)
        self.assertIn("amap_web_key", defaults)

    def test_init_db_and_get_conn_pragmas(self) -> None:
        conn = init_db(self.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "wal")
            # synchronous: 1 == NORMAL
            self.assertEqual(int(conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
            self.assertEqual(int(conn.execute("PRAGMA busy_timeout;").fetchone()[0]), 15000)
            self.assertEqual(int(conn.execute("PRAGMA foreign_keys;").fetchone()[0]), 1)
            # Default setting collector_enabled must be False
            self.assertFalse(get_setting(conn, "collector_enabled"))
        finally:
            conn.close()

        conn2 = get_conn(self.db_path)
        try:
            self.assertEqual(conn2.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "wal")
            self.assertEqual(int(conn2.execute("PRAGMA synchronous;").fetchone()[0]), 1)
            self.assertEqual(int(conn2.execute("PRAGMA busy_timeout;").fetchone()[0]), 15000)
            self.assertEqual(int(conn2.execute("PRAGMA foreign_keys;").fetchone()[0]), 1)
        finally:
            conn2.close()

    def test_secret_key_auto_generation_permissions(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ENCRYPTION_KEY", None)
            key1 = get_or_create_encryption_key(db_path=self.db_path)
            key2 = get_or_create_encryption_key(db_path=self.db_path)
            self.assertEqual(key1, key2)
            key_file = self.db_path.parent / ".secret_key"
            self.assertTrue(key_file.exists())
            mode = key_file.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    @unittest.skipUnless(HAS_CRYPTOGRAPHY, "cryptography package is not installed in this Python env")
    def test_fernet_secret_settings_roundtrip(self) -> None:
        conn = init_db(self.db_path)
        try:
            secret_val = "demo-refresh-token-12345"
            set_setting(conn, "tesla_refresh_token", secret_val, is_secret=True, db_path=self.db_path)
            raw_row = conn.execute(
                "SELECT value, is_secret FROM app_settings WHERE key = ?",
                ("tesla_refresh_token",),
            ).fetchone()
            self.assertEqual(raw_row["is_secret"], 1)
            self.assertNotEqual(raw_row["value"], secret_val)
            self.assertEqual(
                get_setting(conn, "tesla_refresh_token", db_path=self.db_path),
                secret_val,
            )
            token = encrypt_secret("hello", db_path=self.db_path)
            self.assertEqual(decrypt_secret(token, db_path=self.db_path), "hello")
        finally:
            conn.close()

    def test_log_collector_event_rolling_limit(self) -> None:
        conn = init_db(self.db_path)
        try:
            for i in range(10):
                log_collector_event(conn, "INFO", "poll", "asleep", f"msg-{i}", {"idx": i}, max_rows=5)
            rows = conn.execute("SELECT message FROM collector_logs ORDER BY id ASC").fetchall()
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[0]["message"], "msg-5")
            self.assertEqual(rows[-1]["message"], "msg-9")
        finally:
            conn.close()

    def test_online_backup_integrity_and_consistency(self) -> None:
        conn = init_db(self.db_path)
        try:
            conn.execute(
                "INSERT INTO cars (id, name, model, efficiency) VALUES (1, 'Model Y', 'Y', 0.149)"
            )
            conn.execute(
                "INSERT INTO updates (id, start_date, end_date, version, car_id) "
                "VALUES (1, '2025-05-14 01:00:00', '2025-05-14 01:30:00', '2025.14.3', 1)"
            )
            conn.commit()
        finally:
            conn.close()

        backup_path = Path(self.tmpdir.name) / "backup" / "tesla_pulse_hot.db"
        info = online_backup(self.db_path, backup_path)
        self.assertTrue(backup_path.exists())
        self.assertGreater(info["bytes"], 0)

        bconn = sqlite3.connect(str(backup_path))
        try:
            integrity = bconn.execute("PRAGMA integrity_check;").fetchone()[0]
            self.assertEqual(integrity.lower(), "ok")
            car_name = bconn.execute("SELECT name FROM cars WHERE id = 1").fetchone()[0]
            self.assertEqual(car_name, "Model Y")
            upd_ver = bconn.execute("SELECT version FROM updates WHERE id = 1").fetchone()[0]
            self.assertEqual(upd_ver, "2025.14.3")
        finally:
            bconn.close()


class TestImporter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "imported.db"
        self.dump_path = Path(self.tmpdir.name) / "synthetic_teslamate.sql.gz"
        self._write_synthetic_dump(self.dump_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _write_synthetic_dump(self, path: Path) -> None:
        sql = "\n".join(
            [
                "-- Synthetic TeslaMate PG 15.4 dump",
                "COPY public.car_settings (id, suspend_min, suspend_after_idle_min, req_not_unlocked, free_supercharging, use_streaming_api, enabled, lfp_battery) FROM stdin;",
                "1\t21\t15\tf\tf\tt\tt\tt",
                r"\.",
                "COPY public.cars (id, eid, vid, model, efficiency, inserted_at, updated_at, vin, name, trim_badging, settings_id, exterior_color, spoiler_type, wheel_type, display_priority, marketing_name) FROM stdin;",
                "1\t10001\t20001\tY\t0.149\t2025-05-14 00:00:00\t2025-05-14 00:00:00\tTESTVIN0000000001\tModel Y\t50\t1\tMidnightSilver\tNone\tApollo19\t1\tModel Y",
                r"\.",
                "COPY public.tokens (id, access, refresh, inserted_at, updated_at) FROM stdin;",
                "1\tSECRET_ACCESS\tSECRET_REFRESH\t2025-05-14 00:00:00\t2025-05-14 00:00:00",
                r"\.",
                "COPY public.addresses (id, display_name, latitude, longitude, name, house_number, road, neighbourhood, city, county, postcode, state, state_district, country, raw, inserted_at, updated_at, osm_id, osm_type) FROM stdin;",
                r"1	示例市示范区示例大街\\1号\n车库	41.805698	123.431472	示例大街	1	示例大街	\N	示例市	示范区	100000	示例省	\N	中国	{}	2025-05-14 00:00:00	2025-05-14 00:00:00	12345	way",
                r"\.",
                "COPY public.drives (id, start_date, end_date, outside_temp_avg, speed_max, power_max, power_min, start_ideal_range_km, end_ideal_range_km, start_km, end_km, distance, duration_min, car_id, inside_temp_avg, start_address_id, end_address_id, start_rated_range_km, end_rated_range_km, start_position_id, end_position_id, start_geofence_id, end_geofence_id) FROM stdin;",
                r"1	2025-12-01 01:00:00	2025-12-01 01:30:00	-12.5	82	120	-45	350.0	320.0	10000.0	10025.0	25.0	30	1	21.0	1	1	350.0	320.0	1	3	\N	\N",
                r"\.",
                "COPY public.charging_processes (id, start_date, end_date, charge_energy_added, start_ideal_range_km, end_ideal_range_km, start_battery_level, end_battery_level, duration_min, outside_temp_avg, car_id, position_id, address_id, start_rated_range_km, end_rated_range_km, geofence_id, charge_energy_used, cost) FROM stdin;",
                r"1	2025-12-01 14:00:00	2025-12-01 16:00:00	18.5	320.0	410.0	60	85	120	-15.0	1	7	1	320.0	410.0	\N	20.0	9.62",
                r"\.",
                "COPY public.charges (id, date, battery_heater_on, battery_level, charge_energy_added, charger_actual_current, charger_phases, charger_pilot_current, charger_power, charger_voltage, fast_charger_present, conn_charge_cable, fast_charger_brand, fast_charger_type, ideal_battery_range_km, not_enough_power_to_heat, outside_temp, charging_process_id, battery_heater, battery_heater_no_power, rated_battery_range_km, usable_battery_level) FROM stdin;",
                r"1	2025-12-01 14:05:00	t	62	1.2	16	3	16	11	220	f	GB_AC	<invalid>	<invalid>	326.0	f	-15.0	1	t	f	326.0	61",
                r"\.",
                "COPY public.positions (id, date, latitude, longitude, speed, power, odometer, ideal_battery_range_km, battery_level, outside_temp, elevation, fan_status, driver_temp_setting, passenger_temp_setting, is_climate_on, is_rear_defroster_on, is_front_defroster_on, car_id, drive_id, inside_temp, battery_heater, battery_heater_on, battery_heater_no_power, est_battery_range_km, rated_battery_range_km, usable_battery_level, tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr) FROM stdin;",
                # 3 driving points (must all be kept)
                r"1	2025-12-01 01:00:00	41.805698	123.431472	0	0	10000.0	350.0	75	-12.5	50	2	22.0	22.0	t	f	f	1	1	18.0	f	f	f	340.0	350.0	75	2.8	2.8	2.8	2.8",
                r"2	2025-12-01 01:15:00	41.815000	123.441000	65	28	10012.5	335.0	70	-12.5	52	2	22.0	22.0	t	f	f	1	1	21.0	f	f	f	325.0	335.0	70	2.8	2.8	2.8	2.8",
                r"3	2025-12-01 01:30:00	41.820000	123.450000	0	0	10025.0	320.0	65	-12.5	51	0	22.0	22.0	f	f	f	1	1	21.0	f	f	f	310.0	320.0	65	2.8	2.8	2.8	2.8",
                # 5 consecutive identical stationary points (ids 4..8; id 7 is protected by charging_processes.position_id)
                r"4	2025-12-01 02:00:00	41.820000	123.450000	0	0	10025.0	320.0	65	-13.0	51	0	22.0	22.0	f	f	f	1	\N	10.0	f	f	f	310.0	320.0	65	2.8	2.8	2.8	2.8",
                r"5	2025-12-01 02:01:00	41.820000	123.450000	0	0	10025.0	320.0	65	-13.0	51	0	22.0	22.0	f	f	f	1	\N	10.0	f	f	f	310.0	320.0	65	2.8	2.8	2.8	2.8",
                r"6	2025-12-01 02:02:00	41.820000	123.450000	0	0	10025.0	320.0	65	-13.0	51	0	22.0	22.0	f	f	f	1	\N	10.0	f	f	f	310.0	320.0	65	2.8	2.8	2.8	2.8",
                r"7	2025-12-01 02:03:00	41.820000	123.450000	0	0	10025.0	320.0	65	-13.0	51	0	22.0	22.0	f	f	f	1	\N	10.0	f	f	f	310.0	320.0	65	2.8	2.8	2.8	2.8",
                r"8	2025-12-01 02:04:00	41.820000	123.450000	0	0	10025.0	320.0	65	-13.0	51	0	22.0	22.0	f	f	f	1	\N	10.0	f	f	f	310.0	320.0	65	2.8	2.8	2.8	2.8",
                # Stationary point with battery_level change (must be kept)
                r"9	2025-12-01 03:00:00	41.820000	123.450000	0	0	10025.0	315.0	64	-14.0	51	0	22.0	22.0	f	f	f	1	\N	5.0	f	f	f	305.0	315.0	64	2.8	2.8	2.8	2.8",
                r"\.",
                "COPY public.states (id, state, start_date, end_date, car_id) FROM stdin;",
                "1\tdriving\t2025-12-01 01:00:00\t2025-12-01 01:30:00\t1",
                "2\tasleep\t2025-12-01 02:00:00\t2025-12-01 13:59:00\t1",
                r"\.",
                "COPY public.updates (id, start_date, end_date, version, car_id) FROM stdin;",
                "1\t2025-12-01 18:00:00\t2025-12-01 18:45:00\t2025.44.1\t1",
                r"\.",
                "",
            ]
        )
        with gzip.open(path, "wt", encoding="utf-8") as gz:
            gz.write(sql)

    def test_import_thinning_idempotency_aggregates_and_offline(self) -> None:
        # Ensure ZERO external HTTP calls occur during import or cached reverse_geocode
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Network call forbidden!")):
            res1 = import_teslamate_dump(self.dump_path, self.db_path, thin_stationary=True)

            # Sensitive table `tokens` must be skipped
            self.assertIn("tokens", res1["skipped_tables"])
            self.assertNotIn("tokens", res1["tables"])

            # Stationary thinning must drop redundant intermediate points (ids 5, 6)
            # while keeping driving (1,2,3), stationary start (4), protected charging pos (7),
            # stationary end (8), and state-change point (9).
            pos_stats = res1["tables"]["positions"]
            self.assertEqual(pos_stats["read"], 9)
            self.assertEqual(pos_stats["thinned"], 2)
            self.assertEqual(pos_stats["inserted"], 7)

            conn = get_conn(self.db_path)
            try:
                # Stage 1 hard constraint: car_settings.enabled forced to 0
                cs_enabled = conn.execute("SELECT enabled FROM car_settings WHERE id = 1").fetchone()[0]
                self.assertEqual(cs_enabled, 0)

                # PG escape decoding check
                addr_disp = conn.execute("SELECT display_name FROM addresses WHERE id = 1").fetchone()[0]
                self.assertEqual(addr_disp, "示例市示范区示例大街\\1号\n车库")

                # Local cache hit in reverse_geocode (within 150m, zero network!)
                cached = reverse_geocode(41.80575, 123.43150, conn, settings={})
                self.assertIsNotNone(cached)
                self.assertEqual(cached["id"], 1)

                # Positions kept IDs check
                kept_ids = [r[0] for r in conn.execute("SELECT id FROM positions ORDER BY id ASC")]
                self.assertEqual(kept_ids, [1, 2, 3, 4, 7, 8, 9])

                # Aggregates generated
                hm_count = conn.execute("SELECT COUNT(*) FROM heatmap_cells").fetchone()[0]
                self.assertGreaterEqual(hm_count, 3)

                dm = conn.execute("SELECT * FROM daily_metrics WHERE car_id = 1").fetchall()
                self.assertEqual(len(dm), 1)
                self.assertEqual(dm[0]["day"], "2025-12-01")
                self.assertEqual(dm[0]["drive_count"], 1)
                self.assertAlmostEqual(dm[0]["distance_km"], 25.0, places=2)
                self.assertAlmostEqual(dm[0]["energy_added_kwh"], 18.5, places=2)
                self.assertAlmostEqual(dm[0]["charge_cost"], 9.62, places=2)
            finally:
                conn.close()

            # Incremental re-import must be idempotent (0 newly inserted rows)
            res2 = import_teslamate_dump(self.dump_path, self.db_path, thin_stationary=True)
            for tbl, st in res2["tables"].items():
                self.assertEqual(st["inserted"], 0, f"Table {tbl} was not idempotent on re-import")


if __name__ == "__main__":
    unittest.main()
