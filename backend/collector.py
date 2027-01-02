from __future__ import annotations

import asyncio
import email.utils
import hashlib
import json
import logging
import math
import socket
import sqlite3
import time
import zlib
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from backend.config import AppConfig
from backend.database import (
    DB_THREAD_LOCK,
    DB_WRITE_LOCK,
    get_conn,
    get_setting,
    init_db,
    log_collector_event,
    prune_audit_tables,
    redact_telemetry_payload,
    set_setting,
)
from backend.geo import calc_tou_cost, match_geofence, reverse_geocode
from backend.log_i18n import translate_log_entry
from backend.notifier import get_notifier

try:
    import httpx
except ImportError:  # pragma: no cover - optional in minimal local Python envs
    httpx = None  # type: ignore[assignment]

try:
    import websockets
except ImportError:  # pragma: no cover - optional in minimal local Python envs
    websockets = None  # type: ignore[assignment]

logger = logging.getLogger("tesla_pulse.collector")

# Driving-state disconnect grace (tunnel / weak signal). Only applies while a drive is active.
DRIVING_DISCONNECT_GRACE_SEC = 180.0
DRIVING_GRACE_ONLINE_RETRY_SEC = 7.0   # light probe says "online": retry vehicle_data quickly
DRIVING_GRACE_OFFLINE_PROBE_SEC = 12.0  # light probe says "offline": light probes only

_NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    asyncio.TimeoutError,
    ConnectionError,
    TimeoutError,
    socket.gaierror,
)
if httpx is not None:  # pragma: no branch
    _NETWORK_ERRORS = _NETWORK_ERRORS + (httpx.TransportError,)

_TRANSIENT_NET_ERROR_ESCALATION_THRESHOLD = 3
_TRANSIENT_NET_KEYWORDS: tuple[str, ...] = (
    "temporary failure in name resolution",
    "name or service not known",
    "nodename nor servname",
    "getaddrinfo failed",
    "errno -3",
    "errno -2",
    "timed out",
    "connection reset",
    "connection refused",
    "network is unreachable",
    "remote protocol error",
    "server disconnected",
)


def _is_transient_network_error(exc: BaseException) -> bool:
    """Return True for transient DNS / socket / transport jitter errors."""
    if isinstance(exc, _NETWORK_ERRORS):
        return True
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    if cause is not None and isinstance(cause, _NETWORK_ERRORS):
        return True
    msg = str(exc or "").lower()
    return any(kw in msg for kw in _TRANSIENT_NET_KEYWORDS)

_SCHEME_HTTPS = "https"
_SCHEME_WSS = "wss"

REGION_ENDPOINTS: dict[str, dict[str, str]] = {
    "cn": {
        "token_url": f"{_SCHEME_HTTPS}://auth.tesla.cn/oauth2/v3/token",
        "api_base": f"{_SCHEME_HTTPS}://owner-api.vn.cloud.tesla.cn",
        "streaming_url": f"{_SCHEME_WSS}://streaming.vn.cloud.tesla.cn/streaming/",
    },
    "global": {
        "token_url": f"{_SCHEME_HTTPS}://auth.tesla.com/oauth2/v3/token",
        "api_base": f"{_SCHEME_HTTPS}://owner-api.teslamotors.com",
        "streaming_url": f"{_SCHEME_WSS}://streaming.vn.teslamotors.com/streaming/",
    },
}

_MILES_TO_KM = 1.609344
_STREAM_FIELDS = (
    "speed,odometer,soc,elevation,est_heading,est_lat,est_lng,power,"
    "shift_state,range,est_range,heading"
)
_VALID_SHIFT_STATES = frozenset({"", "D", "R", "N", "P"})
_PERMANENT_AUTH_ERRORS = ("invalid_grant", "login_required")

_POSITION_COLUMNS = (
    "date",
    "latitude",
    "longitude",
    "speed",
    "power",
    "odometer",
    "ideal_battery_range_km",
    "battery_level",
    "outside_temp",
    "elevation",
    "fan_status",
    "driver_temp_setting",
    "passenger_temp_setting",
    "is_climate_on",
    "is_rear_defroster_on",
    "is_front_defroster_on",
    "car_id",
    "drive_id",
    "inside_temp",
    "battery_heater",
    "battery_heater_on",
    "battery_heater_no_power",
    "est_battery_range_km",
    "rated_battery_range_km",
    "usable_battery_level",
    "tpms_pressure_fl",
    "tpms_pressure_fr",
    "tpms_pressure_rl",
    "tpms_pressure_rr",
    "climate_keeper_mode",
    "is_preconditioning",
    "defrost_mode",
    "cabin_overheat_protection",
    "seat_heater_left",
    "seat_heater_right",
    "seat_heater_rear_left",
    "seat_heater_rear_center",
    "seat_heater_rear_right",
    "steering_wheel_heater",
    "auto_seat_climate_left",
    "auto_seat_climate_right",
    "sentry_mode",
    "locked",
    "is_user_present",
    "valet_mode",
    "dashcam_state",
    "feature_keep_accessory_power",
    "fd_window",
    "fp_window",
    "rd_window",
    "rp_window",
    "df",
    "pf",
    "dr",
    "pr",
    "ft",
    "rt",
    "charge_limit_soc",
    "time_to_full_charge",
    "charger_phases",
    "preconditioning_enabled",
    "scheduled_charging_mode",
    "off_peak_charging_enabled",
    "active_route_destination",
    "active_route_energy_at_arrival",
    "active_route_miles_to_arrival",
)

# Volatile/high-frequency keys excluded ONLY from diff fingerprinting (still preserved 100% in payload_zlib)
_VOLATILE_DIFF_KEYS: frozenset[str] = frozenset(
    {
        "timestamp",
        "gps_as_of",
        "latitude",
        "longitude",
        "native_latitude",
        "native_longitude",
        "heading",
        "speed",
        "power",
        "odometer",
    }
)


def _flatten_semantic_map(obj: Any, prefix: str = "") -> dict[str, str]:
    """Flatten a redacted payload into dotted key -> canonical JSON string, skipping volatile keys."""
    out: dict[str, str] = {}
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k)
            if key_str.lower() in _VOLATILE_DIFF_KEYS:
                continue
            full_key = f"{prefix}.{key_str}" if prefix else key_str
            if isinstance(v, Mapping):
                if v:
                    out.update(_flatten_semantic_map(v, full_key))
                else:
                    out[full_key] = "{}"
            else:
                out[full_key] = json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return out


def _compute_changed_keys(
    prev_flat: Mapping[str, str] | None, curr_flat: Mapping[str, str]
) -> list[str]:
    if prev_flat is None:
        return []
    changed: list[str] = []
    for k in set(prev_flat.keys()) | set(curr_flat.keys()):
        if prev_flat.get(k) != curr_flat.get(k):
            changed.append(k)
    changed.sort()
    return changed


def _to_clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None

_COLLECTOR_INSTANCE: TeslaCollector | None = None


def repair_states_table(conn: sqlite3.Connection, car_id: int | None = None) -> int:
    """Idempotently repair overlapping or duplicate unclosed rows in `states`.

    Never deletes valid historical states and never touches any other table.
    For each car ordered by (start_date ASC, id ASC):
      1) Any row except the very latest with `end_date IS NULL` gets `end_date = next.start_date`.
      2) Any row with `end_date > next.start_date` is truncated to `next.start_date`.
      3) Any zero-length/inverted duplicate row (`end_date <= start_date`) is safely removed
         when it is not the sole latest open row.
    """
    fixed = 0
    with DB_THREAD_LOCK:
        if car_id is not None:
            car_ids = [int(car_id)]
        else:
            car_ids = [
                int(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT car_id FROM states WHERE car_id IS NOT NULL ORDER BY car_id ASC"
                ).fetchall()
            ]

        for cid in car_ids:
            rows = conn.execute(
                """
                SELECT id, state, start_date, end_date
                FROM states
                WHERE car_id = ?
                ORDER BY start_date ASC, id ASC
                """,
                (cid,),
            ).fetchall()
            if not rows:
                continue

            n = len(rows)
            for idx, r in enumerate(rows):
                rid = int(r["id"])
                s_date = str(r["start_date"] or "").strip()
                e_date = str(r["end_date"]).strip() if r["end_date"] is not None else None
                is_last = idx == n - 1

                if is_last:
                    # Only the latest row is allowed to remain open (end_date IS NULL)
                    continue

                next_s = str(rows[idx + 1]["start_date"] or "").strip()
                if not s_date or not next_s:
                    continue

                target_end = e_date
                if target_end is None or target_end > next_s:
                    target_end = next_s

                # Remove degenerate 0-second / inverted duplicate artifacts produced by restarts
                if target_end <= s_date:
                    conn.execute("DELETE FROM states WHERE id = ?", (rid,))
                    fixed += 1
                    continue

                if target_end != e_date:
                    conn.execute(
                        "UPDATE states SET end_date = ? WHERE id = ?",
                        (target_end, rid),
                    )
                    fixed += 1

        if fixed > 0:
            conn.commit()
    return fixed


class RateLimitError(RuntimeError):
    """Raised when Tesla API returns HTTP 429 or while the Retry-After gate is active."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = float(retry_after)


class TokenInvalidError(RuntimeError):
    """Raised when OAuth2 token refresh fails permanently (invalid_grant / login_required)."""

    def __init__(self, message: str, error_code: str = "invalid_grant") -> None:
        super().__init__(message)
        self.error_code = error_code


class VehicleUnavailableError(RuntimeError):
    """Raised when Tesla returns HTTP 408 on vehicle_data (car asleep/offline, not a fatal error)."""

    def __init__(self, message: str, status_code: int = 408) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


class ApiHttpError(RuntimeError):
    """Raised for non-408/429 Tesla API HTTP errors with status_code and sanitized summary."""

    def __init__(self, message: str, status_code: int, error_summary: str = "") -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_summary = error_summary


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_utc_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = str(ts).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _utc_minute_bucket(dt: datetime | None = None) -> str:
    ref = dt if dt is not None else datetime.now(timezone.utc)
    return ref.strftime("%Y-%m-%dT%H:%M:00Z")


def _parse_iso_dt(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        cleaned = str(iso_str).strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _utc_day_from_iso(iso_str: str | None, tz_offset_hours: int = 8) -> str:
    dt = _parse_iso_dt(iso_str) or datetime.now(timezone.utc)
    return (dt + timedelta(hours=tz_offset_hours)).strftime("%Y-%m-%d")


def _miles_to_km(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        if not math.isfinite(f):
            return None
        return round(f * _MILES_TO_KM, 4)
    except (TypeError, ValueError):
        return None


def _mph_to_kph(val: Any) -> int | None:
    if val is None:
        return None
    try:
        f = float(val)
        if not math.isfinite(f):
            return None
        return int(round(f * _MILES_TO_KM))
    except (TypeError, ValueError):
        return None


def _to_int_bool(val: Any) -> int | None:
    if val is None:
        return None
    return 1 if bool(val) else 0


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        f = float(val)
        return int(round(f)) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _duration_minutes(start_iso: str | None, end_iso: str | None) -> int:
    s = _parse_iso_dt(start_iso)
    e = _parse_iso_dt(end_iso)
    if s is None or e is None:
        return 0
    return max(0, int(round((e - s).total_seconds() / 60.0)))


def _normalize_ts_ms(val: Any) -> int:
    """Normalize a Tesla epoch timestamp (seconds or milliseconds) to integer ms; 0 if invalid."""
    if val is None or val == "":
        return 0
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(f) or f <= 0:
        return 0
    if f < 10_000_000_000:  # seconds -> ms
        f *= 1000.0
    if f < 1_000_000_000_000 or f > 4_102_444_800_000:  # ~2001..2100
        return 0
    return int(round(f))


def parse_retry_after(
    header_value: str | None,
    *,
    default_sec: float = 60.0,
    min_sec: float = 5.0,
    max_sec: float = 3600.0,
    now_utc: datetime | None = None,
) -> float:
    """Parse HTTP Retry-After header (integer/float seconds or HTTP-date) with safe clamping."""
    if not header_value:
        return default_sec
    raw = str(header_value).strip()
    if not raw:
        return default_sec
    try:
        sec = float(raw)
        if math.isfinite(sec):
            return max(min_sec, min(max_sec, sec))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now_utc or datetime.now(timezone.utc)
        delta = (dt - ref).total_seconds()
        return max(min_sec, min(max_sec, delta))
    except Exception:
        return default_sec


def _get_header_ci(resp: Any, name: str) -> str | None:
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    target = name.lower()
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v)
    return None


def _detect_permanent_auth_error(resp: Any) -> str | None:
    """Inspect OAuth response body/text for permanent invalidation codes (invalid_grant / login_required)."""
    candidates: list[str] = []
    try:
        payload = resp.json()
        if isinstance(payload, Mapping):
            for k in ("error", "error_description", "message"):
                v = payload.get(k)
                if v:
                    candidates.append(str(v))
    except Exception:
        pass
    raw_text = getattr(resp, "text", None)
    if raw_text:
        candidates.append(str(raw_text))
    combined = " ".join(candidates).lower()
    for code in _PERMANENT_AUTH_ERRORS:
        if code in combined:
            return code
    return None


def _sample_ac_power_kw(sample: Mapping[str, Any]) -> float | None:
    """Compute AC input power (kW) for a single charge sample, handling Tesla's phases=2 quirk."""
    voltage = _to_float(sample.get("charger_voltage")) or 0.0
    current = _to_float(sample.get("charger_actual_current")) or 0.0
    power_kw = _to_float(sample.get("charger_power")) or 0.0
    phases_raw = _to_int(sample.get("charger_phases"))

    if voltage > 0.0 and current > 0.0:
        p_single = (voltage * current) / 1000.0
        p_three = (voltage * current * 3.0) / 1000.0
        if phases_raw == 3:
            return p_three
        if phases_raw == 2:
            # Tesla API commonly reports charger_phases=2 for 3-phase AC in CN/EU,
            # while split-phase 240V has charger_power close to V*I (1x).
            if power_kw > 0.0:
                if abs(p_three - power_kw) <= abs(p_single - power_kw):
                    return p_three
                return p_single
            return p_three
        return p_single
    if power_kw > 0.0:
        return power_kw
    return None


def _is_dc_charge_sample(sample: Mapping[str, Any], session_fast: bool = False) -> bool:
    if bool(sample.get("fast_charger_present")) or session_fast:
        return True
    phases = _to_int(sample.get("charger_phases"))
    power_kw = _to_float(sample.get("charger_power")) or 0.0
    if (phases is None or phases == 0) and power_kw >= 25.0:
        return True
    return False


def calculate_charge_energy_used(
    samples: Sequence[Mapping[str, Any]],
    energy_added: float,
    *,
    is_fast_charger: bool = False,
) -> float:
    """Integrate actual input energy (kWh) across charge samples (TeslaMate 4.1+/4.6+ methodology).

    - AC charging: computes per-sample single/three-phase power from voltage, current, and
      charger_phases (handling Tesla's phases=2 three-phase convention), then integrates over
      sample intervals so real AC conversion losses (~8-15%) are preserved.
    - DC fast charging: AC voltage/current fields are ignored; integrates charger_power (kW)
      with fallback to max(integrated, energy_added).
    """
    added = max(0.0, float(energy_added or 0.0))
    if not samples or len(samples) < 2:
        return round(added, 4)

    timed_samples: list[tuple[datetime, Mapping[str, Any]]] = []
    for s in samples:
        dt = _parse_iso_dt(s.get("date"))
        if dt is not None:
            timed_samples.append((dt, s))
    if len(timed_samples) < 2:
        return round(added, 4)

    timed_samples.sort(key=lambda item: item[0])

    total_kwh = 0.0
    dc_count = 0
    valid_intervals = 0

    for idx in range(1, len(timed_samples)):
        prev_dt, prev_s = timed_samples[idx - 1]
        curr_dt, curr_s = timed_samples[idx]
        dt_hours = (curr_dt - prev_dt).total_seconds() / 3600.0
        if dt_hours <= 0.0 or dt_hours > 4.0:
            continue

        is_dc = _is_dc_charge_sample(curr_s, session_fast=is_fast_charger) or _is_dc_charge_sample(
            prev_s, session_fast=is_fast_charger
        )
        if is_dc:
            dc_count += 1
            p_prev = _to_float(prev_s.get("charger_power"))
            p_curr = _to_float(curr_s.get("charger_power"))
            if p_prev is not None and p_curr is not None and (p_prev > 0.0 or p_curr > 0.0):
                p_avg = (max(0.0, p_prev) + max(0.0, p_curr)) / 2.0
            elif p_curr is not None and p_curr > 0.0:
                p_avg = p_curr
            elif p_prev is not None and p_prev > 0.0:
                p_avg = p_prev
            else:
                continue
        else:
            p_prev = _sample_ac_power_kw(prev_s)
            p_curr = _sample_ac_power_kw(curr_s)
            if p_prev is not None and p_curr is not None:
                p_avg = (p_prev + p_curr) / 2.0
            elif p_curr is not None:
                p_avg = p_curr
            elif p_prev is not None:
                p_avg = p_prev
            else:
                continue

        total_kwh += p_avg * dt_hours
        valid_intervals += 1

    if valid_intervals == 0 or total_kwh <= 0.0:
        return round(added, 4)

    # Guard against under-estimation when telemetry had missing intervals or DC reporting lag
    if is_fast_charger or dc_count > 0:
        return round(max(total_kwh, added), 4)
    return round(max(total_kwh, added), 4)


