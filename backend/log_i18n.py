"""Pure-function Chinese localization for Tesla Pulse collector audit logs.

Translates historical and live collector log entries into concise, natural
Chinese for UI display while keeping raw database messages intact.
"""
from __future__ import annotations

import re
from typing import Any

LEVEL_LABELS: dict[str, str] = {
    "INFO": "信息",
    "WARN": "警告",
    "WARNING": "警告",
    "ERROR": "异常",
    "DEBUG": "调试",
}

STATE_LABELS: dict[str, str] = {
    "online": "在线",
    "driving": "行驶中",
    "charging": "充电中",
    "asleep": "休眠",
    "offline": "离线",
    "suspending": "待休眠",
    "updating": "升级中",
    "suspended": "已暂停",
    "paused": "已暂停",
    "idle": "空闲",
    "auth_failed": "认证失效",
    "unknown": "未知",
}

_REGION_LABELS: dict[str, str] = {
    "cn": "中国大陆",
    "na": "北美",
    "eu": "欧洲/亚太",
}

_REASON_MAP: dict[str, str] = {
    "idle": "车辆空闲",
    "charging active": "开始充电",
    "vehicle online in /api/1/vehicles": "轻检检测到车辆已上线",
    "startup light probe": "启动轻检",
    "vehicle list check": "列表轻检",
    "vehicle entered sleep during suspend": "待休眠窗口内已入睡",
    "suspend window expired, re-evaluating": "待休眠超时，重新评估",
    "software update installing": "检测到正在安装系统更新",
    "vehicle reported asleep/offline": "车辆上报已休眠或离线",
    "token invalid": "凭证已失效",
    "collector disabled": "已关闭采集",
    "test init": "测试初始化",
}

_RE_STATE_CHANGE = re.compile(
    r"^State changed:\s*([a-z_]+)\s*->\s*([a-z_]+)(?:\s*\((.*)\))?\s*$",
    re.IGNORECASE,
)
_RE_SHIFT_REASON = re.compile(r"^shift\s*=\s*([PRND])\s*$", re.IGNORECASE)
_RE_IDLE_THRESHOLD = re.compile(
    r"^idle\s+(\d+(?:\.\d+)?)s\s+reached\s+threshold\s+(\d+(?:\.\d+)?)m\s*$",
    re.IGNORECASE,
)
_RE_HTTP_408_PROBE = re.compile(
    r"^vehicle_data\s+HTTP\s+(\d{3})\s+confirmed\s+via\s+light\s+probe$",
    re.IGNORECASE,
)
_RE_API_REQ = re.compile(
    r"^(GET|POST)\s+(\S+)\s*->\s*HTTP\s+(\d{3})\s*\((\d+(?:\.\d+)?)\s*ms\)(?:\s*\[vehicle asleep/offline\])?\s*$",
    re.IGNORECASE,
)
_RE_STREAM_RECONNECT = re.compile(
    r"^Streaming disconnected\s*\(attempt\s+(\d+)/(\d+)\),\s*retrying in\s+(\d+(?:\.\d+)?)s(?::\s*(.*))?$",
    re.IGNORECASE,
)
_RE_STREAM_FALLBACK_CNT = re.compile(
    r"^Streaming failed\s+(\d+)\s+times consecutively,\s*degrading to REST polling(?::\s*(.*))?$",
    re.IGNORECASE,
)
_RE_STREAM_STOP_GATE = re.compile(
    r"^Stopping streaming due to auth/rate-limit gate(?::\s*(.*))?$",
    re.IGNORECASE,
)
_RE_ORPHAN_RECOVERY = re.compile(
    r"^Recovered orphan records on startup:\s*drives=(\d+),\s*charging_processes=(\d+)\s*$",
    re.IGNORECASE,
)
_RE_STAGE2 = re.compile(
    r"^Stage 2 activation updated settings\s*\(([^)]*)\)\s*$",
    re.IGNORECASE,
)
_RE_TOKEN_UPDATED = re.compile(
    r"^Updated Tesla refresh token and region=([a-z]+)",
    re.IGNORECASE,
)
_RE_TOKEN_VERIFIED = re.compile(
    r"^Verified and updated Tesla refresh token\s*\(region=([a-z]+),\s*HTTP\s+(\d{3}),\s*(\d+(?:\.\d+)?)ms\)\s*$",
    re.IGNORECASE,
)
_RE_TOKEN_NET_ERR = re.compile(
    r"^Token verification network error\s*\(region=([a-z]+)\):\s*(.*)$",
    re.IGNORECASE,
)
_RE_TOKEN_REJECTED = re.compile(
    r"^Candidate token rejected by OAuth\s*\(HTTP\s+(\d{3}),\s*(\d+(?:\.\d+)?)ms\):\s*(.*)$",
    re.IGNORECASE,
)
_RE_OAUTH_PERM = re.compile(
    r"^OAuth2 permanent failure\s*\(([^)]*)\);\s*collector halted until token is updated\s*$",
    re.IGNORECASE,
)
_RE_POLL_TESLA_API = re.compile(
    r"^Collector poll error:\s*Tesla API\s+(GET|POST)\s+(\S+)\s+failed:\s*HTTP\s+(\d{3})(?:\s*\((.*)\))?\s*$",
    re.IGNORECASE,
)
_RE_POLL_GENERIC = re.compile(r"^Collector poll error:\s*(.*)$", re.IGNORECASE)
_RE_POS_FLUSH = re.compile(r"^Position flush failed:\s*(.*)$", re.IGNORECASE)
_RE_RATE_LIMIT = re.compile(
    r"(?:rate[\s_-]?limit|HTTP\s+429).*?(?:retry(?:_after)?[^\d]*(\d+(?:\.\d+)?)\s*s?)?",
    re.IGNORECASE,
)
_RE_HAS_CJK = re.compile(r"[\u4e00-\u9fff]")


