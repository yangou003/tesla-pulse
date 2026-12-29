from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient  # type: ignore[import-untyped]
    from backend.config import AppConfig
    from backend.main import create_app
    HAS_FASTAPI = True
except ImportError:  # pragma: no cover
    TestClient = None  # type: ignore[assignment]
    AppConfig = None  # type: ignore[assignment]
    create_app = None  # type: ignore[assignment]
    HAS_FASTAPI = False

from backend import analytics, database
from backend.notifier import WebPushNotifier, _compute_sub_id


class TestV20261229aFeatures(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "tesla_pulse.db"
        database.init_db(str(self.db_path))
        self.conn = database.get_conn(str(self.db_path))
        analytics.clear_footprint_cache()
        self._seed_minimal_data()

    def tearDown(self) -> None:
        try:
            self.conn.close()
        finally:
            analytics.clear_footprint_cache()
            self.tmp.cleanup()

    def _seed_minimal_data(self) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO cars (id, name, model) VALUES (1, 'Model Y', '3')"
        )
        # Seed heatmap cells (> 30 rows to trigger gzip >= 1024 bytes when expanded)
        rows = [
            (round(41.80 + i * 0.001, 4), round(123.35 + (i % 10) * 0.001, 4), 100 + i, 5 + (i % 3))
            for i in range(60)
        ]
        self.conn.executemany(
            "INSERT OR REPLACE INTO heatmap_cells (lat_cell, lng_cell, point_count, drive_count) VALUES (?, ?, ?, ?)",
            rows,
        )
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min)
            VALUES (1, 1, '2026-12-28 01:00:00', '2026-12-28 01:20:00', 12.5, 20)
            """
        )
        pos_rows = [
            (1, 1, f"2026-12-28 01:{i:02d}:00", 41.80 + i * 0.001, 123.35 + i * 0.0015, 40)
            for i in range(15)
        ]
        self.conn.executemany(
            "INSERT INTO positions (car_id, drive_id, date, latitude, longitude, speed) VALUES (?, ?, ?, ?, ?, ?)",
            pos_rows,
        )
        self.conn.commit()

    def test_footprint_heatmap_compact_and_cache_invalidation(self) -> None:
        cache_dir = self.tmp_dir / "cache"
        r1 = analytics.get_footprint_heatmap(self.conn, max_cells=100, compact=True, cache_dir=cache_dir)
        self.assertFalse(r1["cached"])
        self.assertTrue(r1["compact"])
        self.assertEqual(r1["returned_cells"], 60)
        self.assertIsInstance(r1["cells"][0], list)
        self.assertEqual(len(r1["cells"][0]), 7)

        # Second call hits memory cache
        r2 = analytics.get_footprint_heatmap(self.conn, max_cells=100, compact=True, cache_dir=cache_dir)
        self.assertTrue(r2["cached"])
        self.assertEqual(r2["cells"][0], r1["cells"][0])

        # Clear memory cache -> hits disk cache
        analytics.clear_footprint_cache()
        r3 = analytics.get_footprint_heatmap(self.conn, max_cells=100, compact=True, cache_dir=cache_dir)
        self.assertTrue(r3["cached"])
        self.assertEqual(r3["returned_cells"], 60)

        # New drive invalidates cache key
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min)
            VALUES (2, 1, '2026-12-29 01:00:00', '2026-12-29 01:15:00', 8.0, 15)
            """
        )
        self.conn.commit()
        r4 = analytics.get_footprint_heatmap(self.conn, max_cells=100, compact=True, cache_dir=cache_dir)
        self.assertFalse(r4["cached"])

    def test_footprint_tracks_cache_and_invalidation(self) -> None:
        cache_dir = self.tmp_dir / "cache"
        t1 = analytics.get_footprint_tracks(self.conn, car_id=1, days=90, cache_dir=cache_dir)
        self.assertFalse(t1["cached"])
        self.assertEqual(t1["rendered_tracks"], 1)

        t2 = analytics.get_footprint_tracks(self.conn, car_id=1, days=90, cache_dir=cache_dir)
        self.assertTrue(t2["cached"])
        self.assertEqual(t2["total_points"], t1["total_points"])

        # Add a second drive -> invalidates cache
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min)
            VALUES (3, 1, '2026-12-29 02:00:00', '2026-12-29 02:10:00', 5.0, 10)
            """
        )
        self.conn.commit()
        t3 = analytics.get_footprint_tracks(self.conn, car_id=1, days=90, cache_dir=cache_dir)
        self.assertFalse(t3["cached"])
        self.assertEqual(t3["drive_count"], 2)

    def test_push_device_legacy_compat_alias_test_and_delete(self) -> None:
        cfg_path = self.tmp_dir / "push_config.json"
        sent_eps: list[str] = []

        def fake_sender(sub: dict, payload: dict, vapid: dict, timeout: float) -> int:
            sent_eps.append(sub["endpoint"])
            return 201

        ep1 = "https://web.push.apple.com/QTEST_DEVICE_ONE_AAAA1111"
        ep2 = "https://web.push.apple.com/QTEST_DEVICE_TWO_BBBB2222"
        # Simulate legacy config without alias/last_push_at/last_status
        legacy = {
            "vapid": {"public_key": "pub", "private_key": "priv", "subject": "mailto:test@example.com"},
            "rules": {},
            "subscriptions": [
                {
                    "endpoint": ep1,
                    "keys": {"p256dh": "p1", "auth": "a1"},
                    "device_label": "iPhone PWA",
                    "created_at": "2026-12-28 19:30:37",
                    "last_success_at": "2026-12-29 08:47:35",
                },
                {
                    "endpoint": ep2,
                    "keys": {"p256dh": "p2", "auth": "a2"},
                    "device_label": "iPhone PWA",
                    "created_at": "2026-12-28 22:41:46",
                },
            ],
            "history": [],
        }
        cfg_path.write_text(json.dumps(legacy), encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        notifier = WebPushNotifier(config_path=cfg_path, sender=fake_sender)
        try:
            pub = notifier.get_public_config(current_endpoint=ep2)
            self.assertEqual(pub["subscription_count"], 2)
            s1, s2 = pub["subscriptions"]
            self.assertEqual(s1["sub_id"], _compute_sub_id(ep1))
            self.assertEqual(s1["endpoint_tail"], "...1111")
            self.assertEqual(s1["last_status"], "ok")
            self.assertFalse(s1["is_current"])
            self.assertEqual(s2["sub_id"], _compute_sub_id(ep2))
            self.assertEqual(s2["last_status"], "pending")
            self.assertTrue(s2["is_current"])

            # Update alias
            updated = notifier.update_subscription_alias(s2["sub_id"], "主力 iPhone", current_endpoint=ep2)
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["subscriptions"][1]["alias"], "主力 iPhone")
            self.assertIsNone(notifier.update_subscription_alias("deadbeef", "x"))

            # Targeted single-device test
            res = notifier.send_test_to_subscription(s2["sub_id"], vehicle_state="asleep", battery_level=65)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["status"], "sent")
            self.assertEqual(sent_eps, [ep2])
            self.assertIsNone(notifier.send_test_to_subscription("deadbeef"))

            pub_after = notifier.get_public_config(current_endpoint=ep2)
            self.assertEqual(pub_after["subscriptions"][1]["last_status"], "ok")
            self.assertIsNotNone(pub_after["subscriptions"][1]["last_push_at"])

            # Single-device delete
            del_miss = notifier.delete_subscription("deadbeef")
            self.assertFalse(del_miss["removed"])
            del_ok = notifier.delete_subscription(s1["sub_id"], current_endpoint=ep2)
            self.assertTrue(del_ok["removed"])
            self.assertEqual(del_ok["subscription_count"], 1)
            self.assertEqual(del_ok["subscriptions"][0]["sub_id"], s2["sub_id"])

            mode = oct(stat.S_IMODE(os.stat(cfg_path).st_mode))
            self.assertEqual(mode, "0o600")
        finally:
            notifier.shutdown()

    @unittest.skipUnless(HAS_FASTAPI, "fastapi not installed in local env")
    def test_gzip_and_push_device_http_endpoints(self) -> None:
        cfg = AppConfig(
            db_path=str(self.db_path),
            auth_username="admin",
            auth_password="test-password-123",
            jwt_secret="test-jwt-secret-key-for-unit-tests-only",
            encryption_key="test-enc-key-123",
            collector_enabled=False,
        )
        app = create_app(cfg)
        with TestClient(app) as client:
            login = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "test-password-123"},
            )
            self.assertEqual(login.status_code, 200)
            token = login.json()["token"]
            headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}

            hm = client.get("/api/footprint/heatmap?max_cells=100&compact=false", headers=headers)
            self.assertEqual(hm.status_code, 200)
            self.assertEqual(hm.headers.get("content-encoding"), "gzip")

            # Subscribe a device, list with X-Push-Endpoint, patch alias, delete
            ep = "https://web.push.apple.com/QHTTP_TEST_ENDPOINT_9999"
            sub_res = client.post(
                "/api/push/subscribe",
                json={"endpoint": ep, "keys": {"p256dh": "k1", "auth": "k2"}, "device_label": "iPhone PWA"},
                headers=headers,
            )
            self.assertEqual(sub_res.status_code, 200)
            sid = sub_res.json()["subscriptions"][0]["sub_id"]

            cfg_res = client.get(
                "/api/push/config",
                headers={**headers, "X-Push-Endpoint": ep},
            )
            self.assertEqual(cfg_res.status_code, 200)
            self.assertTrue(cfg_res.json()["subscriptions"][0]["is_current"])

            patch_res = client.patch(
                f"/api/push/subscriptions/{sid}",
                json={"alias": "测试机"},
                headers={**headers, "X-Push-Endpoint": ep},
            )
            self.assertEqual(patch_res.status_code, 200)
            self.assertEqual(patch_res.json()["subscriptions"][0]["alias"], "测试机")

            del_res = client.delete(f"/api/push/subscriptions/{sid}", headers=headers)
            self.assertEqual(del_res.status_code, 200)
            self.assertEqual(del_res.json()["subscription_count"], 0)

            del_404 = client.delete(f"/api/push/subscriptions/{sid}", headers=headers)
            self.assertEqual(del_404.status_code, 404)

    def test_frontend_container_queries_and_new_ui_markers(self) -> None:
        root = Path(__file__).resolve().parent.parent
        css = (root / "frontend" / "styles.css").read_text(encoding="utf-8")
        js = (root / "frontend" / "app.js").read_text(encoding="utf-8")
        self.assertIn("container-type: inline-size;", css)
        self.assertIn("@container main", css)
        self.assertIn(".wrapped-poster", css)
        self.assertIn(".cockpit-telemetry-band", css)
        self.assertIn(".push-device-list", css)
        self.assertIn("X-Push-Endpoint", js)
        self.assertIn("footprintCache", js)
        self.assertIn("push-dev-del-btn", js)


if __name__ == "__main__":
    unittest.main()
