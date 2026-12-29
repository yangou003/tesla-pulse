from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest import mock

from backend.collector import (
    REGION_ENDPOINTS,
    RateLimitError,
    TeslaCollector,
    TokenInvalidError,
    calculate_charge_energy_used,
    get_collector,
    init_collector,
    parse_retry_after,
    reset_collector,
)
from backend.config import HAS_CRYPTOGRAPHY, AppConfig
from backend.database import get_conn


def _mock_encrypt(plaintext: str, key: bytes | str | None = None, db_path: Any = None) -> str:
    import base64

    return "enc:" + base64.urlsafe_b64encode(plaintext.encode("utf-8")).decode("ascii")


def _mock_decrypt(ciphertext: str, key: bytes | str | None = None, db_path: Any = None) -> str:
    import base64

    raw = ciphertext[4:] if ciphertext.startswith("enc:") else ciphertext
    return base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8")


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        text: str | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text if text is not None else json.dumps(payload, ensure_ascii=False)

    def json(self) -> dict[str, Any]:
        return self._payload


class _MockHttpClient:
    """In-memory mock for httpx.AsyncClient; guarantees zero real network calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.token_status: int = 200
        self.token_headers: dict[str, str] = {}
        self.token_payload: dict[str, Any] = {
            "access_token": "SECRET_ACCESS_TOKEN_999999",
            "refresh_token": "SECRET_REFRESH_TOKEN_888888",
            "expires_in": 28800,
        }
        self.vehicles_status: int = 200
        self.vehicles_headers: dict[str, str] = {}
        self.vehicles_payload: dict[str, Any] = {
            "response": [
                {
                    "id": 123456789,
                    "vehicle_id": 987654321,
                    "display_name": "Model Y",
                    "vin": "TESTVIN0000000002",
                    "state": "asleep",
                }
            ]
        }
        self.vehicle_data_status: int = 200
        self.vehicle_data_headers: dict[str, str] = {}
        self.vehicle_data_payload: dict[str, Any] = {}
        self.vehicle_single_status: int = 200
        self.products_status: int = 200
        self.products_payload: dict[str, Any] | None = None

    async def post(self, url: str, json: dict[str, Any] | None = None, **kwargs: Any) -> _FakeResponse:
        self.calls.append(("POST", url))
        return _FakeResponse(self.token_status, self.token_payload, headers=self.token_headers)

    async def get(self, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> _FakeResponse:
        self.calls.append(("GET", url))
        if "/vehicle_data" in url:
            return _FakeResponse(self.vehicle_data_status, self.vehicle_data_payload, headers=self.vehicle_data_headers)
        if url.endswith("/api/1/products"):
            if self.products_payload is not None:
                return _FakeResponse(self.products_status, self.products_payload)
            return _FakeResponse(self.vehicles_status, self.vehicles_payload, headers=self.vehicles_headers)
        if "/api/1/vehicles/" in url:
            if self.vehicle_single_status >= 400:
                return _FakeResponse(self.vehicle_single_status, {"error": "Precondition Failed"})
            items = self.vehicles_payload.get("response") or []
            return _FakeResponse(200, {"response": items[0] if items else {}})
        if url.endswith("/api/1/vehicles"):
            return _FakeResponse(self.vehicles_status, self.vehicles_payload, headers=self.vehicles_headers)
        return _FakeResponse(404, {})

    async def aclose(self) -> None:
        return None


def _idle_vehicle_data(
    *,
    shift_state: str | None = "P",
    charging_state: str = "Disconnected",
    is_climate_on: bool = False,
    is_preconditioning: bool = False,
    climate_keeper_mode: str | None = "off",
    sentry_mode: bool = False,
    locked: bool = True,
    lat: float = 41.8057,
    lng: float = 123.4315,
    battery_level: int = 80,
    energy_added: float = 0.0,
    drive_timestamp_ms: int | None = None,
    charger_power: int | None = None,
    charger_voltage: int | None = None,
    charger_actual_current: int | None = None,
    charger_phases: int = 1,
    fast_charger_present: bool = False,
) -> dict[str, Any]:
    drive_state: dict[str, Any] = {
        "shift_state": shift_state,
        "speed": 0 if shift_state in (None, "P", "") else 45,
        "power": 0 if shift_state in (None, "P", "") else 18,
        "latitude": lat,
        "longitude": lng,
        "elevation": 55,
    }
    if drive_timestamp_ms is not None:
        drive_state["timestamp"] = drive_timestamp_ms

    return {
        "response": {
            "id": 123456789,
            "vehicle_id": 987654321,
            "state": "online",
            "drive_state": drive_state,
            "charge_state": {
                "charging_state": charging_state,
                "battery_level": battery_level,
                "usable_battery_level": battery_level,
                "charge_energy_added": energy_added,
                "battery_range": 240.0,
                "ideal_battery_range": 240.0,
                "est_battery_range": 220.0,
                "charger_power": charger_power if charger_power is not None else (7 if charging_state == "Charging" else 0),
                "charger_voltage": charger_voltage if charger_voltage is not None else (220 if charging_state == "Charging" else 0),
                "charger_actual_current": (
                    charger_actual_current if charger_actual_current is not None else (32 if charging_state == "Charging" else 0)
                ),
                "charger_phases": charger_phases,
                "charger_pilot_current": 32,
                "fast_charger_present": fast_charger_present,
                "battery_heater_on": False,
            },
            "vehicle_state": {
                "odometer": 10000.0,
                "df": 0,
                "dr": 0,
                "pf": 0,
                "pr": 0,
                "ft": 0,
                "rt": 0,
                "locked": locked,
                "sentry_mode": sentry_mode,
                "car_version": "2026.44.1",
                "software_update": {"status": "", "version": ""},
            },
            "climate_state": {
                "is_climate_on": is_climate_on,
                "is_preconditioning": is_preconditioning,
                "climate_keeper_mode": climate_keeper_mode,
                "outside_temp": -8.5,
                "inside_temp": 18.0,
                "fan_status": 0,
            },
        }
    }


class TestTeslaCollector(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="tesla_pulse_task_b_")
        self.db_path = os.path.join(self.tmpdir, "tesla_pulse.db")
        self.config = AppConfig(
            db_path=self.db_path,
            collector_default_enabled=False,
            timezone="Asia/Shanghai",
        )
        self.mock_http = _MockHttpClient()
        self._crypto_patches: list[Any] = []
        if not HAS_CRYPTOGRAPHY:
            p1 = mock.patch("backend.database.encrypt_secret", side_effect=_mock_encrypt)
            p2 = mock.patch("backend.database.decrypt_secret", side_effect=_mock_decrypt)
            p1.start()
            p2.start()
            self._crypto_patches.extend([p1, p2])
        reset_collector()

    def tearDown(self) -> None:
        inst = get_collector()
        if inst is not None:
            inst.close()
        reset_collector()
        for p in self._crypto_patches:
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_1_default_disabled_zero_external_requests(self) -> None:
        """默认启动处于关闭/暂停模式，绝不发任何外部网络请求。"""
        collector = init_collector(
            self.config,
            flush_interval=0.1,
            asleep_poll_interval=0.1,
            online_poll_interval=0.1,
            http_client=self.mock_http,
        )
        self.assertIs(get_collector(), collector)
        await collector.start()
        try:
            await asyncio.sleep(0.25)
            status = collector.get_status()
            self.assertFalse(status["enabled"])
            self.assertEqual(status["state"], "paused")
            self.assertEqual(status["region"], "cn")
            self.assertEqual(status["requests_count"], 0)
            self.assertEqual(len(self.mock_http.calls), 0)
            self.assertTrue(REGION_ENDPOINTS["cn"]["api_base"].endswith("owner-api.vn.cloud.tesla.cn"))
            self.assertTrue(REGION_ENDPOINTS["cn"]["streaming_url"].endswith("streaming.vn.cloud.tesla.cn/streaming/"))
        finally:
            await collector.stop()

    async def test_2_anti_wake_sleep_state_machine(self) -> None:
        """asleep/offline 仅调 /api/1/vehicles 零次调 vehicle_data；online 怠速满阈值入 suspending 停发 vehicle_data。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            # 配置较短怠速与休眠窗口便于单测
            collector._conn.execute(
                """
                INSERT INTO car_settings (id, suspend_min, suspend_after_idle_min, req_not_unlocked, use_streaming_api, enabled)
                VALUES (1, 21, 1, 1, 0, 1)
                """
            )
            collector._conn.commit()

            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_888888", region="cn")
            await collector.set_enabled(True)

            # A. 切入 asleep，连续两次 poll_once 只能调 /api/1/vehicles，绝不调 vehicle_data
            collector._record_state_transition("asleep", reason="test setup")
            self.mock_http.calls.clear()
            self.mock_http.vehicles_payload["response"][0]["state"] = "asleep"

            await collector.poll_once()
            await collector.poll_once()
            vehicle_data_calls = [u for _, u in self.mock_http.calls if "/vehicle_data" in u]
            vehicles_calls = [
                u for _, u in self.mock_http.calls if u.endswith("/api/1/products") or "/api/1/vehicles/" in u
            ]
            self.assertEqual(len(vehicle_data_calls), 0, "asleep 状态下严禁调用 vehicle_data")
            self.assertEqual(len(vehicles_calls), 2)
            self.assertEqual(collector.get_status()["state"], "asleep")

            # B. 车辆上线 -> online，怠速满阈值后进入 suspending，随后彻底停发 vehicle_data
            self.mock_http.vehicles_payload["response"][0]["state"] = "online"
            self.mock_http.vehicle_data_payload = _idle_vehicle_data(shift_state="P", locked=True)
            await collector.poll_once()  # asleep -> online
            self.assertEqual(collector.get_status()["state"], "online")

            await collector.poll_once()  # 首次记录 idle_started_at
            self.assertEqual(collector.get_status()["state"], "online")

            # 模拟已连续怠速超过 1 分钟（suspend_after_idle_min=1）
            collector._idle_started_at = time.monotonic() - 70.0
            await collector.poll_once()
            self.assertEqual(collector.get_status()["state"], "suspending")
            self.assertGreater(collector.get_status()["suspend_remaining_seconds"], 0)

            # 在 suspending 状态下再次轮询：即使车辆仍 online，也严禁再发 vehicle_data
            self.mock_http.calls.clear()
            await collector.poll_once()
            self.assertEqual(
                [u for _, u in self.mock_http.calls if "/vehicle_data" in u],
                [],
                "suspending 状态下必须彻底停发 vehicle_data",
            )
            self.assertEqual(
                len([u for _, u in self.mock_http.calls if u.endswith("/api/1/products") or "/api/1/vehicles/" in u]),
                1,
            )

            # 车辆最终休眠 -> 从 suspending 切回 asleep
            self.mock_http.vehicles_payload["response"][0]["state"] = "asleep"
            await collector.poll_once()
            self.assertEqual(collector.get_status()["state"], "asleep")
        finally:
            await collector.stop()

    async def test_3_position_memory_buffer_and_batch_flush_and_stop(self) -> None:
        """轨迹点进入内存缓冲，按周期批量提交到 SQLite，且 stop() 确保残余缓冲落盘。"""
        collector = TeslaCollector(self.config, flush_interval=0.15, http_client=self.mock_http)
        await collector.start()
        try:
            for i in range(5):
                collector.enqueue_position(
                    {
                        "date": f"2026-12-25 01:00:0{i}",
                        "latitude": 41.805 + i * 0.0001,
                        "longitude": 123.431 + i * 0.0001,
                        "speed": 40 + i,
                        "power": 15,
                        "odometer": 10000.0 + i * 0.1,
                        "battery_level": 80,
                        "car_id": 1,
                        "drive_id": 99,
                    }
                )
            self.assertEqual(collector.get_status()["buffer_size"], 5)

            # 等待后台周期 flush 触发
            await asyncio.sleep(0.3)
            self.assertEqual(collector.get_status()["buffer_size"], 0)

            conn = get_conn(self.db_path)
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
                self.assertEqual(cnt, 5)
            finally:
                conn.close()

            # 再次写入 3 条后立刻 stop()，验证关停前强制 flush 残余缓冲
            for i in range(3):
                collector.enqueue_position(
                    {
                        "date": f"2026-12-25 01:01:0{i}",
                        "latitude": 41.806,
                        "longitude": 123.432,
                        "speed": 30,
                        "car_id": 1,
                        "drive_id": 99,
                    }
                )
            self.assertEqual(collector.get_status()["buffer_size"], 3)
        finally:
            await collector.stop()

        self.assertEqual(collector.get_status()["buffer_size"], 0)
        conn = get_conn(self.db_path)
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
            cells = conn.execute("SELECT SUM(point_count) FROM heatmap_cells").fetchone()[0]
            self.assertEqual(cnt, 8)
            self.assertEqual(cells, 8)
        finally:
            conn.close()

    async def test_4_collector_logs_record_state_and_api_without_token_leak(self) -> None:
        """collector_logs 清晰记录状态切换与接口路径，且严禁出现任何明文 Token 或 VIN。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            secret_refresh = "SECRET_REFRESH_TOKEN_888888"
            secret_access = "SECRET_ACCESS_TOKEN_999999"
            secret_vin = "TESTVIN0000000002"

            await collector.set_refresh_token(secret_refresh, region="cn")
            await collector.set_enabled(True)
            collector._record_state_transition("asleep", reason="verify log")
            self.mock_http.vehicles_payload["response"][0]["state"] = "asleep"
            await collector.poll_once()

            logs = collector.get_logs(limit=50)
            self.assertGreaterEqual(len(logs), 3)

            event_types = {row["event_type"] for row in logs}
            self.assertIn("state_change", event_types)
            self.assertIn("api_request", event_types)

            api_paths = {
                (row.get("meta") or {}).get("path")
                for row in logs
                if row["event_type"] == "api_request"
            }
            self.assertIn("/oauth2/v3/token", api_paths)
            self.assertTrue(
                "/api/1/products" in api_paths or any(str(p).startswith("/api/1/vehicles/") for p in api_paths)
            )

            serialized = json.dumps(logs, ensure_ascii=False)
            self.assertNotIn(secret_refresh, serialized)
            self.assertNotIn(secret_access, serialized)
            self.assertNotIn(secret_vin, serialized)
        finally:
            await collector.stop()

    async def test_5_charging_completion_calculates_geofence_tou_cost(self) -> None:
        """充电结束自动匹配地理围栏并按分时电价计算 cost。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            # 在示例家桩创建分时电价围栏（谷电 22:00-06:00 0.30 元/度，峰电 06:00-22:00 0.60 元/度，服务费 1.0 元）
            tou_cfg = json.dumps(
                {
                    "periods": [
                        {"start": "22:00", "end": "06:00", "rate": 0.30},
                        {"start": "06:00", "end": "22:00", "rate": 0.60},
                    ],
                    "default_rate": 0.52,
                }
            )
            collector._conn.execute(
                """
                INSERT INTO geofences (id, name, latitude, longitude, radius, cost_per_unit, session_fee, billing_type, tariff_mode, tou_config_json)
                VALUES (1, '示例家充', 41.8057, 123.4315, 100.0, 0.52, 1.0, 'per_kwh', 'tou', ?)
                """,
                (tou_cfg,),
            )
            collector._conn.commit()

            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_888888", region="cn")
            await collector.set_enabled(True)
            collector._needs_startup_probe = False
            collector._state = "online"
            collector._vehicle_id = 123456789

            # 1) 开始充电（UTC 2026-12-24 15:00:00 = 北京时间 23:00:00，全谷电 0.30 元/度）
            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                charging_state="Charging",
                lat=41.8057,
                lng=123.4315,
                battery_level=50,
                energy_added=10.0,
            )
            with mock.patch("backend.collector._utc_now_iso", return_value="2026-12-24 15:00:00"):
                await collector.poll_once()
            self.assertEqual(collector.get_status()["state"], "charging")

            # 2) 持续充电至 20.0 kWh
            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                charging_state="Charging",
                lat=41.8057,
                lng=123.4315,
                battery_level=80,
                energy_added=20.0,
            )
            with mock.patch("backend.collector._utc_now_iso", return_value="2026-12-24 17:00:00"):
                await collector.poll_once()

            # 3) 充电完成（UTC 2026-12-24 18:00:00 = 北京时间次日 02:00:00，全程处于 22:00-06:00 谷电）
            # 预期电费：20.0 kWh * 0.30 + 1.0 session_fee = 7.00 元
            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                charging_state="Complete",
                lat=41.8057,
                lng=123.4315,
                battery_level=100,
                energy_added=20.0,
            )
            with mock.patch("backend.collector._utc_now_iso", return_value="2026-12-24 18:00:00"):
                await collector.poll_once()

            self.assertEqual(collector.get_status()["state"], "online")

            conn = get_conn(self.db_path)
            try:
                proc = conn.execute("SELECT * FROM charging_processes ORDER BY id DESC LIMIT 1").fetchone()
                self.assertIsNotNone(proc)
                self.assertEqual(int(proc["geofence_id"]), 1)
                self.assertAlmostEqual(float(proc["charge_energy_added"]), 20.0, places=3)
                # 预期电费按 charge_energy_used（桩端输入电量，与重算口径 100% 统一）* 0.30 + 1.0 session_fee
                expected_cost = round(float(proc["charge_energy_used"]) * 0.30 + 1.0, 4)
                self.assertGreater(float(proc["charge_energy_used"]), float(proc["charge_energy_added"]))
                self.assertAlmostEqual(float(proc["cost"]), expected_cost, places=3)

                sample_cnt = conn.execute(
                    "SELECT COUNT(*) FROM charges WHERE charging_process_id = ?", (proc["id"],)
                ).fetchone()[0]
                self.assertGreaterEqual(sample_cnt, 2)
            finally:
                conn.close()
        finally:
            await collector.stop()

    # ------------------------------------------------------------------
    # P0-1 ~ P0-7 新增单元测试
    # ------------------------------------------------------------------

    async def test_6_region_streaming_urls(self) -> None:
        """P0-1: 校验 CN 与 Global 区域 Streaming WSS 地址完全正确。"""
        self.assertEqual(
            REGION_ENDPOINTS["cn"]["streaming_url"],
            "wss://streaming.vn.cloud.tesla.cn/streaming/",
        )
        self.assertEqual(
            REGION_ENDPOINTS["global"]["streaming_url"],
            "wss://streaming.vn.teslamotors.com/streaming/",
        )

    async def test_7_http_429_retry_after_gate(self) -> None:
        """P0-2a: HTTP 429 解析整数秒与 HTTP-date Retry-After，退避门控期间零请求。"""
        base_now = datetime(2026, 12, 25, 1, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_retry_after("120", now_utc=base_now), 120.0)
        self.assertEqual(parse_retry_after("45.5", now_utc=base_now), 45.5)
        self.assertEqual(parse_retry_after("Fri, 25 Dec 2026 01:02:00 GMT", now_utc=base_now), 120.0)
        self.assertEqual(parse_retry_after(None, default_sec=60.0, now_utc=base_now), 60.0)
        self.assertEqual(parse_retry_after("not-a-date", default_sec=60.0, now_utc=base_now), 60.0)
        self.assertEqual(parse_retry_after("1", min_sec=5.0, now_utc=base_now), 5.0)
        self.assertEqual(parse_retry_after("99999", max_sec=3600.0, now_utc=base_now), 3600.0)

        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_888888", region="cn")
            await collector.set_enabled(True)
            collector._record_state_transition("asleep", reason="429 test")

            # 首次拉取车辆列表返回 429 + Retry-After: 90
            self.mock_http.calls.clear()
            self.mock_http.vehicles_status = 429
            self.mock_http.vehicles_headers = {"Retry-After": "90"}
            with self.assertRaises(RateLimitError) as cm:
                await collector.poll_once()
            self.assertAlmostEqual(cm.exception.retry_after, 90.0, places=1)

            status = collector.get_status()
            self.assertGreaterEqual(status["rate_limit_remaining_seconds"], 85)
            self.assertIn("429", status["last_error"] or "")

            # 门控期间再次 poll_once 绝不发出任何外部请求，且直接返回剩余退避时间
            calls_after_429 = len(self.mock_http.calls)
            wait1 = await collector.poll_once()
            wait2 = await collector.poll_once()
            self.assertGreater(wait1, 80.0)
            self.assertGreater(wait2, 80.0)
            self.assertEqual(len(self.mock_http.calls), calls_after_429)
        finally:
            await collector.stop()
            collector.close()

    async def test_8_oauth_permanent_auth_failure_halts(self) -> None:
        """P0-2b: OAuth invalid_grant / login_required 永久认证失败立即停机并可经重配 Token 恢复。"""
        for status_code, err_code in ((400, "invalid_grant"), (403, "login_required")):
            collector = TeslaCollector(self.config, http_client=self.mock_http)
            try:
                self.mock_http.calls.clear()
                self.mock_http.token_status = status_code
                self.mock_http.token_payload = {"error": err_code, "error_description": f"mock {err_code}"}

                await collector.set_refresh_token("EXPIRED_REFRESH_TOKEN_0000", region="cn")
                await collector.set_enabled(True)
                collector._access_token = ""
                collector._token_expires_at = 0.0

                with self.assertRaises(TokenInvalidError) as cm:
                    await collector.poll_once()
                self.assertEqual(cm.exception.error_code, err_code)

                status = collector.get_status()
                self.assertTrue(status["token_invalid"], f"{err_code} 必须标记 token_invalid=True")
                self.assertEqual(status["state"], "auth_failed")
                self.assertIn("重新配置", status["auth_error"] or "")
                self.assertIn("重新配置", status["last_error"] or "")

                # 后续 poll_once 绝不继续重试刷新 Token
                calls_before = len(self.mock_http.calls)
                await collector.poll_once()
                await collector.poll_once()
                self.assertEqual(len(self.mock_http.calls), calls_before)

                logs = collector.get_logs(limit=20)
                auth_logs = [row for row in logs if row["event_type"] == "auth_failed"]
                self.assertTrue(auth_logs)
                self.assertEqual((auth_logs[0].get("meta") or {}).get("error_code"), err_code)

                # 用户重新配置 Refresh Token 后自动清除 auth_failed 锁
                self.mock_http.token_status = 200
                self.mock_http.token_payload = {
                    "access_token": "NEW_ACCESS_TOKEN",
                    "refresh_token": "NEW_REFRESH_TOKEN",
                    "expires_in": 28800,
                }
                await collector.set_refresh_token("NEW_REFRESH_TOKEN", region="cn")
                recovered = collector.get_status()
                self.assertFalse(recovered["token_invalid"])
                self.assertIsNone(recovered["auth_error"])
            finally:
                await collector.stop()
                collector.close()

    async def test_9_streaming_frame_validation_and_backoff_fallback(self) -> None:
        """P0-3: Streaming 异常帧严格过滤不污染状态；连续断连指数退避后平滑回落 REST 不卡死。"""
        collector = TeslaCollector(
            self.config,
            http_client=self.mock_http,
            stream_backoff_base=0.01,
            stream_backoff_max=0.04,
            stream_max_failures=3,
            stream_recv_timeout=0.05,
        )
        try:
            # 字段顺序: 0=ts, 1=speed, 2=odometer, 3=soc, 4=elevation, 5=est_heading,
            #           6=est_lat, 7=est_lng, 8=power, 9=shift_state, 10=range, 11=est_range
            ts_ms = int(datetime(2026, 12, 25, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            bad_frames = [
                "not-json",
                json.dumps({"msg_type": "control:hello"}),
                json.dumps({"msg_type": "data:update", "value": "1,2,3"}),  # 字段不足
                json.dumps({"msg_type": "data:update", "value": f"{ts_ms},45,10000,78,50,180,0.0,0.0,15,D,220,210"}),  # (0,0)
                json.dumps({"msg_type": "data:update", "value": f"{ts_ms},45,10000,78,50,180,95.1,123.4,15,D,220,210"}),  # lat 越界
                json.dumps({"msg_type": "data:update", "value": f"{ts_ms},45,10000,78,50,180,41.8,199.0,15,D,220,210"}),  # lng 越界
                json.dumps({"msg_type": "data:update", "value": f"{ts_ms},NaN,10000,78,50,180,41.8,123.4,15,D,220,210"}),  # NaN
                json.dumps({"msg_type": "data:update", "value": f"{ts_ms},45,10000,150,50,180,41.8,123.4,15,D,220,210"}),  # soc > 100
                json.dumps({"msg_type": "data:update", "value": f"{ts_ms},45,10000,78,50,180,41.8,123.4,15,X,220,210"}),  # 非法档位
                json.dumps({"msg_type": "data:update", "value": "-1,45,10000,78,50,180,41.8,123.4,15,D,220,210"}),  # 非法时间戳
            ]
            for raw in bad_frames:
                self.assertIsNone(collector._parse_stream_frame(raw))
            self.assertEqual(collector.get_status()["stream_dropped_frames"], len(bad_frames) - 1)  # control:hello 非异常帧

            # 合法帧解析
            good_raw = json.dumps(
                {
                    "msg_type": "data:update",
                    "value": f"{ts_ms},52,10001.5,79,55,180,41.8057,123.4315,18,D,225,215",
                }
            )
            parsed = collector._parse_stream_frame(good_raw)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["shift_state"], "D")
            self.assertAlmostEqual(parsed["position"]["latitude"], 41.8057, places=4)

            # 模拟 websockets.connect 连续失败 -> 指数退避后平滑退出回落 REST
            connect_attempts = 0
            sleep_delays: list[float] = []

            def _failing_connect(*args: Any, **kwargs: Any) -> Any:
                nonlocal connect_attempts
                connect_attempts += 1
                raise OSError("mock ws disconnect")

            fake_ws_mod = types.ModuleType("websockets")
            fake_ws_mod.connect = _failing_connect  # type: ignore[attr-defined]

            collector._running = True
            collector._enabled = True
            collector._state = "driving"
            collector._refresh_token = "MOCK_REFRESH_TOKEN"
            collector._access_token = "MOCK_ACCESS_TOKEN"
            collector._token_expires_at = time.time() + 3600.0
            collector._vehicle_id = 123456789
            collector._vehicle_vid = 987654321

            real_sleep = asyncio.sleep

            async def _record_sleep(delay: float) -> None:
                sleep_delays.append(delay)
                await real_sleep(0)

            with mock.patch("backend.collector.websockets", fake_ws_mod):
                with mock.patch("backend.collector.asyncio.sleep", side_effect=_record_sleep):
                    await collector._streaming_loop()

            self.assertEqual(connect_attempts, 3)
            self.assertEqual(sleep_delays, [0.01, 0.02])
            self.assertEqual(collector.get_status()["state"], "driving")
            logs = collector.get_logs(limit=20)
            self.assertTrue(any(row["event_type"] == "streaming_fallback" for row in logs))
        finally:
            collector._running = False
            await collector.stop()
            collector.close()

    async def test_10_idle_ready_for_sleep_blocks_sentry_precond_keeper(self) -> None:
        """P0-4: 哨兵模式、预调节、宠物/露营/保持模式任一开启时严禁进入休眠等待。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            # 全部关闭 -> 允许休眠
            ok_vdata = _idle_vehicle_data(
                locked=True,
                is_climate_on=False,
                is_preconditioning=False,
                climate_keeper_mode="off",
                sentry_mode=False,
            )["response"]
            self.assertTrue(collector._is_idle_ready_for_sleep(ok_vdata, req_not_unlocked=True))

            # 哨兵模式开启 -> 禁止休眠
            sentry_vdata = _idle_vehicle_data(sentry_mode=True)["response"]
            self.assertFalse(collector._is_idle_ready_for_sleep(sentry_vdata, req_not_unlocked=True))

            # 预调节开启 -> 禁止休眠
            precond_vdata = _idle_vehicle_data(is_preconditioning=True)["response"]
            self.assertFalse(collector._is_idle_ready_for_sleep(precond_vdata, req_not_unlocked=True))

            # 宠物模式 / 露营模式 / 空调保持模式 -> 禁止休眠
            for mode in ("dog", "camp", "on"):
                keeper_vdata = _idle_vehicle_data(climate_keeper_mode=mode)["response"]
                self.assertFalse(
                    collector._is_idle_ready_for_sleep(keeper_vdata, req_not_unlocked=True),
                    f"climate_keeper_mode={mode} 时不应允许休眠",
                )
        finally:
            await collector.stop()
            collector.close()

    async def test_11_rest_vs_stream_race_and_startup_orphan_recovery(self) -> None:
        """P0-5: 过期 REST 驻车响应不会误切分活跃行程；启动自动闭环孤儿行程与孤儿充电。"""
        # Part A: REST vs Streaming 竞态保护
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_888888", region="cn")
            await collector.set_enabled(True)
            collector._needs_startup_probe = False
            collector._state = "online"
            collector._vehicle_id = 123456789

            # 先开启一段行程
            t0_ms = 1766624400000
            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                shift_state="D",
                drive_timestamp_ms=t0_ms,
                lat=41.8057,
                lng=123.4315,
            )
            with mock.patch("backend.collector.reverse_geocode", return_value=None):
                await collector.poll_once()
            self.assertEqual(collector.get_status()["state"], "driving")
            self.assertIsNotNone(collector._active_drive)
            active_drive_id = collector._active_drive["id"]

            # 模拟 Streaming 收到更新的驾驶帧（t0 + 60s）
            collector._last_stream_ts_ms = t0_ms + 60_000
            collector._last_drive_state_ts_ms = t0_ms + 60_000

            # REST 延迟返回一条更旧（t0 + 30s）的驻车 P 档响应 -> 必须忽略，不结束行程
            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                shift_state="P",
                drive_timestamp_ms=t0_ms + 30_000,
                lat=41.8060,
                lng=123.4320,
            )
            await collector.poll_once()
            self.assertEqual(collector.get_status()["state"], "driving")
            self.assertIsNotNone(collector._active_drive)
            self.assertEqual(collector._active_drive["id"], active_drive_id)

            # REST 返回更新（t0 + 90s）的驻车 P 档响应 -> 正常结束行程
            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                shift_state="P",
                drive_timestamp_ms=t0_ms + 90_000,
                lat=41.8100,
                lng=123.4400,
            )
            with mock.patch("backend.collector.reverse_geocode", return_value=None):
                await collector.poll_once()
            self.assertEqual(collector.get_status()["state"], "online")
            self.assertIsNone(collector._active_drive)
        finally:
            await collector.stop()
            collector.close()

        # Part B: 启动期孤儿记录恢复（模拟进程异常退出留下未闭环的 drives 与 charging_processes）
        conn = get_conn(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO drives (start_date, start_km, car_id)
                VALUES ('2026-12-25 00:00:00', 10000.0, 1)
                """
            )
            orphan_drive_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO positions (date, latitude, longitude, speed, odometer, ideal_battery_range_km, rated_battery_range_km, outside_temp, inside_temp, car_id, drive_id)
                VALUES ('2026-12-25 00:15:00', 41.8123, 123.4456, 65, 10012.5, 220.0, 220.0, -5.0, 20.0, 1, ?)
                """,
                (orphan_drive_id,),
            )

            cur = conn.execute(
                """
                INSERT INTO charging_processes (start_date, start_battery_level, car_id)
                VALUES ('2026-12-25 01:00:00', 40, 1)
                """
            )
            orphan_charge_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO charges (date, battery_level, charge_energy_added, charger_voltage, charger_actual_current, charger_phases, charger_power, fast_charger_present, charging_process_id)
                VALUES
                  ('2026-12-25 01:00:00', 40, 0.0, 220, 32, 1, 7, 0, ?),
                  ('2026-12-25 02:00:00', 55, 6.2, 220, 32, 1, 7, 0, ?)
                """,
                (orphan_charge_id, orphan_charge_id),
            )
            conn.commit()
        finally:
            conn.close()

        collector2 = TeslaCollector(self.config, flush_interval=0.2, http_client=self.mock_http)
        await collector2.start()
        try:
            conn = get_conn(self.db_path)
            try:
                drv = conn.execute("SELECT * FROM drives WHERE id = ?", (orphan_drive_id,)).fetchone()
                self.assertEqual(drv["end_date"], "2026-12-25 00:15:00")
                self.assertAlmostEqual(float(drv["distance"]), 12.5, places=3)
                self.assertEqual(int(drv["duration_min"]), 15)

                chg = conn.execute("SELECT * FROM charging_processes WHERE id = ?", (orphan_charge_id,)).fetchone()
                self.assertEqual(chg["end_date"], "2026-12-25 02:00:00")
                self.assertEqual(int(chg["end_battery_level"]), 55)
                self.assertAlmostEqual(float(chg["charge_energy_added"]), 6.2, places=3)
                self.assertGreater(float(chg["charge_energy_used"]), 6.2)
            finally:
                conn.close()

            logs = collector2.get_logs(limit=20)
            self.assertTrue(any(row["event_type"] == "orphan_recovery" for row in logs))
        finally:
            await collector2.stop()
            collector2.close()

    async def test_12_reverse_geocode_uses_to_thread_outside_write_tx(self) -> None:
        """P0-6: 逆地理编码通过 asyncio.to_thread 执行且调用时未持有主库写事务。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            called_via_to_thread = False
            tx_state_during_geo: list[bool] = []
            same_conn_flags: list[bool] = []

            def _fake_reverse_geocode(lat: float, lng: float, conn: Any, settings: Any) -> dict[str, Any]:
                tx_state_during_geo.append(bool(collector._conn.in_transaction))
                same_conn_flags.append(conn is collector._conn)
                return {"id": None, "display_name": "示例市示范区"}

            real_to_thread = asyncio.to_thread

            async def _spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal called_via_to_thread
                if func is _fake_reverse_geocode:
                    called_via_to_thread = True
                return await real_to_thread(func, *args, **kwargs)

            vdata = _idle_vehicle_data(shift_state="D", lat=41.8057, lng=123.4315)["response"]
            pos = collector._extract_position(vdata)
            with mock.patch("backend.collector.reverse_geocode", _fake_reverse_geocode):
                with mock.patch("backend.collector.asyncio.to_thread", side_effect=_spy_to_thread):
                    await collector._start_drive(pos)

            self.assertTrue(called_via_to_thread, "reverse_geocode 必须经由 asyncio.to_thread 调用")
            self.assertEqual(tx_state_during_geo, [False], "调用 reverse_geocode 时主连接不得处于写事务中")
            self.assertEqual(same_conn_flags, [False], "逆地理线程应使用独立 SQLite 连接")
        finally:
            await collector.stop()
            collector.close()

    async def test_13_charge_energy_used_ac_phases_and_dc_fallback(self) -> None:
        """P0-7: 交流单相/三相（含 phases=2 怪癖）按功率梯形积分保留线损；直流快充按 charger_power 积分及兜底。"""
        # 1) 交流单相：220V * 32A = 7.04 kW，持续 2 小时 -> 14.08 kWh，入电池 12.5 kWh（线损 ~11.2%）
        ac_1p_samples = [
            {
                "date": "2026-12-25 00:00:00",
                "charger_voltage": 220,
                "charger_actual_current": 32,
                "charger_phases": 1,
                "charger_power": 7,
                "fast_charger_present": 0,
            },
            {
                "date": "2026-12-25 01:00:00",
                "charger_voltage": 220,
                "charger_actual_current": 32,
                "charger_phases": 1,
                "charger_power": 7,
                "fast_charger_present": 0,
            },
            {
                "date": "2026-12-25 02:00:00",
                "charger_voltage": 220,
                "charger_actual_current": 32,
                "charger_phases": 1,
                "charger_power": 7,
                "fast_charger_present": 0,
            },
        ]
        used_1p = calculate_charge_energy_used(ac_1p_samples, energy_added=12.5, is_fast_charger=False)
        self.assertAlmostEqual(used_1p, 14.08, places=2)
        self.assertGreater(used_1p, 12.5)

        # 2) 交流三相（Tesla charger_phases=2 怪癖）：220V * 16A * 3 = 10.56 kW（charger_power=11）
        ac_3p_quirk_samples = [
            {
                "date": "2026-12-25 00:00:00",
                "charger_voltage": 220,
                "charger_actual_current": 16,
                "charger_phases": 2,
                "charger_power": 11,
                "fast_charger_present": 0,
            },
            {
                "date": "2026-12-25 01:00:00",
                "charger_voltage": 220,
                "charger_actual_current": 16,
                "charger_phases": 2,
                "charger_power": 11,
                "fast_charger_present": 0,
            },
        ]
        used_3p_quirk = calculate_charge_energy_used(ac_3p_quirk_samples, energy_added=9.5, is_fast_charger=False)
        self.assertAlmostEqual(used_3p_quirk, 10.56, places=2)
        self.assertGreater(used_3p_quirk, 9.5)

        # 3) 交流三相（charger_phases=3）
        ac_3p_samples = [dict(s, charger_phases=3) for s in ac_3p_quirk_samples]
        used_3p = calculate_charge_energy_used(ac_3p_samples, energy_added=9.5, is_fast_charger=False)
        self.assertAlmostEqual(used_3p, 10.56, places=2)

        # 4) 直流快充：忽略交流 V/I，按 charger_power 梯形积分（120 kW -> 60 kW，半小时均值 90 kW -> 45 kWh）
        dc_samples = [
            {
                "date": "2026-12-25 00:00:00",
                "charger_voltage": 380,
                "charger_actual_current": 0,
                "charger_phases": None,
                "charger_power": 120,
                "fast_charger_present": 1,
            },
            {
                "date": "2026-12-25 00:30:00",
                "charger_voltage": 395,
                "charger_actual_current": 0,
                "charger_phases": None,
                "charger_power": 60,
                "fast_charger_present": 1,
            },
        ]
        used_dc = calculate_charge_energy_used(dc_samples, energy_added=42.0, is_fast_charger=True)
        self.assertAlmostEqual(used_dc, 45.0, places=2)

        # 5) 直流快充缺少 charger_power 时兜底回退到 energy_added
        dc_missing_power = [
            {"date": "2026-12-25 00:00:00", "charger_power": 0, "fast_charger_present": 1},
            {"date": "2026-12-25 00:30:00", "charger_power": 0, "fast_charger_present": 1},
        ]
        used_dc_fallback = calculate_charge_energy_used(dc_missing_power, energy_added=38.5, is_fast_charger=True)
        self.assertAlmostEqual(used_dc_fallback, 38.5, places=3)

        # 6) 端到端 _finish_charge 落库校验：AC 220V*32A 充 2 小时，charge_energy_used 应准确写入 > charge_energy_added
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_888888", region="cn")
            await collector.set_enabled(True)
            collector._needs_startup_probe = False
            collector._state = "online"
            collector._vehicle_id = 123456789

            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                charging_state="Charging",
                battery_level=40,
                energy_added=0.0,
                charger_power=7,
                charger_voltage=220,
                charger_actual_current=32,
                charger_phases=1,
            )
            with mock.patch("backend.collector._utc_now_iso", return_value="2026-12-25 00:00:00"):
                with mock.patch("backend.collector.reverse_geocode", return_value=None):
                    await collector.poll_once()

            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                charging_state="Charging",
                battery_level=60,
                energy_added=12.5,
                charger_power=7,
                charger_voltage=220,
                charger_actual_current=32,
                charger_phases=1,
            )
            with mock.patch("backend.collector._utc_now_iso", return_value="2026-12-25 02:00:00"):
                await collector.poll_once()

            self.mock_http.vehicle_data_payload = _idle_vehicle_data(
                charging_state="Complete",
                battery_level=60,
                energy_added=12.5,
                charger_power=0,
                charger_voltage=220,
                charger_actual_current=0,
                charger_phases=1,
            )
            with mock.patch("backend.collector._utc_now_iso", return_value="2026-12-25 02:01:00"):
                await collector.poll_once()

            conn = get_conn(self.db_path)
            try:
                proc = conn.execute("SELECT charge_energy_added, charge_energy_used FROM charging_processes ORDER BY id DESC LIMIT 1").fetchone()
                self.assertIsNotNone(proc)
                self.assertAlmostEqual(float(proc["charge_energy_added"]), 12.5, places=3)
                self.assertGreater(float(proc["charge_energy_used"]), 13.5)
            finally:
                conn.close()
        finally:
            await collector.stop()

    async def test_14_startup_light_probe_offline_avoids_vehicle_data(self) -> None:
        """启动时先轻检 /api/1/vehicles，若车辆处于 offline 则直接进入离线轻检模式，绝不调 vehicle_data。"""
        setup_c = TeslaCollector(self.config, http_client=self.mock_http)
        try:
            await setup_c.set_refresh_token("SECRET_REFRESH_TOKEN_PROBE_123456", region="cn")
            await setup_c.set_enabled(True)
        finally:
            setup_c.close()

        self.mock_http.vehicles_payload["response"][0]["state"] = "offline"
        self.mock_http.calls.clear()

        collector = TeslaCollector(
            self.config,
            http_client=self.mock_http,
            asleep_poll_interval=60.0,
            online_poll_interval=15.0,
        )
        await collector.start()
        try:
            self.assertTrue(collector._enabled)
            self.assertEqual(collector._state, "offline")
            wait = await collector.poll_once()
            self.assertEqual(collector._state, "offline")
            self.assertEqual(wait, 60.0)
            self.assertIsNone(collector.get_status()["last_error"])
            vehicle_data_calls = [c for c in self.mock_http.calls if "vehicle_data" in c[1]]
            list_calls = [c for c in self.mock_http.calls if c[1].endswith("/api/1/products") or "/api/1/vehicles/" in c[1]]
            self.assertEqual(len(vehicle_data_calls), 0)
            self.assertEqual(len(list_calls), 1)
        finally:
            await collector.stop()
            collector.close()

    async def test_15_http_408_transitions_to_asleep_without_error(self) -> None:
        """在线轮询 vehicle_data 返回 HTTP 408 时，经轻检确认进入 asleep/offline 且不产生 ERROR 或 last_error。"""
        collector = TeslaCollector(
            self.config,
            http_client=self.mock_http,
            asleep_poll_interval=60.0,
            online_poll_interval=15.0,
        )
        await collector.start()
        try:
            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_408_123456", region="cn")
            await collector.set_enabled(True)
            collector._state = "online"
            collector._needs_startup_probe = False
            collector._vehicle_id = 123456789
            self.mock_http.vehicles_payload["response"][0]["state"] = "asleep"
            self.mock_http.vehicle_data_status = 408
            self.mock_http.vehicle_data_payload = {"error": "vehicle unavailable"}
            self.mock_http.calls.clear()

            wait = await collector.poll_once()
            self.assertEqual(wait, 60.0)
            self.assertEqual(collector._state, "asleep")
            self.assertIsNone(collector.get_status()["last_error"])

            # Subsequent poll must ONLY call /api/1/vehicles
            self.mock_http.calls.clear()
            await collector.poll_once()
            self.assertEqual(len([c for c in self.mock_http.calls if "vehicle_data" in c[1]]), 0)
            self.assertEqual(len([c for c in self.mock_http.calls if c[1].endswith("/api/1/products") or "/api/1/vehicles/" in c[1]]), 1)

            err_logs = collector._conn.execute(
                "SELECT COUNT(*) FROM collector_logs WHERE level = 'ERROR'"
            ).fetchone()[0]
            self.assertEqual(err_logs, 0)
            sig_logs = collector._conn.execute(
                "SELECT COUNT(*) FROM collector_logs WHERE event_type = 'vehicle_asleep_signal'"
            ).fetchone()[0]
            self.assertGreaterEqual(sig_logs, 1)
            latest_db_state = collector._conn.execute(
                "SELECT state FROM states WHERE end_date IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(latest_db_state, "asleep")
        finally:
            await collector.stop()
            collector.close()

    async def test_15b_http_408_transitions_to_offline_strictly(self) -> None:
        """在线轮询 vehicle_data 返回 HTTP 408 且轻检返回 offline 时，states 表必须严格记为 offline。"""
        collector = TeslaCollector(
            self.config,
            http_client=self.mock_http,
            asleep_poll_interval=60.0,
            online_poll_interval=15.0,
        )
        await collector.start()
        try:
            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_408_OFF_123", region="cn")
            await collector.set_enabled(True)
            collector._state = "online"
            collector._needs_startup_probe = False
            collector._vehicle_id = 123456789
            self.mock_http.vehicles_payload["response"][0]["state"] = "offline"
            self.mock_http.vehicle_data_status = 408
            self.mock_http.vehicle_data_payload = {"error": "vehicle unavailable"}
            self.mock_http.calls.clear()

            wait = await collector.poll_once()
            self.assertEqual(wait, 60.0)
            self.assertEqual(collector._state, "offline")
            self.assertIsNone(collector.get_status()["last_error"])

            latest_db_state = collector._conn.execute(
                "SELECT state FROM states WHERE end_date IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(latest_db_state, "offline")
        finally:
            await collector.stop()
            collector.close()

    async def test_16_412_fallback_to_products_filters_non_vehicles(self) -> None:
        """单车轻检 GET /api/1/vehicles/{eid} 返回 HTTP 412 时，自动降级 GET /api/1/products 并过滤非车辆对象。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        await collector.start()
        try:
            await collector.set_refresh_token("SECRET_REFRESH_TOKEN_412_123456", region="cn")
            await collector.set_enabled(True)
            collector._vehicle_id = 123456789
            collector._state = "offline"
            collector._needs_startup_probe = False

            self.mock_http.vehicle_single_status = 412
            self.mock_http.products_payload = {
                "response": [
                    {"energy_site_id": 99999, "resource_type": "solar", "site_name": "Home Solar"},
                    {
                        "id": 123456789,
                        "vehicle_id": 987654321,
                        "display_name": "Model Y",
                        "vin": "TESTVIN0000000002",
                        "state": "asleep",
                    },
                ]
            }
            self.mock_http.calls.clear()

            wait = await collector.poll_once()
            self.assertEqual(wait, 60.0)
            self.assertEqual(collector._state, "asleep")
            self.assertTrue(any(c[1].endswith("/api/1/vehicles/123456789") for c in self.mock_http.calls))
            self.assertTrue(any(c[1].endswith("/api/1/products") for c in self.mock_http.calls))
            self.assertFalse(any("vehicle_data" in c[1] for c in self.mock_http.calls))
        finally:
            await collector.stop()
            collector.close()

    async def test_17_verify_token_failure_preserves_old_token(self) -> None:
        """新 Token 留空或 OAuth 验真失败时，绝不覆盖现网已生效的旧 Refresh Token。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        await collector.start()
        try:
            old_tok = "VALID_OLD_REFRESH_TOKEN_1234567890"
            await collector.set_refresh_token(old_tok, region="cn")

            # 1) 留空直接拒绝
            with self.assertRaises(ValueError):
                await collector.set_refresh_token("   ", region="cn")
            self.assertEqual(collector._refresh_token, old_tok)

            # 2) OAuth 验真失败（HTTP 401）不覆盖旧 Token
            self.mock_http.token_status = 401
            self.mock_http.token_payload = {"error": "invalid_grant", "error_description": "expired"}
            with self.assertRaises(ValueError):
                await collector.verify_and_set_refresh_token("BAD_NEW_REFRESH_TOKEN_0987654321", region="cn")
            self.assertEqual(collector._refresh_token, old_tok)

            # 3) 验真成功才原子覆盖
            self.mock_http.token_status = 200
            self.mock_http.token_payload = {
                "access_token": "NEW_ACCESS_TOKEN_123456",
                "refresh_token": "GOOD_NEW_REFRESH_TOKEN_0987654321",
                "expires_in": 28800,
            }
            await collector.verify_and_set_refresh_token("GOOD_NEW_REFRESH_TOKEN_0987654321", region="cn")
            self.assertEqual(collector._refresh_token, "GOOD_NEW_REFRESH_TOKEN_0987654321")
        finally:
            await collector.stop()
            collector.close()

    async def test_18_log_filtering_pruning_and_today_stats(self) -> None:
        """校验日志分级筛选、自动滚动清理不误删重要事件、以及今日请求数/均耗时/状态时长统计。"""
        collector = TeslaCollector(self.config, http_client=self.mock_http)
        await collector.start()
        try:
            now_str = collector._conn.execute("SELECT datetime('now')").fetchone()[0]
            old_hb = "2020-01-01 00:00:00"
            collector._conn.executemany(
                "INSERT INTO collector_logs (ts, level, event_type, state, message, meta_json) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (now_str, "INFO", "api_request", "offline", "GET /api/1/vehicles/1 -> HTTP 200 (120ms)", '{"elapsed_ms": 120}'),
                    (now_str, "INFO", "api_request", "offline", "GET /api/1/vehicles/1 -> HTTP 200 (140ms)", '{"elapsed_ms": 140}'),
                    (now_str, "WARNING", "api_request", "offline", "GET /api/1/vehicles/1 -> HTTP 500", '{"elapsed_ms": 200}'),
                    (now_str, "INFO", "lifecycle", "offline", "Collector started", None),
                    (old_hb, "INFO", "api_request", "offline", "old heartbeat", '{"elapsed_ms": 100}'),
                    (now_str, "ERROR", "poll_error", "offline", "recent error", None),
                ],
            )
            collector._conn.commit()

            # Prune removes only old heartbeat (>7d) and keeps recent WARNING/ERROR/lifecycle/heartbeats
            res = collector.prune_collector_logs(heartbeat_keep_days=7, heartbeat_max_rows=3000, important_keep_days=30)
            self.assertGreaterEqual(res["heartbeat_deleted"], 1)

            counts = collector.get_log_counts()
            self.assertEqual(counts["heartbeat"], 2)
            self.assertEqual(counts["errors"], 2)
            self.assertGreaterEqual(counts["key"], 3)

            hb_logs = collector.get_logs(limit=20, category="heartbeat")
            self.assertEqual(len(hb_logs), 2)
            err_logs = collector.get_logs(limit=20, category="errors")
            self.assertEqual(len(err_logs), 2)
            key_logs = collector.get_logs(limit=20, category="key")
            self.assertTrue(all(not (l["event_type"] == "api_request" and l["level"] == "INFO") for l in key_logs))

            st = collector.get_status()
            self.assertEqual(st["today_requests_count"], 3)
            self.assertIsNotNone(st["avg_response_ms"])
        finally:
            await collector.stop()
            collector.close()


if __name__ == "__main__":
    unittest.main()
