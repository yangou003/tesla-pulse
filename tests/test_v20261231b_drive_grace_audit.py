"""v1.0.3: driving-state HTTP 408 grace + Drive Odometer Audit (100% fictitious data)."""
from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from backend import drive_audit
from backend.collector import TeslaCollector, get_collector, reset_collector
from backend.config import HAS_CRYPTOGRAPHY, AppConfig
from backend.database import init_db
from tests.test_task_b import _MockHttpClient, _idle_vehicle_data, _mock_decrypt, _mock_encrypt

try:
    import backend.analytics as analytics
except Exception:  # pragma: no cover
    analytics = None


def _drive_payload(shift: str, speed_odo: float = 5000.0) -> dict:
    payload = _idle_vehicle_data(shift_state=shift)
    payload["response"]["vehicle_state"]["odometer"] = speed_odo
    return payload


class TestDrivingDisconnectGrace(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="tp_grace_")
        self.config = AppConfig(
            db_path=os.path.join(self.tmpdir, "t.db"), collector_default_enabled=False, timezone="Asia/Shanghai"
        )
        self.http = _MockHttpClient()
        self._patches = []
        if not HAS_CRYPTOGRAPHY:
            for tgt, fn in (("backend.database.encrypt_secret", _mock_encrypt), ("backend.database.decrypt_secret", _mock_decrypt)):
                p = mock.patch(tgt, side_effect=fn)
                p.start()
                self._patches.append(p)
        reset_collector()

    def tearDown(self) -> None:
        inst = get_collector()
        if inst is not None:
            inst.close()
        reset_collector()
        for p in self._patches:
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _driving_collector(self) -> TeslaCollector:
        c = TeslaCollector(self.config, http_client=self.http, asleep_poll_interval=60.0,
                           online_poll_interval=15.0, driving_poll_interval=5.0)
        await c.set_refresh_token("SECRET_REFRESH_TOKEN_GRACE_000001", region="cn")
        await c.set_enabled(True)
        c._conn.execute(
            "INSERT OR REPLACE INTO car_settings (id, suspend_min, suspend_after_idle_min, req_not_unlocked, use_streaming_api, enabled) "
            "VALUES (1, 21, 15, 1, 0, 1)"
        )
        c._conn.commit()
        c._needs_startup_probe = False
        c._vehicle_id = 123456789
        c._state = "online"
        self.http.vehicles_payload["response"][0]["state"] = "online"
        self.http.vehicle_data_status = 200
        self.http.vehicle_data_payload = _drive_payload("D")
        await c.poll_once()
        self.assertEqual(c._state, "driving")
        self.assertIsNotNone(c._active_drive)
        return c

    def _n_drives(self, c: TeslaCollector) -> int:
        return c._conn.execute("SELECT COUNT(*) FROM drives").fetchone()[0]

    def _open_states(self, c: TeslaCollector) -> list[str]:
        return [r[0] for r in c._conn.execute("SELECT state FROM states WHERE end_date IS NULL")]

    def _vd_calls(self) -> int:
        return len([x for x in self.http.calls if "vehicle_data" in x[1]])

    async def test_1_single_408_probe_online_resumes_same_drive(self) -> None:
        c = await self._driving_collector()
        try:
            drive_id = c._active_drive["id"]
            offline_before = c._conn.execute("SELECT COUNT(*) FROM states WHERE state='offline'").fetchone()[0]
            self.http.vehicle_data_status = 408
            wait = await c.poll_once()
            self.assertEqual(wait, c.driving_grace_online_retry)
            self.assertLess(wait, 15.0)
            self.assertIsNotNone(c._active_drive)
            self.assertEqual(c._state, "driving")
            self.assertNotIn("offline", self._open_states(c))
            self.assertEqual(
                c._conn.execute("SELECT COUNT(*) FROM states WHERE state='offline'").fetchone()[0], offline_before
            )
            self.http.vehicle_data_status = 200
            await c.poll_once()
            self.assertIsNone(c._driving_disconnect_since)
            self.assertEqual(c._active_drive["id"], drive_id)
            self.assertEqual(self._n_drives(c), 1)
        finally:
            c.close()

    async def test_2_tunnel_offline_recovers_within_grace(self) -> None:
        c = await self._driving_collector()
        try:
            drive_id = c._active_drive["id"]
            self.http.vehicle_data_status = 408
            self.http.vehicles_payload["response"][0]["state"] = "offline"
            wait = await c.poll_once()
            self.assertEqual(wait, c.driving_grace_offline_probe)
            self.assertIsNotNone(c._active_drive)
            # While offline: light probes only, vehicle_data must NOT be called
            self.http.calls.clear()
            await c.poll_once()
            self.assertEqual(self._vd_calls(), 0)
            self.assertEqual(self._n_drives(c), 1)
            # Signal back: one vehicle_data, still driving -> seamless continuation
            self.http.vehicles_payload["response"][0]["state"] = "online"
            self.http.vehicle_data_status = 200
            self.http.calls.clear()
            await c.poll_once()
            self.assertEqual(self._vd_calls(), 1)
            self.assertEqual(c._active_drive["id"], drive_id)
            self.assertIsNone(c._driving_disconnect_since)
            self.assertEqual(self._n_drives(c), 1)
        finally:
            c.close()

    async def test_3_underground_garage_then_park_finishes_normally(self) -> None:
        c = await self._driving_collector()
        try:
            self.http.vehicle_data_status = 408
            self.http.vehicles_payload["response"][0]["state"] = "offline"
            await c.poll_once()
            self.http.vehicles_payload["response"][0]["state"] = "online"
            self.http.vehicle_data_status = 200
            self.http.vehicle_data_payload = _drive_payload("P", 5002.0)
            await c.poll_once()
            self.assertIsNone(c._active_drive)
            row = c._conn.execute("SELECT end_date, end_km FROM drives").fetchone()
            self.assertIsNotNone(row["end_date"])
            self.assertEqual(self._n_drives(c), 1)
            self.assertEqual(c._state, "online")
        finally:
            c.close()

    async def test_4_grace_timeout_finalizes_on_last_valid_frame(self) -> None:
        c = await self._driving_collector()
        try:
            last_frame = c._active_drive["last_date"]
            self.http.vehicle_data_status = 408
            self.http.vehicles_payload["response"][0]["state"] = "offline"
            await c.poll_once()
            c._driving_disconnect_since -= c.driving_disconnect_grace + 5.0
            self.http.calls.clear()
            wait = await c.poll_once()
            self.assertEqual(wait, c.asleep_poll_interval)
            self.assertEqual(self._vd_calls(), 0)
            self.assertIsNone(c._active_drive)
            row = c._conn.execute("SELECT end_date FROM drives").fetchone()
            self.assertEqual(row["end_date"], last_frame)
            self.assertEqual(c._state, "offline")
        finally:
            c.close()

    async def test_5_probe_asleep_ends_drive_immediately(self) -> None:
        c = await self._driving_collector()
        try:
            self.http.vehicle_data_status = 408
            self.http.vehicles_payload["response"][0]["state"] = "asleep"
            wait = await c.poll_once()
            self.assertEqual(wait, c.asleep_poll_interval)
            self.assertIsNone(c._active_drive)
            self.assertEqual(c._state, "asleep")
        finally:
            c.close()

    async def test_6_non_driving_online_408_keeps_legacy_backoff(self) -> None:
        c = TeslaCollector(self.config, http_client=self.http, asleep_poll_interval=60.0, online_poll_interval=15.0)
        try:
            await c.set_refresh_token("SECRET_REFRESH_TOKEN_GRACE_000002", region="cn")
            await c.set_enabled(True)
            c._needs_startup_probe = False
            c._vehicle_id = 123456789
            c._state = "online"
            self.http.vehicles_payload["response"][0]["state"] = "online"
            self.http.vehicle_data_status = 408
            wait = await c.poll_once()
            self.assertEqual(wait, 60.0)
            self.assertEqual(c._state, "offline")
            self.assertIsNone(c._driving_disconnect_since)
        finally:
            c.close()