class TeslaCollector:
    """Async self-hosted Tesla telemetry collector with anti-wake sleep state machine.

    Stage 1 defaults strictly to disabled (`enabled=False`) so no external network
    requests are ever issued unless explicitly enabled with a valid refresh token.
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        flush_interval: float = 5.0,
        asleep_poll_interval: float = 60.0,
        online_poll_interval: float = 15.0,
        driving_poll_interval: float = 5.0,
        charging_poll_interval: float = 15.0,
        driving_disconnect_grace: float = DRIVING_DISCONNECT_GRACE_SEC,
        driving_grace_online_retry: float = DRIVING_GRACE_ONLINE_RETRY_SEC,
        driving_grace_offline_probe: float = DRIVING_GRACE_OFFLINE_PROBE_SEC,
        max_buffer_size: int = 5000,
        stream_backoff_base: float = 2.0,
        stream_backoff_max: float = 60.0,
        stream_max_failures: int = 5,
        stream_recv_timeout: float = 30.0,
        http_client: Any | None = None,
        endpoints: Mapping[str, Mapping[str, str]] | None = None,
        notifier: Any | None = None,
    ) -> None:
        self.config = config
        self.flush_interval = max(0.05, float(flush_interval))
        self.asleep_poll_interval = max(0.05, float(asleep_poll_interval))
        self.online_poll_interval = max(0.05, float(online_poll_interval))
        self.driving_poll_interval = max(0.05, float(driving_poll_interval))
        self.charging_poll_interval = max(0.05, float(charging_poll_interval))
        self.driving_disconnect_grace = max(0.0, float(driving_disconnect_grace))
        self.driving_grace_online_retry = max(0.05, float(driving_grace_online_retry))
        self.driving_grace_offline_probe = max(0.05, float(driving_grace_offline_probe))
        # Driving disconnect grace tracking (monotonic seconds); None = not in grace
        self._driving_disconnect_since: float | None = None
        self._driving_grace_mode: str = "online"
        self.max_buffer_size = max(10, int(max_buffer_size))
        self.stream_backoff_base = max(0.01, float(stream_backoff_base))
        self.stream_backoff_max = max(self.stream_backoff_base, float(stream_backoff_max))
        self.stream_max_failures = max(1, int(stream_max_failures))
        self.stream_recv_timeout = max(0.05, float(stream_recv_timeout))
        self._endpoints: dict[str, dict[str, str]] = {
            k: dict(v) for k, v in (endpoints or REGION_ENDPOINTS).items()
        }

        self._conn: sqlite3.Connection = init_db(config.db_path)
        self._http_client: Any | None = http_client
        self._owns_http_client: bool = http_client is None

        # Runtime state
        self._running: bool = False
        self._enabled: bool = False
        self._state: str = "paused"
        self._region: str = "cn"
        self._car_id: int = 1
        self._vehicle_id: int | None = None
        self._vehicle_vid: int | None = None
        self._vehicle_vin: str = ""
        self._vehicle_summary: dict[str, Any] = {}

        # Secrets kept in memory only for auth headers; NEVER logged
        self._refresh_token: str = ""
        self._access_token: str = ""
        self._token_expires_at: float = 0.0

        # Rate-limit gate & permanent auth failure tracking (P0-2)
        self._rate_limit_until: float = 0.0
        self._auth_failed: bool = False
        self._auth_error: str | None = None

        # Streaming diagnostics & REST/stream race guard (P0-3 / P0-5)
        self._stream_dropped_frames: int = 0
        self._last_stream_ts_ms: int = 0
        self._last_drive_state_ts_ms: int = 0

        # Anti-wake sleep tracking
        self._idle_started_at: float | None = None
        self._idle_seconds: float = 0.0
        self._suspend_started_at: float | None = None
        self._last_poll_at: str | None = None
        self._last_error: str | None = None
        self._requests_count: int = 0

        # Active sessions
        self._active_drive: dict[str, Any] | None = None
        self._active_charge: dict[str, Any] | None = None
        self._active_update: dict[str, Any] | None = None
        self._open_state_id: int | None = None

        # In-memory position buffer (flushed every 5s in batches)
        self._position_buffer: deque[dict[str, Any]] = deque(maxlen=self.max_buffer_size)

        # In-memory raw telemetry archive buffer & semantic diff fingerprint (V2)
        self._raw_archive_buffer: deque[dict[str, Any]] = deque(maxlen=200)
        self._last_archive_semantic: dict[str, str] | None = None
        self._last_archive_mono: float = 0.0
        self._archive_periodic_interval: float = 1800.0

        # In-memory audit buffers (flushed together in the 5s batch transaction)
        self._access_stats_buffer: dict[tuple[str, str], int] = {}
        self._access_stats_notes: dict[tuple[str, str], str] = {}
        self._wake_events_buffer: list[dict[str, Any]] = []
        self._last_audit_prune_mono: float = 0.0
        self._audit_prune_interval: float = 6 * 3600.0

        # Sleep/wake audit tracking
        self._pending_external_wake: dict[str, Any] | None = None
        self._active_external_wake: dict[str, Any] | None = None
        self._sleep_wait_started_mono: float | None = None
        self._sleep_wait_started_iso: str | None = None
        self._last_block_reasons: tuple[str, ...] = ()
        self._last_block_recorded_mono: float = 0.0
        self._last_battery_level: float | None = None
        self._last_usable_battery_level: float | None = None
        self._needs_startup_probe: bool = False
        self._last_log_prune_mono: float = 0.0
        self._notifier: Any | None = notifier
        self._consecutive_poll_errors: int = 0
        self._parked_snapshot: dict[str, Any] | None = None

        # Background tasks
        self._poll_task: asyncio.Task[Any] | None = None
        self._flush_task: asyncio.Task[Any] | None = None
        self._stream_task: asyncio.Task[Any] | None = None
        self._wakeup_event: asyncio.Event = asyncio.Event()

        self._load_persisted_state()

    def _sanitize_text(self, text: str) -> str:
        """Scrub tokens and VIN before writing any log message."""
        out = str(text or "")
        for secret in (self._access_token, self._refresh_token, self._vehicle_vin):
            if secret and len(secret) >= 6:
                out = out.replace(secret, "[REDACTED]")
        return out

    def _rate_limit_remaining(self) -> float:
        return max(0.0, self._rate_limit_until - time.monotonic())

    def _activate_rate_limit(self, resp: Any, path: str) -> None:
        retry_hdr = _get_header_ci(resp, "Retry-After")
        retry_sec = parse_retry_after(retry_hdr)
        self._rate_limit_until = max(self._rate_limit_until, time.monotonic() + retry_sec)
        msg = f"HTTP 429 rate limited on {path}; pausing requests for {int(round(retry_sec))}s"
        self._last_error = msg
        self._log_event(
            "WARNING",
            "rate_limited",
            msg,
            meta={"path": path, "retry_after_sec": round(retry_sec, 1)},
        )
        raise RateLimitError(msg, retry_after=retry_sec)

    def _load_persisted_state(self) -> None:
        region = str(
            get_setting(self._conn, "collector_region", "cn", db_path=self.config.db_path) or "cn"
        ).strip().lower()
        self._region = region if region in self._endpoints else "cn"

        stored_enabled = bool(
            get_setting(
                self._conn,
                "collector_enabled",
                self.config.collector_default_enabled,
                db_path=self.config.db_path,
            )
        )
        try:
            self._refresh_token = str(
                get_setting(self._conn, "tesla_refresh_token", "", db_path=self.config.db_path) or ""
            ).strip()
        except Exception:
            self._refresh_token = ""
        try:
            self._access_token = str(
                get_setting(self._conn, "tesla_access_token", "", db_path=self.config.db_path) or ""
            ).strip()
        except Exception:
            self._access_token = ""
        exp = get_setting(self._conn, "tesla_token_expires_at", 0, db_path=self.config.db_path)
        try:
            self._token_expires_at = float(exp or 0.0)
        except (TypeError, ValueError):
            self._token_expires_at = 0.0

        # Stage 1 strict guard: only enabled if explicitly True AND valid refresh token exists
        self._enabled = bool(stored_enabled and self._refresh_token)
        self._needs_startup_probe = bool(self._enabled)
        # Do NOT assume 'online' on startup before lightweight /api/1/vehicles probe confirms state
        self._state = "paused" if not self._enabled else "offline"

        car_row = self._conn.execute(
            "SELECT id, eid, vid, name, model, vin FROM cars ORDER BY display_priority ASC, id ASC LIMIT 1"
        ).fetchone()
        if car_row:
            self._car_id = int(car_row["id"])
            if car_row["eid"] is not None:
                self._vehicle_id = int(car_row["eid"])
            if car_row["vid"] is not None:
                self._vehicle_vid = int(car_row["vid"])
            if car_row["vin"]:
                self._vehicle_vin = str(car_row["vin"])
            self._vehicle_summary = {
                "car_id": self._car_id,
                "name": car_row["name"] or "Tesla",
                "model": car_row["model"] or "",
            }

    def _get_car_settings(self) -> dict[str, Any]:
        row = self._conn.execute(
            """
            SELECT suspend_min, suspend_after_idle_min, req_not_unlocked,
                   free_supercharging, use_streaming_api, enabled, lfp_battery
            FROM car_settings
            ORDER BY id ASC
            LIMIT 1
            """
        ).fetchone()
        if row:
            return {
                "suspend_min": int(row["suspend_min"] if row["suspend_min"] is not None else 21),
                "suspend_after_idle_min": int(
                    row["suspend_after_idle_min"] if row["suspend_after_idle_min"] is not None else 15
                ),
                "req_not_unlocked": bool(row["req_not_unlocked"]),
                "free_supercharging": bool(row["free_supercharging"]),
                "use_streaming_api": bool(row["use_streaming_api"]),
                "enabled": bool(row["enabled"]),
                "lfp_battery": bool(row["lfp_battery"]),
            }
        return {
            "suspend_min": 21,
            "suspend_after_idle_min": 15,
            "req_not_unlocked": False,
            "free_supercharging": False,
            "use_streaming_api": True,
            "enabled": False,
            "lfp_battery": True,
        }

    def _get_runtime_settings(self) -> dict[str, Any]:
        keys = (
            "amap_web_key",
            "mapbox_token",
            "osm_nominatim_enabled",
            "default_electricity_rate",
            "timezone",
        )
        out: dict[str, Any] = {}
        for k in keys:
            out[k] = get_setting(self._conn, k, None, db_path=self.config.db_path)
        return out

    def _endpoints_for_region(self) -> dict[str, str]:
        return self._endpoints.get(self._region, self._endpoints["cn"])

    def _ensure_http_client(self) -> Any:
        if self._http_client is not None:
            return self._http_client
        if httpx is None:
            raise RuntimeError("httpx is required for live Tesla API polling. Install httpx[http2].")
        try:
            self._http_client = httpx.AsyncClient(http2=True, timeout=20.0)
        except Exception:
            self._http_client = httpx.AsyncClient(timeout=20.0)
        self._owns_http_client = True
        return self._http_client

    def _emit_notify(self, method_name: str, **kwargs: Any) -> None:
        """Purely read-only, non-blocking, exception-isolated push notification hook."""
        try:
            notifier = self._notifier if self._notifier is not None else get_notifier()
            if notifier is None:
                return
            fn = getattr(notifier, method_name, None)
            if callable(fn):
                fn(**kwargs)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Notifier hook %s ignored error: %s", method_name, exc)

    def _log_event(
        self,
        level: str,
        event_type: str,
        message: str,
        meta: dict[str, Any] | None = None,
        state: str | None = None,
    ) -> None:
        safe_msg = self._sanitize_text(message)
        safe_meta = None
        if meta is not None:
            safe_meta = {
                k: self._sanitize_text(v) if isinstance(v, str) else v
                for k, v in meta.items()
                if k.lower() not in {"token", "access_token", "refresh_token", "authorization", "vin"}
            }
        try:
            log_collector_event(
                self._conn,
                level=level,
                event_type=event_type,
                state=state if state is not None else self._state,
                message=safe_msg,
                meta=safe_meta,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Failed to persist collector log: %s", exc)

    def _record_state_transition(self, new_state: str, reason: str = "", force: bool = False) -> None:
        old_state = self._state
        if not force and old_state == new_state:
            return
        self._state = new_state
        now = _utc_now_iso()
        db_state = "suspended" if new_state == "suspending" else new_state

        if db_state not in ("paused", "auth_failed"):
            with DB_THREAD_LOCK:
                # Atomically close ALL open rows for this car to prevent zombie overlaps
                self._conn.execute(
                    "UPDATE states SET end_date = ? WHERE car_id = ? AND end_date IS NULL",
                    (now, self._car_id),
                )
                cur = self._conn.execute(
                    "INSERT INTO states (state, start_date, end_date, car_id) VALUES (?, ?, NULL, ?)",
                    (db_state, now, self._car_id),
                )
                self._open_state_id = int(cur.lastrowid or 0)
                self._conn.commit()
        else:
            with DB_THREAD_LOCK:
                self._conn.execute(
                    "UPDATE states SET end_date = ? WHERE car_id = ? AND end_date IS NULL",
                    (now, self._car_id),
                )
                self._open_state_id = None
                self._conn.commit()

        detail = f"State changed: {old_state} -> {new_state}" + (f" ({reason})" if reason else "")
        self._log_event(
            "INFO" if new_state != "auth_failed" else "ERROR",
            "state_change",
            detail,
            meta={"from": old_state, "to": new_state, "reason": reason},
            state=new_state,
        )

        # Read-only Web Push hooks (zero effect on state machine flow or polling)
        if old_state in ("asleep", "offline") and new_state == "online":
            self._emit_notify(
                "on_wake_from_sleep",
                prev_state=old_state,
                battery_level=self._last_battery_level,
                reason=reason,
            )
        elif new_state in ("driving", "charging", "updating", "asleep", "offline", "suspending", "paused", "auth_failed"):
            self._emit_notify("cancel_pending_wake", new_state=new_state, reason=reason)
        if new_state in ("asleep", "offline"):
            if old_state not in ("asleep", "offline", "paused", "unknown"):
                self._emit_notify(
                    "on_sleep_entered",
                    state=new_state,
                    battery_level=self._last_battery_level,
                    reason=reason,
                )
            if self._last_battery_level is not None and (
                self._parked_snapshot is None or old_state not in ("asleep", "offline")
            ):
                self._parked_snapshot = {
                    "state": new_state,
                    "ts": now,
                    "soc": float(self._last_battery_level),
                }

    def _sync_state_from_probe(self, probed_state: str, reason: str = "startup light probe") -> None:
        """Align collector in-memory state with DB latest open row on startup probe.

        If the latest open row already matches `probed_state`, reuse it without inserting
        a duplicate row or emitting a fake state_change log.
        """
        db_state = "suspended" if probed_state == "suspending" else probed_state
        with DB_THREAD_LOCK:
            open_rows = self._conn.execute(
                """
                SELECT id, state, start_date
                FROM states
                WHERE car_id = ? AND end_date IS NULL
                ORDER BY start_date DESC, id DESC
                """,
                (self._car_id,),
            ).fetchall()

            if open_rows:
                latest = open_rows[0]
                latest_state = str(latest["state"] or "").strip().lower()
                # Close any stray older open rows so at most 1 remains
                if len(open_rows) > 1:
                    repair_states_table(self._conn, car_id=self._car_id)
                if latest_state == db_state:
                    self._state = probed_state
                    self._open_state_id = int(latest["id"])
                    return

        self._record_state_transition(probed_state, reason=reason, force=True)

    # ------------------------------------------------------------------
    # Startup Orphan Record Recovery (P0-5)
    # ------------------------------------------------------------------

    def recover_orphans(self) -> dict[str, int]:
        """Safely close any unclosed drives or charging_processes left after a container restart,
        and repair any overlapping/duplicate open rows in the states table."""
        drives_closed = 0
        charges_closed = 0
        states_repaired = repair_states_table(self._conn, car_id=self._car_id)

        with DB_THREAD_LOCK:
            orphan_drives = self._conn.execute(
                "SELECT * FROM drives WHERE end_date IS NULL ORDER BY id ASC"
            ).fetchall()
            for drv in orphan_drives:
                did = int(drv["id"])
                start_date = drv["start_date"] or _utc_now_iso()
                agg = self._conn.execute(
                    """
                    SELECT
                        MIN(id) AS s_id, MAX(id) AS e_id,
                        MAX(speed) AS speed_max, MAX(power) AS power_max, MIN(power) AS power_min,
                        AVG(outside_temp) AS out_avg, AVG(inside_temp) AS in_avg
                    FROM positions
                    WHERE drive_id = ?
                    """,
                    (did,),
                ).fetchone()
                last_pos = self._conn.execute(
                    """
                    SELECT date, odometer, ideal_battery_range_km, rated_battery_range_km
                    FROM positions
                    WHERE drive_id = ?
                    ORDER BY date DESC, id DESC
                    LIMIT 1
                    """,
                    (did,),
                ).fetchone()

                end_date = (last_pos["date"] if last_pos and last_pos["date"] else None) or start_date
                duration_min = _duration_minutes(start_date, end_date)
                start_km = _to_float(drv["start_km"])
                end_km = (
                    _to_float(last_pos["odometer"])
                    if last_pos and last_pos["odometer"] is not None
                    else start_km
                )
                distance = (
                    round(max(0.0, end_km - start_km), 3)
                    if (start_km is not None and end_km is not None)
                    else 0.0
                )
                end_ideal = (
                    _to_float(last_pos["ideal_battery_range_km"])
                    if last_pos and last_pos["ideal_battery_range_km"] is not None
                    else drv["start_ideal_range_km"]
                )
                end_rated = (
                    _to_float(last_pos["rated_battery_range_km"])
                    if last_pos and last_pos["rated_battery_range_km"] is not None
                    else drv["start_rated_range_km"]
                )
                out_avg = round(float(agg["out_avg"]), 2) if (agg and agg["out_avg"] is not None) else drv["outside_temp_avg"]
                in_avg = round(float(agg["in_avg"]), 2) if (agg and agg["in_avg"] is not None) else drv["inside_temp_avg"]

                self._conn.execute(
                    """
                    UPDATE drives SET
                        end_date = ?, duration_min = ?, end_km = ?, distance = ?,
                        speed_max = COALESCE(?, speed_max),
                        power_max = COALESCE(?, power_max),
                        power_min = COALESCE(?, power_min),
                        outside_temp_avg = ?, inside_temp_avg = ?,
                        end_ideal_range_km = ?, end_rated_range_km = ?,
                        start_position_id = COALESCE(start_position_id, ?),
                        end_position_id = COALESCE(end_position_id, ?)
                    WHERE id = ?
                    """,
                    (
                        end_date,
                        duration_min,
                        end_km,
                        distance,
                        agg["speed_max"] if agg else None,
                        agg["power_max"] if agg else None,
                        agg["power_min"] if agg else None,
                        out_avg,
                        in_avg,
                        end_ideal,
                        end_rated,
                        agg["s_id"] if agg else None,
                        agg["e_id"] if agg else None,
                        did,
                    ),
                )
                drives_closed += 1

            orphan_charges = self._conn.execute(
                "SELECT * FROM charging_processes WHERE end_date IS NULL ORDER BY id ASC"
            ).fetchall()
            for proc in orphan_charges:
                pid = int(proc["id"])
                start_date = proc["start_date"] or _utc_now_iso()
                samples = [
                    dict(r)
                    for r in self._conn.execute(
                        "SELECT * FROM charges WHERE charging_process_id = ? ORDER BY date ASC, id ASC",
                        (pid,),
                    ).fetchall()
                ]
                last_sample = samples[-1] if samples else None
                end_date = (last_sample.get("date") if last_sample and last_sample.get("date") else None) or start_date
                duration_min = _duration_minutes(start_date, end_date)

                added_vals = [
                    float(s["charge_energy_added"])
                    for s in samples
                    if s.get("charge_energy_added") is not None
                ]
                energy_added = round(
                    max(added_vals) if added_vals else float(proc["charge_energy_added"] or 0.0),
                    4,
                )
                is_fast = any(bool(s.get("fast_charger_present")) for s in samples)
                energy_used = calculate_charge_energy_used(samples, energy_added, is_fast_charger=is_fast)

                temps = [float(s["outside_temp"]) for s in samples if s.get("outside_temp") is not None]
                out_avg = round(sum(temps) / len(temps), 2) if temps else proc["outside_temp_avg"]
                end_bat = (
                    _to_int(last_sample.get("battery_level"))
                    if last_sample and last_sample.get("battery_level") is not None
                    else proc["start_battery_level"]
                )
                end_ideal = (
                    _to_float(last_sample.get("ideal_battery_range_km"))
                    if last_sample and last_sample.get("ideal_battery_range_km") is not None
                    else proc["start_ideal_range_km"]
                )
                end_rated = (
                    _to_float(last_sample.get("rated_battery_range_km"))
                    if last_sample and last_sample.get("rated_battery_range_km") is not None
                    else proc["start_rated_range_km"]
                )

                self._conn.execute(
                    """
                    UPDATE charging_processes SET
                        end_date = ?, duration_min = ?,
                        charge_energy_added = ?, charge_energy_used = ?,
                        end_battery_level = ?, end_ideal_range_km = ?,
                        end_rated_range_km = ?, outside_temp_avg = ?
                    WHERE id = ?
                    """,
                    (
                        end_date,
                        duration_min,
                        energy_added,
                        energy_used,
                        end_bat,
                        end_ideal,
                        end_rated,
                        out_avg,
                        pid,
                    ),
                )
                charges_closed += 1

            if drives_closed or charges_closed:
                self._conn.commit()

        if drives_closed or charges_closed:
            self._log_event(
                "WARNING",
                "orphan_recovery",
                f"Recovered orphan records on startup: drives={drives_closed}, charging_processes={charges_closed}",
                meta={"drives_closed": drives_closed, "charges_closed": charges_closed},
            )
        return {"drives_closed": drives_closed, "charges_closed": charges_closed}

    # ------------------------------------------------------------------
    # Public Lifecycle & Control API
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start background flush and poll loops. Recovers orphan records; respects Stage 1 default-off."""
        if self._running:
            return
        async with DB_WRITE_LOCK:
            self.recover_orphans()
            prune_audit_tables(self._conn, keep_days=30)
            self.prune_collector_logs(heartbeat_keep_days=7, heartbeat_max_rows=3000, important_keep_days=30)
            self._last_log_prune_mono = time.monotonic()
        self._last_audit_prune_mono = time.monotonic()

        self._running = True
        self._wakeup_event = asyncio.Event()
        self._flush_task = asyncio.create_task(self._flush_loop(), name="tesla-pulse-flush")
        self._poll_task = asyncio.create_task(self._poll_loop(), name="tesla-pulse-poll")
        if self._enabled and self._refresh_token and not self._auth_failed:
            self._log_event("INFO", "lifecycle", "Collector started (live polling enabled)")
        else:
            self._state = "auth_failed" if self._auth_failed else "paused"
            self._log_event("INFO", "lifecycle", "Collector started in paused offline mode (enabled=False)")

    async def stop(self) -> None:
        """Stop all background tasks and flush remaining buffered positions."""
        if not self._running:
            await self.flush_positions()
            return
        self._running = False
        self._wakeup_event.set()

        for task in (self._stream_task, self._poll_task, self._flush_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._stream_task = None
        self._poll_task = None
        self._flush_task = None

        await self.flush_positions()

        if self._owns_http_client and self._http_client is not None:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
            self._http_client = None

        self._log_event("INFO", "lifecycle", "Collector stopped cleanly")

    def close(self) -> None:
        """Close the collector's SQLite connection (call after stop() on shutdown/tests)."""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass

    async def set_enabled(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable live polling. Persists flag to app_settings."""
        want_enabled = bool(enabled)
        async with DB_WRITE_LOCK:
            set_setting(
                self._conn,
                "collector_enabled",
                want_enabled,
                is_secret=False,
                db_path=self.config.db_path,
            )

        if want_enabled and not self._refresh_token:
            self._enabled = False
            self._last_error = "Refresh token not configured"
            self._record_state_transition("paused", reason="missing refresh token")
            return self.get_status()

        self._enabled = want_enabled
        if not want_enabled:
            self._idle_started_at = None
            self._idle_seconds = 0.0
            self._suspend_started_at = None
            await self._stop_streaming()
            self._record_state_transition("paused", reason="disabled by user")
        else:
            # Explicit re-enable clears previous auth failure state and probes lightly first
            self._auth_failed = False
            self._auth_error = None
            self._last_error = None
            self._needs_startup_probe = True
            self._record_state_transition("offline", reason="enabled by user (awaiting light probe)")
            self._wakeup_event.set()
        return self.get_status()

    async def set_refresh_token(self, refresh_token: str, region: str = "cn") -> dict[str, Any]:
        """Store encrypted refresh token and region in app_settings without logging plaintext."""
        cleaned = (refresh_token or "").strip()
        if not cleaned:
            raise ValueError("Refresh Token 不能为空；如需清除请使用专用清除接口")
        reg = (region or "cn").strip().lower()
        if reg not in self._endpoints:
            raise ValueError(f"Unsupported region: {region}. Expected 'cn' or 'global'.")

        async with DB_WRITE_LOCK:
            set_setting(self._conn, "collector_region", reg, is_secret=False, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_refresh_token", cleaned, is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_access_token", "", is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_token_expires_at", 0, is_secret=False, db_path=self.config.db_path)

        self._region = reg
        self._refresh_token = cleaned
        self._access_token = ""
        self._token_expires_at = 0.0
        self._auth_failed = False
        self._auth_error = None
        self._last_error = None
        self._needs_startup_probe = bool(self._enabled)
        if self._state == "auth_failed":
            self._record_state_transition("offline" if self._enabled else "paused", reason="new refresh token saved")

        self._log_event(
            "INFO",
            "config_update",
            f"Updated Tesla refresh token and region={reg} (configured=True)",
            meta={"region": reg, "has_token": True},
        )
        self._wakeup_event.set()
        return self.get_status()

    async def verify_and_set_refresh_token(self, refresh_token: str, region: str = "cn") -> dict[str, Any]:
        """Verify a candidate Refresh Token against Tesla OAuth BEFORE overwriting the live token."""
        cleaned = (refresh_token or "").strip()
        if not cleaned:
            raise ValueError("Refresh Token 不能为空")
        if len(cleaned) < 20:
            raise ValueError("Refresh Token 长度过短，请检查是否完整复制")
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("Refresh Token 不应包含空格或换行")

        reg = (region or "cn").strip().lower()
        if reg not in self._endpoints:
            raise ValueError(f"Unsupported region: {region}. Expected 'cn' or 'global'.")

        ep = self._endpoints[reg]
        token_url = ep["token_url"]
        client = self._ensure_http_client()
        started = time.monotonic()
        try:
            resp = await client.post(
                token_url,
                json={
                    "grant_type": "refresh_token",
                    "client_id": "ownerapi",
                    "refresh_token": cleaned,
                    "scope": "openid email offline_access",
                },
            )
        except Exception as exc:
            err_msg = self._sanitize_text(str(exc)).replace(cleaned, "[REDACTED]")[:160]
            self._log_event("WARNING", "token_verify_failed", f"Token verification network error (region={reg}): {err_msg}")
            raise ValueError(f"连接 Tesla 授权服务器失败：{err_msg}")

        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        status_code = int(getattr(resp, "status_code", 0))
        payload: dict[str, Any] = {}
        try:
            raw_json = resp.json()
            if isinstance(raw_json, dict):
                payload = raw_json
        except Exception:
            payload = {}

        if not (200 <= status_code < 300) or not payload.get("access_token"):
            err_brief = str(
                payload.get("error_description")
                or payload.get("error")
                or payload.get("message")
                or getattr(resp, "text", "")
                or f"HTTP {status_code}"
            ).strip()
            err_brief = self._sanitize_text(err_brief).replace(cleaned, "[REDACTED]")[:160]
            self._log_event(
                "WARNING",
                "token_verify_failed",
                f"Candidate token rejected by OAuth (HTTP {status_code}, {elapsed_ms}ms): {err_brief}",
                meta={"region": reg, "status": status_code, "elapsed_ms": elapsed_ms},
            )
            raise ValueError(f"新 Token 验真失败（HTTP {status_code}）：{err_brief}")

        new_access = str(payload.get("access_token") or "").strip()
        new_refresh = str(payload.get("refresh_token") or cleaned).strip()
        expires_in = float(payload.get("expires_in") or 28800.0)
        expires_at = time.time() + max(300.0, expires_in)

        async with DB_WRITE_LOCK:
            set_setting(self._conn, "collector_region", reg, is_secret=False, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_refresh_token", new_refresh, is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_access_token", new_access, is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_token_expires_at", expires_at, is_secret=False, db_path=self.config.db_path)

        self._region = reg
        self._refresh_token = new_refresh
        self._access_token = new_access
        self._token_expires_at = expires_at
        self._auth_failed = False
        self._auth_error = None
        self._last_error = None
        self._needs_startup_probe = bool(self._enabled)
        if self._state == "auth_failed":
            self._record_state_transition("offline" if self._enabled else "paused", reason="verified new refresh token")

        self._log_event(
            "INFO",
            "config_update",
            f"Verified and updated Tesla refresh token (region={reg}, HTTP {status_code}, {elapsed_ms}ms)",
            meta={"region": reg, "has_token": True, "verified": True},
        )
        self._wakeup_event.set()
        return self.get_status()

    async def clear_refresh_token(self) -> dict[str, Any]:
        """Explicitly clear the stored Tesla Refresh Token and pause the collector."""
        async with DB_WRITE_LOCK:
            set_setting(self._conn, "tesla_refresh_token", "", is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_access_token", "", is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_token_expires_at", 0, is_secret=False, db_path=self.config.db_path)
            set_setting(self._conn, "collector_enabled", False, is_secret=False, db_path=self.config.db_path)

        self._refresh_token = ""
        self._access_token = ""
        self._token_expires_at = 0.0
        self._enabled = False
        self._auth_failed = False
        self._auth_error = None
        self._needs_startup_probe = False
        await self._stop_streaming()
        self._record_state_transition("paused", reason="refresh token cleared by user")
        self._log_event("INFO", "config_update", "Tesla refresh token explicitly cleared by user")
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        """Return sanitized collector runtime status for API/UI."""
        car_cfg = self._get_car_settings()
        suspend_remaining = 0
        if self._state == "suspending" and self._suspend_started_at is not None:
            elapsed = time.monotonic() - self._suspend_started_at
            suspend_remaining = max(0, int(round(car_cfg["suspend_min"] * 60 - elapsed)))

        state_since = None
        state_duration_seconds = None
        try:
            st_row = self._conn.execute(
                "SELECT start_date FROM states WHERE car_id = ? AND end_date IS NULL ORDER BY id DESC LIMIT 1",
                (self._car_id,),
            ).fetchone()
            if st_row and st_row["start_date"]:
                state_since = str(st_row["start_date"])
                dt = _parse_utc_iso(state_since)
                if dt is not None:
                    state_duration_seconds = max(
                        0, int(round((datetime.now(timezone.utc) - dt).total_seconds()))
                    )
        except Exception:
            pass

        today_requests_count = 0
        avg_response_ms: int | None = None
        try:
            cnt_row = self._conn.execute(
                """
                SELECT COUNT(*) FROM collector_logs
                WHERE event_type IN ('api_request', 'vehicle_asleep_signal')
                  AND date(datetime(ts, '+8 hours')) = date(datetime('now', '+8 hours'))
                """
            ).fetchone()
            today_requests_count = int(cnt_row[0]) if cnt_row else 0

            ms_rows = self._conn.execute(
                """
                SELECT meta_json FROM collector_logs
                WHERE event_type IN ('api_request', 'vehicle_asleep_signal')
                  AND meta_json IS NOT NULL
                ORDER BY id DESC LIMIT 50
                """
            ).fetchall()
            ms_vals: list[float] = []
            for mr in ms_rows:
                try:
                    meta_obj = json.loads(mr["meta_json"])
                    val = meta_obj.get("elapsed_ms")
                    if val is not None:
                        ms_vals.append(float(val))
                except Exception:
                    pass
            if ms_vals:
                avg_response_ms = int(round(sum(ms_vals) / len(ms_vals)))
        except Exception:
            pass

        return {
            "running": self._running,
            "enabled": self._enabled,
            "state": self._state,
            "state_since": state_since,
            "state_duration_seconds": state_duration_seconds,
            "region": self._region,
            "has_token": bool(self._refresh_token),
            "token_invalid": self._auth_failed,
            "auth_error": self._auth_error,
            "rate_limit_remaining_seconds": int(round(self._rate_limit_remaining())),
            "stream_dropped_frames": self._stream_dropped_frames,
            "idle_seconds": int(round(self._idle_seconds)),
            "suspend_remaining_seconds": suspend_remaining,
            "buffer_size": len(self._position_buffer),
            "last_poll_at": self._last_poll_at,
            "last_error": self._sanitize_text(self._last_error) if self._last_error else None,
            "requests_count": self._requests_count,
            "today_requests_count": today_requests_count,
            "avg_response_ms": avg_response_ms,
            "vehicle_summary": dict(self._vehicle_summary),
        }

    def prune_collector_logs(
        self,
        *,
        heartbeat_keep_days: int = 7,
        heartbeat_max_rows: int = 3000,
        important_keep_days: int = 30,
    ) -> dict[str, int]:
        """Roll off verbose INFO heartbeats aggressively while keeping important/error logs longer."""
        now_utc = datetime.now(timezone.utc)
        hb_cutoff = (now_utc - timedelta(days=max(1, int(heartbeat_keep_days)))).strftime("%Y-%m-%d %H:%M:%S")
        imp_cutoff = (now_utc - timedelta(days=max(1, int(important_keep_days)))).strftime("%Y-%m-%d %H:%M:%S")
        deleted_hb = 0
        deleted_imp = 0
        with DB_THREAD_LOCK:
            cur1 = self._conn.execute(
                """
                DELETE FROM collector_logs
                WHERE event_type = 'api_request' AND level = 'INFO'
                  AND datetime(ts) < datetime(?)
                """,
                (hb_cutoff,),
            )
            deleted_hb += int(cur1.rowcount or 0)
            if heartbeat_max_rows > 0:
                cur2 = self._conn.execute(
                    """
                    DELETE FROM collector_logs
                    WHERE event_type = 'api_request' AND level = 'INFO'
                      AND id NOT IN (
                        SELECT id FROM collector_logs
                        WHERE event_type = 'api_request' AND level = 'INFO'
                        ORDER BY id DESC LIMIT ?
                      )
                    """,
                    (int(heartbeat_max_rows),),
                )
                deleted_hb += int(cur2.rowcount or 0)
            cur3 = self._conn.execute(
                """
                DELETE FROM collector_logs
                WHERE NOT (event_type = 'api_request' AND level = 'INFO')
                  AND datetime(ts) < datetime(?)
                """,
                (imp_cutoff,),
            )
            deleted_imp = int(cur3.rowcount or 0)
            self._conn.commit()
        return {"heartbeat_deleted": deleted_hb, "important_deleted": deleted_imp}

    def get_log_counts(self) -> dict[str, int]:
        """Return counts per filter category for audit log badges."""
        row = self._conn.execute(
            """
            SELECT
              COUNT(*) AS total,
              SUM(CASE WHEN NOT (event_type = 'api_request' AND level = 'INFO') THEN 1 ELSE 0 END) AS key_cnt,
              SUM(CASE WHEN level IN ('WARNING', 'ERROR') THEN 1 ELSE 0 END) AS err_cnt,
              SUM(CASE WHEN event_type = 'api_request' AND level = 'INFO' THEN 1 ELSE 0 END) AS hb_cnt
            FROM collector_logs
            """
        ).fetchone()
        if not row:
            return {"all": 0, "key": 0, "errors": 0, "heartbeat": 0}
        return {
            "all": int(row["total"] or 0),
            "key": int(row["key_cnt"] or 0),
            "errors": int(row["err_cnt"] or 0),
            "heartbeat": int(row["hb_cnt"] or 0),
        }

    def get_logs(
        self,
        limit: int = 100,
        *,
        category: str = "all",
        level: str | None = None,
    ) -> list[dict[str, Any]]:
        """Read recent collector audit logs from SQLite with optional category/level filtering."""
        lim = max(1, min(int(limit or 100), 1000))
        clauses: list[str] = []
        params: list[Any] = []
        cat = str(category or "all").strip().lower()
        if cat == "key":
            clauses.append("NOT (event_type = 'api_request' AND level = 'INFO')")
        elif cat == "errors":
            clauses.append("level IN ('WARNING', 'ERROR')")
        elif cat == "heartbeat":
            clauses.append("event_type = 'api_request' AND level = 'INFO'")

        if level:
            lv = str(level).strip().upper()
            if lv in ("DEBUG", "INFO", "WARNING", "ERROR"):
                clauses.append("level = ?")
                params.append(lv)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        rows = self._conn.execute(
            f"""
            SELECT id, ts, level, event_type, state, message, meta_json
            FROM collector_logs
            {where_sql}
            ORDER BY id DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            meta = None
            if r["meta_json"]:
                try:
                    meta = json.loads(r["meta_json"])
                except Exception:
                    meta = None
            result.append(
                translate_log_entry(
                    {
                        "id": int(r["id"]),
                        "ts": r["ts"],
                        "level": r["level"],
                        "event_type": r["event_type"],
                        "state": r["state"],
                        "message": r["message"],
                        "meta": meta,
                    }
                )
            )
        return result

    # ------------------------------------------------------------------
    # OAuth2 & Tesla Owner API Calls (P0-2 Rate Limit & Auth Guard)
    # ------------------------------------------------------------------

    async def _ensure_access_token(self) -> str:
        """Return a valid access token, refreshing 5 minutes before expiry."""
        if self._auth_failed:
            raise TokenInvalidError(
                self._auth_error or "Token 已失效，请在设置页重新配置 Refresh Token"
            )
        if not self._refresh_token:
            raise RuntimeError("Refresh token not configured")
        if self._access_token and time.time() < (self._token_expires_at - 300.0):
            return self._access_token

        remaining = self._rate_limit_remaining()
        if remaining > 0.0:
            raise RateLimitError(
                f"Rate limit gate active ({int(round(remaining))}s remaining)",
                retry_after=remaining,
            )

        ep = self._endpoints_for_region()
        token_url = ep["token_url"]
        client = self._ensure_http_client()
        started = time.monotonic()
        self._requests_count += 1
        self._record_access_stat("token_refresh", note=f"region={self._region}")
        resp = await client.post(
            token_url,
            json={
                "grant_type": "refresh_token",
                "client_id": "ownerapi",
                "refresh_token": self._refresh_token,
                "scope": "openid email offline_access",
            },
        )
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        status_code = int(getattr(resp, "status_code", 0))
        self._log_event(
            "INFO" if 200 <= status_code < 300 else "WARNING",
            "api_request",
            f"POST /oauth2/v3/token -> HTTP {status_code} ({elapsed_ms}ms)",
            meta={"path": "/oauth2/v3/token", "status": status_code, "elapsed_ms": elapsed_ms},
        )
        if status_code == 429:
            self._activate_rate_limit(resp, "/oauth2/v3/token")

        if status_code >= 400:
            perm_err = _detect_permanent_auth_error(resp)
            if perm_err is not None:
                self._auth_failed = True
                self._auth_error = "Token 已失效，请在设置页重新配置 Refresh Token"
                self._last_error = self._auth_error
                self._enabled = False
                self._access_token = ""
                self._token_expires_at = 0.0
                await self._stop_streaming()
                self._log_event(
                    "ERROR",
                    "auth_failed",
                    f"OAuth2 permanent failure ({perm_err}); collector halted until token is updated",
                    meta={"error_code": perm_err, "status": status_code},
                    state="auth_failed",
                )
                self._record_state_transition("auth_failed", reason=perm_err)
                self._emit_notify(
                    "on_collector_error",
                    error_kind="auth_failed",
                    summary=self._auth_error,
                )
                raise TokenInvalidError(self._auth_error, error_code=perm_err)
            raise RuntimeError(f"OAuth2 token refresh failed: HTTP {status_code}")

        payload = resp.json()
        access_token = str(payload.get("access_token") or "").strip()
        new_refresh = str(payload.get("refresh_token") or self._refresh_token).strip()
        expires_in = float(payload.get("expires_in") or 28800)
        if not access_token:
            raise RuntimeError("OAuth2 token refresh response missing access_token")

        expires_at = time.time() + expires_in
        self._access_token = access_token
        self._refresh_token = new_refresh
        self._token_expires_at = expires_at

        async with DB_WRITE_LOCK:
            set_setting(self._conn, "tesla_access_token", access_token, is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_refresh_token", new_refresh, is_secret=True, db_path=self.config.db_path)
            set_setting(self._conn, "tesla_token_expires_at", expires_at, is_secret=False, db_path=self.config.db_path)
        return self._access_token

    async def _api_get(self, path: str) -> dict[str, Any]:
        remaining = self._rate_limit_remaining()
        if remaining > 0.0:
            raise RateLimitError(
                f"Rate limit gate active ({int(round(remaining))}s remaining)",
                retry_after=remaining,
            )

        token = await self._ensure_access_token()
        ep = self._endpoints_for_region()
        url = ep["api_base"].rstrip("/") + path
        client = self._ensure_http_client()
        started = time.monotonic()
        self._requests_count += 1
        resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        status_code = int(getattr(resp, "status_code", 0))

        # Retry once on 401 after forcing token refresh
        if status_code == 401:
            self._access_token = ""
            self._token_expires_at = 0.0
            token = await self._ensure_access_token()
            started = time.monotonic()
            self._requests_count += 1
            resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            status_code = int(getattr(resp, "status_code", 0))

        payload = resp.json() if 200 <= status_code < 300 else {}
        v_state = None
        if isinstance(payload, dict):
            res_obj = payload.get("response")
            if isinstance(res_obj, dict):
                v_state = res_obj.get("state")
            elif isinstance(res_obj, list) and res_obj and isinstance(res_obj[0], dict):
                v_state = res_obj[0].get("state")

        if status_code == 408 and path.endswith("/vehicle_data"):
            self._log_event(
                "INFO",
                "vehicle_asleep_signal",
                f"GET {path} -> HTTP 408 ({elapsed_ms}ms) [vehicle asleep/offline]",
                meta={
                    "path": path,
                    "status": status_code,
                    "elapsed_ms": elapsed_ms,
                },
            )
            raise VehicleUnavailableError(
                f"Tesla vehicle unavailable (HTTP 408): {path}",
                status_code=408,
            )

        err_summary = ""
        if status_code >= 400:
            raw_err = ""
            try:
                err_json = resp.json()
                if isinstance(err_json, dict):
                    raw_err = str(
                        err_json.get("error_description")
                        or err_json.get("error")
                        or err_json.get("message")
                        or ""
                    ).strip()
            except Exception:
                raw_err = ""
            if not raw_err:
                raw_err = str(getattr(resp, "text", "") or "").strip()
            err_summary = self._sanitize_text(raw_err).replace("\n", " ")[:140]

        log_msg = f"GET {path} -> HTTP {status_code} ({elapsed_ms}ms)"
        if err_summary:
            log_msg += f" [{err_summary}]"
        meta_obj: dict[str, Any] = {
            "path": path,
            "status": status_code,
            "elapsed_ms": elapsed_ms,
            "vehicle_state": v_state,
        }
        if err_summary:
            meta_obj["error_summary"] = err_summary

        self._log_event(
            "INFO" if 200 <= status_code < 300 else "WARNING",
            "api_request",
            log_msg,
            meta=meta_obj,
        )
        if status_code == 429:
            self._activate_rate_limit(resp, path)
        if status_code >= 400:
            raise ApiHttpError(
                f"Tesla API GET {path} failed: HTTP {status_code}" + (f" ({err_summary})" if err_summary else ""),
                status_code=status_code,
                error_summary=err_summary,
            )
        return payload if isinstance(payload, dict) else {}

    def _apply_vehicle_summary(self, chosen: dict[str, Any]) -> dict[str, Any]:
        if chosen.get("id") is not None:
            self._vehicle_id = int(chosen["id"])
        if chosen.get("vehicle_id") is not None:
            self._vehicle_vid = int(chosen["vehicle_id"])
        if chosen.get("vin"):
            self._vehicle_vin = str(chosen["vin"])
        self._vehicle_summary = {
            "car_id": self._car_id,
            "name": chosen.get("display_name") or self._vehicle_summary.get("name") or "Tesla",
            "state": chosen.get("state") or self._state,
        }
        return chosen

    async def _fetch_vehicle_list_item(self) -> dict[str, Any] | None:
        """Lightweight anti-wake state check:
        1) When eid is known, prefer GET /api/1/vehicles/{eid} (does NOT wake car).
        2) If eid is missing OR endpoint returns HTTP 412/404, fall back to GET /api/1/products
           and filter only vehicle entries (with vin or vehicle_id).
        """
        if self._vehicle_id is not None:
            path = f"/api/1/vehicles/{self._vehicle_id}"
            self._record_access_stat("vehicles_light", note=path)
            try:
                data = await self._api_get(path)
                res = data.get("response")
                if isinstance(res, dict):
                    return self._apply_vehicle_summary(res)
            except ApiHttpError as exc:
                if exc.status_code not in (404, 412):
                    raise
                self._log_event(
                    "INFO",
                    "api_fallback",
                    f"{path} returned HTTP {exc.status_code}; falling back to /api/1/products",
                    meta={"status": exc.status_code},
                )

        # Fallback (or initial discovery): GET /api/1/products
        self._record_access_stat("vehicles_light", note="/api/1/products")
        data = await self._api_get("/api/1/products")
        products = data.get("response") or []
        vehicles = [
            item
            for item in products
            if isinstance(item, dict) and (item.get("vin") or item.get("vehicle_id"))
        ]
        if not vehicles:
            return None
        chosen = vehicles[0]
        if self._vehicle_id is not None or self._vehicle_vin:
            for v in vehicles:
                if self._vehicle_id is not None and v.get("id") == self._vehicle_id:
                    chosen = v
                    break
                if self._vehicle_vin and str(v.get("vin") or "") == self._vehicle_vin:
                    chosen = v
                    break
        return self._apply_vehicle_summary(chosen)

    async def _fetch_vehicle_data(self) -> dict[str, Any]:
        if self._vehicle_id is None:
            v = await self._fetch_vehicle_list_item()
            if v is None or self._vehicle_id is None:
                raise RuntimeError("No vehicle found on Tesla account")
        self._record_access_stat("vehicle_data_full", note="vehicle_data")
        path = f"/api/1/vehicles/{self._vehicle_id}/vehicle_data"
        data = await self._api_get(path)
        return data.get("response") or {}

    # ------------------------------------------------------------------
    # Position Memory Buffer & 5-Second Batch Flush
    # ------------------------------------------------------------------

    def enqueue_position(self, pos: Mapping[str, Any]) -> None:
        """Append a trajectory/position point to the bounded in-memory buffer."""
        item = dict(pos)
        if not item.get("date"):
            item["date"] = _utc_now_iso()
        if item.get("car_id") is None:
            item["car_id"] = self._car_id
        self._position_buffer.append(item)

    def _record_access_stat(
        self,
        request_type: str,
        note: str | None = None,
        minute_bucket: str | None = None,
    ) -> None:
        """Accumulate an in-memory access audit counter (flushed in 5s batch transactions)."""
        bucket = minute_bucket or _utc_minute_bucket()
        key = (bucket, str(request_type))
        self._access_stats_buffer[key] = self._access_stats_buffer.get(key, 0) + 1
        if note:
            self._access_stats_notes[key] = self._sanitize_text(note)

    def _enqueue_wake_event(self, event: Mapping[str, Any]) -> None:
        """Buffer a wake/sleep audit event for the next batch flush."""
        self._wake_events_buffer.append(dict(event))

    def _close_active_external_wake(
        self,
        end_time: str | None = None,
        end_battery_level: float | None = None,
        end_usable_battery_level: float | None = None,
        reason: str = "",
    ) -> None:
        if self._active_external_wake is None:
            return
        ev = self._active_external_wake
        self._active_external_wake = None
        end_iso = end_time or _utc_now_iso()
        s_dt = _parse_iso_dt(ev.get("start_time"))
        e_dt = _parse_iso_dt(end_iso)
        dur_min = round(max(0.0, (e_dt - s_dt).total_seconds() / 60.0), 2) if (s_dt and e_dt) else 0.0
        end_bat = end_battery_level if end_battery_level is not None else self._last_battery_level
        end_usable = (
            end_usable_battery_level
            if end_usable_battery_level is not None
            else self._last_usable_battery_level
        )
        summary = ev.get("summary") or "疑似外部唤醒"
        if reason:
            summary = f"{summary}（结束原因: {reason}）"
        self._enqueue_wake_event(
            {
                "_op": "close_external_wake",
                "car_id": ev.get("car_id", self._car_id),
                "start_time": ev.get("start_time"),
                "end_time": end_iso,
                "duration_min": dur_min,
                "end_battery_level": end_bat,
                "end_usable_battery_level": end_usable,
                "summary": summary,
            }
        )

    async def flush_positions(self) -> int:
        """Drain in-memory position, audit & raw archive buffers and batch-commit to SQLite."""
        has_positions = bool(self._position_buffer)
        has_stats = bool(self._access_stats_buffer)
        has_events = bool(self._wake_events_buffer)
        has_archives = bool(self._raw_archive_buffer)
        if not has_positions and not has_stats and not has_events and not has_archives:
            return 0

        batch: list[dict[str, Any]] = []
        while self._position_buffer:
            batch.append(self._position_buffer.popleft())

        archive_batch: list[dict[str, Any]] = []
        while self._raw_archive_buffer:
            archive_batch.append(self._raw_archive_buffer.popleft())

        stats_items = list(self._access_stats_buffer.items())
        stats_notes = dict(self._access_stats_notes)
        self._access_stats_buffer.clear()
        self._access_stats_notes.clear()

        wake_events = list(self._wake_events_buffer)
        self._wake_events_buffer.clear()

        rows: list[tuple[Any, ...]] = []
        cell_counts: dict[tuple[float, float], int] = {}
        cell_drives: dict[tuple[float, float], set[int]] = {}
        if batch:
            rows = [tuple(item.get(col) for col in _POSITION_COLUMNS) for item in batch]
            for item in batch:
                lat = item.get("latitude")
                lng = item.get("longitude")
                if lat is not None and lng is not None:
                    key = (round(float(lat), 3), round(float(lng), 3))
                    cell_counts[key] = cell_counts.get(key, 0) + 1
                    if item.get("drive_id") is not None:
                        cell_drives.setdefault(key, set()).add(int(item["drive_id"]))

        now = _utc_now_iso()
        placeholders = ", ".join(["?"] * len(_POSITION_COLUMNS))
        cols_sql = ", ".join(_POSITION_COLUMNS)

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                if rows:
                    self._conn.executemany(
                        f"INSERT INTO positions ({cols_sql}) VALUES ({placeholders})",
                        rows,
                    )
                    for (lat_c, lng_c), cnt in cell_counts.items():
                        d_cnt = len(cell_drives.get((lat_c, lng_c), ()))
                        self._conn.execute(
                            """
                            INSERT INTO heatmap_cells (lat_cell, lng_cell, point_count, drive_count, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(lat_cell, lng_cell) DO UPDATE SET
                                point_count = heatmap_cells.point_count + excluded.point_count,
                                drive_count = heatmap_cells.drive_count + excluded.drive_count,
                                updated_at = excluded.updated_at
                            """,
                            (lat_c, lng_c, cnt, d_cnt, now),
                        )

                if stats_items:
                    stat_rows = [
                        (bucket, req_type, int(cnt), stats_notes.get((bucket, req_type)))
                        for (bucket, req_type), cnt in stats_items
                        if cnt > 0
                    ]
                    if stat_rows:
                        self._conn.executemany(
                            """
                            INSERT INTO collector_access_stats (minute_bucket, request_type, count, note)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(minute_bucket, request_type) DO UPDATE SET
                                count = collector_access_stats.count + excluded.count,
                                note = COALESCE(excluded.note, collector_access_stats.note)
                            """,
                            stat_rows,
                        )

                for ev in wake_events:
                    if ev.get("_op") == "close_external_wake":
                        self._conn.execute(
                            """
                            UPDATE wake_audit_events SET
                                end_time = ?,
                                duration_min = ?,
                                end_battery_level = COALESCE(?, end_battery_level),
                                end_usable_battery_level = COALESCE(?, end_usable_battery_level),
                                summary = COALESCE(?, summary)
                            WHERE car_id = ? AND event_type = 'external_wake'
                              AND start_time = ? AND end_time IS NULL
                            """,
                            (
                                ev.get("end_time"),
                                ev.get("duration_min"),
                                ev.get("end_battery_level"),
                                ev.get("end_usable_battery_level"),
                                ev.get("summary"),
                                ev.get("car_id", self._car_id),
                                ev.get("start_time"),
                            ),
                        )
                    else:
                        self._conn.execute(
                            """
                            INSERT INTO wake_audit_events (
                                car_id, event_type, start_time, end_time, duration_min,
                                start_battery_level, end_battery_level,
                                start_usable_battery_level, end_usable_battery_level,
                                block_reasons, is_suspected_external, summary
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                ev.get("car_id", self._car_id),
                                ev.get("event_type"),
                                ev.get("start_time") or now,
                                ev.get("end_time"),
                                ev.get("duration_min"),
                                ev.get("start_battery_level"),
                                ev.get("end_battery_level"),
                                ev.get("start_usable_battery_level"),
                                ev.get("end_usable_battery_level"),
                                ev.get("block_reasons"),
                                1 if ev.get("is_suspected_external") else 0,
                                ev.get("summary"),
                            ),
                        )
                if archive_batch:
                    try:
                        self._conn.executemany(
                            """
                            INSERT INTO telemetry_raw_archives (
                                car_id, date, trigger_reason, software_version,
                                payload_sha256, changed_keys_json,
                                raw_bytes, compressed_bytes, payload_zlib
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (
                                    int(a.get("car_id", self._car_id)),
                                    str(a.get("date") or now),
                                    str(a.get("trigger_reason") or "field_diff"),
                                    a.get("software_version"),
                                    str(a.get("payload_sha256") or ""),
                                    a.get("changed_keys_json"),
                                    int(a.get("raw_bytes") or 0),
                                    int(a.get("compressed_bytes") or 0),
                                    a.get("payload_zlib"),
                                )
                                for a in archive_batch
                            ],
                        )
                    except Exception as arch_exc:
                        logger.warning("Failed to persist telemetry_raw_archives batch: %s", arch_exc)
                self._conn.commit()
        return len(rows)

    async def _flush_loop(self) -> None:
        while self._running:
            try:
                if (time.monotonic() - self._last_log_prune_mono) >= 3600.0:
                    try:
                        self.prune_collector_logs(heartbeat_keep_days=7, heartbeat_max_rows=3000, important_keep_days=30)
                    except Exception:
                        pass
                    self._last_log_prune_mono = time.monotonic()
                await asyncio.sleep(self.flush_interval)
                await self.flush_positions()
                now_mono = time.monotonic()
                if (now_mono - self._last_audit_prune_mono) >= self._audit_prune_interval:
                    async with DB_WRITE_LOCK:
                        prune_audit_tables(self._conn, keep_days=30)
                    self._last_audit_prune_mono = now_mono
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = f"Position flush error: {exc}"
                self._log_event("ERROR", "flush_error", f"Position flush failed: {exc}")

    # ------------------------------------------------------------------
    # Anti-Wake Idle Detection (P0-4 + Sleep Block Audit)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_sleep_block_reasons(vdata: Mapping[str, Any], req_not_unlocked: bool = False) -> list[str]:
        drive_st = vdata.get("drive_state") or {}
        charge_st = vdata.get("charge_state") or {}
        veh_st = vdata.get("vehicle_state") or {}
        clim_st = vdata.get("climate_state") or {}

        reasons: list[str] = []
        shift = drive_st.get("shift_state")
        if shift not in (None, "", "P"):
            reasons.append("shift_state")
        if (drive_st.get("speed") or 0) > 0:
            reasons.append("speed")
        if str(charge_st.get("charging_state") or "") == "Charging":
            reasons.append("charging")
        for door_key in ("df", "dr", "pf", "pr", "ft", "rt"):
            if int(veh_st.get(door_key) or 0) != 0:
                reasons.append("door_open")
                break
        if bool(veh_st.get("sentry_mode")):
            reasons.append("sentry_mode")
        if bool(clim_st.get("is_climate_on")):
            reasons.append("is_climate_on")
        if bool(clim_st.get("is_preconditioning")):
            reasons.append("is_preconditioning")
        keeper_mode = str(clim_st.get("climate_keeper_mode") or "").strip().lower()
        if keeper_mode and keeper_mode != "off":
            reasons.append("climate_keeper_mode")
        cop = str(clim_st.get("cabin_overheat_protection") or "").strip().lower()
        if cop and cop != "off":
            reasons.append("cabin_overheat_protection")
        if bool(veh_st.get("is_user_present")):
            reasons.append("is_user_present")
        if req_not_unlocked and not bool(veh_st.get("locked", False)):
            reasons.append("unlocked")
        return reasons

    @staticmethod
    def _is_idle_ready_for_sleep(vdata: Mapping[str, Any], req_not_unlocked: bool) -> bool:
        return len(TeslaCollector._get_sleep_block_reasons(vdata, req_not_unlocked=req_not_unlocked)) == 0

    def _extract_position(self, vdata: Mapping[str, Any], drive_id: int | None = None) -> dict[str, Any]:
        drive_st = vdata.get("drive_state") or {}
        charge_st = vdata.get("charge_state") or {}
        veh_st = vdata.get("vehicle_state") or {}
        clim_st = vdata.get("climate_state") or {}
        feature_cfg = veh_st.get("feature_config") if isinstance(veh_st.get("feature_config"), Mapping) else {}

        # Tolerant firmware key extraction for Keep Accessory Power On
        keep_acc_raw = veh_st.get("feature_keep_accessory_power")
        if keep_acc_raw is None:
            keep_acc_raw = veh_st.get("keep_accessory_power")
        if keep_acc_raw is None:
            keep_acc_raw = clim_st.get("feature_keep_accessory_power")
        if keep_acc_raw is None:
            keep_acc_raw = feature_cfg.get("keep_accessory_power")

        return {
            "date": _utc_now_iso(),
            "latitude": _to_float(drive_st.get("latitude")),
            "longitude": _to_float(drive_st.get("longitude")),
            "speed": _mph_to_kph(drive_st.get("speed")),
            "power": _to_int(drive_st.get("power")),
            "odometer": _miles_to_km(veh_st.get("odometer")),
            "ideal_battery_range_km": _miles_to_km(charge_st.get("ideal_battery_range")),
            "battery_level": _to_int(charge_st.get("battery_level")),
            "outside_temp": _to_float(clim_st.get("outside_temp")),
            "elevation": _to_int(drive_st.get("elevation")),
            "fan_status": _to_int(clim_st.get("fan_status")),
            "driver_temp_setting": _to_float(clim_st.get("driver_temp_setting")),
            "passenger_temp_setting": _to_float(clim_st.get("passenger_temp_setting")),
            "is_climate_on": _to_int_bool(clim_st.get("is_climate_on")),
            "is_rear_defroster_on": _to_int_bool(clim_st.get("is_rear_defroster_on")),
            "is_front_defroster_on": _to_int_bool(clim_st.get("is_front_defroster_on")),
            "car_id": self._car_id,
            "drive_id": drive_id,
            "inside_temp": _to_float(clim_st.get("inside_temp")),
            "battery_heater": _to_int_bool(charge_st.get("battery_heater")),
            "battery_heater_on": _to_int_bool(charge_st.get("battery_heater_on")),
            "battery_heater_no_power": _to_int_bool(charge_st.get("battery_heater_no_power")),
            "est_battery_range_km": _miles_to_km(charge_st.get("est_battery_range")),
            "rated_battery_range_km": _miles_to_km(charge_st.get("battery_range")),
            "usable_battery_level": _to_int(charge_st.get("usable_battery_level")),
            "tpms_pressure_fl": _to_float(veh_st.get("tpms_pressure_fl")),
            "tpms_pressure_fr": _to_float(veh_st.get("tpms_pressure_fr")),
            "tpms_pressure_rl": _to_float(veh_st.get("tpms_pressure_rl")),
            "tpms_pressure_rr": _to_float(veh_st.get("tpms_pressure_rr")),
            # V2 Climate & thermal
            "climate_keeper_mode": _to_clean_str(clim_st.get("climate_keeper_mode")),
            "is_preconditioning": _to_int_bool(clim_st.get("is_preconditioning")),
            "defrost_mode": _to_int(clim_st.get("defrost_mode")),
            "cabin_overheat_protection": _to_clean_str(clim_st.get("cabin_overheat_protection")),
            "seat_heater_left": _to_int(clim_st.get("seat_heater_left")),
            "seat_heater_right": _to_int(clim_st.get("seat_heater_right")),
            "seat_heater_rear_left": _to_int(clim_st.get("seat_heater_rear_left")),
            "seat_heater_rear_center": _to_int(clim_st.get("seat_heater_rear_center")),
            "seat_heater_rear_right": _to_int(clim_st.get("seat_heater_rear_right")),
            "steering_wheel_heater": _to_int_bool(clim_st.get("steering_wheel_heater")),
            "auto_seat_climate_left": _to_int_bool(clim_st.get("auto_seat_climate_left")),
            "auto_seat_climate_right": _to_int_bool(clim_st.get("auto_seat_climate_right")),
            # V2 Security, body & drain audit
            "sentry_mode": _to_int_bool(veh_st.get("sentry_mode")),
            "locked": _to_int_bool(veh_st.get("locked")),
            "is_user_present": _to_int_bool(veh_st.get("is_user_present")),
            "valet_mode": _to_int_bool(veh_st.get("valet_mode")),
            "dashcam_state": _to_clean_str(veh_st.get("dashcam_state")),
            "feature_keep_accessory_power": _to_int_bool(keep_acc_raw),
            "fd_window": _to_int(veh_st.get("fd_window")),
            "fp_window": _to_int(veh_st.get("fp_window")),
            "rd_window": _to_int(veh_st.get("rd_window")),
            "rp_window": _to_int(veh_st.get("rp_window")),
            "df": _to_int(veh_st.get("df")),
            "pf": _to_int(veh_st.get("pf")),
            "dr": _to_int(veh_st.get("dr")),
            "pr": _to_int(veh_st.get("pr")),
            "ft": _to_int(veh_st.get("ft")),
            "rt": _to_int(veh_st.get("rt")),
            # V2 Battery, charging & navigation context
            "charge_limit_soc": _to_int(charge_st.get("charge_limit_soc")),
            "time_to_full_charge": _to_float(charge_st.get("time_to_full_charge")),
            "charger_phases": _to_int(charge_st.get("charger_phases")),
            "preconditioning_enabled": _to_int_bool(charge_st.get("preconditioning_enabled")),
            "scheduled_charging_mode": _to_clean_str(charge_st.get("scheduled_charging_mode")),
            "off_peak_charging_enabled": _to_int_bool(charge_st.get("off_peak_charging_enabled")),
            "active_route_destination": _to_clean_str(drive_st.get("active_route_destination")),
            "active_route_energy_at_arrival": _to_int(drive_st.get("active_route_energy_at_arrival")),
            "active_route_miles_to_arrival": _to_float(drive_st.get("active_route_miles_to_arrival")),
        }

    def _maybe_archive_raw_telemetry(
        self,
        vdata: Mapping[str, Any],
        trigger_reason: str | None = None,
        ts: str | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any] | None:
        """Fault-isolated diff-compressed archival of 100% redacted raw vehicle_data."""
        try:
            redacted = redact_telemetry_payload(dict(vdata))
            curr_semantic = _flatten_semantic_map(redacted)
            changed_keys = _compute_changed_keys(self._last_archive_semantic, curr_semantic)
            mono = now_mono if now_mono is not None else time.monotonic()
            periodic_due = (
                self._last_archive_semantic is None
                or (mono - self._last_archive_mono) >= self._archive_periodic_interval
            )

            reason: str | None = None
            if trigger_reason:
                reason = str(trigger_reason)
            elif changed_keys:
                reason = "field_diff"
            elif periodic_due:
                reason = "periodic_30m"

            if reason is None:
                return None

            raw_bytes_data = json.dumps(
                redacted,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
            compressed = zlib.compress(raw_bytes_data, level=6)
            sha256_hex = hashlib.sha256(raw_bytes_data).hexdigest()

            veh_st = redacted.get("vehicle_state") if isinstance(redacted.get("vehicle_state"), Mapping) else {}
            sw_ver = _to_clean_str(veh_st.get("car_version"))

            record = {
                "car_id": self._car_id,
                "date": ts or _utc_now_iso(),
                "trigger_reason": reason,
                "software_version": sw_ver,
                "payload_sha256": sha256_hex,
                "changed_keys_json": json.dumps(changed_keys, ensure_ascii=False) if changed_keys else "[]",
                "raw_bytes": len(raw_bytes_data),
                "compressed_bytes": len(compressed),
                "payload_zlib": compressed,
            }
            self._raw_archive_buffer.append(record)
            self._last_archive_semantic = curr_semantic
            self._last_archive_mono = mono
            return record
        except Exception as exc:
            logger.warning("Raw telemetry archive skipped due to error: %s", exc)
            return None

    def _load_geofences(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM geofences").fetchall()
        return [dict(r) for r in rows]

    async def _resolve_address_and_geofence(
        self, lat: float | None, lng: float | None
    ) -> tuple[int | None, dict[str, Any] | None]:
        """Match local geofence and run reverse_geocode in a worker thread outside any DB write transaction (P0-6)."""
        geofences = self._load_geofences()
        gf = match_geofence(lat, lng, geofences)
        addr_id: int | None = None
        if lat is not None and lng is not None:
            rt_settings = self._get_runtime_settings()
            geo_conn = get_conn(self.config.db_path)
            try:
                addr = await asyncio.to_thread(reverse_geocode, lat, lng, geo_conn, rt_settings)
            finally:
                geo_conn.close()
            if addr and addr.get("id") is not None:
                addr_id = int(addr["id"])
        return addr_id, gf

    async def _start_drive(self, pos: dict[str, Any]) -> None:
        now = pos["date"]
        # P0-6: network/geocode resolution strictly BEFORE acquiring DB write lock
        addr_id, gf = await self._resolve_address_and_geofence(pos.get("latitude"), pos.get("longitude"))
        gf_id = int(gf["id"]) if gf and gf.get("id") is not None else None

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                cur = self._conn.execute(
                    """
                    INSERT INTO drives (
                        start_date, start_ideal_range_km, start_km, car_id,
                        start_address_id, start_rated_range_km, start_geofence_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        pos.get("ideal_battery_range_km"),
                        pos.get("odometer"),
                        self._car_id,
                        addr_id,
                        pos.get("rated_battery_range_km"),
                        gf_id,
                    ),
                )
                drive_id = int(cur.lastrowid or 0)
                self._conn.commit()

        pos["drive_id"] = drive_id
        self.enqueue_position(pos)
        self._active_drive = {
            "id": drive_id,
            "start_date": now,
            "start_address_id": addr_id,
            "start_geofence_id": gf_id,
            "start_km": pos.get("odometer"),
            "end_km": pos.get("odometer"),
            "speed_max": pos.get("speed") or 0,
            "power_max": pos.get("power") if pos.get("power") is not None else 0,
            "power_min": pos.get("power") if pos.get("power") is not None else 0,
            "outside_temps": [pos["outside_temp"]] if pos.get("outside_temp") is not None else [],
            "inside_temps": [pos["inside_temp"]] if pos.get("inside_temp") is not None else [],
            "end_ideal_range_km": pos.get("ideal_battery_range_km"),
            "end_rated_range_km": pos.get("rated_battery_range_km"),
            "last_lat": pos.get("latitude"),
            "last_lng": pos.get("longitude"),
            "last_date": now,
        }

    def _update_drive_metrics(self, pos: dict[str, Any]) -> None:
        if not self._active_drive:
            return
        d = self._active_drive
        pos["drive_id"] = d["id"]
        self.enqueue_position(pos)
        if pos.get("odometer") is not None:
            d["end_km"] = pos["odometer"]
        if pos.get("speed") is not None:
            d["speed_max"] = max(int(d["speed_max"] or 0), int(pos["speed"]))
        if pos.get("power") is not None:
            p = int(pos["power"])
            d["power_max"] = max(int(d["power_max"]), p)
            d["power_min"] = min(int(d["power_min"]), p)
        if pos.get("outside_temp") is not None:
            d["outside_temps"].append(float(pos["outside_temp"]))
        if pos.get("inside_temp") is not None:
            d["inside_temps"].append(float(pos["inside_temp"]))
        if pos.get("ideal_battery_range_km") is not None:
            d["end_ideal_range_km"] = pos["ideal_battery_range_km"]
        if pos.get("rated_battery_range_km") is not None:
            d["end_rated_range_km"] = pos["rated_battery_range_km"]
        if pos.get("latitude") is not None:
            d["last_lat"] = pos["latitude"]
        if pos.get("longitude") is not None:
            d["last_lng"] = pos["longitude"]
        if pos.get("date"):
            d["last_date"] = pos["date"]

    async def _finish_drive(self, pos: dict[str, Any] | None = None, *, use_last_frame: bool = False) -> None:
        if not self._active_drive:
            self._driving_disconnect_since = None
            return
        self._driving_disconnect_since = None
        if pos is not None:
            self._update_drive_metrics(pos)
        await self.flush_positions()

        d = self._active_drive
        self._active_drive = None
        end_iso = (pos.get("date") if pos else None) or (d.get("last_date") if use_last_frame else None) or _utc_now_iso()
        duration_min = _duration_minutes(d["start_date"], end_iso)
        distance = None
        if d.get("start_km") is not None and d.get("end_km") is not None:
            distance = round(max(0.0, float(d["end_km"]) - float(d["start_km"])), 3)
        out_avg = round(sum(d["outside_temps"]) / len(d["outside_temps"]), 2) if d["outside_temps"] else None
        in_avg = round(sum(d["inside_temps"]) / len(d["inside_temps"]), 2) if d["inside_temps"] else None
        # P0-6: network/geocode resolution strictly BEFORE acquiring DB write lock
        start_addr_id = d.get("start_address_id")
        start_gf_id = d.get("start_geofence_id")
        if start_addr_id is None and start_gf_id is None:
            first_gps = self._conn.execute(
                """
                SELECT latitude, longitude
                FROM positions
                WHERE drive_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL
                ORDER BY date ASC, id ASC
                LIMIT 1
                """,
                (d["id"],),
            ).fetchone()
            if first_gps is not None:
                s_addr, s_gf = await self._resolve_address_and_geofence(
                    float(first_gps["latitude"]), float(first_gps["longitude"])
                )
                start_addr_id = s_addr
                start_gf_id = int(s_gf["id"]) if s_gf and s_gf.get("id") is not None else None

        end_addr_id, end_gf = await self._resolve_address_and_geofence(d.get("last_lat"), d.get("last_lng"))
        end_gf_id = int(end_gf["id"]) if end_gf and end_gf.get("id") is not None else None

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                pos_row = self._conn.execute(
                    "SELECT MIN(id) AS s_id, MAX(id) AS e_id FROM positions WHERE drive_id = ?",
                    (d["id"],),
                ).fetchone()
                start_pos_id = pos_row["s_id"] if pos_row else None
                end_pos_id = pos_row["e_id"] if pos_row else None
                self._conn.execute(
                    """
                    UPDATE drives SET
                        end_date = ?, outside_temp_avg = ?, speed_max = ?, power_max = ?, power_min = ?,
                        end_ideal_range_km = ?, end_km = ?, distance = ?, duration_min = ?,
                        inside_temp_avg = ?, start_address_id = COALESCE(start_address_id, ?),
                        start_geofence_id = COALESCE(start_geofence_id, ?),
                        end_address_id = ?, end_rated_range_km = ?,
                        start_position_id = ?, end_position_id = ?, end_geofence_id = ?
                    WHERE id = ?
                    """,
                    (
                        end_iso,
                        out_avg,
                        d.get("speed_max"),
                        d.get("power_max"),
                        d.get("power_min"),
                        d.get("end_ideal_range_km"),
                        d.get("end_km"),
                        distance,
                        duration_min,
                        in_avg,
                        start_addr_id,
                        start_gf_id,
                        end_addr_id,
                        d.get("end_rated_range_km"),
                        start_pos_id,
                        end_pos_id,
                        end_gf_id,
                        d["id"],
                    ),
                )
                day = _utc_day_from_iso(d["start_date"])
                self._conn.execute(
                    """
                    INSERT INTO daily_metrics (
                        day, car_id, drive_count, distance_km, drive_duration_min,
                        max_speed, avg_outside_temp, end_odometer_km
                    ) VALUES (?, ?, 1, ?, ?, ?, ?, ?)
                    ON CONFLICT(day, car_id) DO UPDATE SET
                        drive_count = daily_metrics.drive_count + 1,
                        distance_km = ROUND(daily_metrics.distance_km + excluded.distance_km, 3),
                        drive_duration_min = daily_metrics.drive_duration_min + excluded.drive_duration_min,
                        max_speed = MAX(COALESCE(daily_metrics.max_speed, 0), COALESCE(excluded.max_speed, 0)),
                        end_odometer_km = COALESCE(excluded.end_odometer_km, daily_metrics.end_odometer_km)
                    """,
                    (
                        day,
                        self._car_id,
                        distance or 0.0,
                        duration_min,
                        d.get("speed_max"),
                        out_avg,
                        d.get("end_km"),
                    ),
                )
                self._conn.commit()
        try:
            from backend.energy_precompute import upsert_drive_energy_stats

            upsert_drive_energy_stats(self._conn, self._car_id, [int(d["id"])])
        except Exception as exc:  # pragma: no cover - precompute must never break the collector
            logger.debug("drive energy stats precompute ignored error: %s", exc)
        audit_hint: str | None = None
        try:
            audit_hint = self._run_drive_odometer_audit(d, distance)
        except Exception as exc:  # pragma: no cover - audit must never break the collector
            logger.debug("drive odometer audit ignored error: %s", exc)
        if (distance or 0.0) >= 0.2 or duration_min >= 1:
            notify_kwargs: dict[str, Any] = {
                "distance_km": distance,
                "duration_min": duration_min,
                "start_rated_km": d.get("start_rated_range_km"),
                "end_rated_km": d.get("end_rated_range_km"),
                "end_battery_level": (pos.get("battery_level") if pos else self._last_battery_level),
            }
            if audit_hint:
                notify_kwargs["audit_hint"] = audit_hint
            self._emit_notify("on_drive_finished", **notify_kwargs)

    def _run_drive_odometer_audit(self, d: Mapping[str, Any], distance: float | None) -> str | None:
        """Live self-check after a drive is persisted: log + hint when a gap/deviation >= 0.5 km.

        Read-only: one indexed ``drives`` point lookup, never touches ``positions``.
        """
        from backend import drive_audit

        res = drive_audit.finish_check(
            self._conn, self._car_id, int(d["id"]), d.get("start_km"), d.get("end_km"), distance
        )
        if not res.get("alert"):
            return None
        gap = res.get("gap_before_km") or 0.0
        diff = res.get("odo_diff_km") or 0.0
        parts: list[str] = []
        total = 0.0
        if res.get("has_gap_before") and gap >= drive_audit.AUDIT_ALERT_KM:
            parts.append(f"行程前漏计 +{gap:.2f} km")
            total += gap
        if res.get("has_odo_diff") and abs(diff) >= drive_audit.AUDIT_ALERT_KM:
            parts.append(f"单程表显偏差 {diff:+.2f} km")
            total += abs(diff)
        self._log_event(
            "WARNING",
            "drive_odometer_audit",
            "里程审计：起 {} km → 止 {} km，本程记录 {} km；{}".format(
                d.get("start_km"), d.get("end_km"), distance, "，".join(parts) or "存在偏差"
            ),
            meta={
                "drive_id": int(d["id"]),
                "start_km": d.get("start_km"),
                "end_km": d.get("end_km"),
                "recorded_km": distance,
                "prev_end_km": res.get("prev_end_km"),
                "gap_before_km": res.get("gap_before_km"),
                "odo_diff_km": res.get("odo_diff_km"),
            },
        )
        return f"⚠️ 里程审计：本程前/内存在 +{total:.1f} km 未记录里程"

    async def _probe_light_state(self) -> str:
        """Non-waking light probe; returns online/asleep/offline/unknown. Re-raises rate-limit/auth errors."""
        try:
            probe = await self._fetch_vehicle_list_item()
        except (RateLimitError, TokenInvalidError):
            raise
        except Exception:
            return "unknown"
        if probe is None:
            return "unknown"
        st = str(probe.get("state") or "offline").strip().lower()
        return st if st in ("online", "asleep", "offline") else "unknown"

    async def _driving_disconnect_decide(self, probe_state: str, reason: str) -> float | None:
        """Decide how to treat a driving-state disconnect (HTTP 408 / network error).

        Returns the next poll wait (stay in grace, keep the drive open) or ``None`` when the
        drive must be finalized (asleep / grace exhausted).
        """
        now_m = time.monotonic()
        if self._driving_disconnect_since is None:
            self._driving_disconnect_since = now_m
            self._log_event(
                "WARNING",
                "driving_disconnect_grace",
                f"行驶中遥测中断（{reason}），轻检={probe_state}，进入 {int(self.driving_disconnect_grace)}s 宽限，保持当前行程开启",
                meta={"probe_state": probe_state, "reason": reason},
            )
        elapsed = now_m - self._driving_disconnect_since
        if probe_state == "asleep":
            return None
        if elapsed >= self.driving_disconnect_grace:
            return None
        if probe_state == "online":
            self._driving_grace_mode = "online"
            await self._start_streaming()
            return self.driving_grace_online_retry
        # offline / unknown: light probes only, never vehicle_data
        self._driving_grace_mode = "offline"
        return self.driving_grace_offline_probe

    async def _driving_grace_prepoll(self) -> float | None:
        """While in offline-grace, probe with the light endpoint only. ``None`` = proceed to vehicle_data."""
        if (
            self._driving_disconnect_since is None
            or self._driving_grace_mode != "offline"
            or self._active_drive is None
        ):
            return None
        p_state = await self._probe_light_state()
        if p_state == "online":
            self._driving_grace_mode = "online"
            self._log_event("INFO", "driving_disconnect_probe_online", "宽限期内轻检恢复 online，拉取一次 vehicle_data")
            return None
        wait = await self._driving_disconnect_decide(p_state, "offline_grace_probe")
        if wait is not None:
            return wait
        await self._finalize_driving_disconnect(p_state)
        return self.asleep_poll_interval

    async def _finalize_driving_disconnect(self, probe_state: str) -> None:
        """Grace exhausted / asleep: close the drive on the last valid frame and fall back to normal state machine."""
        await self._stop_streaming()
        await self._finish_drive(use_last_frame=True)
        await self._finish_charge()
        self._pending_external_wake = None
        self._close_active_external_wake(end_time=_utc_now_iso(), reason=f"driving_disconnect_{probe_state}")
        self._idle_started_at = None
        self._idle_seconds = 0.0
        self._sleep_wait_started_mono = None
        self._sleep_wait_started_iso = None
        self._last_block_reasons = ()
        self._last_error = None
        if probe_state == "online":
            self._record_state_transition("online", reason="driving disconnect grace expired, probe online")
        elif probe_state == "asleep":
            self._record_state_transition("asleep", reason="driving disconnect: light probe asleep")
        else:
            self._record_state_transition("offline", reason="driving disconnect grace expired")

    async def _start_charge(self, vdata: Mapping[str, Any], pos: dict[str, Any]) -> None:
        now = pos["date"]
        charge_st = vdata.get("charge_state") or {}
        lat = pos.get("latitude")
        lng = pos.get("longitude")
        fallback_pos_id: int | None = None
        if lat is None or lng is None:
            if self._active_drive and self._active_drive.get("last_lat") is not None and self._active_drive.get("last_lng") is not None:
                lat = self._active_drive.get("last_lat")
                lng = self._active_drive.get("last_lng")
            if lat is None or lng is None:
                fb_row = self._conn.execute(
                    """
                    SELECT id, latitude, longitude
                    FROM positions
                    WHERE car_id = ?
                      AND latitude IS NOT NULL AND longitude IS NOT NULL
                      AND date >= datetime(?, '-15 minutes')
                      AND date <= datetime(?, '+2 minutes')
                    ORDER BY date DESC
                    LIMIT 1
                    """,
                    (self._car_id, now, now),
                ).fetchone()
                if fb_row is not None:
                    fallback_pos_id = int(fb_row["id"])
                    lat = float(fb_row["latitude"])
                    lng = float(fb_row["longitude"])
        # P0-6: network/geocode resolution strictly BEFORE acquiring DB write lock
        addr_id, gf = await self._resolve_address_and_geofence(lat, lng)
        gf_id = int(gf["id"]) if gf and gf.get("id") is not None else None

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                cur = self._conn.execute(
                    """
                    INSERT INTO charging_processes (
                        start_date, start_ideal_range_km, start_battery_level,
                        car_id, address_id, position_id, start_rated_range_km, geofence_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        pos.get("ideal_battery_range_km"),
                        pos.get("battery_level"),
                        self._car_id,
                        addr_id,
                        fallback_pos_id,
                        pos.get("rated_battery_range_km"),
                        gf_id,
                    ),
                )
                proc_id = int(cur.lastrowid or 0)
                self._conn.commit()

        self._active_charge = {
            "id": proc_id,
            "start_date": now,
            "lat": lat,
            "lng": lng,
            "position_id": fallback_pos_id,
            "geofence": gf,
            "energy_added": _to_float(charge_st.get("charge_energy_added")) or 0.0,
            "fast_charger": bool(charge_st.get("fast_charger_present")),
            "outside_temps": [pos["outside_temp"]] if pos.get("outside_temp") is not None else [],
            "end_battery_level": pos.get("battery_level"),
            "end_ideal_range_km": pos.get("ideal_battery_range_km"),
            "end_rated_range_km": pos.get("rated_battery_range_km"),
        }
        await self._record_charge_sample(vdata, pos)
        self._emit_notify(
            "on_charge_started",
            battery_level=pos.get("battery_level"),
            rated_range_km=pos.get("rated_battery_range_km"),
            fast_charger=bool(charge_st.get("fast_charger_present")),
            charger_power=_to_float(charge_st.get("charger_power")),
        )

    async def _record_charge_sample(self, vdata: Mapping[str, Any], pos: dict[str, Any]) -> None:
        if not self._active_charge:
            return
        c = self._active_charge
        charge_st = vdata.get("charge_state") or {}
        added = _to_float(charge_st.get("charge_energy_added"))
        if added is not None:
            c["energy_added"] = max(float(c["energy_added"]), added)
        if charge_st.get("fast_charger_present"):
            c["fast_charger"] = True
        if pos.get("outside_temp") is not None:
            c["outside_temps"].append(float(pos["outside_temp"]))
        if pos.get("battery_level") is not None:
            c["end_battery_level"] = pos["battery_level"]
        if pos.get("ideal_battery_range_km") is not None:
            c["end_ideal_range_km"] = pos["ideal_battery_range_km"]
        if pos.get("rated_battery_range_km") is not None:
            c["end_rated_range_km"] = pos["rated_battery_range_km"]

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                self._conn.execute(
                    """
                    INSERT INTO charges (
                        date, battery_heater_on, battery_level, charge_energy_added,
                        charger_actual_current, charger_phases, charger_pilot_current,
                        charger_power, charger_voltage, fast_charger_present,
                        conn_charge_cable, fast_charger_brand, fast_charger_type,
                        ideal_battery_range_km, not_enough_power_to_heat, outside_temp,
                        charging_process_id, battery_heater, battery_heater_no_power,
                        rated_battery_range_km, usable_battery_level
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pos["date"],
                        pos.get("battery_heater_on"),
                        pos.get("battery_level"),
                        added,
                        _to_int(charge_st.get("charger_actual_current")),
                        _to_int(charge_st.get("charger_phases")),
                        _to_int(charge_st.get("charger_pilot_current")),
                        _to_int(charge_st.get("charger_power")),
                        _to_int(charge_st.get("charger_voltage")),
                        _to_int_bool(charge_st.get("fast_charger_present")),
                        charge_st.get("conn_charge_cable"),
                        charge_st.get("fast_charger_brand"),
                        charge_st.get("fast_charger_type"),
                        pos.get("ideal_battery_range_km"),
                        _to_int_bool(charge_st.get("not_enough_power_to_heat")),
                        pos.get("outside_temp"),
                        c["id"],
                        pos.get("battery_heater"),
                        pos.get("battery_heater_no_power"),
                        pos.get("rated_battery_range_km"),
                        pos.get("usable_battery_level"),
                    ),
                )
                self._conn.commit()

    async def _finish_charge(
        self,
        vdata: Mapping[str, Any] | None = None,
        pos: dict[str, Any] | None = None,
        end_date_override: str | None = None,
    ) -> float:
        if not self._active_charge:
            return 0.0
        if vdata is not None and pos is not None:
            await self._record_charge_sample(vdata, pos)

        c = self._active_charge
        self._active_charge = None
        end_iso = end_date_override or (pos.get("date") if pos else None) or _utc_now_iso()
        duration_min = _duration_minutes(c["start_date"], end_iso)
        out_avg = round(sum(c["outside_temps"]) / len(c["outside_temps"]), 2) if c["outside_temps"] else None
        energy_added = round(float(c.get("energy_added") or 0.0), 4)

        # P0-7: integrate real AC/DC input energy across recorded charge samples
        sample_rows = [
            dict(r)
            for r in self._conn.execute(
                """
                SELECT date, charger_voltage, charger_actual_current, charger_phases,
                       charger_power, fast_charger_present
                FROM charges
                WHERE charging_process_id = ?
                ORDER BY date ASC, id ASC
                """,
                (c["id"],),
            ).fetchall()
        ]
        energy_used = calculate_charge_energy_used(
            sample_rows,
            energy_added,
            is_fast_charger=bool(c.get("fast_charger")),
        )

        c_lat = c.get("lat")
        c_lng = c.get("lng")
        fallback_pos_id = c.get("position_id")
        if (c_lat is None or c_lng is None) and pos is not None:
            if pos.get("latitude") is not None and pos.get("longitude") is not None:
                c_lat = pos.get("latitude")
                c_lng = pos.get("longitude")
        if c_lat is None or c_lng is None:
            fb_row = self._conn.execute(
                """
                SELECT id, latitude, longitude
                FROM positions
                WHERE car_id = ?
                  AND latitude IS NOT NULL AND longitude IS NOT NULL
                  AND date >= datetime(?, '-15 minutes')
                  AND date <= datetime(?, '+2 minutes')
                ORDER BY date DESC
                LIMIT 1
                """,
                (self._car_id, c["start_date"], end_iso),
            ).fetchone()
            if fb_row is not None:
                fallback_pos_id = fallback_pos_id or int(fb_row["id"])
                c_lat = float(fb_row["latitude"])
                c_lng = float(fb_row["longitude"])

        geofences = self._load_geofences()
        gf = match_geofence(c_lat, c_lng, geofences) or c.get("geofence")
        gf_id = int(gf["id"]) if gf and gf.get("id") is not None else None

        rt_settings = self._get_runtime_settings()
        default_rate = float(rt_settings.get("default_electricity_rate") or 0.52)
        tz_name = str(rt_settings.get("timezone") or self.config.timezone or "Asia/Shanghai")
        car_cfg = self._get_car_settings()

        billing_energy = energy_used if (energy_used is not None and energy_used > 0) else energy_added
        if car_cfg.get("free_supercharging") and c.get("fast_charger"):
            cost = 0.0
        else:
            cost = calc_tou_cost(
                c["start_date"],
                end_iso,
                billing_energy,
                gf,
                default_rate=default_rate,
                timezone_name=tz_name,
            )

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                self._conn.execute(
                    """
                    UPDATE charging_processes SET
                        end_date = ?, charge_energy_added = ?, end_ideal_range_km = ?,
                        end_battery_level = ?, duration_min = ?, outside_temp_avg = ?,
                        end_rated_range_km = ?, geofence_id = ?, position_id = COALESCE(position_id, ?),
                        charge_energy_used = ?, cost = ?
                    WHERE id = ?
                    """,
                    (
                        end_iso,
                        energy_added,
                        c.get("end_ideal_range_km"),
                        c.get("end_battery_level"),
                        duration_min,
                        out_avg,
                        c.get("end_rated_range_km"),
                        gf_id,
                        fallback_pos_id,
                        energy_used,
                        cost,
                        c["id"],
                    ),
                )
                day = _utc_day_from_iso(c["start_date"])
                self._conn.execute(
                    """
                    INSERT INTO daily_metrics (
                        day, car_id, energy_added_kwh, charge_cost, charge_duration_min
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(day, car_id) DO UPDATE SET
                        energy_added_kwh = ROUND(daily_metrics.energy_added_kwh + excluded.energy_added_kwh, 3),
                        charge_cost = ROUND(daily_metrics.charge_cost + excluded.charge_cost, 4),
                        charge_duration_min = daily_metrics.charge_duration_min + excluded.charge_duration_min
                    """,
                    (day, self._car_id, energy_added, cost, duration_min),
                )
                # Sync a silent post-charge positions snapshot (drive_id = NULL) so positions
                # watermark never lags behind charges after transitioning back to online.
                try:
                    last_chg_sample = self._conn.execute(
                        """
                        SELECT battery_level, usable_battery_level, rated_battery_range_km,
                               ideal_battery_range_km, outside_temp, battery_heater_on
                        FROM charges
                        WHERE charging_process_id = ?
                        ORDER BY date DESC, id DESC
                        LIMIT 1
                        """,
                        (c["id"],),
                    ).fetchone()
                    last_pos_ref = self._conn.execute(
                        """
                        SELECT odometer, latitude, longitude, inside_temp, is_climate_on,
                               tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr
                        FROM positions
                        WHERE car_id = ? AND date <= ?
                        ORDER BY date DESC, id DESC
                        LIMIT 1
                        """,
                        (self._car_id, end_iso),
                    ).fetchone()
                    snap_bat = (
                        c.get("end_battery_level")
                        if c.get("end_battery_level") is not None
                        else (last_chg_sample["battery_level"] if last_chg_sample else (pos.get("battery_level") if pos else None))
                    )
                    snap_usable = (
                        last_chg_sample["usable_battery_level"]
                        if (last_chg_sample and last_chg_sample["usable_battery_level"] is not None)
                        else (pos.get("usable_battery_level") if pos else None)
                    )
                    snap_rated = (
                        c.get("end_rated_range_km")
                        if c.get("end_rated_range_km") is not None
                        else (last_chg_sample["rated_battery_range_km"] if last_chg_sample else (pos.get("rated_battery_range_km") if pos else None))
                    )
                    snap_ideal = (
                        c.get("end_ideal_range_km")
                        if c.get("end_ideal_range_km") is not None
                        else (last_chg_sample["ideal_battery_range_km"] if last_chg_sample else (pos.get("ideal_battery_range_km") if pos else None))
                    )
                    snap_out = (
                        pos.get("outside_temp")
                        if (pos and pos.get("outside_temp") is not None)
                        else (last_chg_sample["outside_temp"] if last_chg_sample else None)
                    )
                    snap_in = (
                        pos.get("inside_temp")
                        if (pos and pos.get("inside_temp") is not None)
                        else (last_pos_ref["inside_temp"] if last_pos_ref else None)
                    )
                    snap_odo = (
                        pos.get("odometer")
                        if (pos and pos.get("odometer") is not None)
                        else (last_pos_ref["odometer"] if last_pos_ref else None)
                    )
                    snap_lat = c_lat if c_lat is not None else (last_pos_ref["latitude"] if last_pos_ref else None)
                    snap_lng = c_lng if c_lng is not None else (last_pos_ref["longitude"] if last_pos_ref else None)
                    snap_heater = (
                        last_chg_sample["battery_heater_on"]
                        if (last_chg_sample and last_chg_sample["battery_heater_on"] is not None)
                        else (pos.get("battery_heater_on") if pos else None)
                    )
                    self._conn.execute(
                        """
                        INSERT INTO positions (
                            date, car_id, drive_id, latitude, longitude, speed, power, odometer,
                            battery_level, usable_battery_level,
                            rated_battery_range_km, ideal_battery_range_km,
                            outside_temp, inside_temp, is_climate_on, battery_heater_on,
                            tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr
                        ) VALUES (?, ?, NULL, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            end_iso,
                            self._car_id,
                            snap_lat,
                            snap_lng,
                            snap_odo,
                            snap_bat,
                            snap_usable,
                            snap_rated,
                            snap_ideal,
                            snap_out,
                            snap_in,
                            pos.get("is_climate_on") if pos else (last_pos_ref["is_climate_on"] if last_pos_ref else None),
                            snap_heater,
                            last_pos_ref["tpms_pressure_fl"] if last_pos_ref else None,
                            last_pos_ref["tpms_pressure_fr"] if last_pos_ref else None,
                            last_pos_ref["tpms_pressure_rl"] if last_pos_ref else None,
                            last_pos_ref["tpms_pressure_rr"] if last_pos_ref else None,
                        ),
                    )
                except Exception as snap_exc:
                    logger.warning("Post-charge positions snapshot skipped: %s", snap_exc)
                self._conn.commit()
        if energy_added > 0 or duration_min >= 1:
            self._emit_notify(
                "on_charge_finished",
                battery_level=c.get("end_battery_level"),
                energy_added=energy_added,
                cost=cost,
                duration_min=duration_min,
            )
        return cost

    async def _handle_software_update(self, vdata: Mapping[str, Any]) -> bool:
        veh_st = vdata.get("vehicle_state") or {}
        sw = veh_st.get("software_update") or {}
        sw_status = str(sw.get("status") or "").strip().lower()
        version = str(sw.get("version") or veh_st.get("car_version") or "").strip()
        is_installing = sw_status == "installing"
        now = _utc_now_iso()

        if is_installing:
            if self._active_update is None:
                async with DB_WRITE_LOCK:
                    with DB_THREAD_LOCK:
                        cur = self._conn.execute(
                            "INSERT INTO updates (start_date, end_date, version, car_id) VALUES (?, NULL, ?, ?)",
                            (now, version, self._car_id),
                        )
                        upd_id = int(cur.lastrowid or 0)
                        self._conn.commit()
                self._active_update = {"id": upd_id, "version": version}
            return True

        if self._active_update is not None:
            upd_id = self._active_update["id"]
            final_ver = str(veh_st.get("car_version") or self._active_update.get("version") or version)
            self._active_update = None
            async with DB_WRITE_LOCK:
                with DB_THREAD_LOCK:
                    self._conn.execute(
                        "UPDATE updates SET end_date = ?, version = ? WHERE id = ?",
                        (now, final_ver, upd_id),
                    )
                    self._conn.commit()
            try:
                asyncio.create_task(self._archive_official_ota_notes_bg())
            except Exception:
                pass
        return False

    async def _archive_official_ota_notes_bg(self) -> None:
        """Best-effort background archival of official Tesla release notes after an OTA finishes."""
        try:
            from backend import ota_notes
            from backend.database import get_conn

            def _run() -> None:
                c = get_conn(self._db_path)
                try:
                    ota_notes.sync_official_release_notes(c, db_path=self._db_path, car_id=self._car_id)
                finally:
                    c.close()

            await asyncio.to_thread(_run)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Streaming Frame Validation & Exponential Backoff Reconnect (P0-3)
    # ------------------------------------------------------------------

    def _parse_stream_frame(self, raw: Any) -> dict[str, Any] | None:
        """Strictly validate a Tesla WebSocket streaming frame; drop garbled/invalid frames safely."""
        if not isinstance(raw, (str, bytes)):
            self._stream_dropped_frames += 1
            return None
        try:
            msg = json.loads(raw)
        except Exception:
            self._stream_dropped_frames += 1
            logger.debug("Dropped non-JSON streaming frame")
            return None
        if not isinstance(msg, Mapping):
            self._stream_dropped_frames += 1
            return None

        msg_type = str(msg.get("msg_type") or "")
        if msg_type != "data:update":
            return None

        val = msg.get("value")
        if not isinstance(val, str) or not val.strip():
            self._stream_dropped_frames += 1
            return None

        parts = [p.strip() for p in val.split(",")]
        if len(parts) < 12:
            self._stream_dropped_frames += 1
            logger.debug("Dropped short streaming frame (fields=%d)", len(parts))
            return None

        # parts: 0=ts, 1=speed, 2=odometer, 3=soc, 4=elevation, 5=est_heading,
        #        6=est_lat, 7=est_lng, 8=power, 9=shift_state, 10=range, 11=est_range[, 12=heading]
        ts_ms = _normalize_ts_ms(parts[0])
        if ts_ms <= 0:
            self._stream_dropped_frames += 1
            logger.debug("Dropped streaming frame with invalid timestamp: %r", parts[0])
            return None

        def _parse_opt_float(token: str) -> tuple[bool, float | None]:
            if token == "":
                return True, None
            try:
                f = float(token)
            except ValueError:
                return False, None
            if not math.isfinite(f):
                return False, None
            return True, f

        ok_spd, spd_mph = _parse_opt_float(parts[1])
        ok_odo, odo_mi = _parse_opt_float(parts[2])
        ok_soc, soc_val = _parse_opt_float(parts[3])
        ok_ele, ele_val = _parse_opt_float(parts[4])
        ok_lat, lat_val = _parse_opt_float(parts[6])
        ok_lng, lng_val = _parse_opt_float(parts[7])
        ok_pwr, pwr_val = _parse_opt_float(parts[8])
        ok_rng, rng_mi = _parse_opt_float(parts[10])
        ok_erng, erng_mi = _parse_opt_float(parts[11])

        if not all((ok_spd, ok_odo, ok_soc, ok_ele, ok_lat, ok_lng, ok_pwr, ok_rng, ok_erng)):
            self._stream_dropped_frames += 1
            logger.debug("Dropped streaming frame with non-finite/unparseable numeric field")
            return None

        shift_state = parts[9].upper()
        if shift_state not in _VALID_SHIFT_STATES:
            self._stream_dropped_frames += 1
            logger.debug("Dropped streaming frame with invalid shift_state=%r", shift_state)
            return None

        if (lat_val is None) != (lng_val is None):
            self._stream_dropped_frames += 1
            return None
        if lat_val is not None and lng_val is not None:
            if not (-90.0 <= lat_val <= 90.0 and -180.0 <= lng_val <= 180.0):
                self._stream_dropped_frames += 1
                logger.debug("Dropped streaming frame with out-of-range coords (%s, %s)", lat_val, lng_val)
                return None
            if lat_val == 0.0 and lng_val == 0.0:
                self._stream_dropped_frames += 1
                logger.debug("Dropped streaming frame with Null Island (0, 0)")
                return None

        if soc_val is not None and not (0.0 <= soc_val <= 100.0):
            self._stream_dropped_frames += 1
            return None
        if spd_mph is not None and not (0.0 <= spd_mph <= 300.0):
            self._stream_dropped_frames += 1
            return None

        frame_dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "ts_ms": ts_ms,
            "shift_state": shift_state,
            "position": {
                "date": frame_dt,
                "speed": int(round(spd_mph * _MILES_TO_KM)) if spd_mph is not None else None,
                "odometer": round(odo_mi * _MILES_TO_KM, 4) if odo_mi is not None else None,
                "battery_level": int(round(soc_val)) if soc_val is not None else None,
                "elevation": int(round(ele_val)) if ele_val is not None else None,
                "latitude": lat_val,
                "longitude": lng_val,
                "power": int(round(pwr_val)) if pwr_val is not None else None,
                "rated_battery_range_km": round(rng_mi * _MILES_TO_KM, 4) if rng_mi is not None else None,
                "est_battery_range_km": round(erng_mi * _MILES_TO_KM, 4) if erng_mi is not None else None,
                "car_id": self._car_id,
                "drive_id": self._active_drive["id"] if self._active_drive else None,
            },
        }

    async def _start_streaming(self) -> None:
        if websockets is None or self._vehicle_vid is None:
            return
        if self._auth_failed or self._rate_limit_remaining() > 0.0:
            return
        if self._stream_task is not None and not self._stream_task.done():
            return
        self._stream_task = asyncio.create_task(self._streaming_loop(), name="tesla-pulse-stream")

    async def _stop_streaming(self) -> None:
        if self._stream_task is not None and not self._stream_task.done():
            self._stream_task.cancel()
            try:
                await self._stream_task
            except asyncio.CancelledError:
                pass
        self._stream_task = None

    async def _streaming_loop(self) -> None:
        """Tesla WebSocket streaming with frame validation, exponential backoff, and smooth REST fallback."""
        if websockets is None or self._vehicle_vid is None:
            return

        ep = self._endpoints_for_region()
        ws_url = ep["streaming_url"]
        backoff = self.stream_backoff_base
        consecutive_failures = 0

        while self._running and self._enabled and not self._auth_failed and self._state == "driving":
            if self._rate_limit_remaining() > 0.0:
                self._log_event(
                    "WARNING",
                    "streaming_fallback",
                    "Rate limit gate active; exiting streaming loop to REST fallback",
                )
                return

            stream_opened = False
            try:
                token = await self._ensure_access_token()
                async with websockets.connect(ws_url, ping_interval=20, open_timeout=15) as ws:
                    sub_msg = {
                        "msg_type": "data:subscribe_oauth",
                        "token": token,
                        "value": _STREAM_FIELDS,
                        "tag": str(self._vehicle_vid),
                    }
                    await ws.send(json.dumps(sub_msg))
                    stream_opened = True
                    self._record_access_stat("stream_start", note="ws_connected")
                    self._log_event("INFO", "streaming", "Connected Tesla streaming WebSocket")

                    while self._running and self._enabled and not self._auth_failed and self._state == "driving":
                        if self._rate_limit_remaining() > 0.0:
                            return
                        raw = await asyncio.wait_for(ws.recv(), timeout=self.stream_recv_timeout)
                        parsed = self._parse_stream_frame(raw)
                        if parsed is None:
                            # Check for explicit streaming error message
                            if isinstance(raw, (str, bytes)):
                                try:
                                    peek = json.loads(raw)
                                    if isinstance(peek, Mapping) and peek.get("msg_type") == "data:error":
                                        raise RuntimeError(f"Streaming data:error: {peek.get('value')}")
                                except json.JSONDecodeError:
                                    pass
                            continue

                        # Valid frame received -> reset backoff and failure counters
                        backoff = self.stream_backoff_base
                        consecutive_failures = 0
                        ts_ms = int(parsed["ts_ms"])
                        self._last_stream_ts_ms = max(self._last_stream_ts_ms, ts_ms)
                        shift_st = str(parsed.get("shift_state") or "")
                        pos = parsed["position"]
                        if shift_st in ("D", "R", "N") or (pos.get("speed") or 0) > 0:
                            self._last_drive_state_ts_ms = max(self._last_drive_state_ts_ms, ts_ms)
                        self._update_drive_metrics(pos)
            except asyncio.CancelledError:
                raise
            except (TokenInvalidError, RateLimitError) as exc:
                self._log_event(
                    "WARNING",
                    "streaming_fallback",
                    f"Stopping streaming due to auth/rate-limit gate: {exc}",
                )
                return
            except Exception as exc:
                consecutive_failures += 1
                if consecutive_failures >= self.stream_max_failures:
                    self._log_event(
                        "WARNING",
                        "streaming_fallback",
                        f"Streaming failed {consecutive_failures} times consecutively, degrading to REST polling: {exc}",
                        meta={"consecutive_failures": consecutive_failures},
                    )
                    return

                wait_sec = backoff
                backoff = min(backoff * 2.0, self.stream_backoff_max)
                self._log_event(
                    "WARNING",
                    "streaming_reconnect",
                    f"Streaming disconnected (attempt {consecutive_failures}/{self.stream_max_failures}), retrying in {wait_sec:.1f}s: {exc}",
                    meta={"attempt": consecutive_failures, "backoff_sec": wait_sec},
                )
                await asyncio.sleep(wait_sec)
            finally:
                if stream_opened:
                    self._record_access_stat("stream_stop", note="ws_disconnected")

    # ------------------------------------------------------------------
    # State Machine Core Step (Directly Testable)
    # ------------------------------------------------------------------

    async def poll_once(self) -> float:
        """Execute a single anti-wake state machine tick and return next sleep interval (seconds)."""
        if self._auth_failed:
            if self._state != "auth_failed":
                self._record_state_transition("auth_failed", reason="token invalid")
            return self.asleep_poll_interval

        if not self._enabled or not self._refresh_token:
            if self._state != "paused":
                self._record_state_transition("paused", reason="collector disabled")
            return self.asleep_poll_interval

        remaining_rl = self._rate_limit_remaining()
        if remaining_rl > 0.0:
            return remaining_rl

        self._last_poll_at = _utc_now_iso()
        car_cfg = self._get_car_settings()

        # 0. Startup / re-enable lightweight probe (never wakes a sleeping vehicle)
        if self._needs_startup_probe:
            vehicle = await self._fetch_vehicle_list_item()
            if vehicle is None:
                return self.asleep_poll_interval
            self._needs_startup_probe = False
            v_state = str(vehicle.get("state") or "offline").strip().lower()
            if v_state in ("asleep", "offline"):
                self._pending_external_wake = None
                self._sync_state_from_probe(v_state, reason="startup light probe")
                return self.asleep_poll_interval
            self._sync_state_from_probe("online", reason="startup light probe")
            # Fall through to fetch full vehicle_data because vehicle is confirmed online

        # 1. asleep / offline / suspending: NEVER call vehicle_data! Only /api/1/vehicles
        woke_from_sleep_state: str | None = None
        if self._state in ("asleep", "offline", "suspending"):
            vehicle = await self._fetch_vehicle_list_item()
            if vehicle is None:
                return self.asleep_poll_interval

            v_state = str(vehicle.get("state") or "offline").strip().lower()
            if self._state == "suspending":
                if v_state in ("asleep", "offline"):
                    now_iso = _utc_now_iso()
                    now_mono = time.monotonic()
                    wait_ref = self._sleep_wait_started_mono or self._suspend_started_at or now_mono
                    dur_min = round(max(0.0, (now_mono - wait_ref) / 60.0), 2)
                    self._close_active_external_wake(end_time=now_iso, reason=f"entered {v_state}")
                    self._enqueue_wake_event(
                        {
                            "_op": "insert",
                            "car_id": self._car_id,
                            "event_type": "sleep_entered",
                            "start_time": self._sleep_wait_started_iso or now_iso,
                            "end_time": now_iso,
                            "duration_min": dur_min,
                            "start_battery_level": self._last_battery_level,
                            "end_battery_level": self._last_battery_level,
                            "start_usable_battery_level": self._last_usable_battery_level,
                            "end_usable_battery_level": self._last_usable_battery_level,
                            "block_reasons": None,
                            "is_suspected_external": 0,
                            "summary": f"车辆成功进入{v_state}休眠，入睡耗时 {dur_min:.1f} 分钟",
                        }
                    )
                    self._suspend_started_at = None
                    self._idle_started_at = None
                    self._idle_seconds = 0.0
                    self._sleep_wait_started_mono = None
                    self._sleep_wait_started_iso = None
                    self._last_block_reasons = ()
                    self._record_state_transition(v_state, reason="vehicle entered sleep during suspend")
                    return self.asleep_poll_interval
                elapsed_suspend = (
                    time.monotonic() - self._suspend_started_at if self._suspend_started_at is not None else 0.0
                )
                if elapsed_suspend >= car_cfg["suspend_min"] * 60:
                    self._pending_external_wake = {
                        "start_time": _utc_now_iso(),
                        "prev_state": "suspending",
                        "start_battery_level": self._last_battery_level,
                        "start_usable_battery_level": self._last_usable_battery_level,
                    }
                    self._suspend_started_at = None
                    self._idle_started_at = None
                    self._idle_seconds = 0.0
                    self._record_state_transition("online", reason="suspend window expired, re-evaluating")
                    return self.online_poll_interval
                return self.asleep_poll_interval

            # Currently asleep or offline
            if v_state in ("asleep", "offline"):
                if v_state != self._state:
                    self._record_state_transition(v_state, reason="vehicle list check")
                return self.asleep_poll_interval

            # Vehicle woke up externally while we only ran light checks -> mark pending audit
            # and fall through to fetch the first vehicle_data frame immediately (no 15s blind wait).
            # Defer recording "online" state until the first frame succeeds so stale light-probe
            # cache (immediate HTTP 408) produces zero state oscillation or phantom online rows.
            woke_from_sleep_state = self._state
            self._pending_external_wake = {
                "start_time": _utc_now_iso(),
                "prev_state": self._state,
                "start_battery_level": self._last_battery_level,
                "start_usable_battery_level": self._last_usable_battery_level,
            }
            self._idle_started_at = None
            self._idle_seconds = 0.0

        # 2. Active states (online / driving / charging / updating): poll vehicle_data
        in_drive_grace = self._state == "driving" and self._active_drive is not None
        if in_drive_grace:
            grace_wait = await self._driving_grace_prepoll()
            if grace_wait is not None:
                return grace_wait
        try:
            vdata = await self._fetch_vehicle_data()
        except _NETWORK_ERRORS as exc:
            if not in_drive_grace:
                if woke_from_sleep_state is not None:
                    self._pending_external_wake = None
                raise
            p_state = await self._probe_light_state()
            wait = await self._driving_disconnect_decide(p_state, f"network:{type(exc).__name__}")
            if wait is not None:
                return wait
            await self._finalize_driving_disconnect(p_state)
            return self.asleep_poll_interval if p_state != "online" else self.online_poll_interval
        except VehicleUnavailableError:
            if in_drive_grace:
                # Driving-state HTTP 408: never close the drive immediately (tunnel / weak signal).
                p_state = await self._probe_light_state()
                wait = await self._driving_disconnect_decide(p_state, "http_408")
                if wait is not None:
                    return wait
                await self._finalize_driving_disconnect(p_state)
                return self.asleep_poll_interval if p_state != "online" else self.online_poll_interval
            # HTTP 408 means car entered sleep or went offline — confirm via light probe, NOT an error!
            confirmed_state = "offline"
            try:
                probe = await self._fetch_vehicle_list_item()
                if probe is not None:
                    p_state = str(probe.get("state") or "offline").strip().lower()
                    confirmed_state = p_state if p_state in ("asleep", "offline") else "offline"
            except (RateLimitError, TokenInvalidError):
                raise
            except Exception:
                confirmed_state = "offline"

            await self._stop_streaming()
            await self._finish_drive()
            await self._finish_charge()
            now_iso = _utc_now_iso()
            self._pending_external_wake = None
            self._close_active_external_wake(end_time=now_iso, reason=f"http_408_confirmed_{confirmed_state}")
            if self._sleep_wait_started_mono is not None:
                dur_min = round(max(0.0, (time.monotonic() - self._sleep_wait_started_mono) / 60.0), 2)
                self._enqueue_wake_event(
                    {
                        "_op": "insert",
                        "car_id": self._car_id,
                        "event_type": "sleep_entered",
                        "start_time": self._sleep_wait_started_iso or now_iso,
                        "end_time": now_iso,
                        "duration_min": dur_min,
                        "start_battery_level": self._last_battery_level,
                        "end_battery_level": self._last_battery_level,
                        "start_usable_battery_level": self._last_usable_battery_level,
                        "end_usable_battery_level": self._last_usable_battery_level,
                        "block_reasons": None,
                        "is_suspected_external": 0,
                        "summary": f"车辆返回 408 并经轻检确认进入{confirmed_state}，入睡耗时 {dur_min:.1f} 分钟",
                    }
                )
            self._idle_started_at = None
            self._idle_seconds = 0.0
            self._sleep_wait_started_mono = None
            self._sleep_wait_started_iso = None
            self._last_block_reasons = ()
            self._last_error = None
            self._record_state_transition(
                confirmed_state,
                reason="vehicle_data HTTP 408 confirmed via light probe",
            )
            return self.asleep_poll_interval
        except Exception:
            if woke_from_sleep_state is not None:
                self._pending_external_wake = None
            raise
        if self._driving_disconnect_since is not None:
            lost_s = time.monotonic() - self._driving_disconnect_since
            self._driving_disconnect_since = None
            self._driving_grace_mode = "online"
            self._log_event(
                "INFO",
                "driving_disconnect_recovered",
                f"行驶中遥测在宽限期内恢复（中断约 {lost_s:.0f}s），无缝续接/收尾当前行程",
                meta={"lost_sec": round(lost_s, 1)},
            )
        top_state = str(vdata.get("state") or "online").strip().lower()
        if top_state in ("asleep", "offline"):
            await self._stop_streaming()
            await self._finish_drive()
            await self._finish_charge()
            now_iso = _utc_now_iso()
            self._pending_external_wake = None
            self._close_active_external_wake(end_time=now_iso, reason=f"reported {top_state}")
            if self._sleep_wait_started_mono is not None:
                dur_min = round(max(0.0, (time.monotonic() - self._sleep_wait_started_mono) / 60.0), 2)
                self._enqueue_wake_event(
                    {
                        "_op": "insert",
                        "car_id": self._car_id,
                        "event_type": "sleep_entered",
                        "start_time": self._sleep_wait_started_iso or now_iso,
                        "end_time": now_iso,
                        "duration_min": dur_min,
                        "start_battery_level": self._last_battery_level,
                        "end_battery_level": self._last_battery_level,
                        "start_usable_battery_level": self._last_usable_battery_level,
                        "end_usable_battery_level": self._last_usable_battery_level,
                        "block_reasons": None,
                        "is_suspected_external": 0,
                        "summary": f"车辆成功进入{top_state}休眠，入睡耗时 {dur_min:.1f} 分钟",
                    }
                )
            self._idle_started_at = None
            self._idle_seconds = 0.0
            self._sleep_wait_started_mono = None
            self._sleep_wait_started_iso = None
            self._last_block_reasons = ()
            self._record_state_transition(top_state, reason="vehicle reported asleep/offline")
            return self.asleep_poll_interval

        if woke_from_sleep_state is not None:
            self._record_state_transition("online", reason="vehicle online in /api/1/vehicles")

        pos = self._extract_position(vdata)
        if pos.get("battery_level") is not None:
            self._last_battery_level = float(pos["battery_level"])
        if pos.get("usable_battery_level") is not None:
            self._last_usable_battery_level = float(pos["usable_battery_level"])

        drive_st = vdata.get("drive_state") or {}
        charge_st = vdata.get("charge_state") or {}
        veh_st = vdata.get("vehicle_state") or {}
        shift = drive_st.get("shift_state")
        speed_kph = pos.get("speed") or 0
        charging_state = str(charge_st.get("charging_state") or "")
        is_user_present = bool(veh_st.get("is_user_present"))

        rest_ts_ms = (
            _normalize_ts_ms(drive_st.get("timestamp"))
            or _normalize_ts_ms(veh_st.get("timestamp"))
            or _normalize_ts_ms(vdata.get("timestamp"))
        )

        is_updating = await self._handle_software_update(vdata)
        is_driving = (shift in ("D", "R", "N")) or (speed_kph > 0)
        is_charging = charging_state == "Charging"

        # Read-only abnormal parked drain observation (non-sentry, non-preheat, >=2% SOC drop)
        if self._parked_snapshot is not None:
            snap = self._parked_snapshot
            self._parked_snapshot = None
            cur_soc = pos.get("battery_level")
            clim_st = vdata.get("climate_state") or {}
            is_sentry = bool(veh_st.get("sentry_mode"))
            is_precond = bool(clim_st.get("is_preconditioning")) or bool(clim_st.get("is_climate_on"))
            if (
                cur_soc is not None
                and not is_driving
                and not is_charging
                and not is_updating
                and not is_sentry
                and not is_precond
            ):
                drop_pct = float(snap["soc"]) - float(cur_soc)
                if drop_pct >= 2.0:
                    s_dt = _parse_iso_dt(snap.get("ts"))
                    e_dt = _parse_iso_dt(pos.get("date") or _utc_now_iso())
                    dur_m = (
                        round(max(0.0, (e_dt - s_dt).total_seconds() / 60.0), 1)
                        if (s_dt and e_dt)
                        else None
                    )
                    self._emit_notify(
                        "on_abnormal_drain",
                        drop_pct=drop_pct,
                        start_soc=float(snap["soc"]),
                        end_soc=float(cur_soc),
                        duration_min=dur_m,
                    )

        # P0-5: Ignore stale REST parked/idle response that predates latest active driving stream frame
        if (
            self._active_drive is not None
            and not is_driving
            and not is_charging
            and not is_updating
            and rest_ts_ms > 0
            and self._last_drive_state_ts_ms > 0
            and rest_ts_ms < self._last_drive_state_ts_ms
        ):
            self._log_event(
                "DEBUG",
                "stale_rest_ignored",
                "Ignored stale REST parked response older than latest streaming driving frame",
                meta={
                    "rest_ts_ms": rest_ts_ms,
                    "last_drive_state_ts_ms": self._last_drive_state_ts_ms,
                },
            )
            return self.driving_poll_interval

        if is_updating:
            archive_trigger = (
                "drive_end"
                if self._active_drive is not None
                else ("charge_end" if self._active_charge is not None else None)
            )
            self._maybe_archive_raw_telemetry(vdata, trigger_reason=archive_trigger, ts=pos.get("date"))
            await self._stop_streaming()
            await self._finish_drive(pos)
            await self._finish_charge(vdata, pos)
            self._pending_external_wake = None
            self._close_active_external_wake(
                end_time=pos.get("date"),
                end_battery_level=pos.get("battery_level"),
                end_usable_battery_level=pos.get("usable_battery_level"),
                reason="software_update",
            )
            self._idle_started_at = None
            self._idle_seconds = 0.0
            self._sleep_wait_started_mono = None
            self._sleep_wait_started_iso = None
            self._last_block_reasons = ()
            self._record_state_transition("updating", reason="software update installing")
            return self.online_poll_interval

        if is_driving:
            archive_trigger = (
                "drive_start"
                if self._active_drive is None
                else ("charge_end" if self._active_charge is not None else None)
            )
            self._maybe_archive_raw_telemetry(vdata, trigger_reason=archive_trigger, ts=pos.get("date"))
            await self._finish_charge(vdata, pos)
            self._pending_external_wake = None
            self._close_active_external_wake(
                end_time=pos.get("date"),
                end_battery_level=pos.get("battery_level"),
                end_usable_battery_level=pos.get("usable_battery_level"),
                reason="started_driving",
            )
            self._idle_started_at = None
            self._idle_seconds = 0.0
            self._sleep_wait_started_mono = None
            self._sleep_wait_started_iso = None
            self._last_block_reasons = ()
            if rest_ts_ms > self._last_drive_state_ts_ms:
                self._last_drive_state_ts_ms = rest_ts_ms
            if self._active_drive is None:
                await self._start_drive(pos)
            else:
                self._update_drive_metrics(pos)
            self._record_state_transition("driving", reason=f"shift={shift or 'moving'}")
            if car_cfg.get("use_streaming_api"):
                await self._start_streaming()
            return self.driving_poll_interval

        if is_charging:
            archive_trigger = (
                "charge_start"
                if self._active_charge is None
                else ("drive_end" if self._active_drive is not None else None)
            )
            self._maybe_archive_raw_telemetry(vdata, trigger_reason=archive_trigger, ts=pos.get("date"))
            await self._stop_streaming()
            await self._finish_drive(pos)
            self._pending_external_wake = None
            self._close_active_external_wake(
                end_time=pos.get("date"),
                end_battery_level=pos.get("battery_level"),
                end_usable_battery_level=pos.get("usable_battery_level"),
                reason="started_charging",
            )
            self._idle_started_at = None
            self._idle_seconds = 0.0
            self._sleep_wait_started_mono = None
            self._sleep_wait_started_iso = None
            self._last_block_reasons = ()
            if self._active_charge is None:
                await self._start_charge(vdata, pos)
            else:
                await self._record_charge_sample(vdata, pos)
            self._record_state_transition("charging", reason="charging active")
            return self.charging_poll_interval

        # Neither driving, charging, nor updating -> online (idle)
        idle_archive_trigger: str | None = None
        if self._active_drive is not None:
            idle_archive_trigger = "drive_end"
        elif self._active_charge is not None:
            idle_archive_trigger = "charge_end"
        elif self._pending_external_wake is not None:
            idle_archive_trigger = "wake_observed"

        await self._stop_streaming()
        if self._active_drive is not None:
            await self._finish_drive(pos)
        if self._active_charge is not None:
            await self._finish_charge(vdata, pos)
        if self._state != "online":
            self._record_state_transition("online", reason="idle")

        now_mono = time.monotonic()
        now_iso = pos.get("date") or _utc_now_iso()
        if self._sleep_wait_started_mono is None:
            self._sleep_wait_started_mono = now_mono
            self._sleep_wait_started_iso = now_iso

        block_reasons = self._get_sleep_block_reasons(
            vdata,
            req_not_unlocked=bool(car_cfg.get("req_not_unlocked")),
        )

        # Confirm suspected external wake when vehicle came online from sleep/suspend
        # with no driving, no charging, and no user present
        if self._pending_external_wake is not None:
            pending = self._pending_external_wake
            self._pending_external_wake = None
            if not is_user_present:
                start_bat = (
                    pending["start_battery_level"]
                    if pending.get("start_battery_level") is not None
                    else pos.get("battery_level")
                )
                start_usable = (
                    pending["start_usable_battery_level"]
                    if pending.get("start_usable_battery_level") is not None
                    else pos.get("usable_battery_level")
                )
                ev = {
                    "_op": "insert",
                    "car_id": self._car_id,
                    "event_type": "external_wake",
                    "start_time": pending["start_time"],
                    "end_time": None,
                    "duration_min": None,
                    "start_battery_level": start_bat,
                    "end_battery_level": None,
                    "start_usable_battery_level": start_usable,
                    "end_usable_battery_level": None,
                    "block_reasons": json.dumps(block_reasons, ensure_ascii=False) if block_reasons else None,
                    "is_suspected_external": 1,
                    "summary": "休眠/静默期轻检发现车辆异常上线（非驾驶/非充电/车内无人），疑似外部程序唤醒",
                }
                self._active_external_wake = dict(ev)
                self._enqueue_wake_event(ev)
                self._emit_notify(
                    "on_abnormal_wake",
                    battery_level=start_bat,
                    block_reasons=block_reasons,
                    summary=ev["summary"],
                )

        if not block_reasons:
            self._last_block_reasons = ()
            if self._idle_started_at is None:
                self._idle_started_at = now_mono
                self._idle_seconds = 0.0
            else:
                self._idle_seconds = now_mono - self._idle_started_at

            if self._idle_seconds >= car_cfg["suspend_after_idle_min"] * 60:
                self._maybe_archive_raw_telemetry(vdata, trigger_reason="pre_sleep", ts=now_iso)
                self._suspend_started_at = now_mono
                self._record_state_transition(
                    "suspending",
                    reason=f"idle {int(self._idle_seconds)}s reached threshold {car_cfg['suspend_after_idle_min']}m",
                )
                return self.asleep_poll_interval
            self._maybe_archive_raw_telemetry(vdata, trigger_reason=idle_archive_trigger, ts=now_iso)
        else:
            self._maybe_archive_raw_telemetry(vdata, trigger_reason=idle_archive_trigger, ts=now_iso)
            self._idle_started_at = None
            self._idle_seconds = 0.0
            reasons_tuple = tuple(block_reasons)
            if (
                reasons_tuple != self._last_block_reasons
                or (now_mono - self._last_block_recorded_mono) >= 900.0
            ):
                self._last_block_reasons = reasons_tuple
                self._last_block_recorded_mono = now_mono
                self._enqueue_wake_event(
                    {
                        "_op": "insert",
                        "car_id": self._car_id,
                        "event_type": "sleep_blocked",
                        "start_time": now_iso,
                        "end_time": None,
                        "duration_min": None,
                        "start_battery_level": pos.get("battery_level"),
                        "end_battery_level": None,
                        "start_usable_battery_level": pos.get("usable_battery_level"),
                        "end_usable_battery_level": None,
                        "block_reasons": json.dumps(list(reasons_tuple), ensure_ascii=False),
                        "is_suspected_external": 0,
                        "summary": "休眠受阻: " + ", ".join(reasons_tuple),
                    }
                )

        return self.online_poll_interval

    def _handle_poll_exception(self, exc: Exception) -> float:
        """Classify poll loop exceptions: downgrade transient DNS/network jitter to WARNING
        until consecutive failures reach threshold, without ever altering vehicle sleep state."""
        self._consecutive_poll_errors += 1
        sanitized = self._sanitize_text(str(exc))
        is_transient = _is_transient_network_error(exc)
        if is_transient and self._consecutive_poll_errors < _TRANSIENT_NET_ERROR_ESCALATION_THRESHOLD:
            self._log_event(
                "WARNING",
                "poll_transient_error",
                (
                    f"短暂网络/DNS 抖动（第 {self._consecutive_poll_errors}/"
                    f"{_TRANSIENT_NET_ERROR_ESCALATION_THRESHOLD} 次），已自动退避重试（不唤醒车辆）: {exc}"
                ),
            )
            return self.asleep_poll_interval

        self._last_error = sanitized
        if is_transient:
            self._log_event(
                "ERROR",
                "poll_error",
                f"网络/DNS 连续异常（第 {self._consecutive_poll_errors} 次）: {exc}",
            )
        else:
            self._log_event("ERROR", "poll_error", f"Collector poll error: {exc}")
        if self._consecutive_poll_errors >= _TRANSIENT_NET_ERROR_ESCALATION_THRESHOLD:
            self._emit_notify(
                "on_collector_error",
                error_kind="poll_error",
                summary=self._last_error,
                count=self._consecutive_poll_errors,
            )
        return self.asleep_poll_interval

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                if self._auth_failed or not self._enabled or not self._refresh_token:
                    self._wakeup_event.clear()
                    try:
                        await asyncio.wait_for(self._wakeup_event.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                    continue

                next_wait = await self.poll_once()
                self._consecutive_poll_errors = 0
                if self._rate_limit_remaining() <= 0.0 and not self._auth_failed:
                    self._last_error = None
            except asyncio.CancelledError:
                break
            except VehicleUnavailableError:
                # Normal sleep/offline signal; never record as ERROR or set _last_error
                self._consecutive_poll_errors = 0
                self._last_error = None
                next_wait = self.asleep_poll_interval
            except RateLimitError as exc:
                next_wait = max(1.0, exc.retry_after)
            except TokenInvalidError:
                # Permanently halted until user updates Refresh Token
                next_wait = 5.0
            except Exception as exc:
                next_wait = self._handle_poll_exception(exc)

            self._wakeup_event.clear()
            try:
                await asyncio.wait_for(self._wakeup_event.wait(), timeout=next_wait)
            except asyncio.TimeoutError:
                pass


def init_collector(config: AppConfig, **kwargs: Any) -> TeslaCollector:
    """Create or replace the global TeslaCollector singleton."""
    global _COLLECTOR_INSTANCE
    _COLLECTOR_INSTANCE = TeslaCollector(config, **kwargs)
    return _COLLECTOR_INSTANCE


def get_collector() -> TeslaCollector | None:
    """Return the global TeslaCollector singleton if initialized."""
    return _COLLECTOR_INSTANCE


def reset_collector() -> None:
    """Clear the global TeslaCollector singleton reference."""
    global _COLLECTOR_INSTANCE
    _COLLECTOR_INSTANCE = None