def translate_level(level: str | None) -> str:
    """Map raw log level to concise Chinese label."""
    key = str(level or "INFO").strip().upper()
    return LEVEL_LABELS.get(key, key or "信息")


def translate_state(state: str | None) -> str:
    """Map raw vehicle/collector state to concise Chinese label."""
    raw = str(state or "").strip().lower()
    if not raw:
        return "未知"
    return STATE_LABELS.get(raw, raw)


def format_elapsed(ms: int | float | None) -> str:
    """Format request duration cleanly for narrow mobile displays."""
    if ms is None:
        return ""
    val = float(ms)
    if val >= 1000.0:
        return f"{val / 1000.0:.1f} 秒"
    return f"{int(round(val))} ms"


def _translate_region(code: str) -> str:
    return _REGION_LABELS.get(str(code or "").strip().lower(), str(code or "").strip())


def _translate_error_detail(detail: str) -> str:
    text = str(detail or "").strip()
    low = text.lower()
    if not text:
        return "未知错误"
    if "temporary failure in name resolution" in low or "name or service not known" in low or "gaierror" in low:
        return "域名解析临时失败"
    if "timed out" in low or "timeout" in low:
        return "连接超时"
    if "connection reset" in low:
        return "连接被远端重置"
    if "connection refused" in low:
        return "连接被拒绝"
    if "network is unreachable" in low:
        return "网络不可达"
    if "remoteprotocolerror" in low or "disconnected" in low or "server disconnected" in low:
        return "远端提前断开连接"
    if "ssl" in low or "tls" in low:
        return "TLS/SSL 握手异常"
    return text


