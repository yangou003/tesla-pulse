from __future__ import annotations

import json
import tempfile
import unittest
import zlib
from datetime import datetime, timezone
from pathlib import Path

from backend import analytics
from backend.database import get_conn, init_db


def _pack_raw(payload: dict) -> bytes:
    return zlib.compress(json.dumps(payload).encode("utf-8"))


class SleepWakeAuditExemptionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_wake_audit.db"
        init_db(self.db_path)
        analytics._clear_analytics_caches()
        self.conn = get_conn(self.db_path)
        self.conn.execute("INSERT INTO cars (id, name, model, efficiency) VALUES (1, 'DemoEV', 'Y', 0.14)")
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        analytics._clear_analytics_caches()
        self._tmp.cleanup()

    def test_ota_pre_and_post_reboot_wakes_exempt_from_external_wake(self) -> None:
        # Simulated overnight OTA: 18:10~18:50 UTC (02:10~02:50 BJT)
        self.conn.execute(
            "INSERT INTO updates (id, car_id, version, start_date, end_date) VALUES (1, 1, '2025.20.1', '2025-05-01 18:12:00', '2025-05-01 18:50:00')"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES (1, 'offline', '2025-05-01 12:00:00', '2025-05-01 18:10:00')"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES (1, 'updating', '2025-05-01 18:12:00', '2025-05-01 18:50:00')"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES (1, 'online', '2025-05-01 18:50:00', '2025-05-01 19:06:00')"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES (1, 'asleep', '2025-05-01 19:06:00', '2025-05-02 06:00:00')"
        )
        # Pre-OTA wake (2m before start) & Post-OTA reboot sleep-wait wake (16m after end, late night)
        self.conn.execute(
            """
            INSERT INTO wake_audit_events (
                car_id, event_type, start_time, end_time, duration_min,
                start_battery_level, end_battery_level, is_suspected_external, summary
            ) VALUES
            (1, 'external_wake', '2025-05-01 18:10:00', '2025-05-01 18:12:00', 2.0, 90, 90, 1, '结束原因: software_update'),
            (1, 'external_wake', '2025-05-01 18:50:10', '2025-05-01 19:06:10', 16.0, 90, 90, 1, '结束原因: entered asleep')
            """
        )
        # Also add 1 daytime zero-drain unattributed wake (should NOT be dragged into severe by OTA wakes)
        self.conn.execute(
            """
            INSERT INTO wake_audit_events (
                car_id, event_type, start_time, end_time, duration_min,
                start_battery_level, end_battery_level, is_suspected_external, summary
            ) VALUES
            (1, 'external_wake', '2025-05-02 03:00:00', '2025-05-02 03:10:00', 10.0, 90, 90, 1, '结束原因: http_408_confirmed_offline')
            """
        )
        self.conn.commit()

        now_utc = datetime(2025, 5, 2, 6, 0, 0, tzinfo=timezone.utc)
        tl = analytics.get_state_timeline(self.conn, hours=24, car_id=1, timezone="Asia/Shanghai", now_utc=now_utc)
        self.assertEqual(tl["summary"]["external_wake_count"], 0)
        self.assertEqual(tl["summary"]["ota_wake_count"], 2)
        self.assertEqual(tl["summary"]["neutral_wake_count"], 1)

        diag = analytics.get_drain_diagnostics(self.conn, days=1, car_id=1, timezone="Asia/Shanghai", now_utc=now_utc)
        ew_check = next(c for c in diag["checks"] if c["key"] == "external_wake")
        self.assertEqual(ew_check["value"], 0)
        self.assertEqual(ew_check["ota_wake_count"], 2)
        self.assertEqual(ew_check["neutral_count"], 1)
        self.assertEqual(ew_check["status"], "pass")

    def test_short_move_micro_displacement_and_unlock_exempt_from_external_wake(self) -> None:
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES (1, 'offline', '2025-05-02 01:00:00', '2025-05-02 02:55:00')"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES (1, 'online', '2025-05-02 02:55:00', '2025-05-02 03:06:00')"
        )
        self.conn.execute(
            "INSERT INTO states (car_id, state, start_date, end_date) VALUES (1, 'offline', '2025-05-02 03:06:00', '2025-05-02 06:00:00')"
        )
        self.conn.execute(
            """
            INSERT INTO wake_audit_events (
                car_id, event_type, start_time, end_time, duration_min,
                start_battery_level, end_battery_level, is_suspected_external, summary
            ) VALUES
            (1, 'external_wake', '2025-05-02 02:55:00', '2025-05-02 03:06:00', 11.0, 88, 88, 1, '结束原因: http_408_confirmed_offline')
            """
        )
        # Baseline locked archive before wake, then unlocked + micro odometer movement (+0.003 miles ~ 4.8m)
        raw_before = _pack_raw({"vehicle_state": {"odometer": 10000.000, "locked": True, "is_user_present": False}})
        raw_move = _pack_raw({"vehicle_state": {"odometer": 10000.003, "locked": False, "is_user_present": False}})
        self.conn.execute(
            """
            INSERT INTO telemetry_raw_archives (car_id, date, trigger_reason, payload_sha256, raw_bytes, compressed_bytes, payload_zlib)
            VALUES
            (1, '2025-05-02 02:53:40', 'field_diff', 'h1', 100, 50, ?),
            (1, '2025-05-02 02:55:15', 'wake_observed', 'h2', 100, 50, ?)
            """,
            (raw_before, raw_move),
        )
        self.conn.commit()

        now_utc = datetime(2025, 5, 2, 6, 0, 0, tzinfo=timezone.utc)
        tl = analytics.get_state_timeline(self.conn, hours=24, car_id=1, timezone="Asia/Shanghai", now_utc=now_utc)
        self.assertEqual(tl["summary"]["external_wake_count"], 0)
        self.assertEqual(tl["summary"]["short_move_wake_count"], 1)
        short_evs = [iv for iv in tl["intervals"] if iv.get("category") == "short_move"]
        self.assertEqual(len(short_evs), 1)
        self.assertFalse(short_evs[0]["is_suspected_external"])

        diag = analytics.get_drain_diagnostics(self.conn, days=1, car_id=1, timezone="Asia/Shanghai", now_utc=now_utc)
        ew_check = next(c for c in diag["checks"] if c["key"] == "external_wake")
        self.assertEqual(ew_check["value"], 0)
        self.assertEqual(ew_check["short_move_wake_count"], 1)
        self.assertEqual(ew_check["status"], "pass")

    def test_true_high_frequency_external_wakes_still_flagged_red(self) -> None:
        # 3 unattributed daytime wakes within 24h (no OTA, no short move, no user activity) -> must still flag red
        self.conn.execute(
            """
            INSERT INTO wake_audit_events (
                car_id, event_type, start_time, end_time, duration_min,
                start_battery_level, end_battery_level, is_suspected_external, summary
            ) VALUES
            (1, 'external_wake', '2025-05-02 01:00:00', '2025-05-02 01:08:00', 8.0, 80, 80, 1, 'unknown'),
            (1, 'external_wake', '2025-05-02 03:00:00', '2025-05-02 03:08:00', 8.0, 80, 80, 1, 'unknown'),
            (1, 'external_wake', '2025-05-02 05:00:00', '2025-05-02 05:08:00', 8.0, 80, 80, 1, 'unknown')
            """
        )
        self.conn.commit()

        now_utc = datetime(2025, 5, 2, 6, 0, 0, tzinfo=timezone.utc)
        tl = analytics.get_state_timeline(self.conn, hours=24, car_id=1, timezone="Asia/Shanghai", now_utc=now_utc)
        self.assertEqual(tl["summary"]["external_wake_count"], 3)

        diag = analytics.get_drain_diagnostics(self.conn, days=1, car_id=1, timezone="Asia/Shanghai", now_utc=now_utc)
        ew_check = next(c for c in diag["checks"] if c["key"] == "external_wake")
        self.assertEqual(ew_check["value"], 3)
        self.assertEqual(ew_check["status"], "warn")
        self.assertLess(diag["score"], 100)


if __name__ == "__main__":
    unittest.main()
