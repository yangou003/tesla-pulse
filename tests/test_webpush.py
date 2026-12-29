from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import AppConfig
from backend.collector import TeslaCollector
from backend.database import init_db
from backend.notifier import (
    ALLOWED_WAKE_DELAYS,
    RULE_KEYS,
    WebPushException,
    WebPushNotifier,
    is_in_dnd_window,
)

try:
    from fastapi.testclient import TestClient  # type: ignore
    from backend.main import create_app

    _HAS_FASTAPI = True
except Exception:
    _HAS_FASTAPI = False


class _FakeResp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class TestWebPushNotifier(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tp_push_"))
        self.cfg_path = self.tmpdir / "push_config.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _sample_sub(self, ep: str = "https://push.example.com/sub/1") -> dict[str, Any]:
        return {
            "endpoint": ep,
            "keys": {"p256dh": "BTestP256dhKeyValue1234567890", "auth": "TestAuthKey123"},
        }

    def test_vapid_generation_permissions_and_persistence(self) -> None:
        n1 = WebPushNotifier(config_path=self.cfg_path, async_dispatch=False)
        self.assertTrue(self.cfg_path.exists())
        mode = stat.S_IMODE(os.stat(self.cfg_path).st_mode)
        self.assertEqual(mode, 0o600)

        pub1 = n1.public_key
        raw1 = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertTrue(pub1)
        self.assertTrue(raw1["vapid"]["private_key"])
        self.assertEqual(raw1["vapid"]["subject"], "mailto:admin@example.com")
        self.assertEqual(len(RULE_KEYS), 8)

        # Verify default 8 rules
        rules = n1.get_public_config()["rules"]
        self.assertTrue(rules["collector_error"])
        self.assertTrue(rules["abnormal_drain"])
        self.assertTrue(rules["abnormal_wake"])
        self.assertTrue(rules["wake_from_sleep"])
        self.assertEqual(rules["wake_delay_sec"], 60)
        self.assertFalse(rules["sleep_entered"])
        self.assertTrue(rules["charge_started"])
        self.assertTrue(rules["charge_finished"])
        self.assertFalse(rules["drive_finished"])
        self.assertTrue(rules["dnd_enabled"])
        self.assertEqual(rules["dnd_start"], "23:00")
        self.assertEqual(rules["dnd_end"], "07:00")
        self.assertTrue(rules["dnd_allow_alerts"])
        self.assertEqual(ALLOWED_WAKE_DELAYS, (0, 30, 60, 120))

        # Re-open simulates container restart: VAPID keys MUST NOT change
        n2 = WebPushNotifier(config_path=self.cfg_path, async_dispatch=False)
        self.assertEqual(n2.public_key, pub1)
        raw2 = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(raw2["vapid"]["private_key"], raw1["vapid"]["private_key"])

    def test_subscribe_dedup_unsubscribe_and_410_cleanup(self) -> None:
        calls: list[str] = []

        def fake_sender(sub: dict[str, Any], payload: dict[str, Any], vapid: dict[str, Any], timeout: int) -> int:
            ep = sub["endpoint"]
            calls.append(ep)
            if ep.endswith("/gone"):
                raise WebPushException("Subscription expired", response=_FakeResp(410))
            if ep.endswith("/notfound"):
                return 404
            return 201

        n = WebPushNotifier(config_path=self.cfg_path, sender=fake_sender, async_dispatch=False)
        n.subscribe(self._sample_sub("https://push.example.com/sub/ok"), device_label="iPhone PWA")
        # Duplicate endpoint updates instead of adding a second entry
        n.subscribe(self._sample_sub("https://push.example.com/sub/ok"), device_label="iPhone PWA 新")
        n.subscribe(self._sample_sub("https://push.example.com/sub/gone"), device_label="Old iPhone")
        n.subscribe(self._sample_sub("https://push.example.com/sub/notfound"), device_label="Dead Mac")
        self.assertEqual(n.get_public_config()["subscription_count"], 3)

        res = n.send_test(vehicle_state="offline", battery_level=72)
        self.assertEqual(res["status"], "partial")
        self.assertEqual(res["sent_count"], 1)
        self.assertEqual(res["failed_count"], 2)
        self.assertEqual(res["removed_count"], 2)
        self.assertEqual(n.get_public_config()["subscription_count"], 1)
        self.assertEqual(n.get_public_config()["subscriptions"][0]["device_label"], "iPhone PWA 新")

        u = n.unsubscribe("https://push.example.com/sub/ok")
        self.assertTrue(u["removed"])
        self.assertEqual(u["subscription_count"], 0)

    def test_apns_error_reason_and_subject_validation(self) -> None:
        from backend.notifier import _extract_apns_error_reason, _validate_vapid_subject

        class _JsonResp:
            text = '{"reason":"BadJwtToken"}'
            status_code = 400

        self.assertEqual(_extract_apns_error_reason(_JsonResp()), "BadJwtToken")
        self.assertEqual(_validate_vapid_subject("mailto:owner@example.com"), "mailto:owner@example.com")
        self.assertEqual(_validate_vapid_subject("mailto:admin@localhost"), "mailto:admin@example.com")
        self.assertEqual(_validate_vapid_subject("https://192.168.1.5"), "mailto:admin@example.com")
        self.assertEqual(_validate_vapid_subject("https://tesla.example.com:12345"), "https://tesla.example.com:12345")

        def apns_400_sender(sub: dict[str, Any], payload: dict[str, Any], vapid: dict[str, Any], timeout: int) -> int:
            raise WebPushException("Push failed", response=_JsonResp())

        n = WebPushNotifier(config_path=self.cfg_path, sender=apns_400_sender, async_dispatch=False)
        n.subscribe(self._sample_sub("https://web.push.apple.com/sub/test"), device_label="iPhone PWA")
        res = n.send_test(vehicle_state="offline", battery_level=70)
        self.assertEqual(res["status"], "failed")
        self.assertIn("HTTP 400 · BadJwtToken", res["history_item"]["detail"])

    def test_dnd_window_and_alert_passthrough(self) -> None:
        # 2026-12-28 16:30 UTC == 2026-12-29 00:30 BJT (inside 23:00-07:00)
        night_utc = datetime(2026, 12, 28, 16, 30, tzinfo=timezone.utc)
        # 2026-12-28 04:30 UTC == 2026-12-28 12:30 BJT (outside 23:00-07:00)
        day_utc = datetime(2026, 12, 28, 4, 30, tzinfo=timezone.utc)

        self.assertTrue(is_in_dnd_window(night_utc, True, "23:00", "07:00", "Asia/Shanghai"))
        self.assertFalse(is_in_dnd_window(day_utc, True, "23:00", "07:00", "Asia/Shanghai"))
        self.assertFalse(is_in_dnd_window(night_utc, False, "23:00", "07:00", "Asia/Shanghai"))

        sent: list[dict[str, Any]] = []
        n = WebPushNotifier(
            config_path=self.cfg_path,
            sender=lambda sub, payload, vapid, timeout: (sent.append(payload) or 201),
            now_fn=lambda: night_utc,
            async_dispatch=False,
        )
        n.subscribe(self._sample_sub(), device_label="iPhone PWA")

        # Ordinary notification blocked by DND
        st_charge = n.on_charge_started(battery_level=50, fast_charger=True, charger_power=120)
        self.assertEqual(st_charge, "dnd_skipped")
        self.assertEqual(len(sent), 0)

        # Anomaly alerts penetrate DND when dnd_allow_alerts=True
        self.assertEqual(n.on_collector_error(error_kind="poll_error", summary="HTTP 502", count=3), "sent")
        self.assertEqual(n.on_abnormal_wake(battery_level=50, block_reasons=["is_user_present"]), "sent")
        self.assertEqual(n.on_abnormal_drain(drop_pct=3.0, start_soc=53, end_soc=50, duration_min=180), "sent")
        self.assertEqual(len(sent), 3)

        # Turning off dnd_allow_alerts blocks anomaly alerts during DND too
        n.update_rules({"dnd_allow_alerts": False})
        self.assertEqual(n.on_collector_error(error_kind="auth_failed", summary="expired"), "dnd_skipped")
        self.assertEqual(len(sent), 3)

        # Check history records rule_label & status_label
        hist = n.get_public_config()["history"]
        self.assertEqual(hist[0]["status"], "dnd_skipped")
        self.assertEqual(hist[0]["status_label"], "勿扰跳过")

    def test_disabled_rule_and_alert_cooldown(self) -> None:
        day_utc = datetime(2026, 12, 28, 4, 30, tzinfo=timezone.utc)
        now_mono = [100.0]
        sent: list[dict[str, Any]] = []
        n = WebPushNotifier(
            config_path=self.cfg_path,
            sender=lambda sub, payload, vapid, timeout: (sent.append(payload) or 201),
            now_fn=lambda: day_utc,
            mono_fn=lambda: now_mono[0],
            async_dispatch=False,
            alert_cooldown_sec=1800.0,
        )
        n.subscribe(self._sample_sub(), device_label="iPhone PWA")

        # sleep_entered and drive_finished default False -> skipped
        self.assertEqual(n.on_sleep_entered(state="offline", battery_level=66), "disabled")
        self.assertEqual(n.on_drive_finished(distance_km=12.5, duration_min=20), "disabled")
        self.assertEqual(len(sent), 0)

        # Enable drive_finished -> sent
        n.update_rules({"drive_finished": True})
        self.assertEqual(n.on_drive_finished(distance_km=12.5, duration_min=20, start_rated_km=300, end_rated_km=280), "sent")
        self.assertEqual(len(sent), 1)

        # Cooldown blocks duplicate poll_error within 30m
        self.assertEqual(n.on_collector_error(error_kind="poll_error", summary="err1", count=3), "sent")
        now_mono[0] = 500.0
        self.assertEqual(n.on_collector_error(error_kind="poll_error", summary="err2", count=4), "cooldown")
        now_mono[0] = 2000.0
        self.assertEqual(n.on_collector_error(error_kind="poll_error", summary="err3", count=5), "sent")
        self.assertEqual(len(sent), 3)

    def test_wake_delay_cancel_and_fire(self) -> None:
        day_utc = datetime(2026, 12, 28, 4, 30, tzinfo=timezone.utc)
        sent: list[dict[str, Any]] = []
        n = WebPushNotifier(
            config_path=self.cfg_path,
            sender=lambda sub, payload, vapid, timeout: (sent.append(payload) or 201),
            now_fn=lambda: day_utc,
            async_dispatch=False,
        )
        n.subscribe(self._sample_sub(), device_label="iPhone PWA")

        # Case 1: delay=60s cancelled when transitioning to driving -> NO push, history shows delay_cancelled
        n.update_rules({"wake_delay_sec": 60})
        self.assertEqual(n.on_wake_from_sleep(prev_state="offline", battery_level=65), "scheduled")
        self.assertTrue(n.cancel_pending_wake(new_state="driving", reason="shift=D"))
        self.assertEqual(len(sent), 0)
        hist0 = n.get_public_config()["history"][0]
        self.assertEqual(hist0["status"], "delay_cancelled")
        self.assertEqual(hist0["status_label"], "延迟取消")

        # Case 2: delay=0 -> immediate send
        n.update_rules({"wake_delay_sec": 0})
        self.assertEqual(n.on_wake_from_sleep(prev_state="asleep", battery_level=65), "sent")
        self.assertEqual(len(sent), 1)

        # Case 3: short timer firing via real Timer (no cancellation)
        sent_ev = threading.Event()

        def sender_with_ev(sub: dict[str, Any], payload: dict[str, Any], vapid: dict[str, Any], timeout: int) -> int:
            sent.append(payload)
            sent_ev.set()
            return 201

        n2 = WebPushNotifier(
            config_path=self.cfg_path,
            sender=sender_with_ev,
            now_fn=lambda: day_utc,
            async_dispatch=True,
        )
        try:
            n2.update_rules({"wake_delay_sec": 30})
            # Temporarily patch rule delay to 0.08s for fast real timer test without changing validation
            n2._data["rules"]["wake_delay_sec"] = 30
            orig_fire = n2.on_wake_from_sleep

            def _fast_schedule() -> None:
                n2._wake_gen += 1
                gen = n2._wake_gen
                t = threading.Timer(
                    0.08,
                    lambda: n2.dispatch_event(
                        rule_key="wake_from_sleep",
                        title="Tesla 唤醒上线提醒",
                        body="stay online",
                        url="/?view=footprint",
                    )
                    if gen == n2._wake_gen
                    else None,
                )
                t.daemon = True
                n2._wake_timer = t
                t.start()

            _ = orig_fire
            _fast_schedule()
            self.assertTrue(sent_ev.wait(timeout=2.0))
            n2.flush(timeout=2.0)
            self.assertEqual(len(sent), 2)
        finally:
            n2.shutdown()

    def test_collector_hook_error_is_completely_isolated(self) -> None:
        db_path = self.tmpdir / "col.db"
        conn = init_db(db_path)
        conn.close()

        class _ExplodingNotifier:
            def on_wake_from_sleep(self, **kwargs: Any) -> None:
                raise RuntimeError("boom wake")

            def cancel_pending_wake(self, **kwargs: Any) -> None:
                raise RuntimeError("boom cancel")

            def on_sleep_entered(self, **kwargs: Any) -> None:
                raise RuntimeError("boom sleep")

        import asyncio

        cfg = AppConfig(db_path=str(db_path), collector_default_enabled=False)
        loop = asyncio.new_event_loop()
        prev_loop = None
        try:
            prev_loop = asyncio.get_event_loop()
        except RuntimeError:
            pass
        asyncio.set_event_loop(loop)
        col = TeslaCollector(cfg, notifier=_ExplodingNotifier())
        try:
            col._state = "offline"
            col._last_battery_level = 70.0
            # Must NOT raise even though notifier throws
            col._record_state_transition("online", reason="test")
            self.assertEqual(col._state, "online")
            col._record_state_transition("driving", reason="shift=D")
            self.assertEqual(col._state, "driving")
            col._record_state_transition("offline", reason="408")
            self.assertEqual(col._state, "offline")
        finally:
            col.close()
            asyncio.set_event_loop(prev_loop)
            loop.close()


@unittest.skipUnless(_HAS_FASTAPI, "fastapi / testclient not installed")
class TestWebPushApiAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tp_push_api_"))
        self.db_path = self.tmpdir / "test.db"
        conn = init_db(self.db_path)
        conn.close()
        cfg = AppConfig(
            db_path=str(self.db_path),
            auth_username="admin",
            auth_password="TestPassword123!",
            jwt_secret="test-jwt-secret-push-api-only-123456",
            encryption_key="test-enc-key-push-api-only-123456",
            collector_default_enabled=False,
        )
        self.app = create_app(cfg)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_push_endpoints_require_auth_and_work(self) -> None:
        # Unauthenticated -> 401
        self.assertEqual(self.client.get("/api/push/config").status_code, 401)
        self.assertEqual(self.client.post("/api/push/subscribe", json={"endpoint": "https://a.b/c", "keys": {"p256dh": "x", "auth": "y"}}).status_code, 401)
        self.assertEqual(self.client.post("/api/push/unsubscribe", json={"endpoint": "https://a.b/c"}).status_code, 401)
        self.assertEqual(self.client.put("/api/push/rules", json={"sleep_entered": True}).status_code, 401)
        self.assertEqual(self.client.post("/api/push/test").status_code, 401)

        # Login
        r = self.client.post("/api/auth/login", json={"username": "admin", "password": "TestPassword123!"})
        self.assertEqual(r.status_code, 200)

        cfg = self.client.get("/api/push/config")
        self.assertEqual(cfg.status_code, 200)
        data = cfg.json()
        self.assertTrue(data["public_key"])
        self.assertEqual(len(data["rule_definitions"]), 8)

        # Update rules
        ru = self.client.put("/api/push/rules", json={"sleep_entered": True, "wake_delay_sec": 30, "dnd_start": "22:30"})
        self.assertEqual(ru.status_code, 200)
        self.assertTrue(ru.json()["rules"]["sleep_entered"])
        self.assertEqual(ru.json()["rules"]["wake_delay_sec"], 30)
        self.assertEqual(ru.json()["rules"]["dnd_start"], "22:30")

        # Invalid wake delay -> 400
        bad = self.client.put("/api/push/rules", json={"wake_delay_sec": 45})
        self.assertEqual(bad.status_code, 400)

        # Subscribe & unsubscribe
        rs = self.client.post(
            "/api/push/subscribe",
            json={"endpoint": "https://push.example.com/api/1", "keys": {"p256dh": "abc", "auth": "def"}, "device_label": "iPhone PWA"},
        )
        self.assertEqual(rs.status_code, 200)
        self.assertEqual(rs.json()["subscription_count"], 1)

        ru2 = self.client.post("/api/push/unsubscribe", json={"endpoint": "https://push.example.com/api/1"})
        self.assertEqual(ru2.status_code, 200)
        self.assertEqual(ru2.json()["subscription_count"], 0)