def _translate_reason(reason: str) -> str:
    r = str(reason or "").strip()
    if not r:
        return ""
    low = r.lower()
    if low in _REASON_MAP:
        return _REASON_MAP[low]
    m_shift = _RE_SHIFT_REASON.match(r)
    if m_shift:
        return f"挂入 {m_shift.group(1).upper()} 挡"
    m_idle = _RE_IDLE_THRESHOLD.match(r)
    if m_idle:
        return f"空闲 {m_idle.group(1)} 秒达到待休眠阈值 {m_idle.group(2)} 分钟"
    m_408 = _RE_HTTP_408_PROBE.match(r)
    if m_408:
        code = m_408.group(1)
        if code == "408":
            return "详情超时，轻检确认已休眠或离线"
        return f"详情返回 HTTP {code}，轻检确认已休眠或离线"
    if "vehicle online" in low:
        return "轻检检测到车辆已上线"
    if "sleep" in low:
        return "车辆已进入休眠"
    if _RE_HAS_CJK.search(r):
        return r
    return r


def _endpoint_label(path: str) -> str:
    p = str(path or "").strip().lower()
    if p.endswith("/vehicle_data"):
        return "车辆详情"
    if "/oauth2/" in p and p.endswith("/token"):
        return "授权凭证"
    if "/products" in p:
        return "轻检产品列表"
    if "/vehicles" in p:
        return "轻检"
    return "接口"


def _http_status_hint(code: int) -> str:
    if code == 408:
        return "车辆已休眠或离线"
    if code == 412:
        return "接口前置条件不满足"
    if code == 429:
        return "触发接口限流"
    if code == 401:
        return "凭证未授权或已过期"
    if code == 403:
        return "访问被拒绝"
    if code == 404:
        return "接口或车辆不存在"
    if code >= 500:
        return "Tesla 服务端异常"
    return "请求异常"


def _translate_api_request(
    method: str,
    path: str,
    status_code: int,
    elapsed_ms: float,
    state: str,
    meta: dict[str, Any] | None,
    event_type: str,
) -> str:
    dur = format_elapsed(elapsed_ms)
    low_path = path.lower()
    v_state = ""
    if isinstance(meta, dict) and meta.get("vehicle_state"):
        v_state = str(meta.get("vehicle_state") or "").strip().lower()
    if not v_state and state:
        v_state = str(state).strip().lower()

    if "/oauth2/" in low_path and low_path.endswith("/token"):
        if 200 <= status_code < 300:
            return f"刷新授权凭证成功（HTTP {status_code} · {dur}）"
        return f"刷新授权凭证异常（HTTP {status_code} · {dur}，{_http_status_hint(status_code)}）"

    if low_path.endswith("/vehicle_data"):
        if status_code == 408 or event_type == "vehicle_asleep_signal":
            return f"拉取车辆详情超时（HTTP {status_code} · {dur}，车辆已休眠或离线）"
        if 200 <= status_code < 300:
            if v_state in STATE_LABELS:
                return f"拉取车辆详情成功（HTTP {status_code} · {dur}，状态：{translate_state(v_state)}）"
            return f"拉取车辆详情成功（HTTP {status_code} · {dur}）"
        return f"拉取车辆详情异常（HTTP {status_code} · {dur}，{_http_status_hint(status_code)}）"

    # Lightweight probe endpoints (/api/1/vehicles, /api/1/vehicles/{id}, /api/1/products)
    if "/vehicles" in low_path or "/products" in low_path:
        if 200 <= status_code < 300:
            if v_state in STATE_LABELS:
                return f"轻检心跳正常（HTTP {status_code} · {dur}，状态：{translate_state(v_state)}）"
            return f"轻检心跳正常（HTTP {status_code} · {dur}）"
        if status_code == 429:
            return f"轻检触发限流（HTTP 429 · {dur}，已自动退避）"
        return f"轻检接口异常（HTTP {status_code} · {dur}，{_http_status_hint(status_code)}）"

    if 200 <= status_code < 300:
        return f"{method.upper()} 请求成功（HTTP {status_code} · {dur}）"
    return f"{method.upper()} 请求异常（HTTP {status_code} · {dur}，{_http_status_hint(status_code)}）"


