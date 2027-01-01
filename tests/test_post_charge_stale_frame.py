"""Unit tests for post-charge stale positions frame & parked drain time-regression guards.

All fixtures use purely fictitious 2032 dates, synthetic IDs, and synthetic metrics.
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from backend import analytics, drive_audit
from backend.collector import TeslaCollector
from backend.config import AppConfig
from backend.database import init_db


def _seed_car(conn) -> None:
    conn.execute("INSERT INTO cars (id, name, efficiency) VALUES (1, 'Demo EV', 0.145)")
    conn.execute(
        "INSERT INTO car_settings (id, enabled, free_supercharging) VALUES (1, 0, 0)"
    )
    conn.commit()


class TestPostChargeStaleFrameGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "demo_post_charge.db"
        self.conn = init_db(self.db_path)
        analytics._clear_analytics_caches()
        _seed_car(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _seed_pre_charge_and_finished_charge(self) -> None:
        # Drive ended at 10:00 with 2% battery
        self.conn.execute(
            """
            INSERT INTO positions (
                id, car_id, drive_id, date, latitude, longitude, speed, power,
                odometer, battery_level, usable_battery_level,
                rated_battery_range_km, ideal_battery_range_km, outside_temp, inside_temp
            ) VALUES (10, 1, 1, '2032-05-10 10:00:00', 31.2, 121.4, 0, 0, 1000.0, 2, 2, 8.0, 7.5, -3.0, 18.0)
            """
        )
        self.conn.execute(
            """
            INSERT INTO drives (
                id, car_id, start_date, end_date, start_km, end_km, distance,
                duration_min, start_position_id, end_position_id
            ) VALUES (1, 1, '2032-05-10 09:40:00', '2032-05-10 10:00:00', 990.0, 1000.0, 10.0, 20, 10, 10)
            """
        )
        # Charge ran 10:02 -> 11:47 (105 min), ended at 100%, NO positions rows written during charge
        self.conn.execute(
            """
            INSERT INTO charging_processes (
                id, car_id, start_date, end_date, start_battery_level, end_battery_level,
                start_rated_range_km, end_rated_range_km, charge_energy_added, duration_min
            ) VALUES (1, 1, '2032-05-10 10:02:00', '2032-05-10 11:47:00', 2, 100, 8.0, 410.0, 56.0, 105)
            """
        )
        self.conn.execute(
            """
            INSERT INTO charges (
                id, charging_process_id, date, battery_level, usable_battery_level,
                rated_battery_range_km, ideal_battery_range_km, outside_temp, charger_power, charge_energy_added
            ) VALUES (1, 1, '2032-05-10 11:47:00', 100, 100, 410.0, 405.0, -5.0, 10, 56.0)
            """
        )
        # Vehicle just transitioned from charging -> online at 11:47:00
        self.conn.execute(
            """
            INSERT INTO states (id, car_id, state, start_date, end_date)
            VALUES (1, 1, 'charging', '2032-05-10 10:02:00', '2032-05-10 11:47:00'),
                   (2, 1, 'online', '2032-05-10 11:47:00', NULL)
            """
        )
        self.conn.commit()

    def test_overview_uses_newer_charge_sample_and_blocks_phantom_drain(self) -> None:
        self._seed_pre_charge_and_finished_charge()
        ov = analytics.get_overview(
            self.conn,
            car_id=1,
            timezone="Asia/Shanghai",
            now_utc=datetime(2032, 5, 10, 11, 48, 0, tzinfo=timezone.utc),
        )
        st = ov["latest_status"]
        self.assertEqual(st["state"], "online")
        self.assertEqual(st["date"], "2032-05-10 11:47:00")
        self.assertEqual(st["battery_level"], 100)
        self.assertEqual(st["usable_battery_level"], 100)
        self.assertAlmostEqual(st["rated_battery_range_km"], 410.0, places=1)
        # Coordinates & odometer still preserved from latest positions row
        self.assertAlmostEqual(st["latitude"], 31.2, places=3)
        self.assertAlmostEqual(st["odometer_km"], 1000.0, places=1)
        # Parked monitoring must NOT show 98% phantom drain
        self.assertEqual(ov["parked_duration_min"], 0)
        self.assertEqual(ov["parked_soc_delta_pct"], 0)

    def test_normal_post_charge_parked_drain_still_calculated(self) -> None:
        self._seed_pre_charge_and_finished_charge()
        # A genuinely newer positions row arrives 2 hours after charge finished showing 100% -> 98%
        self.conn.execute(
            """
            INSERT INTO positions (
                id, car_id, drive_id, date, latitude, longitude, speed, power,
                odometer, battery_level, usable_battery_level,
                rated_battery_range_km, ideal_battery_range_km, outside_temp
            ) VALUES (11, 1, NULL, '2032-05-10 13:47:00', 31.2, 121.4, 0, 0, 1000.0, 98, 98, 401.0, 396.0, -6.0)
            """
        )
        self.conn.commit()
        ov = analytics.get_overview(
            self.conn,
            car_id=1,
            timezone="Asia/Shanghai",
            now_utc=datetime(2032, 5, 10, 13, 47, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(ov["latest_status"]["battery_level"], 98)
        self.assertEqual(ov["latest_status"]["date"], "2032-05-10 13:47:00")
        self.assertEqual(ov["parked_duration_min"], 120)
        self.assertEqual(ov["parked_soc_delta_pct"], -2)

    def test_finish_charge_inserts_silent_position_snapshot_without_polluting_audit(self) -> None:
        # Seed pre-charge position and drive
        self.conn.execute(
            """
            INSERT INTO positions (
                id, car_id, drive_id, date, latitude, longitude, speed, power,
                odometer, battery_level, usable_battery_level,
                rated_battery_range_km, ideal_battery_range_km, outside_temp, inside_temp
            ) VALUES (10, 1, 1, '2032-05-10 10:00:00', 31.2, 121.4, 0, 0, 1000.0, 2, 2, 8.0, 7.5, -3.0, 18.0)
            """
        )
        self.conn.execute(
            """
            INSERT INTO drives (
                id, car_id, start_date, end_date, start_km, end_km, distance,
                duration_min, start_position_id, end_position_id
            ) VALUES (1, 1, '2032-05-10 09:40:00', '2032-05-10 10:00:00', 990.0, 1000.0, 10.0, 20, 10, 10)
            """
        )
        self.conn.execute(
            """
            INSERT INTO charging_processes (
                id, car_id, start_date, end_date, start_battery_level, start_rated_range_km
            ) VALUES (1, 1, '2032-05-10 10:02:00', NULL, 2, 8.0)
            """
        )
        self.conn.execute(
            """
            INSERT INTO charges (
                id, charging_process_id, date, battery_level, usable_battery_level,
                rated_battery_range_km, ideal_battery_range_km, outside_temp, charger_power, charge_energy_added
            ) VALUES (1, 1, '2032-05-10 11:47:00', 100, 100, 410.0, 405.0, -5.0, 10, 56.0)
            """
        )
        self.conn.commit()

        cfg = AppConfig(
            db_path=self.db_path,
            auth_username="demo",
            auth_password="DemoPassword123!",
            jwt_secret="unit-test-secret",
        )
        emitted: list[str] = []

        async def _run() -> None:
            svc = TeslaCollector(cfg)
            try:
                svc._car_id = 1
                svc._active_charge = {
                    "id": 1,
                    "start_date": "2032-05-10 10:02:00",
                    "energy_added": 56.0,
                    "outside_temps": [-5.0],
                    "end_battery_level": 100,
                    "end_rated_range_km": 410.0,
                    "end_ideal_range_km": 405.0,
                    "fast_charger": True,
                    "lat": 31.2,
                    "lng": 121.4,
                    "position_id": 10,
                    "geofence": None,
                }
                svc._emit_notify = lambda ev, **kw: emitted.append(ev)  # type: ignore[method-assign]
                await svc._finish_charge(end_date_override="2032-05-10 11:47:00")
            finally:
                svc.close()

        asyncio.run(_run())

        latest_pos = self.conn.execute(
            "SELECT drive_id, date, battery_level, usable_battery_level, odometer FROM positions WHERE car_id = 1 ORDER BY date DESC, id DESC LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(latest_pos)
        self.assertIsNone(latest_pos["drive_id"])
        self.assertEqual(latest_pos["date"], "2032-05-10 11:47:00")
        self.assertEqual(latest_pos["battery_level"], 100)
        self.assertEqual(latest_pos["usable_battery_level"], 100)
        self.assertAlmostEqual(latest_pos["odometer"], 1000.0, places=1)
        self.assertEqual(emitted, ["on_charge_finished"])

        # Must not pollute drive odometer audit
        audit = drive_audit.build_audit(self.conn, car_id=1, days=30, timezone="Asia/Shanghai")
        self.assertEqual(audit["summary"]["status"], "ok")

    def test_parked_drain_audit_not_polluted_by_post_charge_transient(self) -> None:
        self._seed_pre_charge_and_finished_charge()
        drain = analytics.get_parked_drain(self.conn, car_id=1, days=30, limit=10, timezone="Asia/Shanghai")
        events = drain.get("events") or drain.get("items") or []
        for ev in events:
            delta = ev.get("soc_delta_pct")
            if delta is not None:
                self.assertGreater(float(delta), -90.0)


if __name__ == "__main__":
    unittest.main()
