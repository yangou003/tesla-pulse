from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from backend import analytics
from backend.collector import TeslaCollector
from backend.config import AppConfig
from backend.database import (
    get_conn,
    get_setting,
    init_db,
    prune_audit_tables,
    set_setting,
)


class AuditAndP1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_audit_p1.db"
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
    # 1. Database Schema, Idempotent Migration & Settings Null Support
    # ------------------------------------------------------------------

    def test_audit_tables_and_idempotent_migration(self) -> None:
        # Simulate a legacy DB missing cost_locked and cost_note on charging_processes
        legacy_path = Path(self._tmpdir.name) / "legacy.db"
        legacy_conn = sqlite3.connect(str(legacy_path))
        legacy_conn.execute(
            """
            CREATE TABLE charging_processes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                start_date TEXT,
                end_date TEXT,
                charge_energy_added REAL,
                cost REAL,
                car_id INTEGER DEFAULT 1
            )
            """
        )
        legacy_conn.commit()
        legacy_conn.close()

        # Running init_db twice must idempotently add columns and audit tables
        c1 = init_db(legacy_path)
        c1.close()
        c2 = init_db(legacy_path)
        try:
            cols = {r[1] for r in c2.execute("PRAGMA table_info(charging_processes)").fetchall()}
            self.assertIn("cost_locked", cols)
            self.assertIn("cost_note", cols)

            tables = {
                r[0]
                for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertIn("collector_access_stats", tables)
            self.assertIn("wake_audit_events", tables)

            # Verify new_car_usable_kwh set & clear to None
            set_setting(c2, "new_car_usable_kwh", 60.5, is_secret=False, db_path=legacy_path)
            self.assertEqual(get_setting(c2, "new_car_usable_kwh", None, db_path=legacy_path), 60.5)
            set_setting(c2, "new_car_usable_kwh", None, is_secret=False, db_path=legacy_path)
            self.assertIsNone(get_setting(c2, "new_car_usable_kwh", None, db_path=legacy_path))
        finally:
            c2.close()

    # ------------------------------------------------------------------
    # 2. Buffered Access Stats Upsert & 30-Day Pruning
    # ------------------------------------------------------------------

    def test_buffered_access_stats_upsert_and_30d_prune(self) -> None:
        cfg = AppConfig(db_path=str(self.db_path), collector_default_enabled=False)
        collector = TeslaCollector(cfg)
        try:
            self.assertFalse(collector.get_status()["enabled"])
            bucket = "2026-12-26T02:10:00Z"
            collector._record_access_stat("vehicles_light", note="poll", minute_bucket=bucket)
            collector._record_access_stat("vehicles_light", note="poll", minute_bucket=bucket)
            collector._record_access_stat("vehicle_data_full", note="active", minute_bucket=bucket)
            collector._record_access_stat("stream_start", note="ws", minute_bucket=bucket)
            collector._record_access_stat("token_refresh", note="oauth", minute_bucket=bucket)

            asyncio.run(collector.flush_positions())

            # Second batch in the same minute bucket must increment via ON CONFLICT DO UPDATE
            collector._record_access_stat("vehicles_light", note="poll", minute_bucket=bucket)
            asyncio.run(collector.flush_positions())

            rows = {
                r["request_type"]: r["count"]
                for r in self.conn.execute(
                    "SELECT request_type, count FROM collector_access_stats WHERE minute_bucket = ?",
                    (bucket,),
                ).fetchall()
            }
            self.assertEqual(rows["vehicles_light"], 3)
            self.assertEqual(rows["vehicle_data_full"], 1)
            self.assertEqual(rows["stream_start"], 1)
            self.assertEqual(rows["token_refresh"], 1)

            # Insert old (> 30d) and recent records and verify pruning
            old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:00Z")
            new_ts = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:00Z")
            self.conn.execute(
                "INSERT INTO collector_access_stats (minute_bucket, request_type, count) VALUES (?, 'vehicles_light', 5)",
                (old_ts,),
            )
            self.conn.execute(
                "INSERT INTO collector_access_stats (minute_bucket, request_type, count) VALUES (?, 'vehicles_light', 2)",
                (new_ts,),
            )
            self.conn.execute(
                "INSERT INTO wake_audit_events (car_id, event_type, start_time, summary) VALUES (1, 'external_wake', ?, 'old')",
                (old_ts,),
            )
            self.conn.execute(
                "INSERT INTO wake_audit_events (car_id, event_type, start_time, summary) VALUES (1, 'external_wake', ?, 'new')",
                (new_ts,),
            )
            self.conn.commit()

            pruned = prune_audit_tables(self.conn, keep_days=30)
            self.assertGreaterEqual(pruned["collector_access_stats_deleted"], 1)
            self.assertGreaterEqual(pruned["wake_audit_events_deleted"], 1)

            rem_stats = self.conn.execute(
                "SELECT COUNT(*) FROM collector_access_stats WHERE minute_bucket = ?", (old_ts,)
            ).fetchone()[0]
            rem_new = self.conn.execute(
                "SELECT COUNT(*) FROM collector_access_stats WHERE minute_bucket = ?", (new_ts,)
            ).fetchone()[0]
            self.assertEqual(rem_stats, 0)
            self.assertEqual(rem_new, 1)
        finally:
            collector.close()

    # ------------------------------------------------------------------
    # 3. Collector Sleep-Block Reasons, External Wake Detection & Closure
    # ------------------------------------------------------------------

    def test_collector_sleep_blocked_external_wake_and_closure(self) -> None:
        async def _run() -> None:
            await self._run_collector_sleep_blocked_external_wake_and_closure()

        asyncio.run(_run())

    async def _run_collector_sleep_blocked_external_wake_and_closure(self) -> None:
        cfg = AppConfig(db_path=str(self.db_path), collector_default_enabled=False)
        collector = TeslaCollector(cfg)
        try:
            # Verify _get_sleep_block_reasons covers all required fields and ignores Off
            vdata_blocked = {
                "drive_state": {"shift_state": None, "speed": 0},
                "charge_state": {"charging_state": "Disconnected"},
                "vehicle_state": {
                    "sentry_mode": True,
                    "is_user_present": True,
                    "locked": True,
                    "df": 0,
                    "dr": 0,
                    "pf": 0,
                    "pr": 0,
                    "ft": 0,
                    "rt": 0,
                },
                "climate_state": {
                    "is_climate_on": True,
                    "is_preconditioning": True,
                    "climate_keeper_mode": "dog",
                    "cabin_overheat_protection": "On",
                },
            }
            reasons = collector._get_sleep_block_reasons(vdata_blocked)
            for expected in (
                "sentry_mode",
                "is_climate_on",
                "is_preconditioning",
                "climate_keeper_mode",
                "cabin_overheat_protection",
                "is_user_present",
            ):
                self.assertIn(expected, reasons)

            vdata_clean = {
                "drive_state": {"shift_state": None, "speed": 0},
                "charge_state": {"charging_state": "Disconnected"},
                "vehicle_state": {
                    "sentry_mode": False,
                    "is_user_present": False,
                    "locked": True,
                    "df": 0,
                    "dr": 0,
                    "pf": 0,
                    "pr": 0,
                    "ft": 0,
                    "rt": 0,
                },
                "climate_state": {
                    "is_climate_on": False,
                    "is_preconditioning": False,
                    "climate_keeper_mode": "off",
                    "cabin_overheat_protection": "Off",
                },
            }
            self.assertEqual(collector._get_sleep_block_reasons(vdata_clean), [])

            # Simulate asleep -> light-check sees online -> external_wake -> sleep_blocked -> asleep (closure + sleep_entered)
            collector._enabled = True
            collector._refresh_token = "test-refresh-token"
            collector._state = "asleep"
            collector._last_battery_level = 80.0
            collector._last_usable_battery_level = 78.0

            async def _fake_list_item() -> dict[str, Any]:
                return {"id": 1001, "state": "online"}

            data_step = {"n": 0}

            async def _fake_vehicle_data() -> dict[str, Any]:
                data_step["n"] += 1
                if data_step["n"] == 1:
                    # Parked, unoccupied, sentry_mode off -> confirms suspected external wake
                    return {
                        "state": "online",
                        "drive_state": {"shift_state": None, "speed": 0, "latitude": 41.8, "longitude": 123.4},
                        "charge_state": {
                            "charging_state": "Disconnected",
                            "battery_level": 79,
                            "usable_battery_level": 77,
                            "battery_range": 240.0,
                        },
                        "vehicle_state": {"sentry_mode": False, "is_user_present": False, "locked": True},
                        "climate_state": {
                            "is_climate_on": False,
                            "is_preconditioning": False,
                            "climate_keeper_mode": "off",
                            "cabin_overheat_protection": "Off",
                        },
                    }
                if data_step["n"] == 2:
                    # Sentry + cabin overheat turned on -> triggers sleep_blocked
                    return {
                        "state": "online",
                        "drive_state": {"shift_state": None, "speed": 0, "latitude": 41.8, "longitude": 123.4},
                        "charge_state": {
                            "charging_state": "Disconnected",
                            "battery_level": 78,
                            "usable_battery_level": 76,
                            "battery_range": 236.0,
                        },
                        "vehicle_state": {"sentry_mode": True, "is_user_present": False, "locked": True},
                        "climate_state": {
                            "is_climate_on": False,
                            "is_preconditioning": False,
                            "climate_keeper_mode": "off",
                            "cabin_overheat_protection": "On",
                        },
                    }
                # Step 3: vehicle reports asleep -> closes external_wake and logs sleep_entered
                return {"state": "asleep"}

            collector._fetch_vehicle_list_item = _fake_list_item  # type: ignore[method-assign]
            collector._fetch_vehicle_data = _fake_vehicle_data  # type: ignore[method-assign]

            # Tick 1: asleep light check sees online -> sets _pending_external_wake, transitions to online
            await collector.poll_once()
            # Tick 2: online vehicle_data -> confirms external_wake
            await collector.poll_once()
            # Tick 3: online vehicle_data with sentry + cabin_overheat -> records sleep_blocked
            await collector.poll_once()
            # Tick 4: vehicle reports asleep -> closes external_wake & records sleep_entered
            await collector.poll_once()
            await collector.flush_positions()

            events = [
                dict(r)
                for r in self.conn.execute(
                    "SELECT event_type, start_time, end_time, duration_min, start_battery_level, "
                    "end_battery_level, start_usable_battery_level, end_usable_battery_level, "
                    "block_reasons, is_suspected_external FROM wake_audit_events ORDER BY id ASC"
                ).fetchall()
            ]
            types = [e["event_type"] for e in events]
            self.assertIn("external_wake", types)
            self.assertIn("sleep_blocked", types)
            self.assertIn("sleep_entered", types)

            ext = next(e for e in events if e["event_type"] == "external_wake")
            self.assertEqual(ext["is_suspected_external"], 1)
            self.assertIsNotNone(ext["end_time"])
            self.assertIsNotNone(ext["duration_min"])
            self.assertEqual(ext["start_battery_level"], 80.0)
            self.assertEqual(ext["end_battery_level"], 78.0)
            self.assertEqual(ext["start_usable_battery_level"], 78.0)
            self.assertEqual(ext["end_usable_battery_level"], 76.0)

            blk = next(e for e in events if e["event_type"] == "sleep_blocked")
            blk_reasons = json.loads(blk["block_reasons"])
            self.assertIn("sentry_mode", blk_reasons)
            self.assertIn("cabin_overheat_protection", blk_reasons)
        finally:
            collector.close()

    # ------------------------------------------------------------------
    # 4. State Timeline & Access Self-Proof Stats
    # ------------------------------------------------------------------

    def test_state_timeline_and_access_stats(self) -> None:
        now_utc = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO states (state, start_date, end_date, car_id) VALUES ('asleep', '2026-12-26 00:00:00', '2026-12-26 08:00:00', 1)"
        )
        self.conn.execute(
            "INSERT INTO drives (start_date, end_date, distance, duration_min, car_id) VALUES ('2026-12-26 08:00:00', '2026-12-26 08:30:00', 22.5, 30, 1)"
        )
        self.conn.execute(
            "INSERT INTO charging_processes (start_date, end_date, charge_energy_added, start_battery_level, end_battery_level, car_id) "
            "VALUES ('2026-12-26 09:00:00', '2026-12-26 10:00:00', 15.0, 50, 75, 1)"
        )
        self.conn.execute(
            "INSERT INTO wake_audit_events (car_id, event_type, start_time, end_time, duration_min, start_battery_level, end_battery_level, "
            "start_usable_battery_level, end_usable_battery_level, is_suspected_external, summary) "
            "VALUES (1, 'external_wake', '2026-12-26T03:00:00Z', '2026-12-26T03:20:00Z', 20.0, 80, 79, 78, 77, 1, '第三方唤醒')"
        )
        self.conn.execute(
            "INSERT INTO collector_access_stats (minute_bucket, request_type, count, note) VALUES "
            "('2026-12-26T03:00:00Z', 'vehicles_light', 2, 'poll'), "
            "('2026-12-26T08:05:00Z', 'vehicle_data_full', 4, 'driving'), "
            "('2026-12-26T08:05:00Z', 'stream_start', 1, 'ws')"
        )
        self.conn.commit()

        tl = analytics.get_state_timeline(self.conn, hours=24, car_id=1, now_utc=now_utc)
        cats = {iv["category"] for iv in tl["intervals"]}
        self.assertTrue({"asleep", "driving", "charging", "external_wake"}.issubset(cats))
        self.assertEqual(tl["summary"]["external_wake_count"], 1)
        ext_iv = next(iv for iv in tl["intervals"] if iv["category"] == "external_wake")
        self.assertTrue(ext_iv["is_suspected_external"])
        self.assertEqual(ext_iv["battery_delta"], -1.0)
        self.assertEqual(ext_iv["usable_delta"], -1.0)

        acc = analytics.get_access_stats(self.conn, hours=24, now_utc=now_utc)
        self.assertEqual(acc["total_requests"], 7)
        self.assertEqual(acc["light_check_requests"], 2)
        self.assertEqual(acc["full_data_requests"], 4)
        self.assertEqual(acc["stream_sessions"], 1)
        self.assertEqual(acc["last_access_at"], "2026-12-26T08:05:00Z")

    # ------------------------------------------------------------------
    # 5. Parked Drain Fine-Grained Breakdown (incl. cold_lock) & Diagnostics
    # ------------------------------------------------------------------

    def test_parked_drain_breakdown_cold_lock_and_diagnostics(self) -> None:
        now_utc = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        # Activity 1: drive ending at T-40h (pos 1: soc=80, usable=78, temp=-12)
        # Activity 2: drive starting at T-30h (pos 2: soc=80, usable=72, temp=-14) -> cold_lock (non-real loss!)
        # Activity 3: drive starting at T-18h (pos 3->4: soc=70->64, sentry_mode in wake_audit_events)
        # Activity 4: drive starting at T-6h (pos 5->6: soc=60->56, external_wake in wake_audit_events)
        positions = [
            (1, "2026-12-24 20:00:00", 80, 78, 320.0, -12.0, 0, 0),
            (2, "2026-12-25 06:00:00", 80, 72, 320.0, -14.0, 0, 0),
            (3, "2026-12-25 07:00:00", 70, 68, 280.0, 5.0, 0, 0),
            (4, "2026-12-25 18:00:00", 64, 62, 256.0, 4.0, 0, 0),
            (5, "2026-12-25 19:00:00", 60, 60, 240.0, 10.0, 0, 0),
            (6, "2026-12-26 06:00:00", 56, 56, 224.0, 10.0, 0, 0),
        ]
        for pid, dt, soc, usable, rng, tmp, clim, htr in positions:
            self.conn.execute(
                "INSERT INTO positions (id, date, latitude, longitude, battery_level, usable_battery_level, "
                "rated_battery_range_km, outside_temp, is_climate_on, battery_heater_on, car_id) "
                "VALUES (?, ?, 41.8, 123.4, ?, ?, ?, ?, ?, ?, 1)",
                (pid, dt, soc, usable, rng, tmp, clim, htr),
            )

        drives = [
            (1, "2026-12-24 19:00:00", "2026-12-24 20:00:00", 1, 1, 320.0, 320.0, -12.0),
            (2, "2026-12-25 06:00:00", "2026-12-25 07:00:00", 2, 3, 320.0, 280.0, -14.0),
            (3, "2026-12-25 18:00:00", "2026-12-25 19:00:00", 4, 5, 256.0, 240.0, 4.0),
            (4, "2026-12-26 06:00:00", "2026-12-26 07:00:00", 6, 6, 224.0, 210.0, 10.0),
        ]
        for did, sd, ed, sp, ep, sr, er, tmp in drives:
            self.conn.execute(
                "INSERT INTO drives (id, start_date, end_date, start_position_id, end_position_id, "
                "start_rated_range_km, end_rated_range_km, outside_temp_avg, distance, duration_min, car_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 15.0, 60, 1)",
                (did, sd, ed, sp, ep, sr, er, tmp),
            )

        # States: low sleep ratio (~40% asleep, 60% online)
        self.conn.execute(
            "INSERT INTO states (state, start_date, end_date, car_id) VALUES "
            "('asleep', '2026-12-24 20:00:00', '2026-12-25 06:00:00', 1), "
            "('online', '2026-12-25 07:00:00', '2026-12-25 18:00:00', 1), "
            "('online', '2026-12-25 19:00:00', '2026-12-26 06:00:00', 1)"
        )
        # Wake audit events: sentry_mode during gap 2, external_wake during gap 3
        self.conn.execute(
            "INSERT INTO wake_audit_events (car_id, event_type, start_time, end_time, duration_min, block_reasons, is_suspected_external) VALUES "
            "(1, 'sleep_blocked', '2026-12-25T10:00:00Z', '2026-12-25T11:00:00Z', 60.0, '[\"sentry_mode\"]', 0), "
            "(1, 'external_wake', '2026-12-26T01:00:00Z', '2026-12-26T01:30:00Z', 30.0, '[]', 1)"
        )
        self.conn.commit()

        drain = analytics.get_parked_drain(self.conn, car_id=1, limit=50)
        self.assertEqual(len(drain["events"]), 3)
        by_cause = {e["breakdown_cause"]: e for e in drain["events"]}
        self.assertIn("cold_lock", by_cause)
        self.assertIn("sentry_mode", by_cause)
        self.assertIn("awake_external", by_cause)

        cold_ev = by_cause["cold_lock"]
        self.assertFalse(cold_ev["is_real_loss"])
        self.assertEqual(cold_ev["cold_lock_pct"], 6)
        self.assertEqual(drain["summary"]["real_drain_pct"], 10)  # 6% sentry + 4% external
        self.assertEqual(drain["summary"]["cold_lock_total_pct"], 6)
        for key in ("sleep_baseline", "sentry_mode", "climate_precond", "cabin_overheat", "cold_lock", "awake_external"):
            self.assertIn(key, drain["breakdown"])
            self.assertIn(key, drain["summary"]["breakdown"])

        diag = analytics.get_drain_diagnostics(self.conn, days=7, car_id=1, now_utc=now_utc)
        self.assertIn(diag["status"], {"warning", "attention"})
        self.assertLess(diag["score"], 80)
        check_keys = {c["key"] for c in diag["checks"]}
        self.assertEqual(check_keys, {"sleep_timeout", "low_sleep_ratio", "external_wake", "high_daily_drain"})
        self.assertEqual(len(diag["vehicle_checklist"]), 4)

    # ------------------------------------------------------------------
    # 6. Battery Health: New Car Usable kWh Calibration + 10-Sample MA
    # ------------------------------------------------------------------

    def test_battery_health_calibration_and_ma_window(self) -> None:
        # 11 normal full charges (435 -> 405 km) + 1 sub-zero outlier
        base_dt = datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone.utc)
        for idx in range(11):
            ts = (base_dt + timedelta(days=idx * 10)).strftime("%Y-%m-%d %H:%M:%S")
            rated = 435.0 - idx * 3.0
            self.conn.execute(
                "INSERT INTO charging_processes (start_date, end_date, end_battery_level, end_rated_range_km, outside_temp_avg, car_id) "
                "VALUES (?, ?, 100, ?, 15.0, 1)",
                (ts, ts, rated),
            )
        # Sub-zero outlier should be filtered
        self.conn.execute(
            "INSERT INTO charging_processes (start_date, end_date, end_battery_level, end_rated_range_km, outside_temp_avg, car_id) "
            "VALUES ('2026-06-01 08:00:00', '2026-06-01 09:00:00', 100, 350.0, -10.0, 1)"
        )
        self.conn.commit()

        bh5 = analytics.get_battery_health(self.conn, car_id=1, ma_window=5)
        bh10 = analytics.get_battery_health(self.conn, car_id=1, ma_window=10)
        self.assertEqual(bh5["ma_window"], 5)
        self.assertEqual(bh10["ma_window"], 10)
        self.assertEqual(bh5["cold_outliers_count"], 1)
        self.assertEqual(bh5["calibration_mode"], "range_baseline")
        self.assertEqual(len(bh5["ma_series"]), 11)
        # Last MA-10 value should be higher than MA-5 value on a declining series
        self.assertGreater(bh10["ma_series"][-1]["moving_avg_range_km"], bh5["ma_series"][-1]["moving_avg_range_km"])

        # Calibrate new_car_usable_kwh = 66.0 in app_settings
        set_setting(self.conn, "new_car_usable_kwh", 66.0, is_secret=False, db_path=self.db_path)
        bh_cal = analytics.get_battery_health(self.conn, car_id=1, ma_window=10)
        self.assertEqual(bh_cal["calibration_mode"], "usable_kwh")
        self.assertEqual(bh_cal["new_car_usable_kwh"], 66.0)
        expected_deg = round((1.0 - bh_cal["current_usable_kwh"] / 66.0) * 100.0, 2)
        self.assertAlmostEqual(bh_cal["degradation_pct"], expected_deg, places=2)

        # Clear calibration -> falls back to range_baseline
        set_setting(self.conn, "new_car_usable_kwh", None, is_secret=False, db_path=self.db_path)
        bh_reset = analytics.get_battery_health(self.conn, car_id=1, ma_window=5)
        self.assertIsNone(bh_reset["new_car_usable_kwh"])
        self.assertEqual(bh_reset["calibration_mode"], "range_baseline")

    # ------------------------------------------------------------------
    # 7. Charge Cost Lock Protected from Geofence Recalculation
    # ------------------------------------------------------------------

    def test_charge_cost_lock_protected_from_recalculate(self) -> None:
        self.conn.execute(
            "INSERT INTO geofences (id, name, latitude, longitude, radius, cost_per_unit, session_fee, billing_type, tariff_mode) "
            "VALUES (1, '家充', 41.8000, 123.4000, 100.0, 0.50, 0.0, 'per_kwh', 'flat')"
        )
        self.conn.execute(
            "INSERT INTO positions (id, date, latitude, longitude, car_id) VALUES (10, '2026-12-20 12:00:00', 41.8000, 123.4000, 1)"
        )
        self.conn.execute(
            "INSERT INTO charging_processes (id, start_date, end_date, charge_energy_added, cost, cost_locked, cost_note, position_id, car_id) VALUES "
            "(1, '2026-12-20 12:00:00', '2026-12-20 14:00:00', 20.0, 35.0, 1, '实付含服务费', 10, 1), "
            "(2, '2026-12-21 12:00:00', '2026-12-21 14:00:00', 20.0, 99.0, 0, NULL, 10, 1)"
        )
        self.conn.commit()

        res = analytics.recalculate_geofence_costs(self.db_path, car_id=1)
        self.assertEqual(res["charges_skipped_locked"], 1)
        self.assertEqual(res["charges_updated"], 1)

        c1 = self.conn.execute("SELECT cost, cost_locked, cost_note FROM charging_processes WHERE id = 1").fetchone()
        c2 = self.conn.execute("SELECT cost, cost_locked, geofence_id FROM charging_processes WHERE id = 2").fetchone()
        self.assertEqual(c1["cost"], 35.0)
        self.assertEqual(c1["cost_locked"], 1)
        self.assertEqual(c1["cost_note"], "实付含服务费")
        self.assertAlmostEqual(c2["cost"], 10.0, places=2)
        self.assertEqual(c2["geofence_id"], 1)

        listed = analytics.list_charges(self.conn, car_id=1)
        item1 = next(x for x in listed["items"] if x["id"] == 1)
        self.assertTrue(item1["cost_locked"])
        self.assertEqual(item1["cost_note"], "实付含服务费")

        detail1 = analytics.get_charge_detail(self.conn, charge_id=1)
        self.assertIsNotNone(detail1)
        assert detail1 is not None
        self.assertTrue(detail1["charge"]["cost_locked"])
        self.assertEqual(detail1["charge"]["cost_note"], "实付含服务费")

    # ------------------------------------------------------------------
    # 8. Speed Efficiency, Charge SOC Distribution, Ascent/Descent & DB Stats
    # ------------------------------------------------------------------

    def test_speed_efficiency_soc_distribution_elevation_and_db_stats(self) -> None:
        # Drives across 3 speed buckets: 20 km/h (0-30), 60 km/h (50-70), 120 km/h (110+)
        self.conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, start_rated_range_km, end_rated_range_km, car_id) VALUES "
            "(101, '2026-12-20 08:00:00', '2026-12-20 08:30:00', 10.0, 30, 300.0, 290.0, 1), "
            "(102, '2026-12-20 09:00:00', '2026-12-20 09:30:00', 30.0, 30, 290.0, 260.0, 1), "
            "(103, '2026-12-20 10:00:00', '2026-12-20 10:30:00', 60.0, 30, 260.0, 180.0, 1)"
        )
        # Positions for drive 101 with normal elevation + single-point spike (500m) that must be filtered
        elev_pts = [
            ("2026-12-20 08:00:00", 100.0),
            ("2026-12-20 08:05:00", 130.0),  # +30
            ("2026-12-20 08:10:00", 500.0),  # spike > 100m -> ignored
            ("2026-12-20 08:15:00", 120.0),  # -10 from 130
            ("2026-12-20 08:20:00", None),   # missing -> ignored
            ("2026-12-20 08:25:00", 145.0),  # +25 from 120
        ]
        for dt, elev in elev_pts:
            self.conn.execute(
                "INSERT INTO positions (date, latitude, longitude, elevation, drive_id, car_id) "
                "VALUES (?, 41.8, 123.4, ?, 101, 1)",
                (dt, elev),
            )

        # Charges for SOC distribution
        self.conn.execute(
            "INSERT INTO charging_processes (start_date, end_date, start_battery_level, end_battery_level, charge_energy_added, car_id) VALUES "
            "('2026-12-20 12:00:00', '2026-12-20 14:00:00', 15, 100, 50.0, 1), "
            "('2026-12-21 12:00:00', '2026-12-21 13:00:00', 45, 85, 24.0, 1)"
        )
        self.conn.commit()

        spd = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(spd["total_drives_analyzed"], 3)
        b_map = {b["bucket"]: b for b in spd["buckets"]}
        self.assertEqual(b_map["0-30"]["drive_count"], 1)
        self.assertEqual(b_map["50-70"]["drive_count"], 1)
        self.assertEqual(b_map["110+"]["drive_count"], 1)
        self.assertEqual(b_map["110+"]["avg_wh_per_km"], 200.0)  # 80 * 0.15 * 1000 / 60

        soc = analytics.get_charge_soc_distribution(self.conn, car_id=1)
        self.assertEqual(soc["total_charges"], 2)
        self.assertEqual(soc["avg_start_soc"], 30.0)
        self.assertEqual(soc["avg_end_soc"], 92.5)
        self.assertEqual(soc["full_charge_count"], 1)
        self.assertEqual(soc["full_charge_ratio_pct"], 50.0)
        self.assertEqual(len(soc["bins"]), 10)
        self.assertEqual(soc["bins"][1]["start_count"], 1)  # 10-20%
        self.assertEqual(soc["bins"][9]["end_count"], 1)    # 90-100%

        detail = analytics.get_drive_detail(self.conn, drive_id=101)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["drive"]["ascent_m"], 55.0)
        self.assertEqual(detail["drive"]["descent_m"], 10.0)
        self.assertEqual(detail["summary"]["ascent_m"], 55.0)
        self.assertEqual(detail["summary"]["descent_m"], 10.0)

        db_stats = analytics.get_database_stats(self.conn, db_path=self.db_path)
        self.assertGreater(db_stats["db_size_bytes"], 0)
        self.assertEqual(len(db_stats["tables"]), 13)
        self.assertEqual(db_stats["counts"]["drives"], 3)
        self.assertEqual(db_stats["counts"]["charging_processes"], 2)
        self.assertEqual(db_stats["counts"]["positions"], 6)

    def test_parked_drain_phase_split_reconciliation_and_three_states(self) -> None:
        # Old gap > 60 days earlier to verify days=30 excludes it while days=90 / days=0 includes it
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, battery_heater_on, outside_temp) VALUES "
            "(1901, 1, '2026-10-01 10:00:00', 80, 80, 320.0, 0, 0, 12.0), "
            "(1902, 1, '2026-10-01 18:00:00', 78, 78, 312.0, 0, 0, 10.0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(191, 1, '2026-10-01 09:30:00', '2026-10-01 10:00:00', 1901, 1901, 330.0, 320.0), "
            "(192, 1, '2026-10-01 18:00:00', '2026-10-01 18:30:00', 1902, 1902, 312.0, 300.0)"
        )
        # Gap 1: Drive 201 ends 2026-12-25 13:28 UTC (21:28 local), Drive 202 starts 2026-12-26 03:20 UTC (11:20 local)
        # - Idle segment [13:28 -> 03:08]: SOC 80->80 (0%), usable 80->77 (-3%, cold lock), range 320.0->313.8 (-6.2 km) -> cold_lock row
        # - Preheat segment [03:08 -> 03:20]: SOC 80->79 (-1%), usable 77->76 (-1%), range 313.8->311.6 (-2.2 km) -> climate_precond row
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, battery_heater_on, outside_temp) VALUES "
            "(2001, 1, '2026-12-25 13:28:00', 80, 80, 320.0, 0, 0, -5.0), "
            "(2002, 1, '2026-12-26 03:07:00', 80, 77, 313.8, 0, 0, -8.0), "
            "(2003, 1, '2026-12-26 03:08:00', 80, 77, 313.8, 1, 0, -8.0), "
            "(2004, 1, '2026-12-26 03:20:00', 79, 76, 311.6, 1, 0, -7.0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(201, 1, '2026-12-25 13:00:00', '2026-12-25 13:28:00', 2001, 2001, 330.0, 320.0), "
            "(202, 1, '2026-12-26 03:20:00', '2026-12-26 03:40:00', 2004, 2005, 311.6, 300.0)"
        )
        # Gap 2: zero-loss idle + preheat (idle has 0% SOC, 0% usable, 0.2 km drop < 0.5 km -> idle MUST be filtered out!)
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, outside_temp) VALUES "
            "(2005, 1, '2026-12-26 03:40:00', 79, 79, 300.0, 0, -6.0), "
            "(2006, 1, '2026-12-26 06:29:00', 79, 79, 299.8, 0, -6.0), "
            "(2007, 1, '2026-12-26 06:30:00', 79, 79, 299.8, 1, -6.0), "
            "(2008, 1, '2026-12-26 06:40:00', 78, 78, 296.0, 1, -6.0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(203, 1, '2026-12-26 06:40:00', '2026-12-26 07:00:00', 2008, 2008, 296.0, 290.0)"
        )
        # States inside gap 1: offline, asleep, online
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-25 13:28:00', '2026-12-26 02:00:00'), "
            "(1, 'asleep',  '2026-12-26 02:00:00', '2026-12-26 02:40:00'), "
            "(1, 'suspending', '2026-12-26 02:40:00', '2026-12-26 03:20:00')"
        )
        self.conn.commit()

        # Check 30-day window excludes 2026-10-01 gap
        drain30 = analytics.get_parked_drain(self.conn, car_id=1, limit=0, days=30)
        self.assertEqual(drain30["days"], 30)
        # Gap 1 -> 2 rows (idle cold_lock + preheat climate_precond); Gap 2 -> 1 row (zero-loss idle filtered, preheat kept)
        self.assertEqual(len(drain30["events"]), 3)
        bd30 = drain30["breakdown"]
        self.assertEqual(sum(int(v["event_count"]) for v in bd30.values()), len(drain30["events"]))
        self.assertEqual(round(sum(float(v["share_pct"]) for v in bd30.values() if v["is_real_loss"]), 1), 100.0)
        self.assertEqual(bd30["climate_precond"]["event_count"], 2)
        self.assertEqual(bd30["climate_precond"]["total_drain_pct"], 2)
        self.assertEqual(bd30["cold_lock"]["event_count"], 1)
        self.assertEqual(bd30["cold_lock"]["total_drain_pct"], 3)

        # Verify 100% row-to-card reconciliation for every cause
        for cause_key, card in bd30.items():
            matched = [e for e in drain30["events"] if e["breakdown_cause"] == cause_key]
            self.assertEqual(len(matched), card["event_count"])
            if cause_key == "cold_lock":
                self.assertEqual(sum(int(e["cold_lock_pct"]) for e in matched), card["total_drain_pct"])
            else:
                self.assertEqual(sum(max(0, int(e["drain_pct"] or 0)) for e in matched), card["total_drain_pct"])
            self.assertAlmostEqual(
                round(sum(max(0.0, float(e["drain_km"] or 0.0)) for e in matched), 2),
                card["total_drain_km"],
                places=2,
            )

        # Check all-history / 90-day window includes 2026-10-01 gap
        drain90 = analytics.get_parked_drain(self.conn, car_id=1, limit=0, days=90)
        self.assertEqual(len(drain90["events"]), 4)
        self.assertEqual(drain90["breakdown"]["sleep_baseline"]["event_count"], 1)
        self.assertEqual(drain90["breakdown"]["sleep_baseline"]["total_drain_pct"], 2)
        drain_all = analytics.get_parked_drain(self.conn, car_id=1, limit=0, days=0)
        self.assertEqual(len(drain_all["events"]), 4)

        # Verify limit slices returned events only while summary remains full-window
        drain_lim = analytics.get_parked_drain(self.conn, car_id=1, limit=2, days=30)
        self.assertEqual(len(drain_lim["events"]), 2)
        self.assertTrue(drain_lim["has_more"])
        self.assertEqual(drain_lim["total_events"], 3)
        self.assertEqual(drain_lim["summary"]["total_events"], 3)

        # Verify 9-state timeline dictionary (includes sentry_mode & preheat_prep; no 'suspending' key)
        self.assertNotIn("suspending", analytics.TIMELINE_CATEGORY_LABELS)
        self.assertIn("sentry_mode", analytics.TIMELINE_CATEGORY_LABELS)
        self.assertIn("preheat_prep", analytics.TIMELINE_CATEGORY_LABELS)
        self.assertEqual(len(analytics.TIMELINE_CATEGORY_LABELS), 11)
        tl = analytics.get_state_timeline(
            self.conn,
            hours=24,
            car_id=1,
            now_utc=datetime(2026, 12, 26, 7, 0, 0, tzinfo=timezone.utc),
        )
        self.assertNotIn("suspending", tl["summary"]["by_category"])
        self.assertEqual(set(tl["summary"]["by_category"].keys()), set(analytics.TIMELINE_CATEGORY_LABELS.keys()))
        self.assertGreater(tl["summary"]["by_category"]["online"]["minutes"], 0)

    def test_sentry_inference_diagnostics_formula_and_timeline_soc_reconciliation(self) -> None:
        # Scenario A: 2026-12-25 00:44:35 ~ 09:12:50 (8.47h, offline 97m + online 400m, sentry_mode=NULL, ~210W, -2% SOC)
        # -> MUST infer sentry_mode (sentry_inferred=True)
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, sentry_mode) VALUES "
            "(3001, 1, '2026-12-25 00:44:34.453', 29, 28, 115.73, 0, NULL), "
            "(3010, 1, '2026-12-25 02:33:10.474', 29, 28, 115.00, 0, NULL), "
            "(3002, 1, '2026-12-25 04:22:41.816', 28, 27, 110.37, 0, NULL), "
            "(3003, 1, '2026-12-25 07:02:31.032', 27, 26, 106.33, 0, NULL), "
            "(3004, 1, '2026-12-25 09:12:50.515', 27, 25, 102.85, 0, NULL)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(301, 1, '2026-12-24 23:32:25', '2026-12-25 00:44:35', 3001, 3001, 184.88, 115.73), "
            "(302, 1, '2026-12-25 09:12:50', '2026-12-25 09:35:54', 3004, 3004, 102.85, 76.23)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'online',  '2026-12-24 23:26:30', '2026-12-25 00:56:18'), "
            "(1, 'offline', '2026-12-25 00:56:18', '2026-12-25 02:33:10'), "
            "(1, 'online',  '2026-12-25 02:33:10', '2026-12-25 09:36:54')"
        )
        # Scenario B: low-power online hang (10h, 1% drop = 0.10%/h, ~80W) -> MUST stay awake_external
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, sentry_mode) VALUES "
            "(3005, 1, '2026-12-26 00:00:00', 70, 70, 280.0, 0, NULL), "
            "(3006, 1, '2026-12-26 10:00:00', 69, 69, 274.7, 0, NULL)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(303, 1, '2026-12-25 23:40:00', '2026-12-26 00:00:00', 3005, 3005, 290.0, 280.0), "
            "(304, 1, '2026-12-26 10:00:00', '2026-12-26 10:20:00', 3006, 3006, 274.7, 265.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'online', '2026-12-26 00:00:00', '2026-12-26 10:00:00')"
        )
        # Scenario C: real sentry_mode=1 -> sentry_mode with sentry_inferred=False
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on, sentry_mode) VALUES "
            "(3007, 1, '2026-12-26 12:00:00', 65, 65, 260.0, 0, 1), "
            "(3008, 1, '2026-12-26 14:00:00', 64, 64, 255.0, 0, 1)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(305, 1, '2026-12-26 11:40:00', '2026-12-26 12:00:00', 3007, 3007, 265.0, 260.0), "
            "(306, 1, '2026-12-26 14:00:00', '2026-12-26 14:20:00', 3008, 3008, 255.0, 250.0)"
        )
        self.conn.commit()

        drain = analytics.get_parked_drain(self.conn, car_id=1, days=30, limit=0)
        by_start = {e["start_date"]: e for e in drain["events"]}

        ev_a = by_start["2026-12-25 02:33:10"]
        self.assertEqual(ev_a["breakdown_cause"], "sentry_mode")
        self.assertTrue(ev_a["sentry_inferred"])
        self.assertEqual(ev_a["drain_pct"], 2)
        self.assertEqual(ev_a["filtered_idle_type"], "deep_sleep")
        self.assertAlmostEqual(ev_a["filtered_idle_hours"], 1.81, places=1)
        self.assertTrue(ev_a["is_split_child"])

        ev_b = by_start["2026-12-26 00:00:00"]
        self.assertEqual(ev_b["breakdown_cause"], "awake_external")
        self.assertFalse(ev_b["sentry_inferred"])

        ev_c = by_start["2026-12-26 12:00:00"]
        self.assertEqual(ev_c["breakdown_cause"], "sentry_mode")
        self.assertFalse(ev_c["sentry_inferred"])

        # Diagnostics score formula strictly matches deductions & exempts sentry_mode (3%)
        diag = analytics.get_drain_diagnostics(
            self.conn,
            days=7,
            car_id=1,
            now_utc=datetime(2026, 12, 26, 15, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(diag["metrics"]["sentry_drain_pct"], 3.0)
        deduct_sum = sum(int(x["points"]) for x in diag["score_breakdown"])
        self.assertEqual(diag["total_deduction"], deduct_sum)
        self.assertEqual(diag["score"], max(0, diag["base_score"] - deduct_sum))

        # Timeline continuous SOC slices inside Scenario A MUST telescope to -2% and 508.3 min
        tl = analytics.get_state_timeline(
            self.conn,
            hours=168,
            car_id=1,
            now_utc=datetime(2026, 12, 26, 15, 0, 0, tzinfo=timezone.utc),
        )
        park_slices = [
            iv for iv in tl["intervals"]
            if iv["category"] in {"offline", "asleep", "sentry_mode", "online"}
            and iv["start"] >= "2026-12-25T00:44:00Z"
            and iv["end"] <= "2026-12-25T09:13:00Z"
        ]
        self.assertEqual(len(park_slices), 3)
        self.assertEqual(park_slices[-1]["category"], "sentry_mode")
        self.assertEqual(sum(int(s["battery_delta"] or 0) for s in park_slices), -2)
        self.assertAlmostEqual(sum(float(s["duration_min"]) for s in park_slices), 508.3, places=0)
        # Verify continuous rated range anchoring & telescoping delta across the 3 parked slices
        self.assertAlmostEqual(park_slices[0]["start_rated_range_km"], 115.73, places=2)
        self.assertAlmostEqual(park_slices[-1]["end_rated_range_km"], 102.85, places=2)
        self.assertAlmostEqual(
            sum(float(s["range_delta"] or 0.0) for s in park_slices),
            round(102.85 - 115.73, 2),
            places=2,
        )
        # Verify range fields exist on all intervals (backward-compatible extension)
        for iv in tl["intervals"]:
            self.assertIn("start_rated_range_km", iv)
            self.assertIn("end_rated_range_km", iv)
            self.assertIn("range_delta", iv)

    def test_preheat_guards_power_cap_rebound_and_kwh_reconciliation(self) -> None:
        # 1) Departure < 2 min brief wake climate (7s) MUST NOT split into preheat
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on) VALUES "
            "(4001, 1, '2026-12-25 13:28:08', 58, 56, 236.0, 0), "
            "(4002, 1, '2026-12-26 03:20:07', 58, 56, 227.6, 1), "
            "(4003, 1, '2026-12-26 03:20:14', 58, 56, 227.6, 1)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(401, 1, '2026-12-25 13:10:00', '2026-12-25 13:28:08', 4001, 4001, 245.0, 236.0), "
            "(402, 1, '2026-12-26 03:20:14', '2026-12-26 03:30:00', 4003, 4003, 227.6, 220.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-25 13:40:00', '2026-12-26 03:20:07'), "
            "(1, 'online',  '2026-12-26 03:20:07', '2026-12-26 03:30:00')"
        )

        # 2) Post-park brief climate followed by long sleep (>50%) MUST NOT be classified as climate_precond
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on) VALUES "
            "(4011, 1, '2026-12-18 12:38:40', 72, 71, 290.0, 0), "
            "(4012, 1, '2026-12-18 12:41:52', 72, 71, 288.5, 1), "
            "(4013, 1, '2026-12-19 04:48:18', 71, 70, 285.0, 0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(403, 1, '2026-12-18 12:20:00', '2026-12-18 12:38:40', 4011, 4011, 300.0, 290.0), "
            "(404, 1, '2026-12-19 04:48:18', '2026-12-19 05:10:00', 4013, 4013, 285.0, 275.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'asleep', '2026-12-18 12:50:00', '2026-12-19 04:46:00')"
        )

        # 3) Real short preheat (3 min = 180s < 5 min) -> splits cleanly AND intercepts bogus power (is_short_recalc=True)
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on) VALUES "
            "(4021, 1, '2026-12-20 13:00:00', 60, 60, 240.0, 0), "
            "(4022, 1, '2026-12-20 22:56:59', 60, 60, 240.0, 0), "
            "(4023, 1, '2026-12-20 22:57:00', 60, 60, 240.0, 1), "
            "(4024, 1, '2026-12-20 23:00:00', 58, 58, 230.0, 1)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(405, 1, '2026-12-20 12:40:00', '2026-12-20 13:00:00', 4021, 4021, 250.0, 240.0), "
            "(406, 1, '2026-12-20 23:00:00', '2026-12-20 23:20:00', 4024, 4024, 230.0, 220.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-20 13:10:00', '2026-12-20 22:57:00')"
        )

        # 4) Warm-up SOC rebound (19% -> 20%, drain_km = 1.5 km) -> drain_pct=0, soc_rebound_pct=1, exact 0-error sum
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, is_climate_on) VALUES "
            "(4031, 1, '2026-12-10 01:26:20', 19, 19, 80.0, 0), "
            "(4032, 1, '2026-12-10 05:57:20', 20, 20, 78.5, 0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(407, 1, '2026-12-10 01:00:00', '2026-12-10 01:26:20', 4031, 4031, 90.0, 80.0), "
            "(408, 1, '2026-12-10 05:57:20', '2026-12-10 06:20:00', 4032, 4032, 78.5, 70.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-10 01:35:00', '2026-12-10 05:56:00')"
        )
        self.conn.commit()

        drain = analytics.get_parked_drain(self.conn, car_id=1, days=30, limit=0)
        events = drain["events"]

        # Verify (1): full overnight sleep_baseline, NO preheat split
        ev1_list = [e for e in events if e["start_date"].startswith("2026-12-25 13:28")]
        self.assertEqual(len(ev1_list), 1)
        self.assertEqual(ev1_list[0]["breakdown_cause"], "sleep_baseline")
        self.assertEqual(ev1_list[0]["segment_type"], "full")
        self.assertAlmostEqual(ev1_list[0]["drain_km"], 8.4, places=1)
        self.assertFalse(ev1_list[0]["is_short_recalc"])
        self.assertGreater(ev1_list[0]["avg_drain_watts"], 0)

        # Verify (2): brief post-park climate + long sleep -> sleep_baseline, NOT climate_precond
        ev2_list = [e for e in events if e["start_date"].startswith("2026-12-18 12:38")]
        self.assertEqual(len(ev2_list), 1)
        self.assertEqual(ev2_list[0]["breakdown_cause"], "sleep_baseline")

        # Verify (3): 3-min preheat splits cleanly, filters 9.95h idle, and intercepts power
        ev3_list = [e for e in events if e["start_date"].startswith("2026-12-20 22:57")]
        self.assertEqual(len(ev3_list), 1)
        ev3 = ev3_list[0]
        self.assertEqual(ev3["breakdown_cause"], "climate_precond")
        self.assertEqual(ev3["segment_type"], "preheat")
        self.assertTrue(ev3["is_short_recalc"])
        self.assertIsNone(ev3["avg_drain_watts"])
        self.assertIsNone(ev3["drain_pct_per_hour"])
        self.assertEqual(ev3["filtered_idle_type"], "idle")
        self.assertAlmostEqual(ev3["filtered_idle_hours"], 9.95, places=1)

        # Verify (4): warm-up SOC rebound clamped to 0 drain_pct, soc_rebound_pct=1
        ev4_list = [e for e in events if e["start_date"].startswith("2026-12-10 01:26")]
        self.assertEqual(len(ev4_list), 1)
        self.assertEqual(ev4_list[0]["drain_pct"], 0)
        self.assertEqual(ev4_list[0]["soc_rebound_pct"], 1)

        # Verify exact 0-error reconciliation between rows & cards for every category + approx_kwh present
        bd = drain["breakdown"]
        cap_kwh = drain["summary"]["usable_capacity_kwh"]
        for cause_key, card in bd.items():
            c_rows = [e for e in events if e["breakdown_cause"] == cause_key]
            self.assertEqual(len(c_rows), card["event_count"])
            if cause_key == "cold_lock":
                self.assertEqual(sum(e["cold_lock_pct"] for e in c_rows), card["total_drain_pct"])
            else:
                self.assertEqual(sum(e["drain_pct"] or 0 for e in c_rows), card["total_drain_pct"])
        real_row_sum = sum(e["drain_pct"] or 0 for e in events if e["is_real_loss"])
        self.assertEqual(real_row_sum, drain["summary"]["real_drain_pct"])
        self.assertEqual(ev3["approx_kwh"], round((2 / 100.0) * cap_kwh, 2))

    def test_streaming_frame_backfill_cold_lock_and_filtered_idle_breakdown(self) -> None:
        # 1) Streaming start frame (NULL usable/range/temp) with nearby complete frames MUST backfill & hit cold_lock
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp, is_climate_on) VALUES "
            "(5001, 1, '2026-12-25 13:28:08.95', 58, 58, 236.09, -14.0, 1), "
            "(5002, 1, '2026-12-26 03:20:07.274', 58, 56, 227.69, -12.5, 1), "
            "(5003, 1, '2026-12-26 03:20:14.308', 58, NULL, NULL, NULL, NULL), "
            "(5004, 1, '2026-12-26 03:20:14.556', 58, 56, 227.69, -12.5, 1)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(501, 1, '2026-12-25 13:14:39', '2026-12-25 13:28:08.95', 5001, 5001, 241.14, 236.09), "
            "(502, 1, '2026-12-26 03:20:14.308', '2026-12-26 03:26:31', 5003, 5004, 227.69, 219.45)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-25 13:41:17', '2026-12-26 03:20:07')"
        )

        # 2) Leading zero-loss online (11m43s = 0.19h) + deep_sleep (1h36m52s = 1.61h) before sentry drain
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp, is_climate_on, sentry_mode) VALUES "
            "(5011, 1, '2026-12-25 00:44:35.642', 29, 28, 115.73, -16.0, 0, NULL), "
            "(5012, 1, '2026-12-25 02:33:10.474', 29, 28, 115.00, -15.5, 0, NULL), "
            "(5013, 1, '2026-12-25 09:12:50.302', 27, NULL, NULL, NULL, NULL, NULL), "
            "(5014, 1, '2026-12-25 09:12:50.515', 27, 25, 102.85, -15.0, 0, NULL)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(503, 1, '2026-12-24 23:32:25', '2026-12-25 00:44:35.642', 5011, 5011, 184.88, 115.73), "
            "(504, 1, '2026-12-25 09:12:50.302', '2026-12-25 09:35:54', 5013, 5014, 102.85, 76.23)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'online',  '2026-12-24 23:26:30', '2026-12-25 00:56:18.109'), "
            "(1, 'offline', '2026-12-25 00:56:18.109', '2026-12-25 02:33:10.474'), "
            "(1, 'online',  '2026-12-25 02:33:10.474', '2026-12-25 09:36:54')"
        )

        # 3) Non-cold-lock d_pct==0, d_km>=1.0 row MUST keep approx_kwh==0.0 and populate range_approx_kwh
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp, is_climate_on) VALUES "
            "(5021, 1, '2026-12-24 10:00:00', 70, 70, 280.0, 5.0, 0), "
            "(5022, 1, '2026-12-24 20:00:00', 70, 70, 277.0, 5.0, 0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(505, 1, '2026-12-24 09:40:00', '2026-12-24 10:00:00', 5021, 5021, 285.0, 280.0), "
            "(506, 1, '2026-12-24 20:00:00', '2026-12-24 20:20:00', 5022, 5022, 277.0, 270.0)"
        )

        # 4) Boundary clamp check: NULL row with nearest complete row >120s away MUST NOT backfill across boundary
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp) VALUES "
            "(5031, 1, '2026-12-20 01:00:00', 80, NULL, NULL, NULL), "
            "(5032, 1, '2026-12-20 01:05:00', 80, 75, 300.0, -5.0)"
        )
        self.conn.commit()

        clamped_snap = analytics._lookup_pos_snapshot(
            self.conn, 1, 5031, "2026-12-20 01:00:00", "after",
            bound_min_ts="2026-12-20 00:00:00", bound_max_ts="2026-12-20 01:02:00",
        )
        self.assertIsNone(clamped_snap["usable_battery_level"])

        drain = analytics.get_parked_drain(self.conn, car_id=1, days=30, limit=0)
        events = drain["events"]

        ev_cold = next(e for e in events if e["start_date"].startswith("2026-12-25 13:28"))
        self.assertEqual(ev_cold["breakdown_cause"], "cold_lock")
        self.assertFalse(ev_cold["is_real_loss"])
        self.assertEqual(ev_cold["end_usable_battery_level"], 56)
        self.assertEqual(ev_cold["cold_lock_pct"], 2)
        self.assertIsNone(ev_cold["avg_drain_watts"])
        self.assertAlmostEqual(ev_cold["drain_km"], 8.4, places=1)

        ev_sentry = next(e for e in events if e["start_date"].startswith("2026-12-25 02:33"))
        self.assertEqual(ev_sentry["breakdown_cause"], "sentry_mode")
        self.assertEqual(ev_sentry["end_usable_battery_level"], 25)
        self.assertEqual(ev_sentry["cold_lock_pct"], 0)
        self.assertAlmostEqual(ev_sentry["filtered_idle_hours"], 1.81, places=1)
        self.assertAlmostEqual(ev_sentry["filtered_online_hours"], 0.19, places=1)
        self.assertAlmostEqual(ev_sentry["filtered_deep_sleep_hours"], 1.61, places=1)
        self.assertAlmostEqual(ev_sentry["filtered_sleep_hours"], 1.61, places=1)
        self.assertAlmostEqual(ev_sentry["filtered_asleep_hours"], 0.0, places=2)

        ev_minor = next(e for e in events if e["start_date"].startswith("2026-12-24 10:00"))
        self.assertEqual(ev_minor["drain_pct"], 0)
        self.assertEqual(ev_minor["approx_kwh"], 0.0)
        self.assertGreater(ev_minor["range_approx_kwh"], 0.0)
        self.assertGreater(ev_minor["avg_drain_watts"], 0.0)

        # Exact 0-error reconciliation check
        bd = drain["breakdown"]
        self.assertEqual(sum(e["drain_pct"] or 0 for e in events if e["is_real_loss"]), drain["summary"]["real_drain_pct"])
        self.assertEqual(sum(e["cold_lock_pct"] for e in events), drain["summary"]["cold_lock_total_pct"])
        self.assertEqual(sum(e["cold_lock_pct"] for e in events if e["breakdown_cause"] == "cold_lock"), bd["cold_lock"]["total_drain_pct"])

    def test_battery_unified_capacity_ota_markers_soc_null_and_high_speed_unsampled(self) -> None:
        # 1) Unified usable capacity across battery health and parked drain (latest 3 valid >=0C >=95% charges)
        self.conn.execute("UPDATE cars SET efficiency = 0.13825 WHERE id = 1")
        self.conn.execute("DELETE FROM app_settings WHERE key = 'new_car_usable_kwh'")
        self.conn.execute(
            "INSERT INTO charging_processes (id, car_id, start_date, end_date, end_battery_level, end_rated_range_km, outside_temp_avg) VALUES "
            "(901, 1, '2026-11-15 07:00:00', '2026-11-15 08:40:00', 100, 407.79, 7.0), "
            "(902, 1, '2026-11-22 07:00:00', '2026-11-22 08:36:00', 100, 407.79, 3.0), "
            "(903, 1, '2026-11-26 07:00:00', '2026-11-26 08:13:00', 96, 392.18, 11.5), "
            "(904, 1, '2026-12-18 00:51:00', '2026-12-18 01:56:00', 95, 387.40, -9.5)"
        )
        # 2) OTA markers: dedupe identical version & suppress dense hotfix in same major.minor branch (<30d)
        self.conn.execute(
            "INSERT INTO updates (id, car_id, start_date, end_date, version) VALUES "
            "(91, 1, '2026-11-16 01:00:00', '2026-11-16 01:20:00', '2026.26.200.11 aaa111'), "
            "(92, 1, '2026-11-20 01:00:00', '2026-11-20 01:20:00', '2026.26.200.11 aaa111'), "
            "(93, 1, '2026-11-25 01:00:00', '2026-11-25 01:20:00', '2026.26.200.12 bbb222'), "
            "(94, 1, '2026-12-11 12:52:00', '2026-12-11 13:14:00', '2026.26.300.12')"
        )
        # 3) SOC comparison: include an isolated Streaming-only hour where usable_battery_level is NULL
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, battery_level, usable_battery_level, outside_temp, speed, power, drive_id) VALUES "
            "(1001, 1, '2026-12-19 04:10:00', 41.8, 123.4, 69, NULL, -8.0, 50, 5, 9001), "
            "(1002, 1, '2026-12-19 05:10:00', 41.8, 123.4, 68, 66, -8.0, 55, 6, 9001), "
            "(1003, 1, '2026-12-19 05:20:00', 41.8, 123.4, 68, NULL, -8.0, 60, 7, 9001)"
        )
        # 4) High-speed unsampled check: create >240_000 id span so step >= 2, ensure speed>=100 non-stride rows are ALL counted
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, battery_level, usable_battery_level, speed, power, drive_id) VALUES "
            "(300001, 1, '2026-12-20 10:00:00', 41.8, 123.4, 60, 60, 122, 24, 9002), "
            "(300002, 1, '2026-12-20 10:00:10', 41.8, 123.4, 60, 60, 124, -12, 9002), "
            "(300003, 1, '2026-12-20 10:00:20', 41.8, 123.4, 60, 60, 125, 25, 9002)"
        )
        self.conn.commit()

        bh = analytics.get_battery_health(self.conn, car_id=1)
        cap_unified = analytics._get_usable_capacity_kwh(self.conn, 1, 0.13825)
        self.assertAlmostEqual(bh["current_usable_kwh"], 56.41, places=2)
        self.assertAlmostEqual(cap_unified, bh["current_usable_kwh"], places=2)

        markers = bh.get("ota_markers", [])
        self.assertEqual([m["version"] for m in markers], ["2026.26.200.11"])
        # Expand end window to include 2026-12-11 (already included by charge 904 on 2026-12-18; suppressed by <30d same branch 2026.26)
        self.conn.execute(
            "INSERT INTO updates (id, car_id, start_date, end_date, version) VALUES "
            "(95, 1, '2026-12-15 01:00:00', '2026-12-15 01:20:00', '2026.32.1 ccc333')"
        )
        self.conn.commit()
        bh2 = analytics.get_battery_health(self.conn, car_id=1)
        self.assertEqual([m["version"] for m in bh2["ota_markers"]], ["2026.26.200.11", "2026.32.1"])

        soc = analytics.get_soc_comparison(self.conn, days=7, car_id=1)
        hours = [p["ts"] for p in soc["points"]]
        self.assertNotIn("2026-12-19 04:00:00", hours)
        self.assertIn("2026-12-19 05:00:00", hours)
        pt05 = next(p for p in soc["points"] if p["ts"] == "2026-12-19 05:00:00")
        self.assertEqual(pt05["usable_battery_level"], 66.0)
        self.assertEqual(pt05["lock_diff"], 2.0)

        spd = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertTrue(spd["high_speed_unsampled"])
        self.assertGreater(spd["sampling_step"], 1)
        b120 = next(b for b in spd["buckets"] if b["bucket"] == "120+")
        self.assertEqual(b120["sample_count"], 3)
        self.assertEqual(b120["drive_count"], 1)
        self.assertFalse(b120["sampled"])
        self.assertTrue(b120["low_sample"])
        self.assertAlmostEqual(b120["regen_ratio_pct"], 33.3, places=1)
        self.assertAlmostEqual(b120["regen_time_ratio_pct"], 33.3, places=1)
        self.assertAlmostEqual(b120["regen_energy_ratio_pct"], 24.5, places=1)  # 12 / (24+25) = 24.5%

        # 5) include_cold toggle: False excludes sub-zero charge 904; True includes it in MA/KPIs while preserving is_cold_outlier
        bh_filtered = analytics.get_battery_health(self.conn, car_id=1, include_cold=False)
        self.assertFalse(bh_filtered["include_cold"])
        self.assertEqual(bh_filtered["valid_samples_count"], 3)
        self.assertEqual(bh_filtered["effective_samples_count"], 3)
        self.assertEqual(bh_filtered["cold_outliers_count"], 1)
        self.assertEqual(len(bh_filtered["moving_average"]), 3)

        bh_all = analytics.get_battery_health(self.conn, car_id=1, include_cold=True)
        self.assertTrue(bh_all["include_cold"])
        self.assertEqual(bh_all["valid_samples_count"], 3)
        self.assertEqual(bh_all["effective_samples_count"], 4)
        self.assertEqual(bh_all["cold_outliers_count"], 1)
        self.assertEqual(len(bh_all["moving_average"]), 4)
        self.assertTrue(any(s["charge_id"] == 904 and s["is_cold_outlier"] for s in bh_all["samples"]))
        # Latest MA point in include_cold=True is sub-zero charge 904 (not 903)
        self.assertEqual(bh_filtered["moving_average"][-1]["charge_id"], 903)
        self.assertEqual(bh_all["moving_average"][-1]["charge_id"], 904)

    def test_monthly_efficiency_and_speed_unique_drive_count(self) -> None:
        self.conn.execute("UPDATE cars SET efficiency = 0.13825 WHERE id = 1")
        # Drives across 3 months with an empty month gap (2026-11) and one short <=0.5km drive ignored
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, distance, outside_temp_avg, start_rated_range_km, end_rated_range_km) VALUES "
            "(801, 1, '2026-10-10 02:00:00', '2026-10-10 03:00:00', 100.0, 15.0, 300.0, 200.0), "
            "(802, 1, '2026-10-12 02:00:00', '2026-10-12 02:10:00', 0.3, 15.0, 200.0, 199.0), "
            "(803, 1, '2026-12-05 02:00:00', '2026-12-05 03:00:00', 50.0, -12.0, 300.0, 200.0), "
            "(804, 1, '2026-12-06 02:00:00', '2026-12-06 03:00:00', 50.0, -8.0, 250.0, 150.0)"
        )
        # Speed unique_drive_count: drive 9501 spans BOTH 40-60 and 100-120 -> unique_drive_count must be 1, not 2
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, speed, power, drive_id) VALUES "
            "(400001, 1, '2026-12-20 10:00:00', 41.8, 123.4, 50, 6, 9501), "
            "(400002, 1, '2026-12-20 10:01:00', 41.8, 123.4, 108, 18, 9501), "
            "(400003, 1, '2026-12-20 10:02:00', 41.8, 123.4, 122, -10, 9502)"
        )
        self.conn.commit()

        me = analytics.get_monthly_efficiency(self.conn, car_id=1, months=12)
        self.assertEqual(len(me["months"]), 12)
        by_m = {m["month"]: m for m in me["months"]}
        self.assertEqual(by_m["2026-11"]["drive_count"], 0)
        self.assertIsNone(by_m["2026-11"]["avg_wh_per_km"])
        self.assertEqual(by_m["2026-10"]["drive_count"], 1)  # 0.3km drive excluded
        self.assertAlmostEqual(by_m["2026-10"]["avg_wh_per_km"], 138.3, places=1)
        self.assertAlmostEqual(by_m["2026-10"]["range_achievement_pct"], 100.0, places=1)
        self.assertEqual(by_m["2026-12"]["drive_count"], 2)
        self.assertAlmostEqual(by_m["2026-12"]["avg_outside_temp"], -10.0, places=1)
        self.assertAlmostEqual(by_m["2026-12"]["avg_wh_per_km"], 276.5, places=1)
        self.assertAlmostEqual(by_m["2026-12"]["range_achievement_pct"], 50.0, places=1)
        self.assertEqual(me["summary"]["total_drives"], 3)
        self.assertAlmostEqual(me["summary"]["total_distance_km"], 200.0, places=1)
        self.assertEqual(me["summary"]["best_month"]["month"], "2026-10")
        self.assertEqual(me["summary"]["worst_month"]["month"], "2026-12")

        spd = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(spd["unique_drive_count"], 2)
        self.assertEqual(spd["total_drives_analyzed"], 3)  # bucket sum includes 9501 twice; unique is 2

    def test_regen_savings_integration_clamp_climate_price_and_cache(self) -> None:
        analytics._clear_regen_savings_cache()
        self.conn.execute("UPDATE cars SET efficiency = 0.13825 WHERE id = 1")
        # Actual price: 80 / 100 = 0.80 CNY/kWh; ignore zero/null cost rows
        self.conn.execute(
            "INSERT INTO charging_processes (id, car_id, start_date, end_date, charge_energy_used, cost, end_battery_level, end_rated_range_km, outside_temp_avg) VALUES "
            "(1101, 1, '2026-12-10 01:00:00', '2026-12-10 03:00:00', 100.0, 80.0, 100, 408.0, 15.0), "
            "(1102, 1, '2026-12-11 01:00:00', '2026-12-11 02:00:00', 50.0, 0.0, 70, 280.0, 10.0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, distance, outside_temp_avg, start_rated_range_km, end_rated_range_km) VALUES "
            "(701, 1, '2026-12-20 02:00:00', '2026-12-20 02:10:00', 100.0, 20.0, 300.0, 200.0), "
            "(702, 1, '2026-12-21 02:00:00', '2026-12-21 02:10:00', 50.0, -10.0, 250.0, 150.0)"
        )
        # Drive 701: outside_temp NULL (fallback to drive 20.0°C), dt=30s gap clamped, +500/-150 outliers filtered
        # Drive 702: explicit outside_temp=-12.0°C
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, power, outside_temp, drive_id) VALUES "
            "(500001, 1, '2026-12-20 02:00:00', 41.8, 123.4, 36.0, NULL, 701), "
            "(500002, 1, '2026-12-20 02:00:10', 41.8, 123.4, -18.0, NULL, 701), "
            "(500003, 1, '2026-12-20 02:00:20', 41.8, 123.4, 0.0, NULL, 701), "
            "(500004, 1, '2026-12-20 02:00:50', 41.8, 123.4, 500.0, NULL, 701), "
            "(500005, 1, '2026-12-20 02:00:55', 41.8, 123.4, -150.0, NULL, 701), "
            "(500006, 1, '2026-12-20 02:01:05', 41.8, 123.4, 0.0, NULL, 701), "
            "(500011, 1, '2026-12-21 02:00:00', 41.8, 123.4, 72.0, -12.0, 702), "
            "(500012, 1, '2026-12-21 02:00:10', 41.8, 123.4, -7.2, -12.0, 702), "
            "(500013, 1, '2026-12-21 02:00:20', 41.8, 123.4, 0.0, -12.0, 702)"
        )
        self.conn.commit()

        r1 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertFalse(r1["cache_hit"])
        self.assertFalse(r1["is_sampled"])
        self.assertEqual(r1["dt_cap_seconds"], 15.0)
        self.assertAlmostEqual(r1["regen_kwh"], 0.07, places=2)
        self.assertAlmostEqual(r1["drive_output_kwh"], 0.30, places=2)
        self.assertAlmostEqual(r1["regen_ratio_pct"], 23.3, places=1)
        self.assertAlmostEqual(r1["regen_energy_ratio_pct"], 23.3, places=1)
        self.assertAlmostEqual(r1["regen_time_ratio_pct"], 50.0, places=1)  # 20s / 40s
        self.assertAlmostEqual(r1["regen_duration_sec"], 20.0, places=1)
        self.assertAlmostEqual(r1["total_duration_sec"], 40.0, places=1)
        self.assertIsNotNone(r1["regen_kwh_per_100km"])
        self.assertEqual(r1["price_source"], "actual")
        self.assertAlmostEqual(r1["avg_unit_price"], 0.80, places=2)
        self.assertAlmostEqual(r1["saved_cost_cny"], 0.06, places=2)
        cc = r1["climate_comparison"]
        self.assertAlmostEqual(cc["warm"]["regen_ratio_pct"], 50.0, places=1)
        self.assertAlmostEqual(cc["warm"]["regen_time_ratio_pct"], 50.0, places=1)
        self.assertAlmostEqual(cc["cold"]["regen_ratio_pct"], 10.0, places=1)
        self.assertAlmostEqual(cc["cold"]["regen_time_ratio_pct"], 50.0, places=1)
        self.assertAlmostEqual(cc["drop_pct_points"], 40.0, places=1)
        self.assertAlmostEqual(cc["drop_relative_pct"], 80.0, places=1)
        self.assertAlmostEqual(cc["retention_pct"], 20.0, places=1)
        # Verify equivalent_km uses weighted avg_wh_per_km = (200 * 0.13825 * 1000) / 150 = 184.3
        self.assertAlmostEqual(r1["avg_wh_per_km"], 184.3, places=1)
        self.assertAlmostEqual(r1["equivalent_km"], 0.4, places=1)

        # Decoupling check: setting new_car_usable_kwh = 80.0 must ONLY affect SOH denominator,
        # NOT _get_usable_capacity_kwh(), regen usable_capacity_kwh, or equivalent_cycles!
        set_setting(self.conn, "new_car_usable_kwh", 80.0, is_secret=False, db_path=self.db_path)
        self.conn.execute("UPDATE charging_processes SET charge_energy_added = 112.8 WHERE id = 1101")
        self.conn.commit()
        cap_actual = analytics._get_usable_capacity_kwh(self.conn, 1, 0.13825)
        self.assertAlmostEqual(cap_actual, 56.41, places=2)
        bh_dec = analytics.get_battery_health(self.conn, car_id=1)
        self.assertAlmostEqual(bh_dec["new_car_usable_kwh"], 80.0, places=2)
        self.assertAlmostEqual(bh_dec["current_usable_kwh"], 56.41, places=2)
        self.assertAlmostEqual(bh_dec["health_pct"], round((56.41 / 80.0) * 100.0, 2), places=2)
        self.assertAlmostEqual(bh_dec["equivalent_cycles"], round(112.8 / 56.41, 1), places=1)
        r_dec = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertAlmostEqual(r_dec["usable_capacity_kwh"], 56.41, places=2)

        # Second call hits cache
        r2 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertTrue(r2["cache_hit"])
        self.assertAlmostEqual(r2["regen_kwh"], 0.07, places=2)

        # Remove positive cost rows -> fallback to default 0.55 without needing cache clear
        self.conn.execute("UPDATE charging_processes SET cost = 0.0")
        self.conn.commit()
        r3 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertTrue(r3["cache_hit"])
        self.assertEqual(r3["price_source"], "default")
        self.assertAlmostEqual(r3["avg_unit_price"], 0.55, places=2)
        self.assertAlmostEqual(r3["saved_cost_cny"], 0.04, places=2)

        # Insert new position -> cache busts automatically
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, power, outside_temp, drive_id) VALUES "
            "(500014, 1, '2026-12-21 02:00:30', 41.8, 123.4, 36.0, -12.0, 702), "
            "(500015, 1, '2026-12-21 02:00:40', 41.8, 123.4, 0.0, -12.0, 702)"
        )
        self.conn.commit()
        r4 = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        self.assertFalse(r4["cache_hit"])
        self.assertAlmostEqual(r4["drive_output_kwh"], 0.40, places=2)

    def test_regen_breakdowns_temp_and_monthly_and_cache(self) -> None:
        analytics._clear_regen_savings_cache()
        self.conn.execute("UPDATE cars SET efficiency = 0.13825 WHERE id = 1")
        # 2026-10 (20~30°C warm) and 2026-12 (<-10°C cold), empty gap 2026-11
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, distance, outside_temp_avg) VALUES "
            "(1201, 1, '2026-10-05 02:00:00', '2026-10-05 02:10:00', 10.0, 22.0), "
            "(1202, 1, '2026-12-05 02:00:00', '2026-12-05 02:10:00', 10.0, -12.0), "
            "(1203, 1, '2026-12-06 02:00:00', '2026-12-06 02:10:00', 0.2, -12.0)"
        )
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, power, drive_id) VALUES "
            "(600001, 1, '2026-10-05 02:00:00', 41.8, 123.4, 36.0, 1201), "
            "(600002, 1, '2026-10-05 02:00:10', 41.8, 123.4, -18.0, 1201), "
            "(600003, 1, '2026-10-05 02:00:20', 41.8, 123.4, 0.0, 1201), "
            "(600011, 1, '2026-12-05 02:00:00', 41.8, 123.4, 72.0, 1202), "
            "(600012, 1, '2026-12-05 02:00:10', 41.8, 123.4, -7.2, 1202), "
            "(600013, 1, '2026-12-05 02:00:20', 41.8, 123.4, 0.0, 1202), "
            "(600021, 1, '2026-12-06 02:00:00', 41.8, 123.4, 36.0, 1203), "
            "(600022, 1, '2026-12-06 02:00:10', 41.8, 123.4, 0.0, 1203)"
        )
        self.conn.commit()

        bd1 = analytics.get_regen_breakdowns(self.conn, car_id=1, months=12)
        self.assertFalse(bd1["cache_hit"])
        self.assertEqual(len(bd1["by_temp_bucket"]), 6)
        self.assertEqual(len(bd1["by_month"]), 12)
        by_t = {b["bucket"]: b for b in bd1["by_temp_bucket"]}
        self.assertAlmostEqual(by_t["20~30°C"]["regen_kwh"], 0.05, places=2)
        self.assertAlmostEqual(by_t["20~30°C"]["regen_ratio_pct"], 50.0, places=1)
        self.assertAlmostEqual(by_t["20~30°C"]["regen_time_ratio_pct"], 50.0, places=1)
        self.assertAlmostEqual(by_t["<-10°C"]["regen_kwh"], 0.02, places=2)
        self.assertAlmostEqual(by_t["<-10°C"]["regen_ratio_pct"], 10.0, places=1)
        self.assertEqual(by_t["<-10°C"]["drive_count"], 1)  # 0.2km drive excluded

        by_m = {m["month"]: m for m in bd1["by_month"]}
        self.assertEqual(by_m["2026-11"]["drive_count"], 0)
        self.assertIsNone(by_m["2026-11"]["regen_ratio_pct"])
        self.assertAlmostEqual(by_m["2026-10"]["regen_kwh"], 0.05, places=2)
        self.assertAlmostEqual(by_m["2026-12"]["regen_kwh"], 0.02, places=2)
        self.assertAlmostEqual(bd1["temp_summary"]["regen_kwh"], 0.07, places=2)
        self.assertAlmostEqual(bd1["monthly_summary"]["regen_ratio_pct"], 23.3, places=1)
        self.assertAlmostEqual(bd1["monthly_summary"]["regen_time_ratio_pct"], 50.0, places=1)

        bd2 = analytics.get_regen_breakdowns(self.conn, car_id=1, months=12)
        self.assertTrue(bd2["cache_hit"])

    def test_regen_four_zone_comparison_and_missing_baseline_degrade(self) -> None:
        analytics._clear_regen_savings_cache()
        self.conn.execute("UPDATE cars SET efficiency = 0.13825 WHERE id = 1")
        # 4 seamless zones with >=5 steps and >=0.5 kWh output in each valid zone
        # comfort (20°C): output=1.0 kWh, regen=0.40 kWh -> 40.0% (baseline 100%)
        # cool (5°C): output=1.0 kWh, regen=0.35 kWh -> 35.0% (retain 87.5%, discount 12.5%)
        # cold (-10°C): output=1.0 kWh, regen=0.10 kWh -> 10.0% (retain 25.0%, discount 75.0%)
        # hot (35°C): only 2 steps (<5) & 0.2 kWh (<0.5) -> has_data=False
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, distance, outside_temp_avg) VALUES "
            "(1301, 1, '2026-12-20 02:00:00', '2026-12-20 02:10:00', 20.0, 20.0), "
            "(1302, 1, '2026-12-21 02:00:00', '2026-12-21 02:10:00', 20.0, 5.0), "
            "(1303, 1, '2026-12-22 02:00:00', '2026-12-22 02:10:00', 20.0, -10.0), "
            "(1304, 1, '2026-12-23 02:00:00', '2026-12-23 02:10:00', 5.0, 35.0)"
        )
        rows = []
        pid = 700001
        for did, dt_base, out_kw, reg_kw in (
            (1301, "2026-12-20 02:00:", 240.0, -96.0),  # 3*5s @240=1.0kWh, 3*5s @-96=0.4kWh
            (1302, "2026-12-21 02:00:", 240.0, -84.0),  # 1.0kWh / 0.35kWh
            (1303, "2026-12-22 02:00:", 240.0, -24.0),  # 1.0kWh / 0.10kWh
        ):
            pwrs = [out_kw, out_kw, out_kw, reg_kw, reg_kw, reg_kw, 0.0]
            for i, pw in enumerate(pwrs):
                rows.append((pid, 1, f"{dt_base}{i*5:02d}", 41.8, 123.4, pw, did))
                pid += 1
        # Tiny hot drive (2 steps, 0.2 kWh output) -> excluded by has_data threshold
        rows.extend([
            (pid, 1, "2026-12-23 02:00:00", 41.8, 123.4, 72.0, 1304),
            (pid + 1, 1, "2026-12-23 02:00:10", 41.8, 123.4, -18.0, 1304),
            (pid + 2, 1, "2026-12-23 02:00:20", 41.8, 123.4, 0.0, 1304),
        ])
        self.conn.executemany(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, power, drive_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()

        r = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        cc = r["climate_comparison"]
        self.assertEqual(cc["baseline_key"], "comfort")
        self.assertTrue(cc["baseline_has_data"])
        zones = {z["key"]: z for z in cc["zones"]}
        self.assertEqual([z["key"] for z in cc["zones"]], ["cold", "cool", "comfort", "hot"])
        self.assertTrue(zones["comfort"]["is_baseline"])
        self.assertAlmostEqual(zones["comfort"]["regen_ratio_pct"], 40.0, places=1)
        self.assertAlmostEqual(zones["comfort"]["retention_pct"], 100.0, places=1)
        self.assertAlmostEqual(zones["cool"]["regen_ratio_pct"], 35.0, places=1)
        self.assertAlmostEqual(zones["cool"]["retention_pct"], 87.5, places=1)
        self.assertAlmostEqual(zones["cool"]["discount_pct"], 12.5, places=1)
        self.assertAlmostEqual(zones["cool"]["delta_pp"], -5.0, places=1)
        self.assertAlmostEqual(zones["cold"]["regen_ratio_pct"], 10.0, places=1)
        self.assertAlmostEqual(zones["cold"]["retention_pct"], 25.0, places=1)
        self.assertAlmostEqual(zones["cold"]["discount_pct"], 75.0, places=1)
        self.assertFalse(zones["hot"]["has_data"])
        self.assertIsNone(zones["hot"]["regen_ratio_pct"])
        self.assertIsNone(zones["hot"]["retention_pct"])

        # Missing baseline degrade: remove comfort drive -> baseline_has_data False, cold retention None
        self.conn.execute("DELETE FROM positions WHERE drive_id = 1301")
        self.conn.execute("DELETE FROM drives WHERE id = 1301")
        self.conn.commit()
        analytics._clear_regen_savings_cache()
        r_nobase = analytics.get_regen_savings(self.conn, car_id=1, days=365)
        cc2 = r_nobase["climate_comparison"]
        self.assertFalse(cc2["baseline_has_data"])
        z2 = {z["key"]: z for z in cc2["zones"]}
        self.assertTrue(z2["cold"]["has_data"])
        self.assertAlmostEqual(z2["cold"]["regen_ratio_pct"], 10.0, places=1)
        self.assertIsNone(z2["cold"]["retention_pct"])
        self.assertIsNone(z2["cold"]["discount_pct"])

    def test_timeline_sentry_mode_split_and_unified_labels(self) -> None:
        # 1) Unified semantic naming dictionary across upper timeline and lower drain breakdown
        self.assertEqual(analytics.TIMELINE_CATEGORY_LABELS["sentry_mode"], "哨兵模式")
        self.assertEqual(analytics.TIMELINE_CATEGORY_LABELS["online"], "在线待机")
        self.assertEqual(analytics.TIMELINE_CATEGORY_LABELS["preheat_prep"], "远程预热/出行准备")
        self.assertEqual(analytics.TIMELINE_CATEGORY_LABELS["asleep"], "休眠中")
        drain_labels = {k: lbl for k, lbl, _ in analytics.DRAIN_BREAKDOWN_META}
        self.assertEqual(drain_labels["sentry_mode"], "哨兵模式")
        self.assertEqual(drain_labels["awake_external"], "在线待机")
        self.assertEqual(drain_labels["climate_precond"], "远程预热/出行准备")

        # 2) Historical inferred sentry_mode alignment (sentry_mode=NULL, ~210W, >=1h, >=60% online)
        now = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp, is_climate_on, sentry_mode) VALUES "
            "(1401, 1, '2026-12-25 00:44:35', 29, 28, 115.73, -16.0, 0, NULL), "
            "(1402, 1, '2026-12-25 02:33:10', 29, 28, 115.00, -15.5, 0, NULL), "
            "(1403, 1, '2026-12-25 09:12:50', 27, 25, 102.85, -15.0, 0, NULL)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(1401, 1, '2026-12-25 00:20:00', '2026-12-25 00:44:35', 1401, 1401, 130.0, 115.73), "
            "(1402, 1, '2026-12-25 09:12:50', '2026-12-25 09:35:00', 1403, 1403, 102.85, 80.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-25 00:56:18', '2026-12-25 02:33:10'), "
            "(1, 'online',  '2026-12-25 02:33:10', '2026-12-25 09:12:50'), "
            "(1, 'offline', '2026-12-25 09:35:00', '2026-12-26 00:00:00')"
        )
        # 3) Real telemetry sentry_mode=1 segment inside a later online block (must split cleanly)
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, sentry_mode) VALUES "
            "(1411, 1, '2026-12-25 10:00:00', 60, 60, 240.0, 0), "
            "(1412, 1, '2026-12-25 10:30:00', 59, 59, 236.0, 1), "
            "(1413, 1, '2026-12-25 11:30:00', 58, 58, 232.0, 0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'online', '2026-12-25 10:00:00', '2026-12-25 12:00:00')"
        )
        self.conn.commit()

        tl = analytics.get_state_timeline(self.conn, hours=24, car_id=1, now_utc=now)
        by_cat = tl["summary"]["by_category"]
        self.assertGreater(by_cat["sentry_mode"]["minutes"], 400.0)
        self.assertEqual(tl["summary"]["external_wake_count"], 0)
        self.assertEqual(by_cat["sentry_mode"]["label"], "哨兵模式")

        # Strict duration & percentage conservation across primary states
        primary = ("offline", "asleep", "driving", "charging", "sentry_mode", "online")
        sum_mins = round(sum(float(by_cat[k]["minutes"]) for k in primary), 1)
        sum_pct = round(sum(float(by_cat[k]["ratio_pct"]) for k in primary), 1)
        self.assertAlmostEqual(sum_mins, tl["summary"]["total_minutes"], delta=0.5)
        self.assertAlmostEqual(sum_pct, 100.0, delta=0.3)

        # Verify historical inferred segment and real telemetry segment both appear as sentry_mode
        sentry_ivs = [iv for iv in tl["intervals"] if iv["category"] == "sentry_mode"]
        self.assertGreaterEqual(len(sentry_ivs), 2)
        self.assertTrue(any("历史功率推算" in str(iv.get("detail") or "") for iv in sentry_ivs))
        self.assertTrue(any("实测标记" in str(iv.get("detail") or "") for iv in sentry_ivs))

    def test_preheat_wake_fallback_and_high_sleep_not_awake_external(self) -> None:
        # Scenario 1: Isomorphic 2026-12-26 12:56 -> 12-27 15:33 (26.5h zero-loss prefix + wake + -0.15km jitter,
        # trailing 6-min preheat recorded ONLY in wake_audit_events, NOT positions.is_climate_on=1)
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp, is_climate_on) VALUES "
            "(1501, 1, '2026-12-26 04:56:03', 51, 49, 199.91, -3.0, 0), "
            "(1502, 1, '2026-12-26 04:55:02', 51, 49, 200.06, -3.0, 0), "
            "(1503, 1, '2026-12-27 07:33:24', 49, 48, 193.12, -2.5, 0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(1501, 1, '2026-12-26 04:52:44', '2026-12-26 04:56:03', 1501, 1501, 200.49, 199.91), "
            "(1502, 1, '2026-12-27 07:33:24', '2026-12-27 07:44:21', 1503, 1503, 193.12, 188.92)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'online',  '2026-12-26 04:56:03', '2026-12-26 05:05:04'), "
            "(1, 'offline', '2026-12-26 05:05:04', '2026-12-26 11:27:28'), "
            "(1, 'online',  '2026-12-26 11:27:28', '2026-12-26 11:50:14'), "
            "(1, 'offline', '2026-12-26 11:50:14', '2026-12-27 07:27:16'), "
            "(1, 'online',  '2026-12-27 07:27:16', '2026-12-27 07:33:24')"
        )
        self.conn.execute(
            "INSERT INTO wake_audit_events (car_id, event_type, start_time, end_time, duration_min, block_reasons, is_suspected_external, summary) VALUES "
            "(1, 'external_wake', '2026-12-26 11:27:28', '2026-12-26 11:32:28', 5.0, '[]', 1, '偶发无掉电唤醒'), "
            "(1, 'external_wake', '2026-12-27 07:27:16', '2026-12-27 07:33:24', 6.13, '[\"is_climate_on\", \"is_preconditioning\"]', 1, '结束原因: started_driving')"
        )

        # Scenario 2: Non-preheat long park (26.6h, 98% combined sleep, ~34W, 2% drop, 1 external_wake) -> MUST be sleep_baseline
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp, is_climate_on) VALUES "
            "(1511, 1, '2026-12-23 00:00:00', 60, 60, 240.0, -5.0, 0), "
            "(1512, 1, '2026-12-24 02:36:00', 58, 58, 233.5, -5.0, 0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(1503, 1, '2026-12-22 23:40:00', '2026-12-23 00:00:00', 1511, 1511, 248.0, 240.0), "
            "(1504, 1, '2026-12-24 02:36:00', '2026-12-24 02:55:00', 1512, 1512, 233.5, 225.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-23 00:00:00', '2026-12-24 02:05:00'), "
            "(1, 'online',  '2026-12-24 02:05:00', '2026-12-24 02:36:00')"
        )
        self.conn.execute(
            "INSERT INTO wake_audit_events (car_id, event_type, start_time, end_time, duration_min, block_reasons, is_suspected_external, summary) VALUES "
            "(1, 'external_wake', '2026-12-24 02:05:00', '2026-12-24 02:10:00', 5.0, '[]', 1, '短时唤醒')"
        )
        self.conn.commit()

        drain = analytics.get_parked_drain(self.conn, car_id=1, days=30, limit=0)
        events = drain["events"]
        self.assertGreaterEqual(len(events), 2)
        for ev in events:
            self.assertIsInstance(ev.get("sub_segments"), list)
            self.assertIsInstance(ev.get("composition_badges"), list)

        # Verify Scenario 1 stripped 26.5h prefix and classified trailing 6m as climate_precond
        ev1 = next(e for e in events if e["start_date"].startswith("2026-12-27 07:27"))
        self.assertEqual(ev1["breakdown_cause"], "climate_precond")
        self.assertEqual(ev1["segment_type"], "preheat")
        self.assertEqual(ev1["drain_pct"], 2)
        self.assertAlmostEqual(ev1["filtered_idle_hours"], 26.52, places=1)
        self.assertEqual(ev1["filtered_neutral_wake_count"], 1)
        self.assertEqual(len(ev1["sub_segments"]), 5)
        self.assertTrue(any(ss["is_filtered"] for ss in ev1["sub_segments"]))
        self.assertTrue(any(ss["category"] == "preheat_prep" and ss["is_drain_source"] for ss in ev1["sub_segments"]))

        # Verify Scenario 2 stayed sleep_baseline (NOT awake_external)
        ev2 = next(e for e in events if e["start_date"].startswith("2026-12-23 00:00"))
        self.assertEqual(ev2["breakdown_cause"], "sleep_baseline")
        self.assertGreaterEqual(ev2["sleep_ratio_pct"], 97)

    def test_cold_lock_fifo_release_trace_full_and_pending(self) -> None:
        # Scenario A: Parked cold lock 2% (58/58 -> 58/56) -> drive releases 1% (58/56 -> 56/55)
        #             -> charge releases 1% (56/55 -> 80/80) => status == "full"
        # Scenario B: Later parked cold lock 2% (80/80 -> 80/78) with no release => status == "pending"
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, battery_level, usable_battery_level, rated_battery_range_km, outside_temp, is_climate_on) VALUES "
            "(2001, 1, '2026-12-25 13:20:00', 58, 58, 236.0, -10.0, 0), "
            "(2002, 1, '2026-12-26 03:20:00', 58, 56, 228.0, -12.0, 0), "
            "(2003, 1, '2026-12-26 03:35:00', 56, 55, 221.0, -9.0, 0), "
            "(2004, 1, '2026-12-26 03:50:00', 56, 55, 221.0, -8.0, 0), "
            "(2005, 1, '2026-12-26 04:30:00', 80, 80, 326.0, -6.0, 0), "
            "(2006, 1, '2026-12-26 12:00:00', 80, 78, 318.0, -13.0, 0), "
            "(2007, 1, '2026-12-26 12:15:00', 79, 77, 314.0, -12.0, 0)"
        )
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, start_position_id, end_position_id, start_rated_range_km, end_rated_range_km) VALUES "
            "(2001, 1, '2026-12-25 13:00:00', '2026-12-25 13:20:00', 2001, 2001, 240.0, 236.0), "
            "(2002, 1, '2026-12-26 03:20:00', '2026-12-26 03:35:00', 2002, 2003, 228.0, 221.0), "
            "(2003, 1, '2026-12-26 12:00:00', '2026-12-26 12:15:00', 2006, 2007, 318.0, 314.0)"
        )
        self.conn.execute(
            "INSERT INTO charging_processes (id, car_id, start_date, end_date, position_id, start_battery_level, end_battery_level, start_rated_range_km, end_rated_range_km, charge_energy_added) VALUES "
            "(201, 1, '2026-12-26 03:50:00', '2026-12-26 04:30:00', 2005, 56, 80, 221.0, 326.0, 14.0)"
        )
        self.conn.execute(
            "INSERT INTO charges (charging_process_id, date, battery_level, usable_battery_level, rated_battery_range_km) VALUES "
            "(201, '2026-12-26 03:50:00', 56, 55, 221.0), "
            "(201, '2026-12-26 04:30:00', 80, 80, 326.0)"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES "
            "(1, 'offline', '2026-12-25 13:20:00', '2026-12-26 03:20:00'), "
            "(1, 'offline', '2026-12-26 04:30:00', '2026-12-26 12:00:00')"
        )
        self.conn.commit()

        drain = analytics.get_parked_drain(self.conn, car_id=1, days=30, limit=0)
        events = drain["events"]
        lock_a = next(e for e in events if e["start_date"].startswith("2026-12-25 13:20"))
        lock_b = next(e for e in events if e["start_date"].startswith("2026-12-26 04:30"))

        self.assertEqual(lock_a["breakdown_cause"], "cold_lock")
        self.assertEqual(lock_a["cold_lock_pct"], 2)
        tr_a = lock_a["cold_lock_trace"]
        self.assertIsNotNone(tr_a)
        self.assertEqual(tr_a["locked_pct"], 2)
        self.assertEqual(tr_a["released_pct"], 2)
        self.assertEqual(tr_a["status"], "full")
        self.assertEqual(len(tr_a["events"]), 2)
        self.assertEqual(tr_a["events"][0]["type"], "drive")
        self.assertEqual(tr_a["events"][0]["ref_id"], 2002)
        self.assertEqual(tr_a["events"][0]["released_pct"], 1)
        self.assertIn("行程", tr_a["events"][0]["label"])
        self.assertEqual(tr_a["events"][1]["type"], "charge")
        self.assertEqual(tr_a["events"][1]["ref_id"], 201)
        self.assertEqual(tr_a["events"][1]["released_pct"], 1)
        self.assertIn("充电", tr_a["events"][1]["label"])

        self.assertEqual(lock_b["breakdown_cause"], "cold_lock")
        self.assertEqual(lock_b["cold_lock_pct"], 2)
        tr_b = lock_b["cold_lock_trace"]
        self.assertIsNotNone(tr_b)
        self.assertEqual(tr_b["locked_pct"], 2)
        self.assertEqual(tr_b["released_pct"], 0)
        self.assertEqual(tr_b["status"], "pending")
        self.assertEqual(tr_b["events"], [])

        s = drain["summary"]
        self.assertEqual(s["real_drain_pct"], 0)
        self.assertEqual(s["cold_lock_total_pct"], 4)
        self.assertEqual(s["cold_lock_released_pct"], 2)
        self.assertEqual(s["cold_lock_pending_pct"], 2)
        self.assertEqual(s["cold_lock_full_count"], 1)
        self.assertEqual(s["cold_lock_pending_count"], 1)

    def test_drive_badges_strictly_split(self) -> None:
        conn = self.conn
        # Drive 1: cold lock ONLY (start gap=2, end gap=1 -> released +1%)
        conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, outside_temp_avg, start_position_id, end_position_id, car_id) "
            "VALUES (501, '2026-12-27 01:00:00', '2026-12-27 01:20:00', 8.5, 20, -8.0, 5011, 5012, 1)"
        )
        conn.execute(
            "INSERT INTO positions (id, date, drive_id, car_id, battery_level, usable_battery_level, is_climate_on, battery_heater_on) "
            "VALUES (5011, '2026-12-27 01:00:00', 501, 1, 60, 58, 0, 0), "
            "(5012, '2026-12-27 01:20:00', 501, 1, 58, 57, 0, 0)"
        )
        # Drive 2: cold-weather cabin AC ONLY -> must NOT trigger snowflake / cold_lock
        conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, outside_temp_avg, start_position_id, end_position_id, car_id) "
            "VALUES (502, '2026-12-27 02:00:00', '2026-12-27 02:20:00', 9.0, 20, -5.0, 5021, 5022, 1)"
        )
        conn.execute(
            "INSERT INTO positions (id, date, drive_id, car_id, battery_level, usable_battery_level, is_climate_on, battery_heater_on) "
            "VALUES (5021, '2026-12-27 02:00:00', 502, 1, 60, 60, 1, 0), "
            "(5022, '2026-12-27 02:20:00', 502, 1, 58, 58, 1, 0)"
        )
        # Drive 3: battery heater ONLY -> must NOT trigger snowflake / cold_lock
        conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, outside_temp_avg, start_position_id, end_position_id, car_id) "
            "VALUES (503, '2026-12-27 03:00:00', '2026-12-27 03:20:00', 10.0, 20, -10.0, 5031, 5032, 1)"
        )
        conn.execute(
            "INSERT INTO positions (id, date, drive_id, car_id, battery_level, usable_battery_level, is_climate_on, battery_heater_on) "
            "VALUES (5031, '2026-12-27 03:00:00', 503, 1, 60, 60, 0, 1), "
            "(5032, '2026-12-27 03:20:00', 503, 1, 57, 57, 0, 1)"
        )
        # Drive 4: all 3 flags active together
        conn.execute(
            "INSERT INTO drives (id, start_date, end_date, distance, duration_min, outside_temp_avg, start_position_id, end_position_id, car_id) "
            "VALUES (504, '2026-12-27 04:00:00', '2026-12-27 04:20:00', 12.0, 20, -12.0, 5041, 5042, 1)"
        )
        conn.execute(
            "INSERT INTO positions (id, date, drive_id, car_id, battery_level, usable_battery_level, is_climate_on, battery_heater_on) "
            "VALUES (5041, '2026-12-27 04:00:00', 504, 1, 55, 52, 1, 1), "
            "(5042, '2026-12-27 04:20:00', 504, 1, 52, 51, 1, 1)"
        )
        conn.commit()

        res = analytics.list_drives(conn, page=1, page_size=20, hide_short=False)
        by_id = {it["id"]: it for it in res["items"]}

        d1 = by_id[501]
        self.assertTrue(d1["has_cold_lock"])
        self.assertEqual(d1["cold_lock_pct"], 2)
        self.assertEqual(d1["cold_lock_released_pct"], 1)
        self.assertFalse(d1["has_climate"])
        self.assertFalse(d1["has_battery_heating"])
        self.assertTrue(d1["show_snowflake"])

        d2 = by_id[502]
        self.assertFalse(d2["has_cold_lock"])
        self.assertTrue(d2["has_climate"])
        self.assertFalse(d2["has_battery_heating"])
        self.assertFalse(d2["show_snowflake"])

        d3 = by_id[503]
        self.assertFalse(d3["has_cold_lock"])
        self.assertFalse(d3["has_climate"])
        self.assertTrue(d3["has_battery_heating"])
        self.assertFalse(d3["show_snowflake"])

        d4 = by_id[504]
        self.assertTrue(d4["has_cold_lock"])
        self.assertEqual(d4["cold_lock_pct"], 3)
        self.assertEqual(d4["cold_lock_released_pct"], 2)
        self.assertTrue(d4["has_climate"])
        self.assertTrue(d4["has_battery_heating"])
        self.assertTrue(d4["show_snowflake"])

        # Confirm get_drive_detail matches
        det2 = analytics.get_drive_detail(conn, 502)
        self.assertIsNotNone(det2)
        self.assertFalse(det2["summary"]["has_cold_lock"])
        self.assertTrue(det2["summary"]["has_climate"])
        self.assertFalse(det2["summary"]["has_battery_heating"])

        det4 = analytics.get_drive_detail(conn, 504)
        self.assertIsNotNone(det4)
        self.assertTrue(det4["summary"]["has_cold_lock"])
        self.assertEqual(det4["summary"]["cold_lock_released_pct"], 2)
        self.assertTrue(det4["summary"]["has_climate"])
        self.assertTrue(det4["summary"]["has_battery_heating"])

        # Confirm get_unified_timeline matches
        tl = analytics.get_unified_timeline(conn, limit=20, hide_short=False)
        tl_drives = {it["ref_id"]: it for it in tl["items"] if it["type"] == "drive"}
        self.assertTrue(tl_drives[501]["has_cold_lock"])
        self.assertFalse(tl_drives[502]["show_snowflake"])
        self.assertTrue(tl_drives[502]["has_climate"])
        self.assertFalse(tl_drives[503]["show_snowflake"])
        self.assertTrue(tl_drives[503]["has_battery_heating"])

    def test_state_timeline_30d_window_and_asleep_color(self) -> None:
        now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        # Event at 15 days ago (outside 7d, inside 30d)
        self.conn.execute(
            "INSERT INTO states (id, car_id, state, start_date, end_date) VALUES "
            "(901, 1, 'asleep', '2026-12-13 00:00:00', '2026-12-13 06:00:00'), "
            # Event at 40 days ago (outside 30d)
            "(902, 1, 'asleep', '2026-11-18 00:00:00', '2026-11-18 06:00:00')"
        )
        self.conn.commit()

        tl_7d = analytics.get_state_timeline(self.conn, hours=168, car_id=1, now_utc=now)
        self.assertEqual(tl_7d["hours"], 168)
        self.assertFalse(any(iv["category"] == "asleep" for iv in tl_7d["intervals"]))

        tl_30d = analytics.get_state_timeline(self.conn, hours=720, car_id=1, now_utc=now)
        self.assertEqual(tl_30d["hours"], 720)
        asleep_ivs = [iv for iv in tl_30d["intervals"] if iv["category"] == "asleep"]
        self.assertEqual(len(asleep_ivs), 1)
        self.assertEqual(asleep_ivs[0]["duration_min"], 360.0)

    def test_overview_tpms_and_temp_indexed_fallback(self) -> None:
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, latitude, longitude, outside_temp, inside_temp, "
            "tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr, battery_level, rated_battery_range_km) VALUES "
            "(7001, 1, '2026-12-28 10:00:00', 41.82, 123.37, -5.0, 12.5, 2.625, 2.65, 2.675, 2.65, 72, 300.0), "
            "(7002, 1, '2026-12-28 10:00:05', 41.821, 123.371, NULL, NULL, NULL, NULL, NULL, NULL, 72, 300.0)"
        )
        self.conn.commit()
        ov = analytics.get_overview(self.conn, car_id=1)
        st = ov["latest_status"]
        self.assertEqual(st["outside_temp"], -5.0)
        self.assertEqual(st["inside_temp"], 12.5)
        self.assertTrue(st["outside_temp_is_fallback"])
        self.assertTrue(st["inside_temp_is_fallback"])
        self.assertTrue(st["tpms_is_fallback"])
        self.assertEqual(st["tpms"]["fl"], 2.625)
        self.assertEqual(st["tpms"]["rr"], 2.65)
        self.assertIn("2026-12-28 10:00:00", st["tpms_updated_at"])

    def test_park_location_and_prev_drive_provenance(self) -> None:
        self.conn.execute("INSERT INTO geofences (id, name, latitude, longitude, radius) VALUES (81, '家里地库', 41.82, 123.37, 150)")
        self.conn.execute(
            "INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min, end_geofence_id, start_position_id, end_position_id) VALUES "
            "(801, 1, '2026-12-27 08:00:00', '2026-12-27 08:25:00', 11.4, 25, 81, 8011, 8012), "
            "(802, 1, '2026-12-27 14:00:00', '2026-12-27 14:20:00', 8.0, 20, 81, 8021, 8022)"
        )
        self.conn.execute(
            "INSERT INTO positions (id, car_id, date, drive_id, battery_level, usable_battery_level, rated_battery_range_km, outside_temp) VALUES "
            "(8011, 1, '2026-12-27 08:00:00', 801, 75, 75, 310.0, -6.0), "
            "(8012, 1, '2026-12-27 08:25:00', 801, 70, 70, 290.0, -6.0), "
            "(8021, 1, '2026-12-27 14:00:00', 802, 68, 68, 281.0, -4.0), "
            "(8022, 1, '2026-12-27 14:20:00', 802, 65, 65, 269.0, -4.0)"
        )
        self.conn.execute(
            "INSERT INTO states (id, car_id, state, start_date, end_date) VALUES "
            "(8801, 1, 'asleep', '2026-12-27 08:30:00', '2026-12-27 13:55:00')"
        )
        self.conn.commit()

        drain = analytics.get_parked_drain(self.conn, car_id=1, days=30, limit=0)
        self.assertTrue(drain["events"])
        ev = drain["events"][0]
        self.assertEqual(ev["park_location"], "家里地库")
        self.assertIsNotNone(ev["prev_drive"])
        self.assertEqual(ev["prev_drive"]["id"], 801)
        self.assertIsNotNone(ev["next_drive"])
        self.assertEqual(ev["next_drive"]["id"], 802)

        now = datetime(2026, 12, 27, 15, 0, 0, tzinfo=timezone.utc)
        tl = analytics.get_state_timeline(self.conn, hours=24, car_id=1, now_utc=now)
        asl = [iv for iv in tl["intervals"] if iv["category"] == "asleep"]
        self.assertTrue(asl)
        self.assertEqual(asl[0]["park_location"], "家里地库")
        self.assertEqual(asl[0]["prev_drive_id"], 801)


if __name__ == "__main__":
    unittest.main()
