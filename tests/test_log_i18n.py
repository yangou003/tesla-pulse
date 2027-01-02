"""Tests for collector audit log Chinese localization (100% fictitious data)."""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import unittest

from backend.collector import TeslaCollector, reset_collector
from backend.config import AppConfig
from backend.log_i18n import (
    format_elapsed,
    translate_level,
    translate_log_entry,
    translate_log_message,
    translate_state,
)


class TestLogI18n(unittest.TestCase):
    def test_level_and_state_labels(self) -> None:
        self.assertEqual(translate_level("INFO"), "信息")
        self.assertEqual(translate_level("WARN"), "警告")
        self.assertEqual(translate_level("WARNING"), "警告")
        self.assertEqual(translate_level("ERROR"), "异常")
        self.assertEqual(translate_level("DEBUG"), "调试")

        self.assertEqual(translate_state("online"), "在线")
        self.assertEqual(translate_state("driving"), "行驶中")
        self.assertEqual(translate_state("charging"), "充电中")
        self.assertEqual(translate_state("asleep"), "休眠")
        self.assertEqual(translate_state("offline"), "离线")
        self.assertEqual(translate_state("suspending"), "待休眠")
        self.assertEqual(translate_state("updating"), "升级中")
        self.assertEqual(translate_state("suspended"), "已暂停")
        self.assertEqual(translate_state("idle"), "空闲")
        self.assertEqual(translate_state("unknown"), "未知")

    def test_format_elapsed(self) -> None:
        self.assertEqual(format_elapsed(158), "158 ms")
        self.assertEqual(format_elapsed(9240), "9.2 秒")

    def test_all_templates_translated(self) -> None:
        cases = [
            ("GET /api/1/vehicles/1234567890 -> HTTP 200 (158ms)", "api_request", "asleep", "轻检心跳正常", "158 ms"),
            ("GET /api/1/vehicles/1234567890/vehicle_data -> HTTP 200 (320ms)", "api_request", "driving", "拉取车辆详情成功", "320 ms"),
            ("GET /api/1/vehicles/1234567890/vehicle_data -> HTTP 408 (9200ms) [vehicle asleep/offline]", "vehicle_asleep_signal", "online", "拉取车辆详情超时", "9.2 秒"),
            ("GET /api/1/vehicles -> HTTP 500 (410ms)", "api_request", "offline", "轻检接口异常", "HTTP 500"),
            ("POST /oauth2/v3/token -> HTTP 200 (280ms)", "api_request", "online", "刷新授权凭证成功", "280 ms"),
            ("State changed: driving -> online (idle)", "state_change", "online", "状态切换：行驶中 → 在线", "车辆空闲"),
            ("State changed: online -> driving (shift=D)", "state_change", "driving", "状态切换：在线 → 行驶中", "挂入 D 挡"),
            ("State changed: online -> driving (shift=R)", "state_change", "driving", "状态切换：在线 → 行驶中", "挂入 R 挡"),
            ("State changed: online -> charging (charging active)", "state_change", "charging", "状态切换：在线 → 充电中", "开始充电"),
            ("State changed: offline -> online (vehicle online in /api/1/vehicles)", "state_change", "online", "状态切换：离线 → 在线", "轻检检测到车辆已上线"),
            ("State changed: offline -> online (startup light probe)", "state_change", "online", "状态切换：离线 → 在线", "启动轻检"),
            ("State changed: offline -> asleep (vehicle list check)", "state_change", "asleep", "状态切换：离线 → 休眠", "列表轻检"),
            ("State changed: online -> offline (vehicle_data HTTP 408 confirmed via light probe)", "state_change", "offline", "状态切换：在线 → 离线", "轻检确认已休眠或离线"),
            ("State changed: online -> suspending (idle 905s reached threshold 15m)", "state_change", "suspending", "状态切换：在线 → 待休眠", "15 分钟"),
            ("State changed: suspending -> asleep (vehicle entered sleep during suspend)", "state_change", "asleep", "状态切换：待休眠 → 休眠", "待休眠窗口内已入睡"),
            ("State changed: online -> updating (software update installing)", "state_change", "updating", "状态切换：在线 → 升级中", "正在安装系统更新"),
            ("Collector started (live polling enabled)", "lifecycle", "online", "采集器已启动", "实时轮询"),
            ("Collector started in paused offline mode (enabled=False)", "lifecycle", "paused", "暂停离线模式", ""),
            ("Collector stopped cleanly", "lifecycle", "offline", "采集器已安全停止", ""),
            ("Connected Tesla streaming WebSocket", "streaming", "driving", "实时数据流已连接", ""),
            ("Streaming disconnected (attempt 1/5), retrying in 2.0s: Streaming data:error: disconnected", "streaming_reconnect", "driving", "实时数据流断开", "1/5"),
            ("Streaming failed 5 times consecutively, degrading to REST polling: timeout", "streaming_fallback", "driving", "降级为普通轮询", "5 次"),
            ("Rate limit gate active; exiting streaming loop to REST fallback", "streaming_fallback", "online", "触发限流保护", ""),
            ("Recovered orphan records on startup: drives=2, charging_processes=1", "orphan_recovery", "offline", "自动修复未关闭记录", "行程 2 段"),
            ("Stage 2 activation updated settings (region=cn, has_token=True, collector_enabled=True)", "stage2_activate", "online", "已完成采集器激活配置", "中国大陆"),
            ("Collector poll error: Tesla API GET /api/1/vehicles failed: HTTP 502", "poll_error", "offline", "采集轮询异常", "HTTP 502"),
            ("Collector poll error: Tesla API GET /api/1/vehicles/1234567890/vehicle_data failed: HTTP 503", "poll_error", "driving", "拉取车辆详情失败", "HTTP 503"),
            ("Collector poll error: [Errno -3] Temporary failure in name resolution", "poll_error", "offline", "域名解析临时失败", ""),
            ("Position flush failed: database is locked", "flush_error", "driving", "轨迹批量落盘失败", ""),
            ("Ignored stale REST parked response older than latest streaming driving frame", "stale_rest_ignored", "driving", "滞后驻车响应", ""),
            ("里程审计：起 100.0 km → 止 105.0 km，本程记录 4.0 km；行程前漏计 1.0 km", "drive_odometer_audit", "online", "里程审计", "漏计"),
            ("行驶中遥测中断（http_408），轻检=online，进入 180s 宽限，保持当前行程开启", "driving_disconnect_grace", "driving", "180s 宽限", ""),
            ("Token verification network error (region=cn): timed out", "token_verify_failed", "online", "连接超时", ""),
            ("Candidate token rejected by OAuth (HTTP 401, 210ms): invalid_grant", "token_verify_failed", "online", "新凭证未通过授权校验", "HTTP 401"),
            ("Verified and updated Tesla refresh token (region=cn, HTTP 200, 195ms)", "config_update", "online", "已验真并更新授权凭证", "中国大陆"),
            ("OAuth2 permanent failure (invalid_grant); collector halted until token is updated", "auth_failed", "auth_failed", "授权凭证永久失效", ""),
        ]
        for msg, ev, st, must1, must2 in cases:
            with self.subTest(msg=msg):
                disp, matched = translate_log_message(msg, event_type=ev, state=st)
                self.assertTrue(matched, f"Expected match for: {msg}")
                self.assertIn(must1, disp)
                if must2:
                    self.assertIn(must2, disp)
                self.assertNotIn("/api/1/vehicles/1234567890", disp)

    def test_unmatched_fallback_preserves_raw_text(self) -> None:
        raw = "Some rare unexpected runtime fault ABC-999"
        out = translate_log_entry({"id": 1, "ts": "2026-01-01T00:00:00Z", "level": "ERROR", "event_type": "other", "state": "offline", "message": raw})
        self.assertFalse(out["translated"])
        self.assertEqual(out["raw_message"], raw)
        self.assertTrue(out["display_message"].startswith("系统日志（原文）："))
        self.assertIn(raw, out["display_message"])
        self.assertEqual(out["display_level"], "异常")
        self.assertEqual(out["display_state"], "离线")

    def test_collector_get_logs_includes_i18n_fields(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="tp_log_i18n_")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            reset_collector()
            cfg = AppConfig(db_path=os.path.join(tmpdir, "t.db"), collector_default_enabled=False, timezone="Asia/Shanghai")
            c = TeslaCollector(cfg)
            c._log_event("INFO", "lifecycle", "Collector stopped cleanly", state="offline")
            items = c.get_logs(limit=10)
            self.assertGreaterEqual(len(items), 1)
            item = items[0]
            self.assertEqual(item["raw_message"], "Collector stopped cleanly")
            self.assertEqual(item["display_message"], "采集器已安全停止")
            self.assertEqual(item["display_level"], "信息")
            self.assertEqual(item["display_state"], "离线")
            self.assertTrue(item["translated"])
            c.close()
        finally:
            reset_collector()
            loop.close()
            asyncio.set_event_loop(None)
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