def _mk_db(tmpdir: str) -> sqlite3.Connection:
    conn = init_db(os.path.join(tmpdir, "audit.db"))
    conn.row_factory = sqlite3.Row
    return conn


def _ins(conn: sqlite3.Connection, did: int, s: str, e: str, sk: float, ek: float, dist: float) -> None:
    conn.execute(
        "INSERT INTO drives (id, car_id, start_date, end_date, start_km, end_km, distance, duration_min) "
        "VALUES (?, 1, ?, ?, ?, ?, ?, 20)",
        (did, s, e, sk, ek, dist),
    )


class TestDriveOdometerAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="tp_audit_")
        self.conn = _mk_db(self.tmpdir)

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_1_gap_between_drives(self) -> None:
        _ins(self.conn, 1, "2030-01-01 08:00:00", "2030-01-01 08:20:00", 1000.0, 1010.0, 10.0)
        _ins(self.conn, 2, "2030-01-01 08:22:00", "2030-01-01 08:42:00", 1015.0, 1025.0, 10.0)
        self.conn.commit()
        rows = {r["drive_id"]: r for r in drive_audit.audit_rows(self.conn, 1)}
        self.assertTrue(rows[2]["has_gap_before"])
        self.assertAlmostEqual(rows[2]["gap_before_km"], 5.0, places=3)
        self.assertIn(drive_audit.CAUSE_TUNNEL, rows[2]["causes"])
        self.assertFalse(rows[1]["flagged"])
        res = drive_audit.build_audit(self.conn, 1, days=0)
        self.assertEqual(res["summary"]["status"], "warn")
        self.assertAlmostEqual(res["summary"]["gap_before_total_km"], 5.0, places=2)

    def test_2_in_drive_odometer_deviation(self) -> None:
        _ins(self.conn, 1, "2030-01-01 08:00:00", "2030-01-01 08:20:00", 2000.0, 2015.0, 10.0)
        self.conn.commit()
        r = drive_audit.audit_rows(self.conn, 1)[0]
        self.assertTrue(r["has_odo_diff"])
        self.assertAlmostEqual(r["odo_diff_km"], 5.0, places=3)
        self.assertAlmostEqual(r["odo_delta_km"], 15.0, places=3)
        self.assertAlmostEqual(r["recorded_km"], 10.0, places=3)
        self.assertIn(drive_audit.CAUSE_ODO_BIAS, r["causes"])

    def test_3_tail_unrecorded(self) -> None:
        _ins(self.conn, 1, "2030-01-01 08:00:00", "2030-01-01 08:20:00", 3000.0, 3010.0, 10.0)
        self.conn.execute(
            "INSERT INTO positions (car_id, date, odometer) VALUES (1, '2030-01-01 09:00:00', 3013.5)"
        )
        self.conn.commit()
        tail = drive_audit.latest_drive_tail(self.conn, 1)
        self.assertTrue(tail["flagged"])
        self.assertAlmostEqual(tail["tail_unrecorded_km"], 3.5, places=3)
        res = drive_audit.build_audit(self.conn, 1, days=0)
        self.assertEqual(res["summary"]["status"], "warn")
        self.assertAlmostEqual(res["summary"]["tail_unrecorded_km"], 3.5, places=3)

    def test_4_continuous_drives_no_false_positive(self) -> None:
        _ins(self.conn, 1, "2030-01-01 08:00:00", "2030-01-01 08:20:00", 4000.0, 4010.0, 10.0)
        _ins(self.conn, 2, "2030-01-01 09:00:00", "2030-01-01 09:20:00", 4010.1, 4020.2, 10.05)
        self.conn.execute("INSERT INTO positions (car_id, date, odometer) VALUES (1, '2030-01-01 10:00:00', 4020.3)")
        self.conn.commit()
        res = drive_audit.build_audit(self.conn, 1, days=0)
        self.assertEqual(res["summary"]["status"], "ok")
        self.assertEqual(res["summary"]["anomaly_count"], 0)
        self.assertEqual(res["items"], [])

    @unittest.skipIf(analytics is None, "analytics unavailable")
    def test_6_list_drives_badges_and_api_wrapper(self) -> None:
        _ins(self.conn, 1, "2030-01-01 08:00:00", "2030-01-01 08:20:00", 1000.0, 1010.0, 10.0)
        _ins(self.conn, 2, "2030-01-01 08:22:00", "2030-01-01 08:42:00", 1015.0, 1025.0, 10.0)
        self.conn.commit()
        res = analytics.list_drives(self.conn, car_id=1, hide_short=False)
        by_id = {i["id"]: i for i in res["items"]}
        self.assertTrue(by_id[2]["has_gap_before"])
        self.assertAlmostEqual(by_id[2]["gap_before_km"], 5.0, places=3)
        self.assertFalse(by_id[1]["audit_flagged"])
        api = analytics.get_drive_odometer_audit(self.conn, car_id=1, days=0)
        self.assertEqual(api["summary"]["gap_before_count"], 1)

    def test_7_audit_query_never_touches_positions_scan(self) -> None:
        _ins(self.conn, 1, "2030-01-01 08:00:00", "2030-01-01 08:20:00", 1000.0, 1010.0, 10.0)
        self.conn.commit()
        stmts: list[str] = []
        self.conn.set_trace_callback(stmts.append)
        drive_audit.audit_rows(self.conn, 1)
        self.conn.set_trace_callback(None)
        self.assertTrue(stmts)
        self.assertFalse([s for s in stmts if "FROM positions" in s])
        plan = " ".join(
            str(r[3]) for r in self.conn.execute(
                "EXPLAIN QUERY PLAN SELECT odometer, date FROM positions WHERE car_id = 1 AND odometer > 0 ORDER BY date DESC LIMIT 1"
            )
        )
        self.assertNotIn("SCAN positions", plan.replace("USING INDEX", ""))


