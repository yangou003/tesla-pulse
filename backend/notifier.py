from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
except ImportError:  # pragma: no cover - fallback when cryptography absent in local minimal env
    serialization = None  # type: ignore[assignment]
    ec = None  # type: ignore[assignment]

try:
    from pywebpush import WebPushException, webpush  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - fallback when pywebpush absent in local minimal env
    webpush = None  # type: ignore[assignment]

    class WebPushException(Exception):  # type: ignore[no-redef]
        def __init__(self, message: str, response: Any = None) -> None:
            super().__init__(message)
            self.response = response

try:
    from py_vapid import Vapid  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    Vapid = None  # type: ignore[assignment]

logger = logging.getLogger("tesla_pulse.notifier")

DEFAULT_VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:admin@example.com").strip() or "mailto:admin@example.com"
MAX_HISTORY_ITEMS = 20
PUSH_TIMEOUT_SEC = 5
ALERT_COOLDOWN_SEC = 1800.0  # 30 minutes per alert key
ALLOWED_WAKE_DELAYS: tuple[int, ...] = (0, 30, 60, 120)
PUSH_TTL_SEC = 86400  # APNs requires explicit positive TTL (24h)

# 3 groups, 8 independent boolean toggles (per spec)
RULE_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "group": "anomaly",
        "group_label": "异常告警组",
        "key": "collector_error",
        "label": "采集器连续报错 / Token 失效",
        "desc": "连续 3 次非 408 接口异常或 Token 刷新失败告警（同类 30 分钟冷却）",
        "default": True,
        "is_alert": True,
    },
    {
        "group": "anomaly",
        "group_label": "异常告警组",
        "key": "abnormal_drain",
        "label": "驻车异常掉电告警",
        "desc": "非哨兵/非预热驻车期间检测到异常表显掉电告警",
        "default": True,
        "is_alert": True,
    },
    {
        "group": "anomaly",
        "group_label": "异常告警组",
        "key": "abnormal_wake",
        "label": "异常外部唤醒告警",
        "desc": "休眠/静默期间检测到非驾驶、非充电、车内无人的异常外部唤醒",
        "default": True,
        "is_alert": True,
    },
    {
        "group": "state",
        "group_label": "车辆状态组",
        "key": "wake_from_sleep",
        "label": "离线/休眠 → 在线唤醒提醒",
        "desc": "车辆从休眠或离线转为在线待机（支持可调防误报观察延迟）",
        "default": True,
        "is_alert": False,
    },
    {
        "group": "state",
        "group_label": "车辆状态组",
        "key": "sleep_entered",
        "label": "进入休眠/离线确认",
        "desc": "车辆确认进入低功耗休眠或离线深睡状态时通知",
        "default": False,
        "is_alert": False,
    },
    {
        "group": "charge_drive",
        "group_label": "充电与行程组",
        "key": "charge_started",
        "label": "开始充电通知",
        "desc": "插枪开始充电时提醒（包含当前 SOC）",
        "default": True,
        "is_alert": False,
    },
    {
        "group": "charge_drive",
        "group_label": "充电与行程组",
        "key": "charge_finished",
        "label": "充电结束/充满通知",
        "desc": "结束充电时提醒（包含当前 SOC、充入度数、估算费用）",
        "default": True,
        "is_alert": False,
    },
    {
        "group": "charge_drive",
        "group_label": "充电与行程组",
        "key": "drive_finished",
        "label": "单次行程结束简报",
        "desc": "每次行程结束时推送里程、耗电与续航达成率",
        "default": False,
        "is_alert": False,
    },
)

RULE_KEYS: tuple[str, ...] = tuple(item["key"] for item in RULE_DEFINITIONS)
ALERT_RULE_KEYS: frozenset[str] = frozenset(item["key"] for item in RULE_DEFINITIONS if item["is_alert"])
RULE_LABELS: dict[str, str] = {item["key"]: item["label"] for item in RULE_DEFINITIONS}
RULE_LABELS["test_push"] = "手动测试推送"

STATUS_LABELS: dict[str, str] = {
    "sent": "已发送",
    "partial": "部分送达",
    "disabled": "规则已关闭跳过",
    "dnd_skipped": "勿扰跳过",
    "delay_cancelled": "延迟取消",
    "cooldown": "冷却跳过",
    "no_subscribers": "无订阅设备",
    "failed": "发送失败",
}

DEFAULT_RULES: dict[str, Any] = {
    "collector_error": True,
    "abnormal_drain": True,
    "abnormal_wake": True,
    "wake_from_sleep": True,
    "wake_delay_sec": 60,
    "sleep_entered": False,
    "charge_started": True,
    "charge_finished": True,
    "drive_finished": False,
    "dnd_enabled": True,
    "dnd_start": "23:00",
    "dnd_end": "07:00",
    "dnd_allow_alerts": True,
}

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

PushSender = Callable[[dict[str, Any], dict[str, Any], dict[str, Any], int], int]


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def _get_tz(tz_name: str = "Asia/Shanghai") -> Any:
    if ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    if tz_name == "Asia/Shanghai":
        return timezone(timedelta(hours=8))
    return timezone.utc


def _now_local_str(tz_name: str = "Asia/Shanghai", now_dt: datetime | None = None) -> str:
    dt = now_dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_get_tz(tz_name)).strftime("%Y-%m-%d %H:%M:%S")


def _parse_hhmm_minutes(hhmm: str | None, fallback: str) -> int:
    s = str(hhmm or "").strip()
    m = _HHMM_RE.match(s)
    if not m:
        m = _HHMM_RE.match(fallback)
    assert m is not None
    return int(m.group(1)) * 60 + int(m.group(2))


def is_in_dnd_window(
    now_dt: datetime | None,
    dnd_enabled: bool,
    dnd_start: str,
    dnd_end: str,
    tz_name: str = "Asia/Shanghai",
) -> bool:
    if not dnd_enabled:
        return False
    dt = now_dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(_get_tz(tz_name))
    now_min = local_dt.hour * 60 + local_dt.minute
    start_min = _parse_hhmm_minutes(dnd_start, "23:00")
    end_min = _parse_hhmm_minutes(dnd_end, "07:00")
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min


