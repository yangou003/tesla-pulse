from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from backend.collector import TeslaCollector
from backend.config import HAS_CRYPTOGRAPHY, AppConfig
from backend.database import get_conn, get_setting, init_db, set_setting
from backend.incremental_sync import get_watermarks, sync_incremental
from backend.stage2_activate import activate_stage2, main as activate_main, validate_refresh_token


def _mock_encrypt(plaintext: str, key: bytes | str | None = None, db_path: Any = None) -> str:
    return "enc:" + base64.urlsafe_b64encode(plaintext.encode("utf-8")).decode("ascii")


def _mock_decrypt(ciphertext: str, key: bytes | str | None = None, db_path: Any = None) -> str:
    raw = ciphertext[4:] if ciphertext.startswith("enc:") else ciphertext
    return base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("wt", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


class TestStage2Cutover(unittest.TestCase):
    def setUp(self) -> None:
        self._crypto_patches: list[Any] = []
        if not HAS_CRYPTOGRAPHY:
            p1 = mock.patch("backend.database.encrypt_secret", side_effect=_mock_encrypt)
            p2 = mock.patch("backend.database.decrypt_secret", side_effect=_mock_decrypt)
            p1.start()
            p2.start()
            self._crypto_patches.extend([p1, p2])

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "tesla_pulse.db"
        self.input_dir = self.root / "delta"
        self.input_dir.mkdir(parents=True, exist_ok=True)

        conn = init_db(self.db_path)
        try:
            # Base car + settings + geofence + app_settings
            conn.execute(
                "INSERT INTO cars (id, name, model, efficiency) VALUES (1, 'Model Y', 'Y', 0.153)"
            )
            conn.execute(
                "INSERT INTO geofences (id, name, latitude, longitude, radius, cost_per_unit, tariff_mode) "
                "VALUES (1, '家充地库', 41.8057, 123.4315, 80, 0.52, 'flat')"
            )
            set_setting(conn, "amap_key", "dummy_amap_key_value", is_secret=True, db_path=self.db_path)
            set_setting(conn, "default_electricity_rate", 0.55, is_secret=False, db_path=self.db_path)

            # Existing addresses
            conn.execute(
                "INSERT INTO addresses (id, display_name, latitude, longitude, name, city) "
                "VALUES (10, '示例市新区', 41.72, 123.45, '家', '示例市')"
            )

            # One closed drive (id=100) and one unclosed drive (id=101)
            conn.execute(
                "INSERT INTO drives (id, start_date, end_date, distance, duration_min, car_id, start_km, end_km, "
                "start_rated_range_km, end_rated_range_km, outside_temp_avg) "
                "VALUES (100, '2026-12-24 01:00:00', '2026-12-24 01:30:00', 20.0, 30, 1, 1000.0, 1020.0, 350.0, 325.0, -8.0)"
            )
            conn.execute(
                "INSERT INTO drives (id, start_date, end_date, distance, duration_min, car_id, start_km) "
                "VALUES (101, '2026-12-25 02:00:00', NULL, NULL, NULL, 1, 1020.0)"
            )

            # One cost_locked=1 charge (id=200) and one unclosed/unlocked charge (id=201)
            conn.execute(
                "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, duration_min, "
                "car_id, cost, cost_locked, cost_note) "
                "VALUES (200, '2026-12-24 14:00:00', '2026-12-24 16:00:00', 20.0, 120, 1, 18.88, 1, '手动锁价凭证')"
            )
            conn.execute(
                "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, duration_min, "
                "car_id, cost, cost_locked, cost_note) "
                "VALUES (201, '2026-12-25 05:00:00', NULL, 5.0, 10, 1, 2.50, 0, NULL)"
            )

            # Existing charge sample & position & open state & open update
            conn.execute(
                "INSERT INTO charges (id, date, battery_level, charge_energy_added, charger_power, charging_process_id) "
                "VALUES (300, '2026-12-25 05:05:00', 55, 5.0, 7, 201)"
            )
            conn.execute(
                "INSERT INTO positions (id, date, latitude, longitude, speed, power, odometer, battery_level, car_id, drive_id) "
                "VALUES (400, '2026-12-25 02:00:00', 41.8057, 123.4315, 0, 0, 1020.0, 70, 1, 101)"
            )
            conn.execute(
                "INSERT INTO states (id, state, start_date, end_date, car_id) "
                "VALUES (500, 'driving', '2026-12-25 02:00:00', NULL, 1)"
            )
            conn.execute(
                "INSERT INTO updates (id, start_date, end_date, version, car_id) "
                "VALUES (600, '2026-12-25 01:00:00', NULL, '2026.44.1', 1)"
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self) -> None:
        for p in self._crypto_patches:
            p.stop()
        self._tmp.cleanup()

    def test_01_watermarks_returns_max_ids_and_open_records(self) -> None:
        wm = get_watermarks(self.db_path)
        self.assertEqual(wm["max_id"]["addresses"], 10)
        self.assertEqual(wm["max_id"]["drives"], 101)
        self.assertEqual(wm["max_id"]["charging_processes"], 201)
        self.assertEqual(wm["max_id"]["charges"], 300)
        self.assertEqual(wm["max_id"]["positions"], 400)
        self.assertEqual(wm["max_id"]["states"], 500)
        self.assertEqual(wm["max_id"]["updates"], 600)
        self.assertEqual(wm["open_drive_ids"], [101])
        self.assertEqual(wm["open_charge_ids"], [201])
        self.assertEqual(wm["open_state_ids"], [500])
        self.assertEqual(wm["open_update_ids"], [600])
        self.assertEqual(wm["latest_position_date"], "2026-12-25 02:00:00")

    def test_02_incremental_sync_guardrails_and_idempotency(self) -> None:
        # Prepare delta JSONL simulating PG row_to_json output (including 'T' timestamps and jsonb raw)
        _write_jsonl(
            self.input_dir / "addresses.jsonl",
            [
                {
                    "id": 11,
                    "display_name": "示例市示范区示例街",
                    "latitude": 41.796,
                    "longitude": 123.401,
                    "name": "太原街",
                    "city": "示例市",
                    "raw": {"source": "pg"},
                }
            ],
        )
        _write_jsonl(
            self.input_dir / "drives.jsonl",
            [
                # Close previously open drive 101
                {
                    "id": 101,
                    "start_date": "2026-12-25T02:00:00",
                    "end_date": "2026-12-25T02:20:00",
                    "distance": 12.5,
                    "duration_min": 20,
                    "car_id": 1,
                    "start_km": 1020.0,
                    "end_km": 1032.5,
                    "start_rated_range_km": 325.0,
                    "end_rated_range_km": 308.0,
                    "outside_temp_avg": -12.0,
                    "speed_max": 78,
                    "end_address_id": 11,
                },
                # Brand new drive 102 on same day
                {
                    "id": 102,
                    "start_date": "2026-12-25T04:00:00",
                    "end_date": "2026-12-25T04:15:00",
                    "distance": 7.5,
                    "duration_min": 15,
                    "car_id": 1,
                    "start_km": 1032.5,
                    "end_km": 1040.0,
                    "start_rated_range_km": 308.0,
                    "end_rated_range_km": 298.0,
                    "outside_temp_avg": -10.0,
                    "speed_max": 65,
                },
            ],
        )
        _write_jsonl(
            self.input_dir / "charging_processes.jsonl",
            [
                # Attempt to overwrite cost_locked=1 record 200 -> MUST keep local cost 18.88 & note
                {
                    "id": 200,
                    "start_date": "2026-12-24T14:00:00",
                    "end_date": "2026-12-24T16:00:00",
                    "charge_energy_added": 20.0,
                    "duration_min": 120,
                    "car_id": 1,
                    "cost": 99.99,
                },
                # Close unlocked charge 201 -> SHOULD update cost & end_date
                {
                    "id": 201,
                    "start_date": "2026-12-25T05:00:00",
                    "end_date": "2026-12-25T06:00:00",
                    "charge_energy_added": 15.0,
                    "duration_min": 60,
                    "car_id": 1,
                    "cost": 7.80,
                },
            ],
        )
        _write_jsonl(
            self.input_dir / "charges.jsonl",
            [
                {
                    "id": 301,
                    "date": "2026-12-25T05:30:00",
                    "battery_level": 75,
                    "charge_energy_added": 15.0,
                    "charger_power": 7,
                    "fast_charger_present": False,
                    "charging_process_id": 201,
                }
            ],
        )
        # Positions: 2 driving points + 4 identical stationary points (middle 2 should be thinned)
        _write_jsonl(
            self.input_dir / "positions.jsonl",
            [
                {
                    "id": 401,
                    "date": "2026-12-25T02:10:00",
                    "latitude": 41.806,
                    "longitude": 123.432,
                    "speed": 50,
                    "power": 15,
                    "odometer": 1026.0,
                    "battery_level": 68,
                    "car_id": 1,
                    "drive_id": 101,
                },
                {
                    "id": 402,
                    "date": "2026-12-25T02:20:00",
                    "latitude": 41.796,
                    "longitude": 123.401,
                    "speed": 0,
                    "power": 0,
                    "odometer": 1032.5,
                    "battery_level": 66,
                    "car_id": 1,
                    "drive_id": 101,
                },
                # 4 identical stationary points -> first (403) and last (406) kept, 404 & 405 thinned
                {
                    "id": 403,
                    "date": "2026-12-25T02:25:00",
                    "latitude": 41.796,
                    "longitude": 123.401,
                    "speed": 0,
                    "power": 0,
                    "odometer": 1032.5,
                    "battery_level": 66,
                    "car_id": 1,
                    "drive_id": None,
                },
                {
                    "id": 404,
                    "date": "2026-12-25T02:26:00",
                    "latitude": 41.796,
                    "longitude": 123.401,
                    "speed": 0,
                    "power": 0,
                    "odometer": 1032.5,
                    "battery_level": 66,
                    "car_id": 1,
                    "drive_id": None,
                },
                {
                    "id": 405,
                    "date": "2026-12-25T02:27:00",
                    "latitude": 41.796,
                    "longitude": 123.401,
                    "speed": 0,
                    "power": 0,
                    "odometer": 1032.5,
                    "battery_level": 66,
                    "car_id": 1,
                    "drive_id": None,
                },
                {
                    "id": 406,
                    "date": "2026-12-25T02:28:00",
                    "latitude": 41.796,
                    "longitude": 123.401,
                    "speed": 0,
                    "power": 0,
                    "odometer": 1032.5,
                    "battery_level": 66,
                    "car_id": 1,
                    "drive_id": None,
                },
            ],
        )
        _write_jsonl(
            self.input_dir / "states.jsonl",
            [
                {
                    "id": 500,
                    "state": "driving",
                    "start_date": "2026-12-25T02:00:00",
                    "end_date": "2026-12-25T02:20:00",
                    "car_id": 1,
                },
                {
                    "id": 501,
                    "state": "asleep",
                    "start_date": "2026-12-25T02:45:00",
                    "end_date": None,
                    "car_id": 1,
                },
            ],
        )
        _write_jsonl(
            self.input_dir / "updates.jsonl",
            [
                {
                    "id": 600,
                    "start_date": "2026-12-25T01:00:00",
                    "end_date": "2026-12-25T01:35:00",
                    "version": "2026.44.1",
                    "car_id": 1,
                }
            ],
        )

        # Run 1: with automatic pre_cutover backup enabled
        res1 = sync_incremental(self.input_dir, self.db_path, skip_backup=False)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["quick_check"], "ok")
        self.assertIsNotNone(res1["backup_path"])
        backup_file = Path(res1["backup_path"])
        self.assertTrue(backup_file.exists())
        self.assertTrue(backup_file.name.startswith("pre_cutover_"))
        self.assertEqual(res1["skipped_cost_locked"], 1)
        self.assertEqual(res1["tables"]["positions"]["thinned"], 2)
        self.assertEqual(res1["tables"]["positions"]["inserted"], 4)
        self.assertEqual(res1["tables"]["drives"]["inserted"], 1)
        self.assertEqual(res1["tables"]["drives"]["updated"], 1)
        self.assertIn("2026-12-25", res1["affected_days"])

        conn = get_conn(self.db_path)
        try:
            # Verify app_settings & geofences untouched
            self.assertEqual(get_setting(conn, "amap_key", db_path=self.db_path), "dummy_amap_key_value")
            self.assertEqual(get_setting(conn, "default_electricity_rate", db_path=self.db_path), 0.55)
            gf_cnt = conn.execute("SELECT COUNT(*) FROM geofences").fetchone()[0]
            self.assertEqual(gf_cnt, 1)

            # Verify cost_locked=1 record 200 preserved, unlocked 201 updated
            cp200 = conn.execute("SELECT cost, cost_locked, cost_note FROM charging_processes WHERE id=200").fetchone()
            self.assertAlmostEqual(cp200["cost"], 18.88, places=2)
            self.assertEqual(cp200["cost_locked"], 1)
            self.assertEqual(cp200["cost_note"], "手动锁价凭证")

            cp201 = conn.execute("SELECT cost, end_date, charge_energy_added FROM charging_processes WHERE id=201").fetchone()
            self.assertAlmostEqual(cp201["cost"], 7.80, places=2)
            self.assertEqual(cp201["end_date"], "2026-12-25 06:00:00")
            self.assertAlmostEqual(cp201["charge_energy_added"], 15.0, places=2)

            # Verify daily_metrics for 2026-12-25: 2 drives (12.5 + 7.5 = 20.0 km), 1 charge (15.0 kWh, 7.80 cost)
            dm = conn.execute("SELECT * FROM daily_metrics WHERE day='2026-12-25' AND car_id=1").fetchone()
            self.assertIsNotNone(dm)
            self.assertEqual(dm["drive_count"], 2)
            self.assertAlmostEqual(dm["distance_km"], 20.0, places=2)
            self.assertAlmostEqual(dm["energy_added_kwh"], 15.0, places=2)
            self.assertAlmostEqual(dm["charge_cost"], 7.80, places=2)

            # Capture heatmap_cells and positions count before replay
            pos_count_1 = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
            hm_sum_1 = conn.execute("SELECT COALESCE(SUM(point_count), 0) FROM heatmap_cells").fetchone()[0]
            self.assertEqual(pos_count_1, 5)  # 400 + (401, 402, 403, 406)
            self.assertEqual(hm_sum_1, 4)  # only the 4 newly inserted positions
        finally:
            conn.close()

        # Run 2: Replay exact same delta packet -> MUST be 100% idempotent
        res2 = sync_incremental(self.input_dir, self.db_path, skip_backup=True)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["tables"]["positions"]["inserted"], 0)
        self.assertEqual(res2["tables"]["charges"]["inserted"], 0)
        self.assertEqual(res2["heatmap_cells_updated"], 0)

        conn = get_conn(self.db_path)
        try:
            pos_count_2 = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
            hm_sum_2 = conn.execute("SELECT COALESCE(SUM(point_count), 0) FROM heatmap_cells").fetchone()[0]
            dm2 = conn.execute("SELECT drive_count, distance_km, charge_cost FROM daily_metrics WHERE day='2026-12-25' AND car_id=1").fetchone()
            self.assertEqual(pos_count_2, pos_count_1)
            self.assertEqual(hm_sum_2, hm_sum_1)
            self.assertEqual(dm2["drive_count"], 2)
            self.assertAlmostEqual(dm2["distance_km"], 20.0, places=2)
            self.assertAlmostEqual(dm2["charge_cost"], 7.80, places=2)
        finally:
            conn.close()

    def test_03_stage2_activate_stdin_encryption_validation_and_collector_recovery(self) -> None:
        # Reject empty, short, whitespace, and error-keyword tokens
        for bad in ("", "   ", "short_tok_123", "token with spaces 1234567890", "error_invalid_token_1234567890", "nil_response_123456789012345"):
            with self.assertRaises(ValueError):
                validate_refresh_token(bad)

        fake_secret = "CN_TEST_REFRESH_TOKEN_0123456789ABCDEF_SECRET"
        old_stdin = sys.stdin
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        try:
            sys.stdin = io.StringIO(f"  {fake_secret}\n")
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = activate_main(["--region", "cn", "--enable", "--db", str(self.db_path)])
        finally:
            sys.stdin = old_stdin

        self.assertEqual(rc, 0, msg=err_buf.getvalue())
        stdout_text = out_buf.getvalue()
        self.assertNotIn(fake_secret, stdout_text)
        self.assertNotIn(fake_secret, err_buf.getvalue())

        payload = json.loads(stdout_text)
        self.assertEqual(
            payload,
            {"ok": True, "region": "cn", "has_token": True, "collector_enabled": True},
        )

        # Verify encrypted in DB (raw column != plaintext) and audit log has zero plaintext
        conn = get_conn(self.db_path)
        try:
            raw_row = conn.execute(
                "SELECT value, is_secret FROM app_settings WHERE key='tesla_refresh_token'"
            ).fetchone()
            self.assertEqual(raw_row["is_secret"], 1)
            self.assertNotEqual(raw_row["value"], fake_secret)
            self.assertNotIn(fake_secret, raw_row["value"])

            decrypted = get_setting(conn, "tesla_refresh_token", db_path=self.db_path)
            self.assertEqual(decrypted, fake_secret)

            log_row = conn.execute(
                "SELECT message, meta_json FROM collector_logs WHERE event_type='stage2_activate' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(log_row)
            self.assertNotIn(fake_secret, log_row["message"] or "")
            self.assertNotIn(fake_secret, log_row["meta_json"] or "")
        finally:
            conn.close()

        # Verify TeslaCollector recovers enabled=True & region='cn' even when COLLECTOR_DEFAULT_ENABLED=false
        async def _verify_collector_recovery() -> None:
            cfg = AppConfig(
                db_path=str(self.db_path),
                collector_default_enabled=False,
            )
            collector = TeslaCollector(cfg)
            try:
                st = collector.get_status()
                self.assertTrue(st["enabled"])
                self.assertTrue(st["has_token"])
                self.assertEqual(st["region"], "cn")
                self.assertEqual(st["state"], "offline")
            finally:
                collector.close()

        asyncio.run(_verify_collector_recovery())


if __name__ == "__main__":
    unittest.main()
