from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from backend import analytics, database
from backend.notifier import WebPushNotifier


class TestV20261229cFeatures(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "tesla_pulse.db"
        database.init_db(str(self.db_path))
        self.conn = database.get_conn(str(self.db_path))
        self.conn.execute("INSERT OR IGNORE INTO cars (id, name, model) VALUES (1, 'Model Y', 'Y')")
        # Seed warm month (2026-05): coldest >= 5°C, hottest 29.5°C
        self.conn.executemany(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min,
                                start_rated_range_km, end_rated_range_km, outside_temp_avg, speed_max)
            VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, "2026-05-10 02:00:00", "2026-05-10 02:30:00", 20.0, 30, 300.0, 275.0, 12.5, 95),
                (2, "2026-05-20 06:00:00", "2026-05-20 06:40:00", 30.0, 40, 280.0, 245.0, 29.5, 110),
            ],
        )
        # Seed cold month (2026-01): coldest -12.0°C
        self.conn.execute(
            """
            INSERT INTO drives (id, car_id, start_date, end_date, distance, duration_min,
                                start_rated_range_km, end_rated_range_km, outside_temp_avg, speed_max)
            VALUES (3, 1, '2026-01-15 01:00:00', '2026-01-15 01:30:00', 15.0, 30, 250.0, 220.0, -12.0, 80)
            """
        )
        self.conn.commit()

    def tearDown(self) -> None:
        try:
            self.conn.close()
        finally:
            self.tmp.cleanup()

    def test_report_range_achievement_and_hottest_drive(self) -> None:
        may = analytics.get_summary_report(self.conn, car_id=1, year=2026, month=5, timezone="Asia/Shanghai")
        # dist=50, range_used=25+35=60 -> 83.3%
        self.assertEqual(may["range_achievement_pct"], 83.3)
        self.assertIsNotNone(may["avg_consumption_kwh_per_100km"])
        self.assertEqual(may["coldest_drive"]["outside_temp_avg"], 12.5)
        self.assertEqual(may["hottest_drive"]["outside_temp_avg"], 29.5)
        self.assertEqual(may["hottest_drive"]["drive_id"], 2)

        jan = analytics.get_summary_report(self.conn, car_id=1, year=2026, month=1, timezone="Asia/Shanghai")
        self.assertEqual(jan["range_achievement_pct"], 50.0)
        self.assertEqual(jan["coldest_drive"]["outside_temp_avg"], -12.0)

    def test_push_device_hint_backfill_without_overwriting_alias(self) -> None:
        cfg_path = self.tmp_dir / "push_config.json"
        ep = "https://web.push.apple.com/QHINT_TEST_1234"
        cfg_path.write_text(
            json.dumps(
                {
                    "vapid": {"public_key": "pub", "private_key": "priv", "subject": "mailto:a@b.com"},
                    "rules": {},
                    "subscriptions": [
                        {
                            "endpoint": ep,
                            "keys": {"p256dh": "p", "auth": "a"},
                            "device_label": "iPhone PWA",
                            "alias": "我的主力机",
                            "created_at": "2026-12-28 20:00:00",
                        }
                    ],
                    "history": [],
                }
            ),
            encoding="utf-8",
        )
        os.chmod(cfg_path, 0o600)
        notifier = WebPushNotifier(config_path=cfg_path, sender=lambda *_: 201)
        try:
            pub = notifier.get_public_config(
                current_endpoint=ep,
                current_device_hint="iPhone (12/13 Pro Max / 14 Plus) · PWA",
            )
            sub = pub["subscriptions"][0]
            self.assertEqual(sub["device_hint"], "iPhone (12/13 Pro Max / 14 Plus) · PWA")
            # Must NOT overwrite custom alias
            self.assertEqual(sub["alias"], "我的主力机")
            self.assertEqual(oct(stat.S_IMODE(os.stat(cfg_path).st_mode)), "0o600")
        finally:
            notifier.shutdown()

    def test_frontend_v20261229c_markers(self) -> None:
        root = Path(__file__).resolve().parent.parent
        app_js = (root / "frontend" / "app.js").read_text(encoding="utf-8")
        css = (root / "frontend" / "styles.css").read_text(encoding="utf-8")
        charts_js = (root / "frontend" / "charts.js").read_text(encoding="utf-8")
        self.assertIn("function detectDeviceHint()", app_js)
        self.assertIn("X-Device-Hint", app_js)
        self.assertIn("月用车报告", app_js)
        self.assertIn("月用车报告", charts_js)
        self.assertIn("最热出发记录", app_js)
        self.assertIn("ota-toolbar-single", app_js)
        self.assertIn(".ota-modal-toolbar.ota-toolbar-single", css)
        self.assertIn(".report-ach-bar-fill", css)


if __name__ == "__main__":
    unittest.main()