class TestLiveFinishAudit(unittest.IsolatedAsyncioTestCase):
    async def test_finish_drive_live_audit_logs_warning_and_hint(self) -> None:
        tmp = tempfile.mkdtemp(prefix="tp_audit_live_")
        patches = []
        if not HAS_CRYPTOGRAPHY:
            for tgt, fn in (("backend.database.encrypt_secret", _mock_encrypt), ("backend.database.decrypt_secret", _mock_decrypt)):
                p = mock.patch(tgt, side_effect=fn)
                p.start()
                patches.append(p)
        reset_collector()
        cfg = AppConfig(db_path=os.path.join(tmp, "t.db"), collector_default_enabled=False, timezone="Asia/Shanghai")
        c = TeslaCollector(cfg, http_client=_MockHttpClient())
        notes: list[dict] = []

        class _N:
            def on_drive_finished(self, **kw):
                notes.append(kw)

        c._notifier = _N()
        try:
            _ins(c._conn, 1, "2030-01-01 08:00:00", "2030-01-01 08:20:00", 1000.0, 1010.0, 10.0)
            c._conn.execute(
                "INSERT INTO drives (id, car_id, start_date, start_km) VALUES (2, 1, '2030-01-01 08:22:00', 1015.0)"
            )
            c._conn.commit()
            c._active_drive = {
                "id": 2, "start_date": "2030-01-01 08:22:00", "start_address_id": None, "start_geofence_id": None,
                "start_km": 1015.0, "end_km": 1025.0, "speed_max": 60, "power_max": 10, "power_min": -5,
                "outside_temps": [], "inside_temps": [], "end_ideal_range_km": None, "end_rated_range_km": None,
                "last_lat": None, "last_lng": None, "last_date": "2030-01-01 08:42:00",
            }
            await c._finish_drive(use_last_frame=True)
            logs = c._conn.execute(
                "SELECT level, message FROM collector_logs WHERE event_type = 'drive_odometer_audit'"
            ).fetchall()
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["level"], "WARNING")
            self.assertIn("5.00", logs[0]["message"])
            self.assertEqual(len(notes), 1)
            self.assertIn("里程审计", notes[0].get("audit_hint", ""))
        finally:
            c.close()
            reset_collector()
            for p in patches:
                p.stop()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