def generate_vapid_keypair() -> dict[str, str]:
    """Generate ES256 (P-256) VAPID keypair in standard unpadded URL-safe Base64."""
    if ec is not None and serialization is not None:
        priv = ec.generate_private_key(ec.SECP256R1())
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        priv_int = priv.private_numbers().private_value
        priv_bytes = priv_int.to_bytes(32, byteorder="big")
        return {
            "public_key": _b64url_encode(pub_bytes),
            "private_key": _b64url_encode(priv_bytes),
            "subject": DEFAULT_VAPID_SUBJECT,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    # Deterministic structural fallback only for minimal environments without cryptography
    raw_priv = os.urandom(32)
    raw_pub = b"\x04" + os.urandom(64)
    return {
        "public_key": _b64url_encode(raw_pub),
        "private_key": _b64url_encode(raw_priv),
        "subject": DEFAULT_VAPID_SUBJECT,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _extract_apns_error_reason(resp: Any, fallback: str = "") -> str:
    """Extract concise, safe error reason from APNs/FCM HTTP error response body (<=60 chars)."""
    reason = ""
    if resp is not None:
        raw_text = str(getattr(resp, "text", "") or "").strip()
        if raw_text:
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict) and parsed.get("reason"):
                    reason = str(parsed["reason"]).strip()
            except Exception:
                reason = raw_text
    if not reason and fallback:
        reason = str(fallback).strip()
    reason = re.sub(r"\s+", " ", reason)
    # Strip any accidental token/endpoint echo
    reason = re.sub(r"https?://\S+", "<url>", reason)
    return reason[:60]


def _validate_vapid_subject(subject: str | None) -> str:
    subj = str(subject or DEFAULT_VAPID_SUBJECT).strip()
    low = subj.lower()
    if low.startswith("mailto:") and "@" in low and "localhost" not in low:
        return subj
    if low.startswith("https://") and "localhost" not in low and not re.match(r"^https://(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[0-1])\.)", low):
        return subj
    return DEFAULT_VAPID_SUBJECT


def _build_vapid_private_arg(private_key_b64: str, expected_public_key_b64: str | None = None) -> Any:
    """Convert stored raw 32-byte base64url VAPID scalar into a verified Vapid object.

    NOTE: py_vapid.Vapid.from_raw() expects a *base64url string* (it calls b64urldecode internally!).
    Passing already-decoded 32 binary bytes previously caused DOUBLE base64url decoding and corrupted
    the signing key, producing HTTP 400 on web.push.apple.com.
    """
    raw_bytes = _b64url_decode(private_key_b64)
    if ec is not None and serialization is not None and len(raw_bytes) == 32:
        priv_int = int.from_bytes(raw_bytes, byteorder="big")
        priv_obj = ec.derive_private_key(priv_int, ec.SECP256R1())
        if expected_public_key_b64:
            derived_pub = _b64url_encode(
                priv_obj.public_key().public_bytes(
                    encoding=serialization.Encoding.X962,
                    format=serialization.PublicFormat.UncompressedPoint,
                )
            )
            if derived_pub != expected_public_key_b64.strip():
                raise ValueError("VAPID private/public keypair mismatch")
        if Vapid is not None:
            return Vapid(priv_obj)
        return priv_obj.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
    if Vapid is not None:
        return Vapid.from_raw(private_key_b64)
    return private_key_b64


def _default_webpush_sender(
    subscription: dict[str, Any],
    payload: dict[str, Any],
    vapid: dict[str, Any],
    timeout: int = PUSH_TIMEOUT_SEC,
) -> int:
    if webpush is None:
        raise RuntimeError("pywebpush 未安装")
    from urllib.parse import urlparse

    endpoint = str(subscription.get("endpoint") or "").strip()
    parsed = urlparse(endpoint)
    aud = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    subj = _validate_vapid_subject(vapid.get("subject"))
    priv_arg = _build_vapid_private_arg(
        str(vapid.get("private_key") or ""),
        expected_public_key_b64=str(vapid.get("public_key") or "").strip() or None,
    )
    claims: dict[str, Any] = {
        "sub": subj,
        "exp": int(time.time()) + 12 * 3600,
    }
    if aud:
        claims["aud"] = aud
    rule_key = str(payload.get("rule_key") or "")
    urgency = "high" if (rule_key in ALERT_RULE_KEYS or rule_key == "test_push") else "normal"
    resp = webpush(
        subscription_info={
            "endpoint": endpoint,
            "keys": dict(subscription.get("keys") or {}),
        },
        data=json.dumps(payload, ensure_ascii=False),
        vapid_private_key=priv_arg,
        vapid_claims=claims,
        ttl=PUSH_TTL_SEC,
        content_encoding="aes128gcm",
        headers={"Urgency": urgency},
        timeout=timeout,
    )
    return int(getattr(resp, "status_code", 201) or 201)


def _normalize_rules(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_RULES)
    if not isinstance(raw, Mapping):
        return out
    for k in RULE_KEYS:
        if k in raw:
            out[k] = bool(raw[k])
    if "wake_delay_sec" in raw:
        try:
            delay = int(raw["wake_delay_sec"])
        except (TypeError, ValueError):
            delay = int(DEFAULT_RULES["wake_delay_sec"])
        out["wake_delay_sec"] = delay if delay in ALLOWED_WAKE_DELAYS else 60
    if "dnd_enabled" in raw:
        out["dnd_enabled"] = bool(raw["dnd_enabled"])
    if "dnd_allow_alerts" in raw:
        out["dnd_allow_alerts"] = bool(raw["dnd_allow_alerts"])
    if "dnd_start" in raw and _HHMM_RE.match(str(raw["dnd_start"] or "").strip()):
        out["dnd_start"] = str(raw["dnd_start"]).strip()
    if "dnd_end" in raw and _HHMM_RE.match(str(raw["dnd_end"] or "").strip()):
        out["dnd_end"] = str(raw["dnd_end"]).strip()
    return out


def _compute_sub_id(endpoint: str) -> str:
    return hashlib.sha256(str(endpoint or "").encode("utf-8")).hexdigest()[:8]


def _endpoint_tail(endpoint: str) -> str:
    s = str(endpoint or "").strip()
    if len(s) <= 6:
        return f"...{s}" if s else ""
    return f"...{s[-4:]}"


def _short_device_label(raw_label: str | None, user_agent: str | None = None) -> str:
    label = str(raw_label or "").strip()
    if label:
        return label[:60]
    ua = str(user_agent or "").lower()
    if "iphone" in ua:
        return "iPhone PWA"
    if "ipad" in ua:
        return "iPad PWA"
    if "android" in ua:
        return "Android PWA"
    if "macintosh" in ua or "mac os" in ua:
        return "Mac 浏览器"
    if "windows" in ua:
        return "Windows 浏览器"
    return "Web 设备"


def _fmt_soc(val: Any) -> str:
    if val is None:
        return "--%"
    try:
        return f"{int(round(float(val)))}%"
    except (TypeError, ValueError):
        return "--%"


def _state_zh(state: str | None) -> str:
    mapping = {
        "online": "在线待机",
        "asleep": "低功耗休眠",
        "offline": "离线/深睡",
        "driving": "行驶中",
        "charging": "充电中",
        "updating": "软件更新中",
        "suspending": "静默等待休眠",
        "paused": "已暂停",
        "auth_failed": "授权失效",
    }
    key = str(state or "").strip().lower()
    return mapping.get(key, state or "未知")


def resolve_push_config_path(db_path: str | Path | None) -> Path | None:
    if not db_path:
        return None
    raw = str(db_path)
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    return Path(raw).expanduser().resolve().parent / "push_config.json"


class WebPushNotifier:
    """Thread-safe, non-blocking RFC 8291 + VAPID Web Push dispatcher."""

    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        db_path: str | Path | None = None,
        timezone_name: str = "Asia/Shanghai",
        sender: PushSender | None = None,
        now_fn: Callable[[], datetime] | None = None,
        mono_fn: Callable[[], float] | None = None,
        async_dispatch: bool = True,
        timeout_sec: int = PUSH_TIMEOUT_SEC,
        alert_cooldown_sec: float = ALERT_COOLDOWN_SEC,
    ) -> None:
        self._config_path: Path | None = (
            Path(config_path).expanduser().resolve()
            if config_path is not None
            else resolve_push_config_path(db_path)
        )
        self._timezone = timezone_name or "Asia/Shanghai"
        self._sender: PushSender = sender or _default_webpush_sender
        self._now_fn: Callable[[], datetime] = now_fn or (lambda: datetime.now(timezone.utc))
        self._mono_fn: Callable[[], float] = mono_fn or time.monotonic
        self._async_dispatch = async_dispatch
        self._timeout_sec = max(1, int(timeout_sec))
        self._alert_cooldown_sec = max(0.0, float(alert_cooldown_sec))

        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._load_or_init_config()
        self._alert_last_sent: dict[str, float] = {}

        # Pending wake timer (anti-false-positive observation window)
        self._wake_timer: threading.Timer | None = None
        self._wake_gen: int = 0
        self._wake_delay_used: int = 60

        # Background worker queue
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=100)
        self._worker: threading.Thread | None = None
        self._closed = False
        if self._async_dispatch:
            self._start_worker()

    @property
    def config_path(self) -> Path | None:
        return self._config_path

    @property
    def public_key(self) -> str:
        with self._lock:
            return str(self._data["vapid"]["public_key"])

    @property
    def is_push_library_ready(self) -> bool:
        return webpush is not None

    # ------------------------------------------------------------------
    # Config persistence (0600 atomic write, zero SQLite/env changes)
    # ------------------------------------------------------------------

    def _load_or_init_config(self) -> dict[str, Any]:
        loaded: dict[str, Any] = {}
        changed = False
        if self._config_path is not None and self._config_path.exists():
            try:
                raw_text = self._config_path.read_text(encoding="utf-8")
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    loaded = parsed
            except Exception as exc:
                logger.warning("Failed to read push_config.json, regenerating defaults: %s", exc)
                changed = True

        vapid = loaded.get("vapid")
        if (
            not isinstance(vapid, dict)
            or not str(vapid.get("public_key") or "").strip()
            or not str(vapid.get("private_key") or "").strip()
        ):
            vapid = generate_vapid_keypair()
            changed = True
        else:
            vapid = {
                "public_key": str(vapid["public_key"]).strip(),
                "private_key": str(vapid["private_key"]).strip(),
                "subject": str(vapid.get("subject") or DEFAULT_VAPID_SUBJECT).strip(),
                "created_at": str(vapid.get("created_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
            }

        rules = _normalize_rules(loaded.get("rules"))
        if loaded.get("rules") != rules:
            changed = True

        subs_raw = loaded.get("subscriptions")
        subs: list[dict[str, Any]] = []
        seen_eps: set[str] = set()
        if isinstance(subs_raw, list):
            for s in subs_raw:
                if not isinstance(s, dict):
                    continue
                ep = str(s.get("endpoint") or "").strip()
                keys = s.get("keys")
                if not ep or not isinstance(keys, dict) or not keys.get("p256dh") or not keys.get("auth"):
                    continue
                if ep in seen_eps:
                    continue
                seen_eps.add(ep)
                subs.append(
                    {
                        "endpoint": ep,
                        "keys": {
                            "p256dh": str(keys["p256dh"]).strip(),
                            "auth": str(keys["auth"]).strip(),
                        },
                        "device_label": _short_device_label(s.get("device_label"), s.get("user_agent")),
                        "device_hint": str(s.get("device_hint") or "")[:100],
                        "alias": str(s.get("alias") or "")[:40],
                        "user_agent": str(s.get("user_agent") or "")[:200],
                        "username": str(s.get("username") or "")[:64],
                        "created_at": str(s.get("created_at") or _now_local_str(self._timezone, self._now_fn())),
                        "last_success_at": s.get("last_success_at"),
                        "last_push_at": s.get("last_push_at") or s.get("last_success_at"),
                        "last_status": str(s.get("last_status") or ("ok" if s.get("last_success_at") else "pending"))[:60],
                    }
                )

        hist_raw = loaded.get("history")
        history: list[dict[str, Any]] = []
        if isinstance(hist_raw, list):
            history = [h for h in hist_raw if isinstance(h, dict)][:MAX_HISTORY_ITEMS]

        data = {
            "vapid": vapid,
            "rules": rules,
            "subscriptions": subs,
            "history": history,
        }
        if changed or (self._config_path is not None and not self._config_path.exists()):
            self._persist_locked(data)
        elif self._config_path is not None:
            try:
                os.chmod(self._config_path, 0o600)
            except OSError:
                pass
        return data

    def _persist_locked(self, data: dict[str, Any] | None = None) -> None:
        if self._config_path is None:
            return
        payload = data if data is not None else self._data
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._config_path.with_name(f".{self._config_path.name}.{os.getpid()}.tmp")
            raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw)
                fh.flush()
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._config_path)
            os.chmod(self._config_path, 0o600)
        except Exception as exc:
            logger.warning("Failed to persist push_config.json: %s", exc)

    # ------------------------------------------------------------------
    # Background worker
    # ------------------------------------------------------------------

    def _start_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="tesla-pulse-webpush",
            daemon=True,
        )
        self._worker.start()

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                self._deliver_sync(
                    rule_key=item["rule_key"],
                    title=item["title"],
                    body=item["body"],
                    url=item.get("url", "/"),
                    tag=item.get("tag"),
                    target_endpoints=item.get("target_endpoints"),
                )
            except Exception as exc:
                logger.warning("Web push worker delivery error: %s", exc)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 3.0) -> None:
        if not self._async_dispatch:
            return
        deadline = time.monotonic() + max(0.1, timeout)
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.02)

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            if self._wake_timer is not None:
                self._wake_timer.cancel()
                self._wake_timer = None
        if self._worker is not None and self._worker.is_alive():
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            self._worker.join(timeout=2.0)

    # ------------------------------------------------------------------
    # Public config / subscription / history API helpers
    # ------------------------------------------------------------------

    def get_public_config(
        self,
        current_endpoint: str | None = None,
        current_device_hint: str | None = None,
    ) -> dict[str, Any]:
        cur_ep = str(current_endpoint or "").strip()
        cur_hint = str(current_device_hint or "").strip()[:100]
        with self._lock:
            hint_updated = False
            subs_summary = []
            for s in self._data["subscriptions"]:
                ep = str(s.get("endpoint") or "")
                is_cur = bool(cur_ep and ep == cur_ep)
                if is_cur and cur_hint and s.get("device_hint") != cur_hint:
                    s["device_hint"] = cur_hint
                    hint_updated = True
                sub_id = _compute_sub_id(ep)
                subs_summary.append(
                    {
                        "id": sub_id,
                        "sub_id": sub_id,
                        "endpoint_tail": _endpoint_tail(ep),
                        "device_label": s.get("device_label") or "Web 设备",
                        "device_hint": str(s.get("device_hint") or "")[:100],
                        "alias": str(s.get("alias") or "")[:40],
                        "username": s.get("username") or "",
                        "created_at": s.get("created_at"),
                        "last_success_at": s.get("last_success_at"),
                        "last_push_at": s.get("last_push_at") or s.get("last_success_at"),
                        "last_status": str(s.get("last_status") or ("ok" if s.get("last_success_at") else "pending"))[:60],
                        "is_current": is_cur,
                    }
                )
            if hint_updated:
                self._persist_locked()
            return {
                "public_key": self._data["vapid"]["public_key"],
                "subject": self._data["vapid"]["subject"],
                "library_ready": self.is_push_library_ready or (self._sender is not _default_webpush_sender),
                "rules": dict(self._data["rules"]),
                "rule_definitions": [dict(r) for r in RULE_DEFINITIONS],
                "allowed_wake_delays": list(ALLOWED_WAKE_DELAYS),
                "subscription_count": len(self._data["subscriptions"]),
                "subscriptions": subs_summary,
                "history": [dict(h) for h in self._data["history"][:MAX_HISTORY_ITEMS]],
                "config_file": self._config_path.name if self._config_path else "memory",
            }

    def update_rules(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            merged = dict(self._data["rules"])
            for k in RULE_KEYS:
                if k in updates and updates[k] is not None:
                    merged[k] = bool(updates[k])
            if "wake_delay_sec" in updates and updates["wake_delay_sec"] is not None:
                try:
                    d = int(updates["wake_delay_sec"])
                except (TypeError, ValueError):
                    raise ValueError("wake_delay_sec must be one of 0, 30, 60, 120")
                if d not in ALLOWED_WAKE_DELAYS:
                    raise ValueError("wake_delay_sec must be one of 0, 30, 60, 120")
                merged["wake_delay_sec"] = d
            if "dnd_enabled" in updates and updates["dnd_enabled"] is not None:
                merged["dnd_enabled"] = bool(updates["dnd_enabled"])
            if "dnd_allow_alerts" in updates and updates["dnd_allow_alerts"] is not None:
                merged["dnd_allow_alerts"] = bool(updates["dnd_allow_alerts"])
            for tk in ("dnd_start", "dnd_end"):
                if tk in updates and updates[tk] is not None:
                    s = str(updates[tk]).strip()
                    if not _HHMM_RE.match(s):
                        raise ValueError(f"{tk} must be HH:MM (00:00~23:59)")
                    merged[tk] = s
            self._data["rules"] = _normalize_rules(merged)
            self._persist_locked()
            return self.get_public_config()

    def subscribe(
        self,
        subscription: Mapping[str, Any],
        *,
        device_label: str | None = None,
        device_hint: str | None = None,
        user_agent: str | None = None,
        username: str | None = None,
    ) -> dict[str, Any]:
        ep = str(subscription.get("endpoint") or "").strip()
        keys = subscription.get("keys")
        if not ep or not ep.startswith(("https://", "http://")):
            raise ValueError("Invalid push subscription endpoint")
        if not isinstance(keys, Mapping):
            raise ValueError("Push subscription keys are required")
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        if not p256dh or not auth:
            raise ValueError("Push subscription p256dh and auth keys are required")

        now_str = _now_local_str(self._timezone, self._now_fn())
        label = _short_device_label(device_label, user_agent)
        with self._lock:
            existing_idx = next(
                (i for i, s in enumerate(self._data["subscriptions"]) if s.get("endpoint") == ep),
                None,
            )
            entry = {
                "endpoint": ep,
                "keys": {"p256dh": p256dh, "auth": auth},
                "device_label": label,
                "device_hint": (
                    str(device_hint or "").strip()[:100]
                    or (str(self._data["subscriptions"][existing_idx].get("device_hint") or "")[:100] if existing_idx is not None else "")
                ),
                "alias": (
                    str(self._data["subscriptions"][existing_idx].get("alias") or "")[:40]
                    if existing_idx is not None
                    else ""
                ),
                "user_agent": str(user_agent or "")[:200],
                "username": str(username or "")[:64],
                "created_at": (
                    self._data["subscriptions"][existing_idx]["created_at"]
                    if existing_idx is not None
                    else now_str
                ),
                "last_success_at": (
                    self._data["subscriptions"][existing_idx].get("last_success_at")
                    if existing_idx is not None
                    else None
                ),
                "last_push_at": (
                    self._data["subscriptions"][existing_idx].get("last_push_at")
                    if existing_idx is not None
                    else None
                ),
                "last_status": (
                    str(self._data["subscriptions"][existing_idx].get("last_status") or "pending")[:60]
                    if existing_idx is not None
                    else "pending"
                ),
            }
            if existing_idx is not None:
                self._data["subscriptions"][existing_idx] = entry
            else:
                self._data["subscriptions"].append(entry)
            self._persist_locked()
            return self.get_public_config(current_endpoint=ep)

    def unsubscribe(self, endpoint: str) -> dict[str, Any]:
        ep = str(endpoint or "").strip()
        removed = False
        with self._lock:
            before = len(self._data["subscriptions"])
            self._data["subscriptions"] = [s for s in self._data["subscriptions"] if s.get("endpoint") != ep]
            removed = len(self._data["subscriptions"]) < before
            if removed:
                self._persist_locked()
            cfg = self.get_public_config()
            cfg["removed"] = removed
            return cfg

    def delete_subscription(self, sub_id: str, current_endpoint: str | None = None) -> dict[str, Any]:
        target_id = str(sub_id or "").strip()
        if not target_id:
            return {"removed": False, "config": self.get_public_config(current_endpoint)}
        removed = False
        with self._lock:
            before = len(self._data["subscriptions"])
            self._data["subscriptions"] = [
                s for s in self._data["subscriptions"]
                if _compute_sub_id(str(s.get("endpoint") or "")) != target_id
            ]
            removed = len(self._data["subscriptions"]) < before
            if removed:
                self._persist_locked()
            cfg = self.get_public_config(current_endpoint=current_endpoint)
            cfg["removed"] = removed
            return cfg

    def update_subscription_alias(
        self,
        sub_id: str,
        alias: str,
        current_endpoint: str | None = None,
    ) -> dict[str, Any] | None:
        target_id = str(sub_id or "").strip()
        clean_alias = str(alias or "").strip()[:40]
        with self._lock:
            matched = False
            for s in self._data["subscriptions"]:
                if _compute_sub_id(str(s.get("endpoint") or "")) == target_id:
                    s["alias"] = clean_alias
                    matched = True
                    break
            if not matched:
                return None
            self._persist_locked()
            return self.get_public_config(current_endpoint=current_endpoint)

    def send_test_to_subscription(
        self,
        sub_id: str,
        *,
        vehicle_state: str | None = None,
        battery_level: float | None = None,
    ) -> dict[str, Any] | None:
        target_id = str(sub_id or "").strip()
        with self._lock:
            matched_ep = next(
                (
                    str(s.get("endpoint") or "")
                    for s in self._data["subscriptions"]
                    if _compute_sub_id(str(s.get("endpoint") or "")) == target_id
                ),
                None,
            )
        if not matched_ep:
            return None
        now_str = _now_local_str(self._timezone, self._now_fn())
        state_text = _state_zh(vehicle_state)
        soc_text = f" · 电量 {_fmt_soc(battery_level)}" if battery_level is not None else ""
        return self._deliver_sync(
            rule_key="test_push",
            title="Tesla Pulse 单机测试推送",
            body=f"目标设备 #{target_id} · {state_text}{soc_text} · {now_str[11:]}",
            url="/?view=settings",
            tag=f"tesla-pulse-test-{target_id}",
            target_endpoints={matched_ep},
            bypass_rules=True,
        )

    def _append_history_locked(
        self,
        *,
        rule_key: str,
        title: str,
        body: str,
        status: str,
        detail: str = "",
        sent_count: int = 0,
        failed_count: int = 0,
    ) -> dict[str, Any]:
        item = {
            "id": uuid.uuid4().hex[:10],
            "ts": _now_local_str(self._timezone, self._now_fn()),
            "rule_key": rule_key,
            "rule_label": RULE_LABELS.get(rule_key, rule_key),
            "title": str(title or "")[:120],
            "body": str(body or "")[:240],
            "status": status,
            "status_label": STATUS_LABELS.get(status, status),
            "detail": str(detail or "")[:200],
            "sent_count": int(sent_count),
            "failed_count": int(failed_count),
        }
        hist = self._data.setdefault("history", [])
        hist.insert(0, item)
        if len(hist) > MAX_HISTORY_ITEMS:
            del hist[MAX_HISTORY_ITEMS:]
        self._persist_locked()
        return item

    # ------------------------------------------------------------------
    # Delivery engine
    # ------------------------------------------------------------------

    def _deliver_sync(
        self,
        *,
        rule_key: str,
        title: str,
        body: str,
        url: str = "/",
        tag: str | None = None,
        target_endpoints: set[str] | None = None,
        bypass_rules: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            subs = list(self._data["subscriptions"])
            if target_endpoints is not None:
                subs = [s for s in subs if s.get("endpoint") in target_endpoints]
            vapid = dict(self._data["vapid"])
            if not subs:
                item = self._append_history_locked(
                    rule_key=rule_key,
                    title=title,
                    body=body,
                    status="no_subscribers",
                    detail="当前无已绑定推送设备",
                )
                return {
                    "status": "no_subscribers",
                    "status_label": STATUS_LABELS["no_subscribers"],
                    "sent_count": 0,
                    "failed_count": 0,
                    "removed_count": 0,
                    "results": [],
                    "history_item": item,
                }

        payload = {
            "title": title,
            "body": body,
            "url": url or "/",
            "tag": tag or f"tesla-pulse-{rule_key}",
            "rule_key": rule_key,
            "ts": _now_local_str(self._timezone, self._now_fn()),
        }

        sent_count = 0
        failed_count = 0
        expired_endpoints: list[str] = []
        succeeded_endpoints: list[str] = []
        status_by_endpoint: dict[str, str] = {}
        results: list[dict[str, Any]] = []

        for sub in subs:
            ep = str(sub.get("endpoint") or "")
            sid = _compute_sub_id(ep)
            label = str(sub.get("alias") or sub.get("device_label") or "Web 设备")
            try:
                status_code = int(self._sender(sub, payload, vapid, self._timeout_sec) or 201)
                if 200 <= status_code < 300:
                    sent_count += 1
                    succeeded_endpoints.append(ep)
                    status_by_endpoint[ep] = "ok"
                    results.append({"sub_id": sid, "device_label": label, "status_code": status_code, "ok": True})
                elif status_code in (404, 410):
                    failed_count += 1
                    expired_endpoints.append(ep)
                    status_by_endpoint[ep] = f"HTTP {status_code}"
                    results.append({"sub_id": sid, "device_label": label, "status_code": status_code, "ok": False, "error": "订阅已失效并自动清理"})
                else:
                    failed_count += 1
                    status_by_endpoint[ep] = f"HTTP {status_code}"
                    results.append({"sub_id": sid, "device_label": label, "status_code": status_code, "ok": False, "error": f"HTTP {status_code}"})
            except WebPushException as exc:
                resp = getattr(exc, "response", None)
                code = int(getattr(resp, "status_code", 0) or 0)
                failed_count += 1
                if code in (404, 410):
                    expired_endpoints.append(ep)
                    status_by_endpoint[ep] = f"HTTP {code}"
                    results.append({"sub_id": sid, "device_label": label, "status_code": code, "ok": False, "error": "订阅已失效并自动清理"})
                else:
                    reason = _extract_apns_error_reason(resp, fallback=str(exc) if not code else "")
                    err_msg = f"HTTP {code} · {reason}" if (code and reason) else (f"HTTP {code}" if code else reason or "发送失败")
                    status_by_endpoint[ep] = f"HTTP {code}" if code else (reason[:24] or "error")
                    results.append({"sub_id": sid, "device_label": label, "status_code": code or None, "ok": False, "error": err_msg[:80]})
            except Exception as exc:
                failed_count += 1
                short_err = _extract_apns_error_reason(None, str(exc)) or "发送失败"
                status_by_endpoint[ep] = short_err[:24]
                results.append({"sub_id": sid, "device_label": label, "status_code": None, "ok": False, "error": short_err})

        now_str = _now_local_str(self._timezone, self._now_fn())
        with self._lock:
            if expired_endpoints:
                expired_set = set(expired_endpoints)
                self._data["subscriptions"] = [
                    s for s in self._data["subscriptions"] if s.get("endpoint") not in expired_set
                ]
            ok_set = set(succeeded_endpoints)
            for s in self._data["subscriptions"]:
                ep_s = str(s.get("endpoint") or "")
                if ep_s in status_by_endpoint:
                    s["last_push_at"] = now_str
                    s["last_status"] = status_by_endpoint[ep_s]
                if ep_s in ok_set:
                    s["last_success_at"] = now_str

            if sent_count > 0 and failed_count == 0:
                overall = "sent"
            elif sent_count > 0 and failed_count > 0:
                overall = "partial"
            else:
                overall = "failed"

            detail_parts = [f"成功 {sent_count} / 失败 {failed_count}"]
            if expired_endpoints:
                detail_parts.append(f"清理失效 {len(expired_endpoints)}")
            if overall == "failed" and results:
                first_err = results[0].get("error") or ""
                if first_err:
                    detail_parts.append(first_err)
            elif overall == "partial" and results:
                first_err = next((r.get("error") for r in results if not r.get("ok") and r.get("error")), "")
                if first_err:
                    detail_parts.append(first_err)

            item = self._append_history_locked(
                rule_key=rule_key,
                title=title,
                body=body,
                status=overall,
                detail=" · ".join(detail_parts),
                sent_count=sent_count,
                failed_count=failed_count,
            )

        return {
            "status": overall,
            "status_label": STATUS_LABELS.get(overall, overall),
            "sent_count": sent_count,
            "failed_count": failed_count,
            "removed_count": len(expired_endpoints),
            "results": results,
            "history_item": item,
        }

    def send_test(self, *, vehicle_state: str | None = None, battery_level: float | None = None) -> dict[str, Any]:
        now_str = _now_local_str(self._timezone, self._now_fn())
        state_text = _state_zh(vehicle_state)
        soc_text = f" · 电量 {_fmt_soc(battery_level)}" if battery_level is not None else ""
        return self._deliver_sync(
            rule_key="test_push",
            title="Tesla Pulse 推送测试",
            body=f"当前状态：{state_text}{soc_text} · {now_str[11:]}",
            url="/?view=settings",
            tag="tesla-pulse-test",
            bypass_rules=True,
        )

    def dispatch_event(
        self,
        *,
        rule_key: str,
        title: str,
        body: str,
        url: str = "/",
        tag: str | None = None,
        cooldown_key: str | None = None,
    ) -> str:
        """Apply rule toggle, cooldown, and DND checks, then queue async Web Push delivery."""
        if self._closed:
            return "closed"

        with self._lock:
            rules = dict(self._data["rules"])
            if not bool(rules.get(rule_key, False)):
                self._append_history_locked(
                    rule_key=rule_key,
                    title=title,
                    body=body,
                    status="disabled",
                    detail="该推送开关已关闭",
                )
                return "disabled"

            is_alert = rule_key in ALERT_RULE_KEYS
            in_dnd = is_in_dnd_window(
                self._now_fn(),
                dnd_enabled=bool(rules.get("dnd_enabled", True)),
                dnd_start=str(rules.get("dnd_start") or "23:00"),
                dnd_end=str(rules.get("dnd_end") or "07:00"),
                tz_name=self._timezone,
            )
            if in_dnd and not (is_alert and bool(rules.get("dnd_allow_alerts", True))):
                self._append_history_locked(
                    rule_key=rule_key,
                    title=title,
                    body=body,
                    status="dnd_skipped",
                    detail=f"处于夜间勿扰 {rules.get('dnd_start')}–{rules.get('dnd_end')}",
                )
                return "dnd_skipped"

            if cooldown_key and self._alert_cooldown_sec > 0:
                now_mono = self._mono_fn()
                last_mono = self._alert_last_sent.get(cooldown_key)
                if last_mono is not None and (now_mono - last_mono) < self._alert_cooldown_sec:
                    rem_min = max(1, int(round((self._alert_cooldown_sec - (now_mono - last_mono)) / 60.0)))
                    self._append_history_locked(
                        rule_key=rule_key,
                        title=title,
                        body=body,
                        status="cooldown",
                        detail=f"同类告警 30 分钟冷却中（剩约 {rem_min} 分钟）",
                    )
                    return "cooldown"
                self._alert_last_sent[cooldown_key] = now_mono

        if not self._async_dispatch:
            res = self._deliver_sync(rule_key=rule_key, title=title, body=body, url=url, tag=tag)
            return str(res.get("status") or "queued")

        self._start_worker()
        try:
            self._queue.put_nowait(
                {
                    "rule_key": rule_key,
                    "title": title,
                    "body": body,
                    "url": url,
                    "tag": tag,
                }
            )
            return "queued"
        except queue.Full:
            logger.warning("Web push queue full; dropping event %s", rule_key)
            return "dropped"

    # ------------------------------------------------------------------
    # Collector Read-Only Event Hooks (never raise into collector loop)
    # ------------------------------------------------------------------

    def on_wake_from_sleep(
        self,
        *,
        prev_state: str = "offline",
        battery_level: float | None = None,
        reason: str = "",
    ) -> str:
        try:
            with self._lock:
                rules = dict(self._data["rules"])
                enabled = bool(rules.get("wake_from_sleep", True))
                delay = int(rules.get("wake_delay_sec", 60))
                if delay not in ALLOWED_WAKE_DELAYS:
                    delay = 60
                if not enabled:
                    self._append_history_locked(
                        rule_key="wake_from_sleep",
                        title="车辆已唤醒上线",
                        body=f"从{_state_zh(prev_state)}切入在线待机（当前 {_fmt_soc(battery_level)}）",
                        status="disabled",
                        detail="该推送开关已关闭",
                    )
                    return "disabled"

                # Cancel any previous pending wake observation
                if self._wake_timer is not None:
                    self._wake_timer.cancel()
                    self._wake_timer = None
                self._wake_gen += 1
                gen = self._wake_gen
                self._wake_delay_used = delay

            title = "Tesla 唤醒上线提醒"
            prev_label = _state_zh(prev_state)
            soc_txt = f" · 电量 {_fmt_soc(battery_level)}" if battery_level is not None else ""

            if delay <= 0:
                return self.dispatch_event(
                    rule_key="wake_from_sleep",
                    title=title,
                    body=f"车辆从{prev_label}切入在线待机{soc_txt}",
                    url="/?view=footprint",
                    tag="tesla-pulse-wake",
                )

            def _fire() -> None:
                try:
                    with self._lock:
                        if self._closed or gen != self._wake_gen:
                            return
                        self._wake_timer = None
                    self.dispatch_event(
                        rule_key="wake_from_sleep",
                        title=title,
                        body=f"车辆从{prev_label}唤醒并持续在线待机 {delay} 秒{soc_txt}",
                        url="/?view=footprint",
                        tag="tesla-pulse-wake",
                    )
                except Exception as exc:
                    logger.debug("Wake timer callback error: %s", exc)

            timer = threading.Timer(float(delay), _fire)
            timer.daemon = True
            with self._lock:
                if self._closed or gen != self._wake_gen:
                    return "closed"
                self._wake_timer = timer
            timer.start()
            return "scheduled"
        except Exception as exc:
            logger.debug("on_wake_from_sleep error: %s", exc)
            return "error"

    def cancel_pending_wake(self, *, new_state: str = "", reason: str = "") -> bool:
        try:
            with self._lock:
                if self._wake_timer is None:
                    return False
                timer = self._wake_timer
                self._wake_timer = None
                self._wake_gen += 1
                delay_used = self._wake_delay_used
                timer.cancel()
                self._append_history_locked(
                    rule_key="wake_from_sleep",
                    title="车辆唤醒观察已取消",
                    body=f"在 {delay_used} 秒观察窗内转为{_state_zh(new_state)}",
                    status="delay_cancelled",
                    detail=f"防误报拦截（{new_state or reason or 'state changed'}）",
                )
                return True
        except Exception as exc:
            logger.debug("cancel_pending_wake error: %s", exc)
            return False

    def on_sleep_entered(
        self,
        *,
        state: str = "offline",
        battery_level: float | None = None,
        reason: str = "",
    ) -> str:
        try:
            soc_txt = f" · 电量 {_fmt_soc(battery_level)}" if battery_level is not None else ""
            return self.dispatch_event(
                rule_key="sleep_entered",
                title=f"车辆已进入{_state_zh(state)}",
                body=f"防唤醒监测正常运行{soc_txt}",
                url="/?view=footprint",
                tag="tesla-pulse-sleep",
            )
        except Exception as exc:
            logger.debug("on_sleep_entered error: %s", exc)
            return "error"

    def on_charge_started(
        self,
        *,
        battery_level: float | None = None,
        rated_range_km: float | None = None,
        fast_charger: bool = False,
        charger_power: float | None = None,
    ) -> str:
        try:
            mode = "快充" if fast_charger else "慢充"
            parts = [f"当前电量 {_fmt_soc(battery_level)}"]
            if rated_range_km is not None:
                parts.append(f"表显 {float(rated_range_km):.0f} km")
            if charger_power is not None and float(charger_power) > 0:
                parts.append(f"功率 {float(charger_power):.0f} kW")
            return self.dispatch_event(
                rule_key="charge_started",
                title=f"开始{mode}",
                body=" · ".join(parts),
                url="/?view=charging",
                tag="tesla-pulse-charge",
            )
        except Exception as exc:
            logger.debug("on_charge_started error: %s", exc)
            return "error"

    def on_charge_finished(
        self,
        *,
        battery_level: float | None = None,
        energy_added: float | None = None,
        cost: float | None = None,
        duration_min: int | None = None,
    ) -> str:
        try:
            soc = _fmt_soc(battery_level)
            is_full = battery_level is not None and float(battery_level) >= 98
            title = f"充电已完成（{soc}）" if is_full else f"充电结束（{soc}）"
            parts = [f"当前电量 {soc}"]
            if energy_added is not None:
                parts.append(f"充入 {float(energy_added):.2f} 度")
            if cost is not None:
                parts.append(f"估算 ¥{float(cost):.2f}")
            if duration_min is not None and int(duration_min) > 0:
                parts.append(f"用时 {int(duration_min)} 分钟")
            return self.dispatch_event(
                rule_key="charge_finished",
                title=title,
                body=" · ".join(parts),
                url="/?view=charging",
                tag="tesla-pulse-charge",
            )
        except Exception as exc:
            logger.debug("on_charge_finished error: %s", exc)
            return "error"

    def on_drive_finished(
        self,
        *,
        distance_km: float | None = None,
        duration_min: int | None = None,
        start_rated_km: float | None = None,
        end_rated_km: float | None = None,
        end_battery_level: float | None = None,
        efficiency_kwh_per_km: float = 0.153,
        audit_hint: str | None = None,
    ) -> str:
        try:
            dist = float(distance_km or 0.0)
            dur = int(duration_min or 0)
            parts = [f"里程 {dist:.1f} km"]
            if dur > 0:
                parts.append(f"{dur} 分钟")
            if start_rated_km is not None and end_rated_km is not None:
                used_km = float(start_rated_km) - float(end_rated_km)
                if used_km > 0.1:
                    energy_kwh = used_km * float(efficiency_kwh_per_km or 0.153)
                    ach_pct = (dist / used_km) * 100.0 if dist > 0 else 0.0
                    parts.append(f"耗电 {energy_kwh:.1f} 度")
                    if ach_pct > 0:
                        parts.append(f"达成率 {ach_pct:.0f}%")
            if end_battery_level is not None:
                parts.append(f"剩余 {_fmt_soc(end_battery_level)}")
            if audit_hint:
                parts.append(str(audit_hint))
            return self.dispatch_event(
                rule_key="drive_finished",
                title="行程结束简报",
                body=" · ".join(parts),
                url="/?view=drives",
                tag="tesla-pulse-drive",
            )
        except Exception as exc:
            logger.debug("on_drive_finished error: %s", exc)
            return "error"

    def on_collector_error(
        self,
        *,
        error_kind: str = "poll_error",
        summary: str = "",
        count: int | None = None,
    ) -> str:
        try:
            if error_kind == "auth_failed":
                title = "Tesla 授权已失效"
                body = summary or "Token 刷新失败，采集器已暂停，请前往设置页重新授权"
            else:
                cnt_txt = f"连续 {count} 次" if count else ""
                title = f"采集器{cnt_txt}异常告警"
                body = summary or "Tesla 接口持续异常，请检查日志与网络状态"
            return self.dispatch_event(
                rule_key="collector_error",
                title=title,
                body=body[:200],
                url="/?view=settings",
                tag=f"tesla-pulse-err-{error_kind}",
                cooldown_key=f"collector_error:{error_kind}",
            )
        except Exception as exc:
            logger.debug("on_collector_error error: %s", exc)
            return "error"

    def on_abnormal_wake(
        self,
        *,
        battery_level: float | None = None,
        block_reasons: list[str] | tuple[str, ...] | None = None,
        summary: str = "",
    ) -> str:
        try:
            parts = []
            if battery_level is not None:
                parts.append(f"当前电量 {_fmt_soc(battery_level)}")
            if block_reasons:
                parts.append("阻断项：" + ", ".join(str(x) for x in list(block_reasons)[:4]))
            body = " · ".join(parts) if parts else (summary or "休眠期检测到疑似外部程序唤醒")
            return self.dispatch_event(
                rule_key="abnormal_wake",
                title="疑似异常外部唤醒告警",
                body=body[:200],
                url="/?view=footprint",
                tag="tesla-pulse-abnormal-wake",
                cooldown_key="abnormal_wake",
            )
        except Exception as exc:
            logger.debug("on_abnormal_wake error: %s", exc)
            return "error"

    def on_abnormal_drain(
        self,
        *,
        drop_pct: float,
        start_soc: float | None = None,
        end_soc: float | None = None,
        duration_min: float | None = None,
    ) -> str:
        try:
            parts = [f"表显下降 {drop_pct:.0f}%"]
            if start_soc is not None and end_soc is not None:
                parts.append(f"SOC {_fmt_soc(start_soc)} → {_fmt_soc(end_soc)}")
            if duration_min is not None and duration_min > 0:
                if duration_min >= 60:
                    parts.append(f"时长 {duration_min / 60.0:.1f} 小时")
                else:
                    parts.append(f"时长 {duration_min:.0f} 分钟")
            return self.dispatch_event(
                rule_key="abnormal_drain",
                title="驻车异常掉电告警",
                body=" · ".join(parts) + "（非哨兵/非预热）",
                url="/?view=footprint",
                tag="tesla-pulse-abnormal-drain",
                cooldown_key="abnormal_drain",
            )
        except Exception as exc:
            logger.debug("on_abnormal_drain error: %s", exc)
            return "error"


_NOTIFIER_INSTANCE: WebPushNotifier | None = None


def init_notifier(config_path_or_db: str | Path | None = None, **kwargs: Any) -> WebPushNotifier:
    global _NOTIFIER_INSTANCE
    cfg_path = resolve_push_config_path(config_path_or_db) if "config_path" not in kwargs else kwargs.pop("config_path")
    _NOTIFIER_INSTANCE = WebPushNotifier(config_path=cfg_path, **kwargs)
    return _NOTIFIER_INSTANCE


def get_notifier() -> WebPushNotifier | None:
    return _NOTIFIER_INSTANCE


def reset_notifier() -> None:
    global _NOTIFIER_INSTANCE
    if _NOTIFIER_INSTANCE is not None:
        _NOTIFIER_INSTANCE.shutdown()
    _NOTIFIER_INSTANCE = None
