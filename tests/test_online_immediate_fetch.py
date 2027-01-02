"""Tests for immediate first vehicle_data fetch on asleep/offline -> online transition (100% fictitious data)."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from backend.collector import TeslaCollector, get_collector, reset_collector
from backend.config import HAS_CRYPTOGRAPHY, AppConfig
from tests.test_task_b import _MockHttpClient, _idle_vehicle_data, _mock_decrypt, _mock_encrypt


class TestOnlineImmediateFirstFrame(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="tp_imm_fetch_")
        self.config = AppConfig(
            db_path=os.path.join(self.tmpdir, "t.db"),
            collector_default_enabled=False,
            timezone="Asia/Shanghai",
        )
        self.http = _MockHttpClient()
        self._patches = []
        if not HAS_CRYPTOGRAPHY:
            for tgt, fn in (
                ("backend.database.encrypt_secret", _mock_encrypt),
                ("backend.database.decrypt_secret", _mock_decrypt),
            ):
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

    async def _make_sleeping_collector(self, initial_state: str = "offline") -> TeslaCollector:
        c = TeslaCollector(
            self.config,
            http_client=self.http,
            asleep_poll_interval=60.0,
            online_poll_interval=15.0,
            driving_poll_interval=5.0,
        )
        await c.set_refresh_token("SECRET_REFRESH_TOKEN_IMM_000001", region="cn")
        await c.set_enabled(True)
        c._conn.execute(
            "INSERT OR REPLACE INTO car_settings "
            "(id, suspend_min, suspend_after_idle_min, req_not_unlocked, use_streaming_api, enabled) "
            "VALUES (1, 21, 15, 1, 0, 1)"
        )
        c._conn.commit()
        c._needs_startup_probe = False
        c._vehicle_id = 987654321
        c._record_state_transition(initial_state, reason="test init", force=True)
        self.http.calls.clear()
        return c

    def _vd_calls(self) -> int:
        return len([x for x in self.http.calls if "vehicle_data" in x[1]])

    async def test_1_offline_to_online_immediately_fetches_and_starts_drive(self) -> None:
        """When light probe detects online from offline/asleep, fetch vehicle_data immediately without 15s wait."""
        for start_state in ("offline", "asleep"):
            with self.subTest(start_state=start_state):
                self.http = _MockHttpClient()
                self.config = AppConfig(
                    db_path=os.path.join(self.tmpdir, f"t_{start_state}.db"),
                    collector_default_enabled=False,
                    timezone="Asia/Shanghai",
                )
                c = await self._make_sleeping_collector(start_state)
                self.http.vehicles_payload["response"][0]["state"] = "online"
                payload = _idle_vehicle_data(shift_state="D")
                payload["response"]["vehicle_state"]["odometer"] = 1234.5
                self.http.vehicle_data_status = 200
                self.http.vehicle_data_payload = payload

                next_wait = await c.poll_once()

                self.assertEqual(self._vd_calls(), 1)
                self.assertEqual(c._state, "driving")
                self.assertIsNotNone(c._active_drive)
                self.assertEqual(next_wait, c.driving_poll_interval)
                drives_cnt = c._conn.execute("SELECT COUNT(*) FROM drives").fetchone()[0]
                self.assertEqual(drives_cnt, 1)
                c.close()

    async def test_2_stale_light_probe_408_backs_off_to_60s_without_oscillation(self) -> None:
        """If light probe cache lags (reports online) and immediate vehicle_data returns HTTP 408,
        collector must back off cleanly to offline/asleep with full 60s interval, zero retries, and no phantom online row."""
        c = await self._make_sleeping_collector("offline")
        # Stale light probe reports online, but actual vehicle_data returns HTTP 408
        self.http.vehicles_payload["response"][0]["state"] = "online"
        self.http.vehicle_data_status = 408

        next_wait = await c.poll_once()

        self.assertEqual(self._vd_calls(), 1)
        self.assertEqual(c._state, "offline")
        self.assertEqual(next_wait, 60.0)
        self.assertIsNone(c._pending_external_wake)
        # Ensure zero phantom "online" state rows were inserted
        online_rows = c._conn.execute(
            "SELECT COUNT(*) FROM states WHERE state = 'online'"
        ).fetchone()[0]
        self.assertEqual(online_rows, 0)
        open_states = [
            r[0] for r in c._conn.execute("SELECT state FROM states WHERE end_date IS NULL")
        ]
        self.assertEqual(open_states, ["offline"])
        c.close()

    async def test_3_asleep_stays_asleep_with_60s_light_probe_only(self) -> None:
        """Sleeping vehicle must never trigger vehicle_data and must retain full 60s light probe interval."""
        c = await self._make_sleeping_collector("asleep")
        self.http.vehicles_payload["response"][0]["state"] = "asleep"

        next_wait = await c.poll_once()

        self.assertEqual(self._vd_calls(), 0)
        self.assertEqual(c._state, "asleep")
        self.assertEqual(next_wait, 60.0)
        c.close()


if __name__ == "__main__":
    unittest.main()