def translate_log_message(
    message: str | None,
    event_type: str | None = "",
    state: str | None = "",
    meta: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Translate a single collector log message into Chinese.

    Returns ``(display_message, matched_translation)``.
    """
    raw = str(message or "").strip()
    ev = str(event_type or "").strip().lower()
    st = str(state or "").strip().lower()
    if not raw:
        return "（无日志内容）", True

    # 1. API request / asleep signal
    m_api = _RE_API_REQ.match(raw)
    if m_api:
        return (
            _translate_api_request(
                m_api.group(1),
                m_api.group(2),
                int(m_api.group(3)),
                float(m_api.group(4)),
                st,
                meta,
                ev,
            ),
            True,
        )

    # 2. State transition
    m_st = _RE_STATE_CHANGE.match(raw)
    if m_st:
        from_zh = translate_state(m_st.group(1))
        to_zh = translate_state(m_st.group(2))
        reason_zh = _translate_reason(m_st.group(3) or "")
        if reason_zh:
            return f"状态切换：{from_zh} → {to_zh}（{reason_zh}）", True
        return f"状态切换：{from_zh} → {to_zh}", True

    # 3. Lifecycle / config exact matches
    exact_map = {
        "Collector started (live polling enabled)": "采集器已启动（实时轮询已开启）",
        "Collector started in paused offline mode (enabled=False)": "采集器已启动（暂停离线模式）",
        "Collector stopped cleanly": "采集器已安全停止",
        "Tesla refresh token explicitly cleared by user": "已手动清除 Tesla 授权凭证",
        "Connected Tesla streaming WebSocket": "实时数据流已连接",
        "Rate limit gate active; exiting streaming loop to REST fallback": "触发限流保护，实时数据流已切换为低频轮询",
        "Ignored stale REST parked response older than latest streaming driving frame": "已忽略早于实时行驶帧的滞后驻车响应",
    }
    if raw in exact_map:
        return exact_map[raw], True

    # 4. Streaming WebSocket reconnect / fallback / auth gate
    m_sr = _RE_STREAM_RECONNECT.match(raw)
    if m_sr:
        attempt, total, sec = m_sr.group(1), m_sr.group(2), m_sr.group(3)
        return f"实时数据流断开（第 {attempt}/{total} 次重试，{sec} 秒后重连）", True

    m_sf = _RE_STREAM_FALLBACK_CNT.match(raw)
    if m_sf:
        return f"实时数据流连续失败 {m_sf.group(1)} 次，已降级为普通轮询", True

    m_sg = _RE_STREAM_STOP_GATE.match(raw)
    if m_sg:
        return "受认证或限流限制，已停止实时数据流", True

    # 5. Startup orphan recovery & Stage 2 activation
    m_or = _RE_ORPHAN_RECOVERY.match(raw)
    if m_or:
        return f"启动时自动修复未关闭记录：行程 {m_or.group(1)} 段、充电 {m_or.group(2)} 次", True

    m_s2 = _RE_STAGE2.match(raw)
    if m_s2:
        inner = m_s2.group(1)
        m_reg = re.search(r"region=([a-z]+)", inner, re.IGNORECASE)
        parts: list[str] = []
        if m_reg:
            parts.append(f"区域：{_translate_region(m_reg.group(1))}")
        if "has_token=True" in inner:
            parts.append("凭证已就绪")
        if "collector_enabled=True" in inner:
            parts.append("自动采集已开启")
        elif "collector_enabled=False" in inner:
            parts.append("自动采集已暂停")
        suffix = f"（{'，'.join(parts)}）" if parts else ""
        return f"已完成采集器激活配置{suffix}", True

    # 6. Token update / verify / OAuth permanent failure
    m_tu = _RE_TOKEN_UPDATED.match(raw)
    if m_tu:
        return f"已更新授权凭证与服务区域（区域：{_translate_region(m_tu.group(1))}）", True

    m_tv = _RE_TOKEN_VERIFIED.match(raw)
    if m_tv:
        dur = format_elapsed(float(m_tv.group(3)))
        return f"已验真并更新授权凭证（区域：{_translate_region(m_tv.group(1))} · HTTP {m_tv.group(2)} · {dur}）", True

    m_tn = _RE_TOKEN_NET_ERR.match(raw)
    if m_tn:
        return f"凭证验真网络异常（区域：{_translate_region(m_tn.group(1))}）：{_translate_error_detail(m_tn.group(2))}", True

    m_tr = _RE_TOKEN_REJECTED.match(raw)
    if m_tr:
        dur = format_elapsed(float(m_tr.group(2)))
        return f"新凭证未通过授权校验（HTTP {m_tr.group(1)} · {dur}，{_http_status_hint(int(m_tr.group(1)))}）", True

    m_op = _RE_OAUTH_PERM.match(raw)
    if m_op:
        return f"授权凭证永久失效（{m_op.group(1)}），已暂停采集等待重新授权", True

    # 7. Poll errors (Tesla API HTTP / DNS / network)
    m_pa = _RE_POLL_TESLA_API.match(raw)
    if m_pa:
        ep_label = _endpoint_label(m_pa.group(2))
        code = int(m_pa.group(3))
        if ep_label == "车辆详情":
            return f"采集轮询异常：拉取车辆详情失败（HTTP {code}，{_http_status_hint(code)}）", True
        if ep_label == "轻检":
            return f"采集轮询异常：轻检请求失败（HTTP {code}，{_http_status_hint(code)}）", True
        return f"采集轮询异常：{ep_label}失败（HTTP {code}，{_http_status_hint(code)}）", True

    m_pg = _RE_POLL_GENERIC.match(raw)
    if m_pg:
        return f"采集轮询异常：{_translate_error_detail(m_pg.group(1))}", True

    # 8. Position flush error & rate limiting
    m_pf = _RE_POS_FLUSH.match(raw)
    if m_pf:
        return f"轨迹批量落盘失败：{_translate_error_detail(m_pf.group(1))}", True

    if ev == "rate_limited" or _RE_RATE_LIMIT.search(raw):
        m_rl = _RE_RATE_LIMIT.search(raw)
        sec = m_rl.group(1) if m_rl else None
        if sec:
            return f"触发接口限流（HTTP 429），已暂停 {sec} 秒后重试", True
        return "触发接口限流（HTTP 429），已自动暂停重试", True

    # 9. Already-Chinese messages written directly by newer collector features
    if _RE_HAS_CJK.search(raw):
        cleaned = raw
        if "Temporary failure in name resolution" in cleaned:
            cleaned = cleaned.replace("[Errno -3] Temporary failure in name resolution", "域名解析临时失败")
            cleaned = cleaned.replace("Temporary failure in name resolution", "域名解析临时失败")
        return cleaned, True

    # 10. Rare unmatched fallback — keep raw text visible with Chinese prefix
    return f"系统日志（原文）：{raw}", False


def translate_log_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Attach Chinese display fields to a collector log dict without altering raw fields."""
    raw_msg = str(entry.get("message") or "")
    raw_lvl = str(entry.get("level") or "INFO")
    raw_st = str(entry.get("state") or "")
    disp_msg, matched = translate_log_message(
        raw_msg,
        event_type=str(entry.get("event_type") or ""),
        state=raw_st,
        meta=entry.get("meta") if isinstance(entry.get("meta"), dict) else None,
    )
    out = dict(entry)
    out["raw_message"] = raw_msg
    out["display_message"] = disp_msg
    out["display_level"] = translate_level(raw_lvl)
    out["display_state"] = translate_state(raw_st)
    out["translated"] = matched
    return out
