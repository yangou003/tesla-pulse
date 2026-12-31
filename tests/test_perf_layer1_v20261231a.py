from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from backend import analytics
from backend.database import init_db


class TestLayer1PerfAndCaching(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_perf.db"
        init_db(self.db_path)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "INSERT OR REPLACE INTO cars (id, name, model, efficiency) VALUES (1, 'Demo', 'Model Y', 0.13825)"
        )
        self.conn.commit()
        analytics._clear_analytics_caches()

    def tearDown(self) -> None:
        analytics._clear_analytics_caches()
        try:
            self.conn.close()
        except Exception:
            pass
        # Ensure directory permissions restored before cleanup
        try:
            os.chmod(self.tmpdir.name, 0o755)
        except Exception:
            pass
        self.tmpdir.cleanup()

    def _seed_sample_drive(self, drive_id: int, start_iso: str, end_iso: str, base_pid: int) -> None:
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min,
                                start_rated_range_km, end_rated_range_km, outside_temp_avg)
            VALUES (?, 1, ?, ?, 15.0, 20, 350.0, 330.0, 18.0)
            """,
            (drive_id, start_iso, end_iso),
        )
        # 4 frames spaced 10s apart: +36kW, -18kW, +36kW, 0kW -> out=0.20 kWh, regen=0.05 kWh
        pts = [
            (base_pid, start_iso, 50.0, 36.0, 18.0),
            (base_pid + 1, start_iso[:-2] + "10", 65.0, -18.0, 18.0),
            (base_pid + 2, start_iso[:-2] + "20", 110.0, 36.0, 18.0),
            (base_pid + 3, start_iso[:-2] + "30", 110.0, 0.0, 18.0),
        ]
        for pid, ts, spd, pwr, ot in pts:
            self.conn.execute(
                """
                INSERT INTO positions (id, car_id, date, latitude, longitude, speed, power,
                                       battery_level, usable_battery_level, rated_battery_range_km,
                                       outside_temp, drive_id)
                VALUES (?, 1, ?, 31.2, 121.4, ?, ?, 80, 80, 340.0, ?, ?)
                """,
                (pid, ts, spd, pwr, ot, drive_id),
            )
        self.conn.commit()

    def test_singleflight_parked_drain_runs_once_under_concurrency(self) -> None:
        # Seed 2 drives separated by 4h parked gap
        self._seed_sample_drive(101, "2026-12-20 01:00:00", "2026-12-20 01:20:00", 1001)
        self._seed_sample_drive(102, "2026-12-20 05:20:00", "2026-12-20 05:40:00", 1011)

        calls = 0
        call_lock = threading.Lock()
        orig_fn = analytics._compute_parked_drain_full

        def slow_compute(*args, **kwargs):
            nonlocal calls
            with call_lock:
                calls += 1
            time.sleep(0.08)
            return orig_fn(*args, **kwargs)

        results: list[dict] = []
        errors: list[Exception] = []

        def worker():
            try:
                c = sqlite3.connect(str(self.db_path))
                c.row_factory = sqlite3.Row
                try:
                    results.append(analytics.get_parked_drain(c, car_id=1, days=30, limit=0))
                finally:
                    c.close()
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(analytics, "_compute_parked_drain_full", side_effect=slow_compute):
            threads = [threading.Thread(target=worker) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 5)
        self.assertEqual(calls, 1, "Singleflight lock must prevent concurrent cache stampede")

    def test_speed_efficiency_disk_cache_date_and_corruption_fallback(self) -> None:
        self._seed_sample_drive(201, "2026-12-25 02:00:00", "2026-12-25 02:20:00", 2001)
        res1 = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(res1["unique_drive_count"], 1)
        cache_file = Path(self.tmpdir.name) / ".cache_speed_eff_c1.json"
        self.assertTrue(cache_file.exists())

        # Verify no leftover .tmp files
        tmps = list(Path(self.tmpdir.name).glob("*.tmp"))
        self.assertEqual(tmps, [])

        payload = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema_version"], analytics._SPEED_EFF_CACHE_SCHEMA)
        self.assertEqual(payload["fingerprint"]["max_completed_drive_id"], 201)
        self.assertIn("today_local_date", payload)

        # Simulate stale calendar date -> must invalidate and rewrite with today's date
        payload["today_local_date"] = "2020-01-01"
        cache_file.write_text(json.dumps(payload), encoding="utf-8")
        analytics._SPEED_EFF_CACHE.clear()
        res2 = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(res2["unique_drive_count"], 1)
        payload2 = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertNotEqual(payload2["today_local_date"], "2020-01-01")

        # Corrupt JSON -> must silently degrade and recompute without raising
        cache_file.write_text("{corrupt-json", encoding="utf-8")
        analytics._SPEED_EFF_CACHE.clear()
        res3 = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(res3["unique_drive_count"], 1)

    def test_regen_incremental_cache_ignores_parked_positions_and_handles_readonly_dir(self) -> None:
        self._seed_sample_drive(301, "2026-12-26 02:00:00", "2026-12-26 02:20:00", 3001)
        r1 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertFalse(r1["cache_hit"])
        self.assertAlmostEqual(r1["regen_kwh"], 0.05, places=2)
        self.assertAlmostEqual(r1["drive_output_kwh"], 0.20, places=2)

        # Insert a parked position (drive_id IS NULL) -> MUST NOT bust regen cache
        self.conn.execute(
            """
            INSERT INTO positions (id, car_id, date, latitude, longitude, speed, power,
                                   battery_level, usable_battery_level, outside_temp, drive_id)
            VALUES (3999, 1, '2026-12-26 04:00:00', 31.2, 121.4, 0, 0, 79, 79, 15.0, NULL)
            """
        )
        self.conn.commit()
        r2 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertTrue(r2["cache_hit"])

        # Complete a new drive -> incremental update appends drive 302 cleanly
        self._seed_sample_drive(302, "2026-12-27 02:00:00", "2026-12-27 02:20:00", 4001)
        analytics._REGEN_STORE_CACHE.clear()
        r3 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertFalse(r3["cache_hit"])
        self.assertAlmostEqual(r3["regen_kwh"], 0.10, places=2)
        self.assertAlmostEqual(r3["drive_output_kwh"], 0.40, places=2)

        # Read-only cache directory -> atomic write fails silently without raising
        cache_file = Path(self.tmpdir.name) / ".cache_regen_drives_c1.json"
        if cache_file.exists():
            cache_file.unlink()
        os.chmod(self.tmpdir.name, 0o555)
        try:
            analytics._clear_analytics_caches()
            r4 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
            self.assertAlmostEqual(r4["regen_kwh"], 0.10, places=2)
        finally:
            os.chmod(self.tmpdir.name, 0o755)

    def test_soc_comparison_filters_streaming_skew_frames(self) -> None:
        # Within same hour: 3 Streaming frames (bl=95, usable=NULL) + 2 REST frames (bl=75, usable=75)
        self.conn.execute(
            """
            INSERT INTO positions (id, car_id, date, latitude, longitude, battery_level, usable_battery_level, outside_temp)
            VALUES
              (5001, 1, '2026-12-28 07:05:00', 31.2, 121.4, 95, NULL, NULL),
              (5002, 1, '2026-12-28 07:10:00', 31.2, 121.4, 95, NULL, NULL),
              (5003, 1, '2026-12-28 07:15:00', 31.2, 121.4, 95, NULL, NULL),
              (5004, 1, '2026-12-28 07:20:00', 31.2, 121.4, 75, 75, 5.0),
              (5005, 1, '2026-12-28 07:25:00', 31.2, 121.4, 75, 75, 5.0)
            """
        )
        self.conn.commit()
        res = analytics.get_soc_comparison(self.conn, days=7, car_id=1)
        self.assertEqual(len(res["points"]), 1)
        pt = res["points"][0]
        self.assertAlmostEqual(pt["battery_level"], 75.0, places=1)
        self.assertAlmostEqual(pt["usable_battery_level"], 75.0, places=1)
        self.assertAlmostEqual(pt["lock_diff"], 0.0, places=1)


if __name__ == "__main__":
    unittest.main()
