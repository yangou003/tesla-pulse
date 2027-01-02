from __future__ import annotations

import bisect
import json
import math
import os
import re
import sqlite3
import threading
import time
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone

_UTC = timezone.utc
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from backend.database import DB_THREAD_LOCK, get_conn, get_setting
from backend.geo import calc_tou_cost, haversine_m, match_geofence, wgs84_to_gcj02

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

DEFAULT_EFFICIENCY_KWH_PER_KM = 0.153

TEMP_BUCKETS: tuple[tuple[str, float | None, float | None], ...] = (
    ("<-10°C", None, -10.0),
    ("-10~0°C", -10.0, 0.0),
    ("0~10°C", 0.0, 10.0),
    ("10~20°C", 10.0, 20.0),
    ("20~30°C", 20.0, 30.0),
    (">30°C", 30.0, None),
)


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


_TZ_CACHE: dict[str, Any] = {}
_FRAC_SEC_RE = re.compile(r"\.(\d+)(?=$|[+-]\d{2}:\d{2})")


def _get_tz(tz_name: str = "Asia/Shanghai") -> Any:
    cached = _TZ_CACHE.get(tz_name)
    if cached is not None:
        return cached
    tz_obj: Any = None
    if ZoneInfo is not None:
        try:
            tz_obj = ZoneInfo(tz_name)
        except Exception:
            tz_obj = None
    if tz_obj is None:
        if tz_name == "Asia/Shanghai":
            tz_obj = timezone(timedelta(hours=8))
        else:
            tz_obj = _UTC
    _TZ_CACHE[tz_name] = tz_obj
    return tz_obj


def _tz_offset_hours(tz_name: str = "Asia/Shanghai") -> int:
    tz = _get_tz(tz_name)
    now = datetime.now(tz)
    offset = now.utcoffset()
    if offset is None:
        return 8 if tz_name == "Asia/Shanghai" else 0
    return int(round(offset.total_seconds() / 3600.0))


def _tz_modifier(tz_name: str = "Asia/Shanghai") -> str:
    return f"{_tz_offset_hours(tz_name):+d} hours"


def _parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    cleaned = ts.strip() if isinstance(ts, str) else str(ts).strip()
    if not cleaned:
        return None
    try:
        if cleaned.endswith("Z"):
            dt = datetime.fromisoformat(cleaned[:-1] + "+00:00")
        else:
            dt = datetime.fromisoformat(cleaned)
    except ValueError:
        s = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        s = _FRAC_SEC_RE.sub(
            lambda m: "." + (m.group(1)[:6].ljust(6, "0")),
            s,
        )
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_UTC)
    return dt


def _to_local_iso(ts: str | None, tz_name: str = "Asia/Shanghai") -> str | None:
    dt = _parse_utc(ts)
    if dt is None:
        return None
    return dt.astimezone(_get_tz(tz_name)).strftime("%Y-%m-%d %H:%M:%S")


class _SingleflightCache:
    """Thread-safe bounded in-memory cache with per-key singleflight locking.

    Concurrent callers requesting the same uncached key serialize on a per-key lock
    so the compute function runs exactly once while unrelated keys run in parallel.
    """

    def __init__(self, max_items: int = 64) -> None:
        self._max_items = max(1, int(max_items))
        self._cache: dict[tuple[Any, ...], Any] = {}
        self._meta_lock = threading.Lock()
        self._inflight: dict[tuple[Any, ...], list[Any]] = {}

    def get_or_compute(
        self,
        key: tuple[Any, ...],
        compute_fn: Callable[[], Any],
    ) -> tuple[Any, bool]:
        with self._meta_lock:
            if key in self._cache:
                return self._cache[key], True
            entry = self._inflight.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._inflight[key] = entry
            entry[1] += 1
            key_lock: threading.Lock = entry[0]

        try:
            with key_lock:
                with self._meta_lock:
                    if key in self._cache:
                        return self._cache[key], True
                value = compute_fn()
                with self._meta_lock:
                    if len(self._cache) >= self._max_items and key not in self._cache:
                        self._cache.pop(next(iter(self._cache)), None)
                    self._cache[key] = value
                return value, False
        finally:
            with self._meta_lock:
                cur = self._inflight.get(key)
                if cur is not None:
                    cur[1] -= 1
                    if cur[1] <= 0:
                        self._inflight.pop(key, None)

    def clear(self) -> None:
        with self._meta_lock:
            self._cache.clear()


_PARKED_DRAIN_CACHE = _SingleflightCache(max_items=32)
_SOC_COMPARISON_CACHE = _SingleflightCache(max_items=32)
_SPEED_EFF_CACHE = _SingleflightCache(max_items=16)
_REGEN_STORE_CACHE = _SingleflightCache(max_items=16)
_BATTERY_HEALTH_CACHE = _SingleflightCache(max_items=32)
_TEMP_EFF_CACHE = _SingleflightCache(max_items=32)
_MONTHLY_EFF_CACHE = _SingleflightCache(max_items=32)
_FOOTPRINT_PLACES_CACHE = _SingleflightCache(max_items=16)
_DB_STATS_CACHE = _SingleflightCache(max_items=8)
_RAW_ARCHIVE_AGG_LOCK = threading.Lock()
_RAW_ARCHIVE_AGG_STATE: dict[str, tuple[int, int, int, int]] = {}


def _get_derived_cache_dir(conn: sqlite3.Connection) -> Path | None:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for r in rows:
            name = r[1] if isinstance(r, tuple) else r["name"]
            db_file = r[2] if isinstance(r, tuple) else r["file"]
            if name == "main" and db_file and str(db_file) != ":memory:":
                p = Path(str(db_file)).parent
                if p.exists() and p.is_dir():
                    return p
    except Exception:
        pass
    return None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> bool:
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, path)
        return True
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        return False


def _read_derived_json(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        if not path.exists():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _get_completed_drives_fingerprint(
    conn: sqlite3.Connection,
    car_id: int,
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt,
               MIN(id) AS min_id,
               MAX(id) AS max_id,
               MAX(end_date) AS max_end
        FROM drives
        WHERE car_id = ? AND end_date IS NOT NULL
        """,
        (car_id,),
    ).fetchone()
    return {
        "car_id": int(car_id),
        "completed_drive_count": int(row["cnt"] or 0) if row else 0,
        "min_completed_drive_id": int(row["min_id"] or 0) if row else 0,
        "max_completed_drive_id": int(row["max_id"] or 0) if row else 0,
        "latest_completed_end_date": str(row["max_end"] or "") if row else "",
    }


def _get_latest_drive_pos_sig(
    conn: sqlite3.Connection,
    car_id: int,
    max_completed_drive_id: int,
) -> tuple[int, int, str]:
    """O(log N) signature of driving telemetry (ignores parked drive_id IS NULL rows)."""
    open_row = conn.execute(
        "SELECT MAX(id) AS oid FROM drives WHERE car_id = ? AND end_date IS NULL",
        (car_id,),
    ).fetchone()
    open_drive_id = int(open_row["oid"] or 0) if open_row else 0
    probe_did = max(open_drive_id, int(max_completed_drive_id))
    if probe_did <= 0:
        return (0, 0, "")
    pos_row = conn.execute(
        """
        SELECT id, date
        FROM positions
        WHERE drive_id = ?
        ORDER BY date DESC, id DESC
        LIMIT 1
        """,
        (probe_did,),
    ).fetchone()
    if pos_row is None:
        return (open_drive_id, 0, "")
    return (open_drive_id, int(pos_row["id"] or 0), str(pos_row["date"] or ""))


def _get_battery_watermark(conn: sqlite3.Connection, car_id: int) -> tuple[Any, ...]:
    """O(log N) watermark covering completed drives, charges, and OTA updates for battery caches."""
    d_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt, MAX(id) AS max_id, MAX(end_date) AS max_end
        FROM drives
        WHERE car_id = ? AND end_date IS NOT NULL
        """,
        (car_id,),
    ).fetchone()
    c_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt, MAX(id) AS max_id, MAX(end_date) AS max_end
        FROM charging_processes
        WHERE car_id = ?
        """,
        (car_id,),
    ).fetchone()
    u_row = conn.execute(
        "SELECT COUNT(*) AS cnt, MAX(id) AS max_id FROM updates WHERE car_id = ?",
        (car_id,),
    ).fetchone()
    return (
        int(d_row["cnt"] or 0) if d_row else 0,
        int(d_row["max_id"] or 0) if d_row else 0,
        str(d_row["max_end"] or "") if d_row else "",
        int(c_row["cnt"] or 0) if c_row else 0,
        int(c_row["max_id"] or 0) if c_row else 0,
        str(c_row["max_end"] or "") if c_row else "",
        int(u_row["cnt"] or 0) if u_row else 0,
        int(u_row["max_id"] or 0) if u_row else 0,
    )


def _clear_analytics_caches() -> None:
    _PARKED_DRAIN_CACHE.clear()
    _SOC_COMPARISON_CACHE.clear()
    _SPEED_EFF_CACHE.clear()
    _REGEN_STORE_CACHE.clear()
    _BATTERY_HEALTH_CACHE.clear()
    _TEMP_EFF_CACHE.clear()
    _MONTHLY_EFF_CACHE.clear()
    _FOOTPRINT_PLACES_CACHE.clear()
    _DB_STATS_CACHE.clear()
    with _RAW_ARCHIVE_AGG_LOCK:
        _RAW_ARCHIVE_AGG_STATE.clear()
    with _FOOTPRINT_CACHE_LOCK:
        _FOOTPRINT_MEM_CACHE.clear()
    _clear_regen_savings_cache()


def _with_gcj02(lat: float | None, lng: float | None) -> dict[str, float | None]:
    if lat is None or lng is None:
        return {
            "latitude": None,
            "longitude": None,
            "gcj_latitude": None,
            "gcj_longitude": None,
        }
    lat_f = float(lat)
    lng_f = float(lng)
    gcj_lat, gcj_lng = wgs84_to_gcj02(lat_f, lng_f)
    return {
        "latitude": round(lat_f, 6),
        "longitude": round(lng_f, 6),
        "gcj_latitude": round(gcj_lat, 6),
        "gcj_longitude": round(gcj_lng, 6),
    }


def _get_car_efficiency(conn: sqlite3.Connection, car_id: int = 1) -> float:
    row = conn.execute("SELECT efficiency FROM cars WHERE id = ?", (car_id,)).fetchone()
    if row and row["efficiency"] is not None:
        eff = float(row["efficiency"])
        if eff > 0:
            return eff
    return DEFAULT_EFFICIENCY_KWH_PER_KM


def _get_cost_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    default_rate = float(get_setting(conn, "default_electricity_rate", 0.52) or 0.52)
    gas_price = float(get_setting(conn, "gas_price_per_liter", 7.8) or 7.8)
    gas_l_per_100km = float(get_setting(conn, "gas_consumption_l_per_100km", 8.5) or 8.5)
    currency = str(get_setting(conn, "currency", "CNY") or "CNY")
    currency_symbol = str(get_setting(conn, "currency_symbol", "¥") or "¥")
    return {
        "default_electricity_rate": default_rate,
        "gas_price_per_liter": gas_price,
        "gas_consumption_l_per_100km": gas_l_per_100km,
        "currency": currency,
        "currency_symbol": currency_symbol,
    }


def _estimate_ice_cost(distance_km: float, gas_price: float, gas_l_per_100km: float) -> float:
    if distance_km <= 0:
        return 0.0
    return round((distance_km / 100.0) * gas_l_per_100km * gas_price, 2)


def _downsample(items: Sequence[Any], max_points: int) -> list[Any]:
    """Uniformly downsample a sequence while strictly preserving first and last points."""
    n = len(items)
    if max_points <= 0 or n <= max_points:
        return list(items)
    if max_points == 1:
        return [items[0]]
    step = (n - 1) / float(max_points - 1)
    indices: list[int] = []
    seen: set[int] = set()
    for i in range(max_points):
        idx = int(round(i * step))
        if idx >= n:
            idx = n - 1
        if idx not in seen:
            seen.add(idx)
            indices.append(idx)
    if indices[-1] != n - 1:
        indices[-1] = n - 1
    return [items[i] for i in indices]


def _lookup_local_address_name(
    conn: sqlite3.Connection,
    lat: float | None,
    lng: float | None,
    radius_m: float = 200.0,
) -> str | None:
    """Fast indexed local-only address lookup (zero external API calls)."""
    if lat is None or lng is None:
        return None
    lat_f, lng_f = float(lat), float(lng)
    lat_pad = radius_m / 111000.0 + 0.001
    cos_lat = max(0.1, math.cos(math.radians(lat_f)))
    lng_pad = radius_m / (111000.0 * cos_lat) + 0.001
    rows = conn.execute(
        """
        SELECT name, display_name, latitude, longitude
        FROM addresses
        WHERE latitude BETWEEN ? AND ?
          AND longitude BETWEEN ? AND ?
        """,
        (lat_f - lat_pad, lat_f + lat_pad, lng_f - lng_pad, lng_f + lng_pad),
    ).fetchall()
    best_name: str | None = None
    best_dist = float("inf")
    for r in rows:
        if r["latitude"] is None or r["longitude"] is None:
            continue
        d = haversine_m(lat_f, lng_f, float(r["latitude"]), float(r["longitude"]))
        if d <= radius_m and d < best_dist:
            best_dist = d
            best_name = r["name"] or r["display_name"]
    return best_name


def _compute_drive_metrics(
    distance: float | None,
    duration_min: int | None,
    start_rated: float | None,
    end_rated: float | None,
    efficiency: float,
) -> dict[str, float | None]:
    dist = float(distance) if distance is not None else 0.0
    dur = int(duration_min) if duration_min is not None else 0
    range_used = (
        float(start_rated) - float(end_rated)
        if (start_rated is not None and end_rated is not None)
        else None
    )
    energy_kwh = round(range_used * efficiency, 3) if (range_used is not None and range_used > 0) else None
    avg_wh_per_km = (
        round((energy_kwh * 1000.0) / dist, 1)
        if (energy_kwh is not None and dist > 0.1)
        else None
    )
    range_efficiency_pct = (
        round((dist / range_used) * 100.0, 1)
        if (range_used is not None and range_used > 0.1 and dist > 0)
        else None
    )
    avg_speed_kmh = round(dist / (dur / 60.0), 1) if (dur > 0 and dist > 0) else None
    return {
        "rated_range_used_km": round(range_used, 2) if range_used is not None else None,
        "energy_consumed_kwh": energy_kwh,
        "avg_wh_per_km": avg_wh_per_km,
        "range_efficiency_pct": range_efficiency_pct,
        "avg_speed_kmh": avg_speed_kmh,
    }


def _query_kpi_window(
    conn: sqlite3.Connection,
    car_id: int,
    efficiency: float,
    cost_cfg: Mapping[str, Any],
    tz_mod: str,
    date_prefix: str | None = None,
) -> dict[str, Any]:
    """Compute KPI block for total, year ('YYYY'), or month ('YYYY-MM')."""
    drive_params: list[Any] = [car_id]
    charge_params: list[Any] = [car_id]
    drive_filter = ""
    charge_filter = ""

    if date_prefix is not None:
        if len(date_prefix) == 4:
            drive_filter = " AND strftime('%Y', datetime(start_date, ?)) = ?"
            charge_filter = " AND strftime('%Y', datetime(start_date, ?)) = ?"
        else:
            drive_filter = " AND strftime('%Y-%m', datetime(start_date, ?)) = ?"
            charge_filter = " AND strftime('%Y-%m', datetime(start_date, ?)) = ?"
        drive_params.extend([tz_mod, date_prefix])
        charge_params.extend([tz_mod, date_prefix])

    d_row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS drive_count,
            COALESCE(SUM(distance), 0.0) AS distance_km,
            COALESCE(SUM(duration_min), 0) AS drive_duration_min,
            COALESCE(SUM(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND distance IS NOT NULL AND distance > 0.1
                         AND (start_rated_range_km - end_rated_range_km) > 0
                        THEN (start_rated_range_km - end_rated_range_km)
                    ELSE 0.0
                END
            ), 0.0) AS range_used_km,
            COALESCE(SUM(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND distance IS NOT NULL AND distance > 0.1
                         AND (start_rated_range_km - end_rated_range_km) > 0
                        THEN distance
                    ELSE 0.0
                END
            ), 0.0) AS range_dist_km
        FROM drives
        WHERE car_id = ? {drive_filter}
        """,
        drive_params,
    ).fetchone()

    c_row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS charge_count,
            COALESCE(SUM(charge_energy_added), 0.0) AS energy_added_kwh,
            COALESCE(SUM(COALESCE(cost, 0.0)), 0.0) AS charge_cost
        FROM charging_processes
        WHERE car_id = ? {charge_filter}
        """,
        charge_params,
    ).fetchone()

    distance_km = round(float(d_row["distance_km"] or 0.0), 2)
    drive_count = int(d_row["drive_count"] or 0)
    drive_duration_min = int(d_row["drive_duration_min"] or 0)
    charge_count = int(c_row["charge_count"] or 0)
    energy_added_kwh = round(float(c_row["energy_added_kwh"] or 0.0), 2)
    charge_cost = round(float(c_row["charge_cost"] or 0.0), 2)

    avg_wh_per_km: float | None = None
    if d_row["range_dist_km"] and float(d_row["range_dist_km"]) > 0.1:
        avg_wh_per_km = round(
            (float(d_row["range_used_km"]) * efficiency * 1000.0) / float(d_row["range_dist_km"]),
            1,
        )
    elif distance_km > 0.1 and energy_added_kwh > 0:
        avg_wh_per_km = round((energy_added_kwh * 1000.0) / distance_km, 1)

    ice_cost = _estimate_ice_cost(
        distance_km,
        float(cost_cfg["gas_price_per_liter"]),
        float(cost_cfg["gas_consumption_l_per_100km"]),
    )
    savings = round(ice_cost - charge_cost, 2)

    return {
        "distance_km": distance_km,
        "drive_count": drive_count,
        "drive_duration_min": drive_duration_min,
        "charge_count": charge_count,
        "energy_added_kwh": energy_added_kwh,
        "charge_cost": charge_cost,
        "ice_cost_estimate": ice_cost,
        "savings_vs_ice": savings,
        "avg_wh_per_km": avg_wh_per_km,
    }


# ---------------------------------------------------------------------------
# Public Cleaning & Formatting Helpers
# ---------------------------------------------------------------------------

_POSTAL_CODE_RE = re.compile(r"^\d{5,6}$")
_COUNTRY_TOKENS = frozenset({"中国", "中华人民共和国", "china", "prc", "people's republic of china"})
_PROVINCE_SUFFIX_RE = re.compile(r"(省|自治区|特别行政区)$")
_DISTRICT_RE = re.compile(r"([\u4e00-\u9fa5]{1,8}(?:自治县|自治旗|区|县|旗|盟))")
_NON_ADMIN_DISTRICT_SUFFIX_RE = re.compile(
    r"(?:院区|服务区|校区|小区|社区|景区|园区|公园|厂区|港区|站区|街区|广场|学区|库区|营区|生活区|住宅区|商业区|办公区|教学区|作业区|开发区|示范区|风景区|旅游区|度假区|工业区|管理区|保护区)$"
)
_AMAP_PREFIX_RE = re.compile(
    r"^(?:中华人民共和国|中国)?(?:[\u4e00-\u9fa5]{2,8}(?:省|自治区|特别行政区))?"
)


def _is_valid_admin_district(name: str) -> bool:
    s = name.strip()
    if len(s) < 2 or len(s) > 10:
        return False
    if _NON_ADMIN_DISTRICT_SUFFIX_RE.search(s):
        return False
    # Reject truncated city prefixes like '阳市经济技术开发区' or '阳市XX区'
    if s.startswith(("市", "省", "镇", "村", "乡", "阳市", "连市", "顺市", "溪市")):
        return False
    if not re.search(r"(?:自治县|自治旗|区|县|旗|盟)$", s):
        return False
    return True


def _extract_admin_district(
    county: str | None,
    city: str | None,
    state: str | None,
    display_name: str | None,
) -> str:
    """Strictly extract a valid administrative district/county (excluding campus/service-area/community noise)."""
    c_raw = str(county or "").strip()
    if c_raw and _is_valid_admin_district(c_raw):
        return c_raw

    # Scan comma-separated tokens in display_name from right to left (admin hierarchy is usually after street)
    if display_name:
        tokens = [t.strip() for t in str(display_name).replace("，", ",").split(",") if t.strip()]
        for tok in reversed(tokens):
            if tok in _COUNTRY_TOKENS or _POSTAL_CODE_RE.match(tok) or _PROVINCE_SUFFIX_RE.search(tok):
                continue
            cleaned = _AMAP_PREFIX_RE.sub("", tok).strip()
            # Strip leading 'XX市' prefix if present in concatenated token (e.g. '示例市中心区')
            cleaned = re.sub(r"^[\u4e00-\u9fa5]{2,5}市", "", cleaned).strip()
            if _is_valid_admin_district(cleaned):
                return cleaned
            # Fallback regex strictly anchored to token end
            m = _DISTRICT_RE.search(cleaned)
            if m and _is_valid_admin_district(m.group(1)):
                return m.group(1)

    city_raw = str(city or "").strip()
    if city_raw:
        if _is_valid_admin_district(city_raw):
            return city_raw
        return city_raw

    state_raw = str(state or "").strip()
    if state_raw and not _PROVINCE_SUFFIX_RE.search(state_raw):
        return state_raw
    return "其他地区"


def clean_ota_version(raw: str | None) -> str:
    """Strip trailing git commit hash or whitespace from Tesla firmware version strings.

    Example: '2025.38.11 18a09ea0cf3d' -> '2025.38.11'
    """
    if not raw:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    first_token = s.split()[0].strip()
    if first_token.startswith(("v", "V")) and len(first_token) > 1 and first_token[1].isdigit():
        first_token = first_token[1:]
    return first_token


def shorten_address(addr: str | None) -> str:
    """Shorten verbose Nominatim or AMap addresses by stripping country/province/postcode redundancy.

    Examples:
      '示例商场, 示例大街, 中心区, 示例市, 示例省, 100000, 中国' -> '示例商场 · 中心区'
      '示例省示例市中心区示例南街123号示例商场' -> '中心区示例南街123号示例商场'
    """
    if not addr:
        return ""
    text = str(addr).strip()
    if not text:
        return ""

    # Comma-separated format (Nominatim / mixed CN-EN)
    if "," in text or "，" in text:
        raw_parts = [p.strip() for p in re.split(r"[,，]+", text) if p.strip()]
        filtered: list[str] = []
        for part in raw_parts:
            low = part.lower()
            if low in _COUNTRY_TOKENS or _POSTAL_CODE_RE.match(part):
                continue
            if _PROVINCE_SUFFIX_RE.search(part):
                continue
            filtered.append(part)
        if not filtered:
            return raw_parts[0] if raw_parts else text

        # Drop trailing city name if we already have >= 2 more specific segments (POI/road + district)
        while len(filtered) > 2 and filtered[-1].endswith("市"):
            filtered.pop()

        if len(filtered) == 1:
            return filtered[0]

        # Prefer core POI/road (first) + district (if present), else first 2 segments
        primary = filtered[0]
        district = next(
            (p for p in filtered[1:] if p.endswith(("区", "县", "旗", "镇", "街道"))),
            None,
        )
        if district and district != primary:
            return f"{primary} · {district}"
        # Keep up to 2 concise parts
        second = filtered[1]
        if second == primary:
            return primary
        return f"{primary} · {second}"

    # Continuous Chinese string format (AMap)
    cleaned = _AMAP_PREFIX_RE.sub("", text).strip()
    # Strip leading city (e.g. '示例市中心区...' -> '中心区...') when district/road follows
    m_city = re.match(r"^([\u4e00-\u9fa5]{2,8}市)(.+)$", cleaned)
    if m_city and len(m_city.group(2).strip()) >= 3:
        cleaned = m_city.group(2).strip()
    # Strip trailing postal code / country if attached
    cleaned = re.sub(r"[\s,，]*\d{5,6}[\s,，]*(?:中国)?$", "", cleaned).strip()
    return cleaned or text


def _get_usable_capacity_kwh(
    conn: sqlite3.Connection,
    car_id: int,
    efficiency: float,
    *,
    rated_range_km: float | None = None,
    battery_level: int | float | None = None,
) -> float:
    """Resolve CURRENT actual usable battery capacity in kWh from telemetry/recent full charges.

    NOTE: ``new_car_usable_kwh`` is intentionally decoupled and used ONLY as the 100% new-car
    denominator for battery SOH/degradation in ``get_battery_health()``.
    """
    if rated_range_km is not None and battery_level is not None:
        try:
            rng_f = float(rated_range_km)
            soc_f = float(battery_level)
            if rng_f > 20.0 and soc_f >= 10.0:
                inferred = (rng_f / (soc_f / 100.0)) * efficiency
                if 30.0 <= inferred <= 150.0:
                    return inferred
        except (TypeError, ValueError):
            pass
    # Unified with get_battery_health(): prefer mean of latest 3 valid (>=0°C) full/near-full (>=95%) charges
    valid_rows = conn.execute(
        """
        SELECT end_rated_range_km, end_battery_level
        FROM charging_processes
        WHERE car_id = ?
          AND end_battery_level >= 95
          AND end_rated_range_km IS NOT NULL
          AND end_rated_range_km > 0
          AND (outside_temp_avg IS NULL OR outside_temp_avg >= 0.0)
        ORDER BY COALESCE(end_date, start_date) DESC
        LIMIT 3
        """,
        (car_id,),
    ).fetchall()
    if valid_rows:
        est_ranges = [
            float(r["end_rated_range_km"]) / (float(r["end_battery_level"]) / 100.0)
            for r in valid_rows
            if r["end_rated_range_km"] and r["end_battery_level"]
        ]
        if est_ranges:
            avg_est_range = sum(est_ranges) / len(est_ranges)
            inferred = avg_est_range * efficiency
            if 30.0 <= inferred <= 150.0:
                return inferred
    # Fallback: latest single >=90% charge
    row = conn.execute(
        """
        SELECT end_rated_range_km, end_battery_level
        FROM charging_processes
        WHERE car_id = ? AND end_battery_level >= 90 AND end_rated_range_km > 100
        ORDER BY COALESCE(end_date, start_date) DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()
    if row and row["end_rated_range_km"] and row["end_battery_level"]:
        inferred = (float(row["end_rated_range_km"]) / (float(row["end_battery_level"]) / 100.0)) * efficiency
        if 30.0 <= inferred <= 150.0:
            return inferred
    return 60.0


def _flatten_non_overlapping_segments(
    segments: list[tuple[datetime, datetime, int, dict[str, Any]]],
    window_start: datetime,
    window_end: datetime,
) -> list[tuple[datetime, datetime, dict[str, Any]]]:
    """Resolve overlapping intervals strictly within [window_start, window_end] using a sweep line.

    Higher integer priority wins when intervals overlap; returns sorted contiguous non-overlapping
    slices (cs, ce, payload) whose total duration is guaranteed <= (window_end - window_start).
    """
    clipped: list[tuple[datetime, datetime, int, dict[str, Any]]] = []
    points: set[datetime] = set()
    for s_dt, e_dt, prio, payload in segments:
        cs = max(window_start, s_dt)
        ce = min(window_end, e_dt)
        if ce <= cs:
            continue
        clipped.append((cs, ce, prio, payload))
        points.add(cs)
        points.add(ce)

    if not clipped:
        return []

    boundaries = sorted(points)
    out: list[tuple[datetime, datetime, dict[str, Any]]] = []
    for i in range(len(boundaries) - 1):
        seg_s = boundaries[i]
        seg_e = boundaries[i + 1]
        if seg_e <= seg_s:
            continue
        best: tuple[int, dict[str, Any]] | None = None
        for cs, ce, prio, payload in clipped:
            if cs <= seg_s and ce >= seg_e:
                if best is None or prio > best[0]:
                    best = (prio, payload)
        if best is None:
            continue
        _, win_payload = best
        # Coalesce adjacent slices with identical category/payload key
        if (
            out
            and out[-1][1] == seg_s
            and out[-1][2].get("category") == win_payload.get("category")
            and out[-1][2].get("detail") == win_payload.get("detail")
        ):
            out[-1] = (out[-1][0], seg_e, out[-1][2])
        else:
            out.append((seg_s, seg_e, win_payload))
    return out


def _compute_status_24h(
    conn: sqlite3.Connection,
    car_id: int,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Compute past-24h duration (seconds, hours) and percentage breakdown across 5 vehicle states."""
    end_dt = now_utc.astimezone(_UTC) if now_utc is not None else datetime.now(_UTC)
    start_dt = end_dt - timedelta(hours=24)
    win_start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    win_end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")

    rows = conn.execute(
        """
        SELECT state, start_date, end_date
        FROM states
        WHERE car_id = ?
          AND start_date <= ?
          AND (end_date IS NULL OR end_date >= ?)
        ORDER BY start_date ASC, id ASC
        """,
        (car_id, win_end_str, win_start_str),
    ).fetchall()

    buckets_order = ("offline", "asleep", "online", "driving", "charging")
    secs: dict[str, float] = {k: 0.0 for k in buckets_order}
    state_aliases = {
        "offline": "offline",
        "asleep": "asleep",
        "online": "online",
        "suspending": "online",
        "updating": "online",
        "driving": "driving",
        "charging": "charging",
    }
    prio_map = {"offline": 1, "asleep": 1, "online": 2, "driving": 3, "charging": 3}

    raw_segs: list[tuple[datetime, datetime, int, dict[str, Any]]] = []
    for idx, r in enumerate(rows):
        s_d = _parse_utc(r["start_date"])
        if s_d is None:
            continue
        e_d = _parse_utc(r["end_date"]) if r["end_date"] else end_dt
        if e_d is None:
            e_d = end_dt
        if e_d <= s_d:
            continue
        raw_st = str(r["state"] or "online").strip().lower()
        mapped = state_aliases.get(raw_st, "online")
        # Break ties in favor of newer rows (higher idx) by adding fractional priority
        raw_segs.append((s_d, e_d, prio_map.get(mapped, 1) * 100000 + idx, {"category": mapped}))

    flat = _flatten_non_overlapping_segments(raw_segs, start_dt, end_dt)
    for cs, ce, payload in flat:
        secs[payload["category"]] += (ce - cs).total_seconds()

    total_sec = sum(secs.values())
    out: list[dict[str, Any]] = []
    for st in buckets_order:
        s_val = round(secs[st], 1)
        out.append(
            {
                "state": st,
                "seconds": s_val,
                "hours": round(s_val / 3600.0, 2),
                "pct": round((s_val / total_sec) * 100.0, 1) if total_sec > 0 else 0.0,
            }
        )
    return out


# ---------------------------------------------------------------------------
# 1. Overview
# ---------------------------------------------------------------------------


def get_overview(
    conn: sqlite3.Connection,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
    reference_date: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Return vehicle profile, latest telemetry/state, 24h status split, and month/year/total KPIs."""
    tz = _get_tz(timezone)
    tz_mod = _tz_modifier(timezone)
    efficiency = _get_car_efficiency(conn, car_id)
    cost_cfg = _get_cost_settings(conn)

    car_row = conn.execute(
        """
        SELECT c.id, c.name, c.model, c.marketing_name, c.trim_badging,
               c.exterior_color, c.wheel_type, c.efficiency,
               COALESCE(cs.lfp_battery, 1) AS lfp_battery
        FROM cars c
        LEFT JOIN car_settings cs ON c.settings_id = cs.id
        WHERE c.id = ?
        """,
        (car_id,),
    ).fetchone()

    upd_row = conn.execute(
        "SELECT version, start_date, end_date FROM updates WHERE car_id = ? ORDER BY start_date DESC LIMIT 1",
        (car_id,),
    ).fetchone()

    raw_fw = upd_row["version"] if upd_row else None
    clean_fw = clean_ota_version(raw_fw) if raw_fw else None

    car_info = {
        "id": int(car_row["id"]) if car_row else car_id,
        "name": (car_row["name"] if car_row and car_row["name"] else "我的特斯拉"),
        "model": (car_row["model"] if car_row and car_row["model"] else "Y"),
        "marketing_name": (car_row["marketing_name"] if car_row and car_row["marketing_name"] else "Model Y SR"),
        "trim_badging": car_row["trim_badging"] if car_row else None,
        "exterior_color": car_row["exterior_color"] if car_row else None,
        "wheel_type": car_row["wheel_type"] if car_row else None,
        "efficiency": efficiency,
        "lfp_battery": bool(car_row["lfp_battery"]) if car_row else True,
        "battery_type": "LFP" if (not car_row or bool(car_row["lfp_battery"])) else "NMC",
        "firmware_version": clean_fw,
        "raw_version": raw_fw,
    }

    # Latest state (indexed via idx_states_car_start)
    state_row = conn.execute(
        """
        SELECT state, start_date, end_date
        FROM states
        WHERE car_id = ?
        ORDER BY start_date DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()

    # Latest position (indexed via idx_positions_car_date)
    pos_row = conn.execute(
        """
        SELECT date, latitude, longitude, speed, power, odometer,
               battery_level, usable_battery_level,
               rated_battery_range_km, ideal_battery_range_km, est_battery_range_km,
               outside_temp, inside_temp, is_climate_on, battery_heater_on,
               tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr
        FROM positions
        WHERE car_id = ?
        ORDER BY date DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()

    latest_pos_date = pos_row["date"] if pos_row else None
    effective_telemetry_date = latest_pos_date

    # O(log N) lookup of the latest charge sample across ANY recent session (open or just-closed)
    latest_chg_proc = conn.execute(
        """
        SELECT id, start_date, end_date, charge_energy_added
        FROM charging_processes
        WHERE car_id = ?
        ORDER BY start_date DESC, id DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()
    latest_any_chg_pt = None
    if latest_chg_proc is not None:
        latest_any_chg_pt = conn.execute(
            """
            SELECT date, charger_power, charge_energy_added,
                   battery_level, usable_battery_level,
                   rated_battery_range_km, ideal_battery_range_km,
                   outside_temp, battery_heater_on
            FROM charges
            WHERE charging_process_id = ?
            ORDER BY date DESC, id DESC
            LIMIT 1
            """,
            (latest_chg_proc["id"],),
        ).fetchone()

    chg_pt_is_newer = bool(
        latest_any_chg_pt is not None
        and latest_any_chg_pt["date"]
        and (latest_pos_date is None or str(latest_any_chg_pt["date"]) > str(latest_pos_date))
    )
    eff_bat_level = (
        int(latest_any_chg_pt["battery_level"])
        if (chg_pt_is_newer and latest_any_chg_pt["battery_level"] is not None)
        else (pos_row["battery_level"] if pos_row else None)
    )
    eff_usable_level = (
        int(latest_any_chg_pt["usable_battery_level"])
        if (chg_pt_is_newer and latest_any_chg_pt["usable_battery_level"] is not None)
        else (pos_row["usable_battery_level"] if pos_row else None)
    )
    eff_rated_range = (
        float(latest_any_chg_pt["rated_battery_range_km"])
        if (chg_pt_is_newer and latest_any_chg_pt["rated_battery_range_km"] is not None)
        else (pos_row["rated_battery_range_km"] if pos_row else None)
    )

    latest_pos_dt = _parse_utc(latest_pos_date) if latest_pos_date else None
    pos_cutoff_30d = (
        (latest_pos_dt - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        if latest_pos_dt is not None
        else "1970-01-01 00:00:00"
    )
    pos_cutoff_24h = (
        (latest_pos_dt - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        if latest_pos_dt is not None
        else "1970-01-01 00:00:00"
    )

    eff_lat = pos_row["latitude"] if pos_row else None
    eff_lng = pos_row["longitude"] if pos_row else None
    if eff_lat is None or eff_lng is None:
        gps_row = conn.execute(
            """
            SELECT latitude, longitude
            FROM positions
            WHERE car_id = ? AND date >= ? AND latitude IS NOT NULL AND longitude IS NOT NULL
            ORDER BY date DESC
            LIMIT 1
            """,
            (car_id, pos_cutoff_30d),
        ).fetchone()
        if gps_row is not None:
            eff_lat = gps_row["latitude"]
            eff_lng = gps_row["longitude"]

    coords = _with_gcj02(eff_lat, eff_lng)
    address_name = _lookup_local_address_name(conn, eff_lat, eff_lng)
    if not address_name:
        last_drive_addr = conn.execute(
            """
            SELECT COALESCE(ea.name, ea.display_name) AS addr_name
            FROM drives d
            LEFT JOIN addresses ea ON d.end_address_id = ea.id
            WHERE d.car_id = ? AND d.end_address_id IS NOT NULL
            ORDER BY d.start_date DESC
            LIMIT 1
            """,
            (car_id,),
        ).fetchone()
        if last_drive_addr:
            address_name = last_drive_addr["addr_name"]

    # Dynamic estimated range fallback when telemetry est_battery_range_km is NULL or <= 0
    raw_est = pos_row["est_battery_range_km"] if pos_row else None
    est_range_km: float | None = None
    est_range_source: str | None = None
    if raw_est is not None and float(raw_est) > 0:
        est_range_km = round(float(raw_est), 1)
        est_range_source = "telemetry"
    elif pos_row is not None:
        # Compute recent average Wh/km from last 10 valid drives (distance >= 2 km)
        recent_drives = conn.execute(
            """
            SELECT distance, start_rated_range_km, end_rated_range_km
            FROM drives
            WHERE car_id = ?
              AND distance >= 2.0
              AND start_rated_range_km IS NOT NULL
              AND end_rated_range_km IS NOT NULL
              AND (start_rated_range_km - end_rated_range_km) > 0.2
            ORDER BY start_date DESC
            LIMIT 10
            """,
            (car_id,),
        ).fetchall()
        sum_dist = sum(float(r["distance"]) for r in recent_drives)
        sum_r_used = sum(float(r["start_rated_range_km"]) - float(r["end_rated_range_km"]) for r in recent_drives)
        if sum_dist >= 2.0 and sum_r_used > 0.2:
            recent_wh_per_km = (sum_r_used * efficiency * 1000.0) / sum_dist
            recent_wh_per_km = max(90.0, min(400.0, recent_wh_per_km))
        else:
            recent_wh_per_km = (efficiency * 1000.0) if efficiency > 0 else 155.0

        usable_soc = (
            eff_usable_level
            if eff_usable_level is not None
            else eff_bat_level
        )
        cap_kwh = _get_usable_capacity_kwh(
            conn,
            car_id,
            efficiency,
            rated_range_km=eff_rated_range,
            battery_level=eff_bat_level,
        )
        if usable_soc is not None and float(usable_soc) >= 0:
            rem_kwh = (float(usable_soc) / 100.0) * cap_kwh
            est_range_km = round((rem_kwh * 1000.0) / recent_wh_per_km, 1)
            est_range_source = "estimated"
        elif eff_rated_range is not None and float(eff_rated_range) > 0:
            rem_kwh = float(eff_rated_range) * efficiency
            est_range_km = round((rem_kwh * 1000.0) / recent_wh_per_km, 1)
            est_range_source = "estimated"

    # Bounded 30-day indexed lookback fallback for TPMS / outside_temp / inside_temp when latest row is a Streaming frame (NULL)
    def _fallback_pos_scalar(col: str) -> tuple[Any, str | None, bool]:
        cur_val = pos_row[col] if pos_row else None
        if cur_val is not None:
            return cur_val, latest_pos_date, False
        fb = conn.execute(
            f"""
            SELECT date, {col} AS val
            FROM positions
            WHERE car_id = ? AND date >= ? AND {col} IS NOT NULL
            ORDER BY date DESC
            LIMIT 1
            """,
            (car_id, pos_cutoff_30d),
        ).fetchone()
        if fb is not None and fb["val"] is not None:
            return fb["val"], fb["date"], True
        return None, None, False

    out_temp, out_temp_ts, out_temp_fb = _fallback_pos_scalar("outside_temp")
    in_temp, in_temp_ts, in_temp_fb = _fallback_pos_scalar("inside_temp")

    tpms_fl = pos_row["tpms_pressure_fl"] if pos_row else None
    tpms_fr = pos_row["tpms_pressure_fr"] if pos_row else None
    tpms_rl = pos_row["tpms_pressure_rl"] if pos_row else None
    tpms_rr = pos_row["tpms_pressure_rr"] if pos_row else None
    tpms_ts: str | None = latest_pos_date if any(v is not None for v in (tpms_fl, tpms_fr, tpms_rl, tpms_rr)) else None
    tpms_fb = False
    if any(v is None for v in (tpms_fl, tpms_fr, tpms_rl, tpms_rr)):
        fb_tpms = conn.execute(
            """
            SELECT date, tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr
            FROM positions
            WHERE car_id = ? AND date >= ?
              AND (tpms_pressure_fl IS NOT NULL OR tpms_pressure_fr IS NOT NULL
                   OR tpms_pressure_rl IS NOT NULL OR tpms_pressure_rr IS NOT NULL)
            ORDER BY date DESC
            LIMIT 1
            """,
            (car_id, pos_cutoff_30d),
        ).fetchone()
        if fb_tpms is not None:
            if tpms_fl is None and fb_tpms["tpms_pressure_fl"] is not None:
                tpms_fl = fb_tpms["tpms_pressure_fl"]
                tpms_fb = True
            if tpms_fr is None and fb_tpms["tpms_pressure_fr"] is not None:
                tpms_fr = fb_tpms["tpms_pressure_fr"]
                tpms_fb = True
            if tpms_rl is None and fb_tpms["tpms_pressure_rl"] is not None:
                tpms_rl = fb_tpms["tpms_pressure_rl"]
                tpms_fb = True
            if tpms_rr is None and fb_tpms["tpms_pressure_rr"] is not None:
                tpms_rr = fb_tpms["tpms_pressure_rr"]
                tpms_fb = True
            if tpms_ts is None or tpms_fb:
                tpms_ts = fb_tpms["date"]

    temp_updated_at = out_temp_ts or in_temp_ts
    temp_is_fb = bool(out_temp_fb or in_temp_fb)

    latest_status: dict[str, Any] = {
        "state": state_row["state"] if state_row else "unknown",
        "state_since": state_row["start_date"] if state_row else None,
        "state_since_local": _to_local_iso(state_row["start_date"], timezone) if state_row else None,
        "date": latest_pos_date,
        "date_local": _to_local_iso(latest_pos_date, timezone) if latest_pos_date else None,
        "battery_level": pos_row["battery_level"] if pos_row else None,
        "usable_battery_level": pos_row["usable_battery_level"] if pos_row else None,
        "rated_battery_range_km": round(float(pos_row["rated_battery_range_km"]), 1)
        if (pos_row and pos_row["rated_battery_range_km"] is not None)
        else None,
        "ideal_battery_range_km": round(float(pos_row["ideal_battery_range_km"]), 1)
        if (pos_row and pos_row["ideal_battery_range_km"] is not None)
        else None,
        "est_battery_range_km": est_range_km,
        "est_range_source": est_range_source,
        "odometer_km": round(float(pos_row["odometer"]), 1)
        if (pos_row and pos_row["odometer"] is not None)
        else None,
        "outside_temp": out_temp,
        "inside_temp": in_temp,
        "outside_temp_updated_at": out_temp_ts,
        "outside_temp_updated_at_local": _to_local_iso(out_temp_ts, timezone) if out_temp_ts else None,
        "outside_temp_is_fallback": out_temp_fb,
        "inside_temp_updated_at": in_temp_ts,
        "inside_temp_updated_at_local": _to_local_iso(in_temp_ts, timezone) if in_temp_ts else None,
        "inside_temp_is_fallback": in_temp_fb,
        "temp_updated_at": temp_updated_at,
        "temp_updated_at_local": _to_local_iso(temp_updated_at, timezone) if temp_updated_at else None,
        "temp_is_fallback": temp_is_fb,
        "is_climate_on": bool(pos_row["is_climate_on"]) if (pos_row and pos_row["is_climate_on"] is not None) else False,
        "battery_heater_on": bool(pos_row["battery_heater_on"]) if (pos_row and pos_row["battery_heater_on"] is not None) else False,
        "tpms": {
            "fl": tpms_fl,
            "fr": tpms_fr,
            "rl": tpms_rl,
            "rr": tpms_rr,
        },
        "tpms_updated_at": tpms_ts,
        "tpms_updated_at_local": _to_local_iso(tpms_ts, timezone) if tpms_ts else None,
        "tpms_is_fallback": tpms_fb,
        **coords,
        "address_name": address_name,
        "address_short": shorten_address(address_name) if address_name else None,
    }

    if reference_date:
        ref_month = reference_date[:7]
        ref_year = reference_date[:4]
        ref_day = reference_date[:10] if len(reference_date) >= 10 else datetime.now(tz).strftime("%Y-%m-%d")
    else:
        now_local = datetime.now(tz)
        ref_month = now_local.strftime("%Y-%m")
        ref_year = now_local.strftime("%Y")
        ref_day = now_local.strftime("%Y-%m-%d")

    kpi_month = _query_kpi_window(conn, car_id, efficiency, cost_cfg, tz_mod, ref_month)
    kpi_year = _query_kpi_window(conn, car_id, efficiency, cost_cfg, tz_mod, ref_year)
    kpi_total = _query_kpi_window(conn, car_id, efficiency, cost_cfg, tz_mod, None)

    anchor_utc = now_utc
    if anchor_utc is None:
        anchor_utc = datetime.now(_UTC)
    status_24h = _compute_status_24h(conn, car_id, now_utc=anchor_utc)

    # 1. Today / Month distance increments (Asia/Shanghai)
    today_row = conn.execute(
        """
        SELECT COALESCE(SUM(distance), 0.0) AS dist
        FROM drives
        WHERE car_id = ?
          AND end_date IS NOT NULL
          AND distance IS NOT NULL
          AND distance >= 0.1
          AND strftime('%Y-%m-%d', datetime(start_date, ?)) = ?
        """,
        (car_id, tz_mod, ref_day),
    ).fetchone()
    today_distance_km = round(float(today_row["dist"] or 0.0), 1) if today_row else 0.0
    month_distance_km = round(float(kpi_month.get("distance_km") or 0.0), 1)

    # 2. Current charge cycle ('本箱电实跑'), aligned with get_charge_cycles() (> 0.5 kWh)
    cap_kwh_overview = _get_usable_capacity_kwh(
        conn,
        car_id,
        efficiency,
        rated_range_km=pos_row["rated_battery_range_km"] if pos_row else None,
        battery_level=pos_row["battery_level"] if pos_row else None,
    )
    last_valid_charge = conn.execute(
        """
        SELECT id, start_date, end_date, charge_energy_added,
               start_battery_level, end_battery_level,
               start_rated_range_km, end_rated_range_km
        FROM charging_processes
        WHERE car_id = ?
          AND COALESCE(charge_energy_added, 0) > 0.5
          AND start_date IS NOT NULL
        ORDER BY start_date DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()
    last_full_charge = conn.execute(
        """
        SELECT start_date, end_date
        FROM charging_processes
        WHERE car_id = ?
          AND COALESCE(charge_energy_added, 0) > 0.5
          AND end_battery_level IS NOT NULL
          AND end_battery_level >= 95
          AND start_date IS NOT NULL
        ORDER BY start_date DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()

    def _days_since_ts(ts_str: str | None) -> int | None:
        dt = _parse_utc(ts_str)
        if dt is None:
            return None
        diff_sec = (anchor_utc - dt).total_seconds()
        return max(0, int(diff_sec // 86400))

    days_since_last_charge: int | None = None
    days_since_last_full_charge: int | None = None
    current_cycle_distance_km = 0.0
    current_cycle_avg_wh_per_km: float | None = None
    current_cycle_kwh_per_100km: float | None = None
    current_cycle_drive_count = 0
    current_cycle_start_local: str | None = None

    if last_full_charge is not None:
        days_since_last_full_charge = _days_since_ts(last_full_charge["end_date"] or last_full_charge["start_date"])

    if last_valid_charge is not None:
        cyc_start = last_valid_charge["end_date"] or last_valid_charge["start_date"]
        days_since_last_charge = _days_since_ts(cyc_start)
        current_cycle_start_local = _to_local_iso(cyc_start, timezone) if cyc_start else None

        cyc_drives = conn.execute(
            """
            SELECT distance, start_rated_range_km, end_rated_range_km
            FROM drives
            WHERE car_id = ?
              AND start_date IS NOT NULL
              AND start_date >= ?
              AND distance IS NOT NULL
              AND distance >= 0.1
            ORDER BY start_date ASC
            """,
            (car_id, cyc_start),
        ).fetchall()
        drive_energy_sum = 0.0
        for cd in cyc_drives:
            d_val = float(cd["distance"] or 0.0)
            current_cycle_distance_km += d_val
            current_cycle_drive_count += 1
            d_sr = cd["start_rated_range_km"]
            d_er = cd["end_rated_range_km"]
            if d_sr is not None and d_er is not None and (float(d_sr) - float(d_er)) > 0:
                drive_energy_sum += (float(d_sr) - float(d_er)) * efficiency
        current_cycle_distance_km = round(current_cycle_distance_km, 1)

        cur_rated_val = pos_row["rated_battery_range_km"] if pos_row else None
        cur_soc_val = pos_row["battery_level"] if pos_row else None
        cyc_energy_kwh: float | None = None
        if (
            last_valid_charge["end_rated_range_km"] is not None
            and cur_rated_val is not None
            and (float(last_valid_charge["end_rated_range_km"]) - float(cur_rated_val)) > 0.5
        ):
            cyc_energy_kwh = (float(last_valid_charge["end_rated_range_km"]) - float(cur_rated_val)) * efficiency
        elif (
            last_valid_charge["end_battery_level"] is not None
            and cur_soc_val is not None
            and (int(last_valid_charge["end_battery_level"]) - int(cur_soc_val)) > 0
        ):
            cyc_energy_kwh = ((int(last_valid_charge["end_battery_level"]) - int(cur_soc_val)) / 100.0) * cap_kwh_overview
        elif drive_energy_sum > 0:
            cyc_energy_kwh = drive_energy_sum

        if cyc_energy_kwh is not None and cyc_energy_kwh > 0 and current_cycle_distance_km >= 0.5:
            current_cycle_avg_wh_per_km = round((cyc_energy_kwh * 1000.0) / current_cycle_distance_km, 1)
            current_cycle_kwh_per_100km = round(current_cycle_avg_wh_per_km / 10.0, 1)

    # 3. Dynamic state / parked monitoring summary
    cur_state = str(latest_status.get("state") or "unknown").lower()
    parked_duration_min: int | None = None
    parked_soc_delta_pct: int | None = None
    parked_cold_lock = False
    parked_cold_lock_pct = 0
    parked_since_local: str | None = None
    charger_power_kw: float | None = None
    charge_energy_added_kwh: float | None = None
    charge_limit_soc: int | None = None
    time_to_full_charge_min: int | None = None
    speed_kmh: float | None = None
    active_drive_distance_km: float | None = None
    active_drive_duration_min: int | None = None

    cur_bat = pos_row["battery_level"] if (pos_row and pos_row["battery_level"] is not None) else None
    cur_usable = pos_row["usable_battery_level"] if (pos_row and pos_row["usable_battery_level"] is not None) else None

    # Timestamp-based merge: NEVER let a stale pre-charge positions row override a newer charges sample
    # (applies both while charging AND immediately after charging finishes / transitions to online).
    if chg_pt_is_newer and latest_any_chg_pt is not None:
        chg_pt_date = latest_any_chg_pt["date"]
        effective_telemetry_date = chg_pt_date
        latest_status["date"] = chg_pt_date
        latest_status["date_local"] = _to_local_iso(chg_pt_date, timezone)
        if latest_any_chg_pt["battery_level"] is not None:
            latest_status["battery_level"] = int(latest_any_chg_pt["battery_level"])
            cur_bat = latest_status["battery_level"]
        if latest_any_chg_pt["usable_battery_level"] is not None:
            latest_status["usable_battery_level"] = int(latest_any_chg_pt["usable_battery_level"])
            cur_usable = latest_status["usable_battery_level"]
        if latest_any_chg_pt["rated_battery_range_km"] is not None:
            latest_status["rated_battery_range_km"] = round(float(latest_any_chg_pt["rated_battery_range_km"]), 1)
        if latest_any_chg_pt["ideal_battery_range_km"] is not None:
            latest_status["ideal_battery_range_km"] = round(float(latest_any_chg_pt["ideal_battery_range_km"]), 1)
        if latest_any_chg_pt["outside_temp"] is not None:
            latest_status["outside_temp"] = latest_any_chg_pt["outside_temp"]
            latest_status["outside_temp_updated_at"] = chg_pt_date
            latest_status["outside_temp_updated_at_local"] = _to_local_iso(chg_pt_date, timezone)
            latest_status["outside_temp_is_fallback"] = False
            latest_status["temp_updated_at"] = chg_pt_date
            latest_status["temp_updated_at_local"] = _to_local_iso(chg_pt_date, timezone)
            latest_status["temp_is_fallback"] = False
        if latest_any_chg_pt["battery_heater_on"] is not None:
            latest_status["battery_heater_on"] = bool(latest_any_chg_pt["battery_heater_on"])

    if cur_state == "charging":
        open_chg = conn.execute(
            """
            SELECT id, start_date, charge_energy_added
            FROM charging_processes
            WHERE car_id = ? AND end_date IS NULL
            ORDER BY start_date DESC
            LIMIT 1
            """,
            (car_id,),
        ).fetchone()
        chg_session_start = (
            (open_chg["start_date"] if (open_chg is not None and open_chg["start_date"]) else None)
            or (state_row["start_date"] if (state_row is not None and state_row["start_date"]) else None)
            or pos_cutoff_24h
        )
        if open_chg is not None:
            latest_chg_pt = conn.execute(
                """
                SELECT date, charger_power, charge_energy_added,
                       battery_level, usable_battery_level,
                       rated_battery_range_km, ideal_battery_range_km,
                       outside_temp, battery_heater_on
                FROM charges
                WHERE charging_process_id = ?
                ORDER BY date DESC
                LIMIT 1
                """,
                (open_chg["id"],),
            ).fetchone()
            if latest_chg_pt is not None:
                if latest_chg_pt["charger_power"] is not None:
                    charger_power_kw = round(float(latest_chg_pt["charger_power"]), 1)
                ea = latest_chg_pt["charge_energy_added"]
                if ea is not None:
                    charge_energy_added_kwh = round(float(ea), 2)
                # Refresh latest_status with live charging sample when newer than latest positions row
                chg_pt_date = latest_chg_pt["date"]
                if chg_pt_date and (latest_pos_date is None or str(chg_pt_date) >= str(latest_pos_date)):
                    latest_status["date"] = chg_pt_date
                    latest_status["date_local"] = _to_local_iso(chg_pt_date, timezone)
                    if latest_chg_pt["battery_level"] is not None:
                        latest_status["battery_level"] = int(latest_chg_pt["battery_level"])
                        cur_bat = latest_status["battery_level"]
                    if latest_chg_pt["usable_battery_level"] is not None:
                        latest_status["usable_battery_level"] = int(latest_chg_pt["usable_battery_level"])
                        cur_usable = latest_status["usable_battery_level"]
                    if latest_chg_pt["rated_battery_range_km"] is not None:
                        latest_status["rated_battery_range_km"] = round(float(latest_chg_pt["rated_battery_range_km"]), 1)
                    if latest_chg_pt["ideal_battery_range_km"] is not None:
                        latest_status["ideal_battery_range_km"] = round(float(latest_chg_pt["ideal_battery_range_km"]), 1)
                    if latest_chg_pt["outside_temp"] is not None:
                        latest_status["outside_temp"] = latest_chg_pt["outside_temp"]
                        latest_status["outside_temp_updated_at"] = chg_pt_date
                        latest_status["outside_temp_updated_at_local"] = _to_local_iso(chg_pt_date, timezone)
                        latest_status["outside_temp_is_fallback"] = False
                        latest_status["temp_updated_at"] = chg_pt_date
                        latest_status["temp_updated_at_local"] = _to_local_iso(chg_pt_date, timezone)
                        latest_status["temp_is_fallback"] = False
                    if latest_chg_pt["battery_heater_on"] is not None:
                        latest_status["battery_heater_on"] = bool(latest_chg_pt["battery_heater_on"])
            if charge_energy_added_kwh is None and open_chg["charge_energy_added"] is not None:
                charge_energy_added_kwh = round(float(open_chg["charge_energy_added"]), 2)
        if charger_power_kw is None and pos_row is not None and pos_row["power"] is not None and float(pos_row["power"]) < 0:
            charger_power_kw = round(abs(float(pos_row["power"])), 1)
        # Prefer indexed telemetry_raw_archives scoped to (car_id, current charging session) -> O(log N)
        try:
            raw_chg = conn.execute(
                """
                SELECT date, payload_zlib
                FROM telemetry_raw_archives
                WHERE car_id = ? AND date >= ?
                ORDER BY date DESC
                LIMIT 1
                """,
                (car_id, chg_session_start),
            ).fetchone()
            if raw_chg is not None and raw_chg["payload_zlib"]:
                payload = json.loads(zlib.decompress(raw_chg["payload_zlib"]).decode("utf-8"))
                cs = payload.get("charge_state") if isinstance(payload, dict) else None
                if isinstance(cs, dict):
                    raw_lim = cs.get("charge_limit_soc")
                    if raw_lim is not None:
                        charge_limit_soc = int(raw_lim)
                    raw_ttf = cs.get("time_to_full_charge")
                    if raw_ttf is not None and float(raw_ttf) > 0:
                        time_to_full_charge_min = max(0, int(round(float(raw_ttf) * 60.0)))
        except Exception:
            pass
        # Bounded 24h fallback on positions (strictly indexed via idx_positions_car_date, never full-table scan)
        if charge_limit_soc is None:
            try:
                lim_row = conn.execute(
                    """
                    SELECT charge_limit_soc
                    FROM positions
                    WHERE car_id = ? AND date >= ? AND charge_limit_soc IS NOT NULL
                    ORDER BY date DESC
                    LIMIT 1
                    """,
                    (car_id, pos_cutoff_24h),
                ).fetchone()
                if lim_row is not None and lim_row["charge_limit_soc"] is not None:
                    charge_limit_soc = int(lim_row["charge_limit_soc"])
            except sqlite3.OperationalError:
                pass
        if time_to_full_charge_min is None:
            try:
                ttf_row = conn.execute(
                    """
                    SELECT time_to_full_charge
                    FROM positions
                    WHERE car_id = ? AND date >= ? AND time_to_full_charge IS NOT NULL AND time_to_full_charge > 0
                    ORDER BY date DESC
                    LIMIT 1
                    """,
                    (car_id, pos_cutoff_24h),
                ).fetchone()
                if ttf_row is not None and ttf_row["time_to_full_charge"] is not None:
                    time_to_full_charge_min = max(0, int(round(float(ttf_row["time_to_full_charge"]) * 60.0)))
            except sqlite3.OperationalError:
                pass
    elif cur_state == "driving":
        speed_kmh = round(float(pos_row["speed"] or 0.0), 0) if pos_row else 0.0
        open_drv = conn.execute(
            """
            SELECT start_date, start_km, distance, duration_min
            FROM drives
            WHERE car_id = ? AND end_date IS NULL
            ORDER BY start_date DESC
            LIMIT 1
            """,
            (car_id,),
        ).fetchone()
        if open_drv is not None:
            if open_drv["distance"] is not None:
                active_drive_distance_km = round(float(open_drv["distance"]), 1)
            elif open_drv["start_km"] is not None and pos_row is not None and pos_row["odometer"] is not None:
                active_drive_distance_km = round(max(0.0, float(pos_row["odometer"]) - float(open_drv["start_km"])), 1)
            s_dt = _parse_utc(open_drv["start_date"])
            if s_dt is not None:
                active_drive_duration_min = max(0, int((anchor_utc - s_dt).total_seconds() // 60))
            elif open_drv["duration_min"] is not None:
                active_drive_duration_min = max(0, int(open_drv["duration_min"]))
        if active_drive_distance_km is None:
            active_drive_distance_km = 0.0
        if active_drive_duration_min is None:
            active_drive_duration_min = 0
    else:
        # Parked state (asleep / offline / online non-driving non-charging)
        last_drv_end = conn.execute(
            """
            SELECT end_date, end_position_id
            FROM drives
            WHERE car_id = ? AND end_date IS NOT NULL
            ORDER BY end_date DESC
            LIMIT 1
            """,
            (car_id,),
        ).fetchone()
        last_chg_end = conn.execute(
            """
            SELECT end_date, end_battery_level
            FROM charging_processes
            WHERE car_id = ? AND end_date IS NOT NULL
            ORDER BY end_date DESC
            LIMIT 1
            """,
            (car_id,),
        ).fetchone()

        park_ts: str | None = None
        park_start_soc: int | None = None
        park_start_usable: int | None = None
        drv_end_ts = last_drv_end["end_date"] if last_drv_end else None
        chg_end_ts = last_chg_end["end_date"] if last_chg_end else None

        if drv_end_ts and (not chg_end_ts or str(drv_end_ts) >= str(chg_end_ts)):
            park_ts = drv_end_ts
            if last_drv_end["end_position_id"] is not None:
                ep = conn.execute(
                    "SELECT battery_level, usable_battery_level FROM positions WHERE id = ?",
                    (last_drv_end["end_position_id"],),
                ).fetchone()
                if ep is not None:
                    park_start_soc = int(ep["battery_level"]) if ep["battery_level"] is not None else None
                    park_start_usable = int(ep["usable_battery_level"]) if ep["usable_battery_level"] is not None else None
        elif chg_end_ts:
            park_ts = chg_end_ts
            if last_chg_end["end_battery_level"] is not None:
                park_start_soc = int(last_chg_end["end_battery_level"])
        elif state_row and state_row["start_date"]:
            park_ts = state_row["start_date"]

        if park_ts and (park_start_soc is None or park_start_usable is None):
            fb_park = conn.execute(
                """
                SELECT battery_level, usable_battery_level
                FROM positions
                WHERE car_id = ? AND date <= ? AND battery_level IS NOT NULL
                ORDER BY date DESC
                LIMIT 1
                """,
                (car_id, park_ts),
            ).fetchone()
            if fb_park is not None:
                if park_start_soc is None and fb_park["battery_level"] is not None:
                    park_start_soc = int(fb_park["battery_level"])
                if park_start_usable is None and fb_park["usable_battery_level"] is not None:
                    park_start_usable = int(fb_park["usable_battery_level"])

        park_dt = _parse_utc(park_ts)
        # Anti-time-regression guard: never compute parked drain or duration from a stale telemetry
        # frame whose timestamp is earlier than or equal to the last drive/charge end timestamp.
        telemetry_is_post_event = bool(
            park_ts
            and effective_telemetry_date
            and str(effective_telemetry_date) > str(park_ts)
        )
        if park_dt is not None:
            parked_since_local = _to_local_iso(park_ts, timezone)
            if telemetry_is_post_event:
                parked_duration_min = max(0, int((anchor_utc - park_dt).total_seconds() // 60))
            else:
                parked_duration_min = 0

        if not telemetry_is_post_event:
            parked_soc_delta_pct = 0
        elif cur_bat is not None and park_start_soc is not None:
            parked_soc_delta_pct = int(cur_bat) - int(park_start_soc)

        cur_gap = max(0, int(cur_bat) - int(cur_usable)) if (cur_bat is not None and cur_usable is not None) else 0
        start_gap = (
            max(0, int(park_start_soc) - int(park_start_usable))
            if (park_start_soc is not None and park_start_usable is not None)
            else 0
        )
        if cur_gap > 0:
            parked_cold_lock = True
            parked_cold_lock_pct = max(cur_gap - start_gap, cur_gap)

    return {
        "car": car_info,
        "latest_status": latest_status,
        "status_24h": status_24h,
        "kpi": {
            "month": {"period": ref_month, **kpi_month},
            "year": {"period": ref_year, **kpi_year},
            "total": {"period": "all", **kpi_total},
        },
        # v20261229g: 4-cell cockpit summary fields (strictly read-only, backwards compatible)
        "today_distance_km": today_distance_km,
        "month_distance_km": month_distance_km,
        "current_cycle_distance_km": current_cycle_distance_km,
        "current_cycle_drive_count": current_cycle_drive_count,
        "current_cycle_start_local": current_cycle_start_local,
        "days_since_last_charge": days_since_last_charge,
        "days_since_last_full_charge": days_since_last_full_charge,
        "current_cycle_avg_wh_per_km": current_cycle_avg_wh_per_km,
        "current_cycle_kwh_per_100km": current_cycle_kwh_per_100km,
        "parked_duration_min": parked_duration_min,
        "parked_since_local": parked_since_local,
        "parked_soc_delta_pct": parked_soc_delta_pct,
        "parked_cold_lock": parked_cold_lock,
        "parked_cold_lock_pct": parked_cold_lock_pct,
        "charger_power_kw": charger_power_kw,
        "charge_energy_added_kwh": charge_energy_added_kwh,
        "charge_limit_soc": charge_limit_soc,
        "time_to_full_charge_min": time_to_full_charge_min,
        "speed_kmh": speed_kmh,
        "active_drive_distance_km": active_drive_distance_km,
        "active_drive_duration_min": active_drive_duration_min,
        "currency": cost_cfg["currency"],
        "currency_symbol": cost_cfg["currency_symbol"],
        "timezone": timezone,
    }


def get_tpms_history(
    conn: sqlite3.Connection,
    days: int = 30,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Aggregate daily average tire pressure (bar) for FL/FR/RL/RR over the past N days using idx_positions_car_date."""
    num_days = max(1, min(int(days), 365))
    tz_mod = _tz_modifier(timezone)

    # Anchor window to latest position date (O(log N) via idx_positions_car_date) so historical DBs also return data
    max_row = conn.execute(
        "SELECT date FROM positions WHERE car_id = ? ORDER BY date DESC LIMIT 1",
        (car_id,),
    ).fetchone()
    if not max_row or not max_row["date"]:
        return {
            "car_id": car_id,
            "days": num_days,
            "low_warning_bar": 2.4,
            "points": [],
        }

    end_dt = _parse_utc(max_row["date"]) or datetime.now(_UTC)
    start_dt = end_dt - timedelta(days=num_days)
    start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")

    rows = conn.execute(
        """
        SELECT
            date(datetime(date, ?)) AS day,
            AVG(CASE WHEN tpms_pressure_fl BETWEEN 1.0 AND 4.5 THEN tpms_pressure_fl END) AS fl,
            AVG(CASE WHEN tpms_pressure_fr BETWEEN 1.0 AND 4.5 THEN tpms_pressure_fr END) AS fr,
            AVG(CASE WHEN tpms_pressure_rl BETWEEN 1.0 AND 4.5 THEN tpms_pressure_rl END) AS rl,
            AVG(CASE WHEN tpms_pressure_rr BETWEEN 1.0 AND 4.5 THEN tpms_pressure_rr END) AS rr
        FROM positions
        WHERE car_id = ?
          AND date >= ?
          AND (
              (tpms_pressure_fl BETWEEN 1.0 AND 4.5)
              OR (tpms_pressure_fr BETWEEN 1.0 AND 4.5)
              OR (tpms_pressure_rl BETWEEN 1.0 AND 4.5)
              OR (tpms_pressure_rr BETWEEN 1.0 AND 4.5)
          )
        GROUP BY day
        ORDER BY day ASC
        """,
        (tz_mod, car_id, start_str),
    ).fetchall()

    points: list[dict[str, Any]] = []
    for r in rows:
        if not r["day"]:
            continue
        points.append(
            {
                "day": r["day"],
                "fl": round(float(r["fl"]), 2) if r["fl"] is not None else None,
                "fr": round(float(r["fr"]), 2) if r["fr"] is not None else None,
                "rl": round(float(r["rl"]), 2) if r["rl"] is not None else None,
                "rr": round(float(r["rr"]), 2) if r["rr"] is not None else None,
            }
        )

    return {
        "car_id": car_id,
        "days": num_days,
        "low_warning_bar": 2.4,
        "points": points,
    }


def _evaluate_tpms_diagnostics(
    reading: dict[str, Any] | None,
    low_warning_bar: float = 2.3,
    diff_warning_bar: float = 0.2,
) -> dict[str, Any]:
    """Check single-wheel low pressure (< low_warning_bar) and imbalance/slow-leak (>= diff_warning_bar)."""
    wheel_labels = (("fl", "左前 FL"), ("fr", "右前 FR"), ("rl", "左后 RL"), ("rr", "右后 RR"))
    if not reading:
        return {
            "status": "unknown",
            "has_alert": False,
            "low_warning_bar": low_warning_bar,
            "diff_warning_bar": diff_warning_bar,
            "low_wheels": [],
            "imbalance_alerts": [],
            "front_diff": None,
            "rear_diff": None,
            "overall_diff": None,
            "min_bar": None,
            "max_bar": None,
            "summary": "暂无有效胎压采样数据",
        }

    vals: dict[str, float] = {}
    low_wheels: list[dict[str, Any]] = []
    for k, lbl in wheel_labels:
        v = reading.get(k)
        if v is None:
            continue
        fv = round(float(v), 2)
        vals[k] = fv
        if fv < low_warning_bar:
            low_wheels.append({"wheel": k, "label": lbl, "value": fv})

    front_diff = round(abs(vals["fl"] - vals["fr"]), 2) if ("fl" in vals and "fr" in vals) else None
    rear_diff = round(abs(vals["rl"] - vals["rr"]), 2) if ("rl" in vals and "rr" in vals) else None
    min_bar = min(vals.values()) if vals else None
    max_bar = max(vals.values()) if vals else None
    overall_diff = round(max_bar - min_bar, 2) if (min_bar is not None and max_bar is not None) else None

    imbalance_alerts: list[str] = []
    if front_diff is not None and front_diff >= diff_warning_bar:
        imbalance_alerts.append(f"前轴左右压差 {front_diff:.2f} bar")
    if rear_diff is not None and rear_diff >= diff_warning_bar:
        imbalance_alerts.append(f"后轴左右压差 {rear_diff:.2f} bar")
    if not imbalance_alerts and overall_diff is not None and overall_diff >= diff_warning_bar:
        imbalance_alerts.append(f"四轮最大压差 {overall_diff:.2f} bar")

    if low_wheels:
        status = "alert"
        w_txt = "、".join(f"{w['label']} {w['value']:.2f}" for w in low_wheels)
        summary = f"低压预警：{w_txt} bar（低于 {low_warning_bar:.1f} bar）"
        if imbalance_alerts:
            summary += f"；另检测到{'，'.join(imbalance_alerts)}"
    elif imbalance_alerts:
        status = "warn"
        summary = f"慢漏气/失衡提示：{'，'.join(imbalance_alerts)}（≥ {diff_warning_bar:.1f} bar），建议复查气门与胎面"
    elif vals:
        status = "ok"
        summary = (
            f"四轮胎压均衡正常（范围 {min_bar:.2f}–{max_bar:.2f} bar，"
            f"最大压差 {overall_diff:.2f} bar）"
        )
    else:
        status = "unknown"
        summary = "暂无有效胎压采样数据"

    return {
        "status": status,
        "has_alert": bool(low_wheels or imbalance_alerts),
        "low_warning_bar": low_warning_bar,
        "diff_warning_bar": diff_warning_bar,
        "low_wheels": low_wheels,
        "imbalance_alerts": imbalance_alerts,
        "front_diff": front_diff,
        "rear_diff": rear_diff,
        "overall_diff": overall_diff,
        "min_bar": min_bar,
        "max_bar": max_bar,
        "summary": summary,
    }


def get_tpms_drive_history(
    conn: sqlite3.Connection,
    days: int = 90,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
    low_warning_bar: float = 2.3,
    diff_warning_bar: float = 0.2,
    max_drives: int = 300,
) -> dict[str, Any]:
    """Per-drive last valid TPMS snapshot via idx_drives_car_start + idx_positions_drive_date (zero full table scan)."""
    num_days = max(1, min(int(days), 365))
    cap_drives = max(10, min(int(max_drives), 500))

    # Latest non-null reading via idx_positions_car_date
    latest_row = conn.execute(
        """
        SELECT date, tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr
        FROM positions
        WHERE car_id = ?
          AND (
              (tpms_pressure_fl BETWEEN 1.0 AND 4.5)
              OR (tpms_pressure_fr BETWEEN 1.0 AND 4.5)
              OR (tpms_pressure_rl BETWEEN 1.0 AND 4.5)
              OR (tpms_pressure_rr BETWEEN 1.0 AND 4.5)
          )
        ORDER BY date DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()

    def _clean_bar(v: Any) -> float | None:
        if v is None:
            return None
        fv = float(v)
        return round(fv, 2) if 1.0 <= fv <= 4.5 else None

    current: dict[str, Any] | None = None
    if latest_row:
        current = {
            "date": latest_row["date"],
            "updated_at_local": _to_local_iso(latest_row["date"], timezone),
            "fl": _clean_bar(latest_row["tpms_pressure_fl"]),
            "fr": _clean_bar(latest_row["tpms_pressure_fr"]),
            "rl": _clean_bar(latest_row["tpms_pressure_rl"]),
            "rr": _clean_bar(latest_row["tpms_pressure_rr"]),
        }

    # Anchor window to latest drive or latest position
    anchor_row = conn.execute(
        "SELECT end_date, start_date FROM drives WHERE car_id = ? ORDER BY start_date DESC LIMIT 1",
        (car_id,),
    ).fetchone()
    anchor_str = (
        (anchor_row["end_date"] or anchor_row["start_date"]) if anchor_row else None
    ) or (latest_row["date"] if latest_row else None)

    if not anchor_str:
        return {
            "car_id": car_id,
            "days": num_days,
            "low_warning_bar": low_warning_bar,
            "diff_warning_bar": diff_warning_bar,
            "current": current,
            "latest_drive": None,
            "diagnostics": _evaluate_tpms_diagnostics(current, low_warning_bar, diff_warning_bar),
            "drive_count": 0,
            "points": [],
            "recent_drives": [],
        }

    end_dt = _parse_utc(anchor_str) or datetime.now(_UTC)
    start_str = (end_dt - timedelta(days=num_days)).strftime("%Y-%m-%d %H:%M:%S")

    drive_rows = conn.execute(
        """
        SELECT
            d.id,
            d.start_date,
            d.end_date,
            d.distance,
            d.outside_temp_avg,
            COALESCE(eg.name, ea.name, ea.display_name) AS end_place
        FROM drives d
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        WHERE d.car_id = ?
          AND d.start_date >= ?
        ORDER BY d.start_date DESC
        LIMIT ?
        """,
        (car_id, start_str, cap_drives),
    ).fetchall()

    points_desc: list[dict[str, Any]] = []
    for dr in drive_rows:
        tp_row = conn.execute(
            """
            SELECT date, tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr
            FROM positions
            WHERE drive_id = ?
              AND (
                  (tpms_pressure_fl BETWEEN 1.0 AND 4.5)
                  OR (tpms_pressure_fr BETWEEN 1.0 AND 4.5)
                  OR (tpms_pressure_rl BETWEEN 1.0 AND 4.5)
                  OR (tpms_pressure_rr BETWEEN 1.0 AND 4.5)
              )
            ORDER BY date DESC
            LIMIT 1
            """,
            (dr["id"],),
        ).fetchone()
        if not tp_row:
            continue
        fl = _clean_bar(tp_row["tpms_pressure_fl"])
        fr = _clean_bar(tp_row["tpms_pressure_fr"])
        rl = _clean_bar(tp_row["tpms_pressure_rl"])
        rr = _clean_bar(tp_row["tpms_pressure_rr"])
        vals = [v for v in (fl, fr, rl, rr) if v is not None]
        if not vals:
            continue
        min_b = min(vals)
        max_b = max(vals)
        max_diff = round(max_b - min_b, 2)
        f_diff = round(abs(fl - fr), 2) if (fl is not None and fr is not None) else None
        r_diff = round(abs(rl - rr), 2) if (rl is not None and rr is not None) else None
        is_low = min_b < low_warning_bar
        is_diff_warn = max_diff >= diff_warning_bar
        ts_local = _to_local_iso(tp_row["date"] or dr["end_date"] or dr["start_date"], timezone)
        end_local = _to_local_iso(dr["end_date"] or dr["start_date"], timezone)
        place_short = shorten_address(dr["end_place"]) if dr["end_place"] else ""
        points_desc.append(
            {
                "drive_id": int(dr["id"]),
                "date": tp_row["date"],
                "time_local": ts_local,
                "end_date_local": end_local,
                "day": (ts_local or "")[:10],
                "label": (ts_local or "")[5:16] if len(ts_local or "") >= 16 else (ts_local or ""),
                "distance_km": round(float(dr["distance"] or 0.0), 1),
                "outside_temp_avg": round(float(dr["outside_temp_avg"]), 1) if dr["outside_temp_avg"] is not None else None,
                "end_address_short": place_short or "行程终点",
                "fl": fl,
                "fr": fr,
                "rl": rl,
                "rr": rr,
                "min_bar": min_b,
                "max_bar": max_b,
                "front_diff": f_diff,
                "rear_diff": r_diff,
                "max_diff": max_diff,
                "is_low": is_low,
                "is_diff_warn": is_diff_warn,
            }
        )

    latest_drive = points_desc[0] if points_desc else None
    points_asc = list(reversed(points_desc))
    diag_source = current or latest_drive
    diagnostics = _evaluate_tpms_diagnostics(diag_source, low_warning_bar, diff_warning_bar)

    return {
        "car_id": car_id,
        "days": num_days,
        "low_warning_bar": low_warning_bar,
        "diff_warning_bar": diff_warning_bar,
        "current": current,
        "latest_drive": latest_drive,
        "diagnostics": diagnostics,
        "drive_count": len(points_asc),
        "points": points_asc,
        "recent_drives": points_desc[:60],
    }


# ---------------------------------------------------------------------------
# 2. Drives List & Detail
# ---------------------------------------------------------------------------


def list_drives(
    conn: sqlite3.Connection,
    car_id: int = 1,
    page: int = 1,
    page_size: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    keyword: str | None = None,
    min_distance: float | None = None,
    hide_short: bool = True,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Paginated drive listing with address/geofence names, SOC/energy metrics, and short-drive filtering."""
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 200))
    tz_mod = _tz_modifier(timezone)
    efficiency = _get_car_efficiency(conn, car_id)
    cap_kwh = _get_usable_capacity_kwh(conn, car_id, efficiency)

    base_clauses = ["d.car_id = ?"]
    base_params: list[Any] = [car_id]

    if start_date:
        base_clauses.append("date(datetime(d.start_date, ?)) >= ?")
        base_params.extend([tz_mod, start_date[:10]])
    if end_date:
        base_clauses.append("date(datetime(d.start_date, ?)) <= ?")
        base_params.extend([tz_mod, end_date[:10]])
    if min_distance is not None:
        base_clauses.append("COALESCE(d.distance, 0) >= ?")
        base_params.append(float(min_distance))
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        base_clauses.append(
            "(sa.display_name LIKE ? OR sa.name LIKE ? OR ea.display_name LIKE ? "
            "OR ea.name LIKE ? OR sg.name LIKE ? OR eg.name LIKE ?)"
        )
        base_params.extend([kw, kw, kw, kw, kw, kw])

    base_where_sql = " AND ".join(base_clauses)

    # Count hidden short repositions (< 0.1 km) matching the same base filters
    hidden_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE {base_where_sql} AND COALESCE(d.distance, 0) < 0.1
        """,
        base_params,
    ).fetchone()
    hidden_short_count = int(hidden_row["cnt"]) if hidden_row else 0

    where_clauses = list(base_clauses)
    params = list(base_params)
    if hide_short:
        where_clauses.append("COALESCE(d.distance, 0) >= 0.1")

    where_sql = " AND ".join(where_clauses)

    total_row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS cnt,
            COALESCE(SUM(COALESCE(d.distance, 0.0)), 0.0) AS total_distance_km,
            COALESCE(SUM(
                CASE
                    WHEN d.start_rated_range_km IS NOT NULL AND d.end_rated_range_km IS NOT NULL
                         AND (d.start_rated_range_km - d.end_rated_range_km) > 0
                        THEN (d.start_rated_range_km - d.end_rated_range_km) * ?
                    ELSE 0.0
                END
            ), 0.0) AS total_energy_kwh,
            COALESCE(SUM(
                CASE
                    WHEN d.start_rated_range_km IS NOT NULL AND d.end_rated_range_km IS NOT NULL
                         AND d.distance IS NOT NULL AND d.distance >= 0.1
                         AND (d.start_rated_range_km - d.end_rated_range_km) > 0
                        THEN (d.start_rated_range_km - d.end_rated_range_km)
                    ELSE 0.0
                END
            ), 0.0) AS range_used_km,
            COALESCE(SUM(
                CASE
                    WHEN d.start_rated_range_km IS NOT NULL AND d.end_rated_range_km IS NOT NULL
                         AND d.distance IS NOT NULL AND d.distance >= 0.1
                         AND (d.start_rated_range_km - d.end_rated_range_km) > 0
                        THEN d.distance
                    ELSE 0.0
                END
            ), 0.0) AS range_dist_km
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE {where_sql}
        """,
        [efficiency, *params],
    ).fetchone()
    total = int(total_row["cnt"]) if total_row else 0
    sum_dist_km = round(float(total_row["total_distance_km"] or 0.0), 2) if total_row else 0.0
    sum_energy_kwh = round(float(total_row["total_energy_kwh"] or 0.0), 2) if total_row else 0.0
    sum_range_used = float(total_row["range_used_km"] or 0.0) if total_row else 0.0
    sum_range_dist = float(total_row["range_dist_km"] or 0.0) if total_row else 0.0
    avg_cons_100 = (
        round((sum_range_used * efficiency * 100.0) / sum_range_dist, 1)
        if sum_range_dist >= 0.1 and sum_range_used > 0
        else None
    )
    avg_eff_pct = (
        round((sum_range_dist / sum_range_used) * 100.0, 1)
        if sum_range_used >= 0.1 and sum_range_dist > 0
        else None
    )
    summary = {
        "total_drives": total,
        "total_distance_km": sum_dist_km,
        "total_energy_kwh": sum_energy_kwh,
        "avg_consumption_kwh_per_100km": avg_cons_100,
        "avg_efficiency_pct": avg_eff_pct,
    }

    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        SELECT
            d.id, d.start_date, d.end_date, d.outside_temp_avg, d.inside_temp_avg,
            d.speed_max, d.power_max, d.power_min, d.distance, d.duration_min,
            d.start_km, d.end_km, d.start_rated_range_km, d.end_rated_range_km,
            d.start_ideal_range_km, d.end_ideal_range_km, d.car_id,
            d.start_address_id, d.end_address_id,
            d.start_geofence_id, d.end_geofence_id,
            COALESCE(sa.name, sa.display_name) AS start_address_name,
            sa.display_name AS start_address_full,
            COALESCE(ea.name, ea.display_name) AS end_address_name,
            ea.display_name AS end_address_full,
            sg.name AS start_geofence_name,
            eg.name AS end_geofence_name,
            sp.battery_level AS start_battery_level,
            ep.battery_level AS end_battery_level
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        LEFT JOIN positions sp ON d.start_position_id = sp.id
        LEFT JOIN positions ep ON d.end_position_id = ep.id
        WHERE {where_sql}
        ORDER BY d.start_date DESC
        LIMIT ? OFFSET ?
        """,
        [*params, page_size, offset],
    ).fetchall()

    # Preload geofences once for zero-API local fallback when start/end address is missing
    geofences_cache: list[dict[str, Any]] = []
    try:
        geofences_cache = [dict(g) for g in conn.execute("SELECT * FROM geofences").fetchall()]
    except sqlite3.OperationalError:
        geofences_cache = []

    def _fallback_drive_endpoint(drive_id: int, is_start: bool) -> tuple[str | None, str | None]:
        order_sql = "ASC" if is_start else "DESC"
        p_gps = conn.execute(
            f"""
            SELECT latitude, longitude
            FROM positions
            WHERE drive_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL
            ORDER BY date {order_sql}, id {order_sql}
            LIMIT 1
            """,
            (drive_id,),
        ).fetchone()
        if p_gps is None:
            return None, None
        gf = match_geofence(p_gps["latitude"], p_gps["longitude"], geofences_cache)
        if gf and gf.get("name"):
            nm = str(gf["name"])
            return nm, nm
        addr_nm = _lookup_local_address_name(conn, p_gps["latitude"], p_gps["longitude"], radius_m=300.0)
        if addr_nm:
            return addr_nm, shorten_address(addr_nm) or addr_nm
        return None, None

    # Batch-query strictly separated drive flags (cold lock / cabin climate / battery heater)
    # Strictly scoped to current page drive_ids via idx_positions_drive_date.
    drive_ids = [int(r["id"]) for r in rows]
    hvac_map: dict[int, tuple[bool, bool, int, int]] = {}
    if drive_ids:
        try:
            pos_cols = {
                (pr["name"] if isinstance(pr, sqlite3.Row) else pr[1])
                for pr in conn.execute("PRAGMA table_info(positions)").fetchall()
            }
            bh_expr = (
                "MAX(CASE WHEN COALESCE(battery_heater_on, 0) = 1 OR COALESCE(battery_heater, 0) = 1 THEN 1 ELSE 0 END)"
                if "battery_heater" in pos_cols
                else "MAX(COALESCE(battery_heater_on, 0))"
            )
            lock_expr = (
                "MAX(CASE WHEN battery_level IS NOT NULL AND usable_battery_level IS NOT NULL "
                "AND battery_level > usable_battery_level THEN battery_level - usable_battery_level ELSE 0 END)"
                if "usable_battery_level" in pos_cols
                else "0"
            )
            placeholders = ",".join(["?"] * len(drive_ids))
            hvac_rows = conn.execute(
                f"""
                SELECT drive_id,
                       MAX(COALESCE(is_climate_on, 0)) AS any_clim,
                       {bh_expr} AS any_bh,
                       {lock_expr} AS max_lock_pct
                FROM positions
                WHERE drive_id IN ({placeholders})
                GROUP BY drive_id
                """,
                drive_ids,
            ).fetchall()
            for hr in hvac_rows:
                did_h = int(hr["drive_id"])
                max_lk = int(round(float(hr["max_lock_pct"] or 0)))
                rel_pct = 0
                if max_lk > 0 and "usable_battery_level" in pos_cols:
                    first_u = conn.execute(
                        """
                        SELECT battery_level, usable_battery_level
                        FROM positions
                        WHERE drive_id = ? AND battery_level IS NOT NULL AND usable_battery_level IS NOT NULL
                        ORDER BY date ASC, id ASC LIMIT 1
                        """,
                        (did_h,),
                    ).fetchone()
                    last_u = conn.execute(
                        """
                        SELECT battery_level, usable_battery_level
                        FROM positions
                        WHERE drive_id = ? AND battery_level IS NOT NULL AND usable_battery_level IS NOT NULL
                        ORDER BY date DESC, id DESC LIMIT 1
                        """,
                        (did_h,),
                    ).fetchone()
                    if first_u is not None and last_u is not None:
                        s_gap = max(0, int(round(float(first_u["battery_level"]) - float(first_u["usable_battery_level"]))))
                        e_gap = max(0, int(round(float(last_u["battery_level"]) - float(last_u["usable_battery_level"]))))
                        rel_pct = max(0, s_gap - e_gap)
                hvac_map[did_h] = (bool(hr["any_clim"]), bool(hr["any_bh"]), max_lk, rel_pct)
        except sqlite3.OperationalError:
            pass

    # Lightweight SVG route thumbnail downsampling (<=20 pts normalized to [0..100, 0..100])
    # Strictly scoped to current page drive_ids via idx_positions_drive_date.
    route_points_map: dict[int, list[list[float]]] = {}
    if drive_ids:
        def _normalize_preview(raw_pts: list[tuple[float, float]], max_pts: int = 20, pad: float = 10.0) -> list[list[float]]:
            n = len(raw_pts)
            if n < 2:
                return []
            if n > max_pts:
                sampled = [raw_pts[int(round(i * (n - 1) / (max_pts - 1)))] for i in range(max_pts)]
            else:
                sampled = raw_pts
            lats = [p[0] for p in sampled]
            lngs = [p[1] for p in sampled]
            min_lat, max_lat = min(lats), max(lats)
            min_lng, max_lng = min(lngs), max(lngs)
            mid_lat = (min_lat + max_lat) * 0.5
            cos_lat = max(0.15, math.cos(math.radians(mid_lat)))
            span_y = max_lat - min_lat
            span_x = (max_lng - min_lng) * cos_lat
            max_span = max(span_x, span_y)
            if max_span < 1e-4:
                return []
            inner = 100.0 - 2.0 * pad
            scale = inner / max_span
            off_x = pad + (inner - span_x * scale) * 0.5
            off_y = pad + (inner - span_y * scale) * 0.5
            out: list[list[float]] = []
            for lat, lng in sampled:
                x = off_x + ((lng - min_lng) * cos_lat) * scale
                # Invert latitude so North is up (smaller SVG y)
                y = off_y + (max_lat - lat) * scale
                out.append([round(x, 1), round(y, 1)])
            return out

        for did in drive_ids:
            try:
                mid_rows = conn.execute(
                    """
                    SELECT latitude, longitude
                    FROM positions
                    WHERE drive_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL
                      AND (id % 40 = 0)
                    ORDER BY date ASC
                    """,
                    (did,),
                ).fetchall()
                if len(mid_rows) >= 4:
                    p_first = conn.execute(
                        """
                        SELECT latitude, longitude FROM positions
                        WHERE drive_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL
                        ORDER BY date ASC LIMIT 1
                        """,
                        (did,),
                    ).fetchone()
                    p_last = conn.execute(
                        """
                        SELECT latitude, longitude FROM positions
                        WHERE drive_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL
                        ORDER BY date DESC LIMIT 1
                        """,
                        (did,),
                    ).fetchone()
                    coords = []
                    if p_first is not None:
                        coords.append((float(p_first["latitude"]), float(p_first["longitude"])))
                    coords.extend((float(pr["latitude"]), float(pr["longitude"])) for pr in mid_rows)
                    if p_last is not None:
                        coords.append((float(p_last["latitude"]), float(p_last["longitude"])))
                else:
                    p_rows = conn.execute(
                        """
                        SELECT latitude, longitude
                        FROM positions
                        WHERE drive_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL
                        ORDER BY date ASC
                        """,
                        (did,),
                    ).fetchall()
                    coords = [(float(pr["latitude"]), float(pr["longitude"])) for pr in p_rows]
                route_points_map[did] = _normalize_preview(coords, max_pts=20, pad=10.0)
            except sqlite3.OperationalError:
                route_points_map[did] = []

    items: list[dict[str, Any]] = []
    for r in rows:
        metrics = _compute_drive_metrics(
            r["distance"],
            r["duration_min"],
            r["start_rated_range_km"],
            r["end_rated_range_km"],
            efficiency,
        )
        start_soc = int(r["start_battery_level"]) if r["start_battery_level"] is not None else None
        end_soc = int(r["end_battery_level"]) if r["end_battery_level"] is not None else None
        energy_used = metrics["energy_consumed_kwh"]
        if energy_used is None and r["start_ideal_range_km"] is not None and r["end_ideal_range_km"] is not None:
            ideal_diff = float(r["start_ideal_range_km"]) - float(r["end_ideal_range_km"])
            if ideal_diff > 0:
                energy_used = round(ideal_diff * efficiency, 3)
        if energy_used is None and start_soc is not None and end_soc is not None and start_soc > end_soc:
            energy_used = round(((start_soc - end_soc) / 100.0) * cap_kwh, 3)

        start_addr = r["start_geofence_name"] or r["start_address_name"]
        end_addr = r["end_geofence_name"] or r["end_address_name"]
        start_addr_short = r["start_geofence_name"] or shorten_address(r["start_address_name"] or r["start_address_full"]) or None
        end_addr_short = r["end_geofence_name"] or shorten_address(r["end_address_name"] or r["end_address_full"]) or None

        if not start_addr:
            fb_s, fb_s_short = _fallback_drive_endpoint(int(r["id"]), is_start=True)
            if fb_s:
                start_addr = fb_s
                start_addr_short = fb_s_short
        if not end_addr:
            fb_e, fb_e_short = _fallback_drive_endpoint(int(r["id"]), is_start=False)
            if fb_e:
                end_addr = fb_e
                end_addr_short = fb_e_short

        any_clim, any_bh, cold_lock_pct, cold_lock_released_pct = hvac_map.get(int(r["id"]), (False, False, 0, 0))
        has_cold_lock = bool(cold_lock_pct > 0)
        reasons_parts: list[str] = []
        if has_cold_lock:
            if cold_lock_released_pct > 0:
                reasons_parts.append(f"低温锁电 {cold_lock_pct}%（本趟回温释放 +{cold_lock_released_pct}%）")
            else:
                reasons_parts.append(f"低温锁电 {cold_lock_pct}%")
        if any_clim:
            reasons_parts.append("空调")
        if any_bh:
            reasons_parts.append("电池加热")
        hvac_reason = " · ".join(reasons_parts) if reasons_parts else None
        # Strictly decoupled: snowflake ONLY represents cold-lock (battery_level > usable_battery_level)
        show_snowflake = has_cold_lock

        items.append(
            {
                "id": int(r["id"]),
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "start_date_local": _to_local_iso(r["start_date"], timezone),
                "end_date_local": _to_local_iso(r["end_date"], timezone),
                "distance_km": round(float(r["distance"]), 2) if r["distance"] is not None else 0.0,
                "duration_min": int(r["duration_min"] or 0),
                "outside_temp_avg": r["outside_temp_avg"],
                "inside_temp_avg": r["inside_temp_avg"],
                "has_cold_lock": has_cold_lock,
                "cold_lock_pct": cold_lock_pct,
                "cold_lock_released_pct": cold_lock_released_pct,
                "has_climate": any_clim,
                "has_battery_heating": any_bh,
                "has_climate_on": any_clim,
                "has_battery_heater": any_bh,
                "hvac_reason": hvac_reason,
                "show_snowflake": show_snowflake,
                "speed_max": r["speed_max"],
                "power_max": r["power_max"],
                "power_min": r["power_min"],
                "start_rated_range_km": r["start_rated_range_km"],
                "end_rated_range_km": r["end_rated_range_km"],
                "start_battery_level": start_soc,
                "end_battery_level": end_soc,
                "energy_used_kwh": energy_used,
                "start_address": start_addr,
                "end_address": end_addr,
                "start_address_short": start_addr_short,
                "end_address_short": end_addr_short,
                "start_address_full": r["start_address_full"],
                "end_address_full": r["end_address_full"],
                "start_geofence_id": r["start_geofence_id"],
                "end_geofence_id": r["end_geofence_id"],
                "start_geofence_name": r["start_geofence_name"],
                "end_geofence_name": r["end_geofence_name"],
                "route_points": route_points_map.get(int(r["id"]), []),
                **_drive_audit_fields(conn, car_id, r),
                **metrics,
            }
        )

    pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "hide_short": bool(hide_short),
        "hidden_short_count": hidden_short_count,
        "summary": summary,
    }


def _drive_audit_fields(conn: sqlite3.Connection, car_id: int, drive_row: Mapping[str, Any]) -> dict[str, Any]:
    """Per-drive odometer audit badge fields via one indexed ``drives`` point lookup (no positions scan)."""
    from backend import drive_audit as _da

    try:
        prev = conn.execute(
            """
            SELECT id, end_km, end_date FROM drives
            WHERE car_id = ? AND end_date IS NOT NULL AND end_km IS NOT NULL
              AND (start_date < ? OR (start_date = ? AND id < ?))
            ORDER BY start_date DESC, id DESC LIMIT 1
            """,
            (car_id, drive_row["start_date"], drive_row["start_date"], drive_row["id"]),
        ).fetchone()
    except sqlite3.OperationalError:
        prev = None
    prev_end = float(prev["end_km"]) if prev is not None else None
    prev_id = int(prev["id"]) if prev is not None else None
    f = _da.compute_flags(prev_end, drive_row["start_km"], drive_row["end_km"], drive_row["distance"])
    itype = "both" if (f["has_gap_before"] and f["has_odo_diff"]) else ("gap_before" if f["has_gap_before"] else ("odo_diff" if f["has_odo_diff"] else "ok"))
    issue_key = _da.make_issue_key(itype, int(drive_row["id"]), prev_id) if f["flagged"] else None
    dismissed = False
    if f["flagged"] and issue_key:
        try:
            dm = conn.execute(
                "SELECT 1 FROM drive_audit_dismissals WHERE car_id = ? AND issue_key = ? LIMIT 1",
                (car_id, issue_key),
            ).fetchone()
            dismissed = dm is not None
        except sqlite3.OperationalError:
            dismissed = False
    return {
        "gap_before_km": f["gap_before_km"] if f["has_gap_before"] else 0.0,
        "odo_diff_km": f["odo_diff_km"] if f["has_odo_diff"] else 0.0,
        "has_gap_before": f["has_gap_before"],
        "has_odo_diff": f["has_odo_diff"],
        "audit_flagged": bool(f["flagged"] and not dismissed),
        "audit_raw_flagged": bool(f["flagged"]),
        "audit_dismissed": dismissed,
        "audit_issue_key": issue_key,
        "audit_detail": {
            "prev_end_km": prev_end,
            "start_km": drive_row["start_km"],
            "end_km": drive_row["end_km"],
            "odo_delta_km": f["odo_delta_km"],
            "recorded_km": drive_row["distance"],
        },
    }


def get_drive_odometer_audit(
    conn: sqlite3.Connection,
    car_id: int = 1,
    days: int = 30,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Drive Odometer Audit: gaps before drives, in-drive odometer deviation, and tail difference."""
    from backend import drive_audit as _da

    days = int(days)
    if days not in _da.ALLOWED_DAYS:
        days = 30
    since_utc = None
    if days > 0:
        since_utc = (datetime.now(_UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    return _da.build_audit(conn, car_id=car_id, days=days, timezone=timezone, since_utc=since_utc)


def get_drive_detail(
    conn: sqlite3.Connection,
    drive_id: int,
    max_points: int = 600,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any] | None:
    """Return full drive metadata, uniformly downsampled trajectory (WGS-84 + GCJ-02), and summary."""
    row = conn.execute(
        """
        SELECT
            d.*,
            COALESCE(sa.name, sa.display_name) AS start_address_name,
            sa.display_name AS start_address_full,
            COALESCE(ea.name, ea.display_name) AS end_address_name,
            ea.display_name AS end_address_full,
            sg.name AS start_geofence_name,
            eg.name AS end_geofence_name
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE d.id = ?
        """,
        (drive_id,),
    ).fetchone()
    if row is None:
        return None

    car_id = int(row["car_id"] or 1)
    efficiency = _get_car_efficiency(conn, car_id)
    metrics = _compute_drive_metrics(
        row["distance"],
        row["duration_min"],
        row["start_rated_range_km"],
        row["end_rated_range_km"],
        efficiency,
    )

    # Indexed via idx_positions_drive_date
    pos_cols_d = {
        (pr["name"] if isinstance(pr, sqlite3.Row) else pr[1])
        for pr in conn.execute("PRAGMA table_info(positions)").fetchall()
    }
    bh_col_sel = ", battery_heater" if "battery_heater" in pos_cols_d else ""
    pos_rows = conn.execute(
        f"""
        SELECT id, date, latitude, longitude, speed, power, odometer,
               battery_level, usable_battery_level,
               rated_battery_range_km, ideal_battery_range_km,
               outside_temp, inside_temp, elevation,
               is_climate_on, battery_heater_on,
               is_front_defroster_on, is_rear_defroster_on{bh_col_sel}
        FROM positions
        WHERE drive_id = ?
        ORDER BY date ASC
        """,
        (drive_id,),
    ).fetchall()

    total_points = len(pos_rows)
    elev_gain = 0.0
    elev_loss = 0.0
    climate_on_cnt = 0
    heater_on_cnt = 0
    start_soc: int | None = None
    end_soc: int | None = None
    first_lock_gap: int | None = None
    last_lock_gap: int | None = None
    max_cold_lock_pct = 0

    valid_elevs: list[float] = []
    for p in pos_rows:
        if p["battery_level"] is not None:
            if start_soc is None:
                start_soc = int(p["battery_level"])
            end_soc = int(p["battery_level"])
        if p["battery_level"] is not None and p["usable_battery_level"] is not None:
            gap = max(0, int(round(float(p["battery_level"]) - float(p["usable_battery_level"]))))
            if first_lock_gap is None:
                first_lock_gap = gap
            last_lock_gap = gap
            if gap > max_cold_lock_pct:
                max_cold_lock_pct = gap
        if p["is_climate_on"]:
            climate_on_cnt += 1
        bh_raw = bool(p["battery_heater_on"]) or (bool(p["battery_heater"]) if "battery_heater" in pos_cols_d else False)
        if bh_raw:
            heater_on_cnt += 1
        if p["elevation"] is not None:
            valid_elevs.append(float(p["elevation"]))

    has_cold_lock_d = bool(max_cold_lock_pct > 0)
    cold_lock_released_d = (
        max(0, first_lock_gap - last_lock_gap)
        if (first_lock_gap is not None and last_lock_gap is not None)
        else 0
    )
    has_climate_d = bool(climate_on_cnt > 0)
    has_battery_heating_d = bool(heater_on_cnt > 0)

    # Compute ascent/descent while filtering abnormal elevation jumps (> 100m single-step jump)
    max_elev_jump_m = 100.0
    prev_elev: float | None = None
    for idx_e, cur_elev in enumerate(valid_elevs):
        if prev_elev is None:
            prev_elev = cur_elev
            continue
        delta = cur_elev - prev_elev
        if abs(delta) > max_elev_jump_m:
            # Single-point GPS/barometer spike: skip without moving baseline if next point returns near baseline
            if idx_e + 1 < len(valid_elevs) and abs(valid_elevs[idx_e + 1] - prev_elev) <= max_elev_jump_m:
                continue
            # Telemetry gap / step change: reset baseline without counting the jump
            prev_elev = cur_elev
            continue
        if delta > 0:
            elev_gain += delta
        elif delta < 0:
            elev_loss += abs(delta)
        prev_elev = cur_elev

    ascent_m = round(elev_gain, 1)
    descent_m = round(elev_loss, 1)

    sampled = _downsample(pos_rows, max_points)
    points: list[dict[str, Any]] = []
    for p in sampled:
        coords = _with_gcj02(p["latitude"], p["longitude"])
        points.append(
            {
                "id": int(p["id"]),
                "date": p["date"],
                "date_local": _to_local_iso(p["date"], timezone),
                **coords,
                "speed": p["speed"],
                "power": p["power"],
                "odometer": p["odometer"],
                "battery_level": p["battery_level"],
                "usable_battery_level": p["usable_battery_level"],
                "rated_battery_range_km": p["rated_battery_range_km"],
                "outside_temp": p["outside_temp"],
                "inside_temp": p["inside_temp"],
                "elevation": p["elevation"],
                "is_climate_on": bool(p["is_climate_on"]) if p["is_climate_on"] is not None else False,
                "battery_heater_on": 1 if p["battery_heater_on"] else 0,
                "is_front_defroster_on": bool(p["is_front_defroster_on"]) if p["is_front_defroster_on"] is not None else False,
                "is_rear_defroster_on": bool(p["is_rear_defroster_on"]) if p["is_rear_defroster_on"] is not None else False,
            }
        )

    battery_used_pct = (
        start_soc - end_soc if (start_soc is not None and end_soc is not None) else None
    )
    start_addr_short = row["start_geofence_name"] or shorten_address(row["start_address_name"] or row["start_address_full"]) or None
    end_addr_short = row["end_geofence_name"] or shorten_address(row["end_address_name"] or row["end_address_full"]) or None

    return {
        "drive": {
            "id": int(row["id"]),
            "car_id": car_id,
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "start_date_local": _to_local_iso(row["start_date"], timezone),
            "end_date_local": _to_local_iso(row["end_date"], timezone),
            "distance_km": round(float(row["distance"]), 2) if row["distance"] is not None else 0.0,
            "duration_min": int(row["duration_min"] or 0),
            "start_km": row["start_km"],
            "end_km": row["end_km"],
            "outside_temp_avg": row["outside_temp_avg"],
            "inside_temp_avg": row["inside_temp_avg"],
            "speed_max": row["speed_max"],
            "power_max": row["power_max"],
            "power_min": row["power_min"],
            "start_rated_range_km": row["start_rated_range_km"],
            "end_rated_range_km": row["end_rated_range_km"],
            "start_address": row["start_geofence_name"] or row["start_address_name"],
            "end_address": row["end_geofence_name"] or row["end_address_name"],
            "start_address_short": start_addr_short,
            "end_address_short": end_addr_short,
            "start_address_full": row["start_address_full"],
            "end_address_full": row["end_address_full"],
            "start_geofence_id": row["start_geofence_id"],
            "end_geofence_id": row["end_geofence_id"],
            "start_geofence_name": row["start_geofence_name"],
            "end_geofence_name": row["end_geofence_name"],
            "ascent_m": ascent_m,
            "descent_m": descent_m,
            "has_cold_lock": has_cold_lock_d,
            "cold_lock_pct": max_cold_lock_pct,
            "cold_lock_released_pct": cold_lock_released_d,
            "has_climate": has_climate_d,
            "has_battery_heating": has_battery_heating_d,
            **_drive_audit_fields(conn, car_id, row),
            **metrics,
        },
        "summary": {
            "start_battery_level": start_soc,
            "end_battery_level": end_soc,
            "battery_used_pct": battery_used_pct,
            "ascent_m": ascent_m,
            "descent_m": descent_m,
            "elevation_gain_m": ascent_m,
            "elevation_loss_m": descent_m,
            "climate_on_ratio_pct": round((climate_on_cnt / total_points) * 100.0, 1) if total_points else 0.0,
            "battery_heater_ratio_pct": round((heater_on_cnt / total_points) * 100.0, 1) if total_points else 0.0,
            "has_cold_lock": has_cold_lock_d,
            "cold_lock_pct": max_cold_lock_pct,
            "cold_lock_released_pct": cold_lock_released_d,
            "has_climate": has_climate_d,
            "has_battery_heating": has_battery_heating_d,
            "total_points": total_points,
            "returned_points": len(points),
            **metrics,
        },
        "points": points,
    }


def get_unified_timeline(
    conn: sqlite3.Connection,
    limit: int = 100,
    offset: int = 0,
    hide_short: bool = True,
    hide_invalid: bool = True,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Merge drives, charging_processes, and parked state segments into a reverse-chronological feed."""
    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    fetch_cap = min(2000, off + lim + 200)
    efficiency = _get_car_efficiency(conn, car_id)

    # Check available V2 columns once for graceful backward compatibility
    try:
        pos_cols = {
            (r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(positions)").fetchall()
        }
    except sqlite3.OperationalError:
        pos_cols = set()
    has_keeper_col = "climate_keeper_mode" in pos_cols
    has_defrost_col = "defrost_mode" in pos_cols
    has_heater_col = "battery_heater" in pos_cols
    has_sentry_col = "sentry_mode" in pos_cols

    events: list[dict[str, Any]] = []

    # 1. Drives
    drive_filter = "AND COALESCE(d.distance, 0) >= 0.1" if hide_short else ""
    d_rows = conn.execute(
        f"""
        SELECT
            d.id, d.start_date, d.end_date, d.distance, d.duration_min,
            d.start_rated_range_km, d.end_rated_range_km, d.outside_temp_avg,
            COALESCE(sg.name, sa.name, sa.display_name) AS start_addr,
            COALESCE(eg.name, ea.name, ea.display_name) AS end_addr,
            sp.battery_level AS start_soc,
            ep.battery_level AS end_soc
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        LEFT JOIN positions sp ON d.start_position_id = sp.id
        LEFT JOIN positions ep ON d.end_position_id = ep.id
        WHERE d.car_id = ? AND d.start_date IS NOT NULL {drive_filter}
        ORDER BY d.start_date DESC
        LIMIT ?
        """,
        (car_id, fetch_cap),
    ).fetchall()

    gf_cache_tl: list[dict[str, Any]] = []
    try:
        gf_cache_tl = [dict(g) for g in conn.execute("SELECT * FROM geofences").fetchall()]
    except sqlite3.OperationalError:
        gf_cache_tl = []

    def _tl_fallback_endpoint(drive_id: int, is_start: bool) -> str | None:
        order_sql = "ASC" if is_start else "DESC"
        p_gps = conn.execute(
            f"""
            SELECT latitude, longitude
            FROM positions
            WHERE drive_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL
            ORDER BY date {order_sql}, id {order_sql}
            LIMIT 1
            """,
            (drive_id,),
        ).fetchone()
        if p_gps is None:
            return None
        gf = match_geofence(p_gps["latitude"], p_gps["longitude"], gf_cache_tl)
        if gf and gf.get("name"):
            return str(gf["name"])
        addr_nm = _lookup_local_address_name(conn, p_gps["latitude"], p_gps["longitude"], radius_m=300.0)
        return shorten_address(addr_nm) if addr_nm else None

    tl_drive_ids = [int(r["id"]) for r in d_rows]
    tl_hvac_map: dict[int, tuple[bool, bool, int, int]] = {}
    if tl_drive_ids:
        try:
            bh_expr_tl = (
                "MAX(CASE WHEN COALESCE(battery_heater_on, 0) = 1 OR COALESCE(battery_heater, 0) = 1 THEN 1 ELSE 0 END)"
                if has_heater_col
                else "MAX(COALESCE(battery_heater_on, 0))"
            )
            lock_expr_tl = (
                "MAX(CASE WHEN battery_level IS NOT NULL AND usable_battery_level IS NOT NULL "
                "AND battery_level > usable_battery_level THEN battery_level - usable_battery_level ELSE 0 END)"
                if "usable_battery_level" in pos_cols
                else "0"
            )
            ph_tl = ",".join(["?"] * len(tl_drive_ids))
            for hr in conn.execute(
                f"""
                SELECT drive_id,
                       MAX(COALESCE(is_climate_on, 0)) AS any_clim,
                       {bh_expr_tl} AS any_bh,
                       {lock_expr_tl} AS max_lock_pct
                FROM positions
                WHERE drive_id IN ({ph_tl})
                GROUP BY drive_id
                """,
                tl_drive_ids,
            ).fetchall():
                did_t = int(hr["drive_id"])
                max_lk_t = int(round(float(hr["max_lock_pct"] or 0)))
                rel_t = 0
                if max_lk_t > 0 and "usable_battery_level" in pos_cols:
                    fu = conn.execute(
                        """
                        SELECT battery_level, usable_battery_level
                        FROM positions
                        WHERE drive_id = ? AND battery_level IS NOT NULL AND usable_battery_level IS NOT NULL
                        ORDER BY date ASC, id ASC LIMIT 1
                        """,
                        (did_t,),
                    ).fetchone()
                    lu = conn.execute(
                        """
                        SELECT battery_level, usable_battery_level
                        FROM positions
                        WHERE drive_id = ? AND battery_level IS NOT NULL AND usable_battery_level IS NOT NULL
                        ORDER BY date DESC, id DESC LIMIT 1
                        """,
                        (did_t,),
                    ).fetchone()
                    if fu is not None and lu is not None:
                        s_g = max(0, int(round(float(fu["battery_level"]) - float(fu["usable_battery_level"]))))
                        e_g = max(0, int(round(float(lu["battery_level"]) - float(lu["usable_battery_level"]))))
                        rel_t = max(0, s_g - e_g)
                tl_hvac_map[did_t] = (bool(hr["any_clim"]), bool(hr["any_bh"]), max_lk_t, rel_t)
        except sqlite3.OperationalError:
            pass

    for r in d_rows:
        dist = round(float(r["distance"]), 2) if r["distance"] is not None else 0.0
        r_used = (
            float(r["start_rated_range_km"]) - float(r["end_rated_range_km"])
            if (r["start_rated_range_km"] is not None and r["end_rated_range_km"] is not None)
            else None
        )
        en_kwh = round(r_used * efficiency, 2) if (r_used is not None and r_used > 0) else None
        s_short = shorten_address(r["start_addr"]) if r["start_addr"] else (_tl_fallback_endpoint(int(r["id"]), True) or "起点")
        e_short = shorten_address(r["end_addr"]) if r["end_addr"] else (_tl_fallback_endpoint(int(r["id"]), False) or "终点")
        any_clim, any_bh, cold_lock_pct_t, cold_lock_rel_t = tl_hvac_map.get(int(r["id"]), (False, False, 0, 0))
        has_cold_lock_t = bool(cold_lock_pct_t > 0)
        tl_reasons: list[str] = []
        if has_cold_lock_t:
            tl_reasons.append(
                f"低温锁电 {cold_lock_pct_t}%（释放 +{cold_lock_rel_t}%）" if cold_lock_rel_t > 0 else f"低温锁电 {cold_lock_pct_t}%"
            )
        if any_clim:
            tl_reasons.append("空调")
        if any_bh:
            tl_reasons.append("电池加热")
        hvac_reason = " · ".join(tl_reasons) if tl_reasons else None
        show_snowflake = has_cold_lock_t
        events.append(
            {
                "type": "drive",
                "ref_id": int(r["id"]),
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "start_date_local": _to_local_iso(r["start_date"], timezone),
                "end_date_local": _to_local_iso(r["end_date"], timezone),
                "duration_min": int(r["duration_min"] or 0),
                "distance_km": dist,
                "start_soc": int(r["start_soc"]) if r["start_soc"] is not None else None,
                "end_soc": int(r["end_soc"]) if r["end_soc"] is not None else None,
                "energy_kwh": en_kwh,
                "outside_temp": r["outside_temp_avg"],
                "has_cold_lock": has_cold_lock_t,
                "cold_lock_pct": cold_lock_pct_t,
                "cold_lock_released_pct": cold_lock_rel_t,
                "has_climate": any_clim,
                "has_battery_heating": any_bh,
                "has_climate_on": any_clim,
                "has_battery_heater": any_bh,
                "hvac_reason": hvac_reason,
                "show_snowflake": show_snowflake,
                "start_address_short": s_short,
                "end_address_short": e_short,
                "label": f"{s_short} → {e_short}",
            }
        )

    # 2. Charging processes
    charge_filter = (
        "AND NOT (COALESCE(cp.charge_energy_added, 0) <= 0 AND COALESCE(cp.duration_min, 0) < 3)"
        if hide_invalid
        else ""
    )
    c_rows = conn.execute(
        f"""
        SELECT
            cp.id, cp.start_date, cp.end_date, cp.duration_min,
            cp.charge_energy_added, cp.start_battery_level, cp.end_battery_level,
            cp.outside_temp_avg,
            COALESCE(g.name, a.name, a.display_name) AS loc_name
        FROM charging_processes cp
        LEFT JOIN addresses a ON cp.address_id = a.id
        LEFT JOIN geofences g ON cp.geofence_id = g.id
        WHERE cp.car_id = ? AND cp.start_date IS NOT NULL {charge_filter}
        ORDER BY cp.start_date DESC
        LIMIT ?
        """,
        (car_id, fetch_cap),
    ).fetchall()

    for r in c_rows:
        loc_short = shorten_address(r["loc_name"]) or "充电站"
        en_kwh = round(float(r["charge_energy_added"] or 0.0), 2)
        events.append(
            {
                "type": "charge",
                "ref_id": int(r["id"]),
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "start_date_local": _to_local_iso(r["start_date"], timezone),
                "end_date_local": _to_local_iso(r["end_date"], timezone),
                "duration_min": int(r["duration_min"] or 0),
                "distance_km": None,
                "start_soc": int(r["start_battery_level"]) if r["start_battery_level"] is not None else None,
                "end_soc": int(r["end_battery_level"]) if r["end_battery_level"] is not None else None,
                "energy_kwh": en_kwh,
                "outside_temp": r["outside_temp_avg"],
                "label": f"充电 · {loc_short}",
            }
        )

    # 3. Parked state segments (asleep / offline / online / suspending, >= 5 min)
    s_rows = conn.execute(
        """
        SELECT id, state, start_date, end_date
        FROM states
        WHERE car_id = ?
          AND start_date IS NOT NULL
          AND end_date IS NOT NULL
          AND state IN ('asleep', 'offline', 'online', 'suspending')
        ORDER BY start_date DESC
        LIMIT ?
        """,
        (car_id, fetch_cap),
    ).fetchall()
    park_labels = {
        "asleep": "休眠（低功耗待命）停放",
        "offline": "离线（深睡/断网）停放",
        "online": "在线停放待机",
        "suspending": "准备休眠停放",
    }
    for r in s_rows:
        t1 = _parse_utc(r["start_date"])
        t2 = _parse_utc(r["end_date"])
        if t1 is None or t2 is None or t2 <= t1:
            continue
        dur_min = int(round((t2 - t1).total_seconds() / 60.0))
        if dur_min < 5:
            continue
        st = str(r["state"] or "asleep").lower()
        events.append(
            {
                "type": "park",
                "ref_id": int(r["id"]),
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "start_date_local": _to_local_iso(r["start_date"], timezone),
                "end_date_local": _to_local_iso(r["end_date"], timezone),
                "duration_min": dur_min,
                "distance_km": None,
                "start_soc": None,
                "end_soc": None,
                "energy_kwh": None,
                "outside_temp": None,
                "label": park_labels.get(st, f"停放 ({st})"),
            }
        )

    events.sort(key=lambda x: str(x["start_date"] or ""), reverse=True)
    total = len(events)
    sliced = events[off : off + lim]
    return {
        "car_id": car_id,
        "items": sliced,
        "total": total,
        "limit": lim,
        "offset": off,
        "hide_short": bool(hide_short),
        "hide_invalid": bool(hide_invalid),
    }


def get_charge_cycles(
    conn: sqlite3.Connection,
    limit: int = 60,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Segment real-world driving into charge-to-charge cycles ('一箱电实跑') using valid charges (> 0.5 kWh)."""
    lim = max(1, min(int(limit), 300))
    efficiency = _get_car_efficiency(conn, car_id)
    cap_kwh = _get_usable_capacity_kwh(conn, car_id, efficiency)

    charges = conn.execute(
        """
        SELECT id, start_date, end_date, charge_energy_added,
               start_battery_level, end_battery_level,
               start_rated_range_km, end_rated_range_km
        FROM charging_processes
        WHERE car_id = ?
          AND COALESCE(charge_energy_added, 0) > 0.5
          AND start_date IS NOT NULL
        ORDER BY start_date ASC
        """,
        (car_id,),
    ).fetchall()

    if len(charges) < 2:
        return {
            "car_id": car_id,
            "total_cycles": 0,
            "skipped_pseudo_cycles": 0,
            "summary": {
                "total_cycles": 0,
                "total_distance_km": 0.0,
                "max_distance_km": 0.0,
                "max_distance_period": None,
                "avg_distance_km": 0.0,
                "weighted_efficiency_pct": None,
            },
            "items": [],
        }

    # Preload drives once for O(N) sweep across cycles
    drives = conn.execute(
        """
        SELECT start_date, end_date, distance, duration_min, outside_temp_avg,
               start_km, end_km, start_rated_range_km, end_rated_range_km
        FROM drives
        WHERE car_id = ? AND start_date IS NOT NULL
        ORDER BY start_date ASC
        """,
        (car_id,),
    ).fetchall()

    cycles: list[dict[str, Any]] = []
    d_idx = 0
    n_drives = len(drives)
    skipped_pseudo_cycles = 0

    for idx in range(len(charges) - 1):
        c_prev = charges[idx]
        c_next = charges[idx + 1]
        cyc_start = c_prev["end_date"] or c_prev["start_date"]
        cyc_end = c_next["start_date"]
        if not cyc_start or not cyc_end or cyc_end <= cyc_start:
            continue

        # Advance drive pointer
        while d_idx < n_drives and str(drives[d_idx]["start_date"]) < str(cyc_start):
            d_idx += 1

        dist_km = 0.0
        drive_cnt = 0
        total_dur_min = 0
        drive_energy_kwh = 0.0
        temp_w_sum = 0.0
        temp_w_dist = 0.0
        temp_vals: list[float] = []
        j = d_idx
        while j < n_drives and str(drives[j]["start_date"]) <= str(cyc_end):
            d_val = float(drives[j]["distance"] or 0.0)
            if d_val >= 0.1:
                dist_km += d_val
                drive_cnt += 1
                total_dur_min += int(drives[j]["duration_min"] or 0)
                d_sr = drives[j]["start_rated_range_km"]
                d_er = drives[j]["end_rated_range_km"]
                if d_sr is not None and d_er is not None and (float(d_sr) - float(d_er)) > 0:
                    drive_energy_kwh += (float(d_sr) - float(d_er)) * efficiency
                ot = drives[j]["outside_temp_avg"]
                if ot is not None:
                    ot_f = float(ot)
                    temp_vals.append(ot_f)
                    temp_w_sum += ot_f * d_val
                    temp_w_dist += d_val
            j += 1

        # Skip stationary double-plug pseudo-cycles (no driving between consecutive charges)
        if dist_km <= 0.1 and drive_cnt == 0:
            skipped_pseudo_cycles += 1
            continue

        start_soc = int(c_prev["end_battery_level"]) if c_prev["end_battery_level"] is not None else None
        end_soc = int(c_next["start_battery_level"]) if c_next["start_battery_level"] is not None else None
        soc_used = (start_soc - end_soc) if (start_soc is not None and end_soc is not None) else None

        rated_diff = (
            float(c_prev["end_rated_range_km"]) - float(c_next["start_rated_range_km"])
            if (c_prev["end_rated_range_km"] is not None and c_next["start_rated_range_km"] is not None)
            else None
        )
        # Never confuse next charge's energy_added with cycle energy_consumed!
        energy_used_kwh: float | None = None
        if rated_diff is not None and rated_diff > 0.5:
            energy_used_kwh = round(rated_diff * efficiency, 2)
        elif soc_used is not None and soc_used > 0:
            energy_used_kwh = round((soc_used / 100.0) * cap_kwh, 2)
        elif drive_energy_kwh > 0:
            energy_used_kwh = round(drive_energy_kwh, 2)

        avg_temp: float | None = None
        if temp_w_dist > 0:
            avg_temp = round(temp_w_sum / temp_w_dist, 1)
        elif temp_vals:
            avg_temp = round(sum(temp_vals) / len(temp_vals), 1)

        wh_per_km = (
            round((energy_used_kwh * 1000.0) / dist_km, 1)
            if (energy_used_kwh is not None and energy_used_kwh > 0 and dist_km >= 0.5)
            else None
        )
        range_ach = (
            round((dist_km / rated_diff) * 100.0, 1)
            if (rated_diff is not None and rated_diff >= 1.0 and dist_km > 0)
            else None
        )

        cycles.append(
            {
                "cycle_index": len(cycles) + 1,
                "start_charge_id": int(c_prev["id"]),
                "end_charge_id": int(c_next["id"]),
                "start_date": cyc_start,
                "end_date": cyc_end,
                "start_date_local": _to_local_iso(cyc_start, timezone),
                "end_date_local": _to_local_iso(cyc_end, timezone),
                "start_soc": start_soc,
                "end_soc": end_soc,
                "soc_used": soc_used,
                "distance_km": round(dist_km, 2),
                "drive_count": drive_cnt,
                "total_duration_min": total_dur_min,
                "avg_outside_temp": avg_temp,
                "rated_range_used_km": round(rated_diff, 1) if rated_diff is not None else None,
                "energy_used_kwh": energy_used_kwh,
                "wh_per_km": wh_per_km,
                "range_achievement_pct": range_ach,
            }
        )

    # Compute summary across ALL valid cycles (before slicing)
    total_cycles_cnt = len(cycles)
    sum_cyc_dist = sum(float(c["distance_km"] or 0.0) for c in cycles)
    max_cyc = max(cycles, key=lambda c: float(c["distance_km"] or 0.0)) if cycles else None
    max_dist_km = round(float(max_cyc["distance_km"] or 0.0), 1) if max_cyc else 0.0
    max_dist_period = (
        (str(max_cyc.get("end_date_local") or max_cyc.get("start_date_local") or "")[:7] or None)
        if max_cyc
        else None
    )
    avg_dist_km = round(sum_cyc_dist / total_cycles_cnt, 1) if total_cycles_cnt > 0 else 0.0
    ach_dist = 0.0
    ach_rated = 0.0
    for c in cycles:
        ru = c.get("rated_range_used_km")
        dk = float(c.get("distance_km") or 0.0)
        if ru is not None and float(ru) >= 1.0 and dk > 0:
            ach_dist += dk
            ach_rated += float(ru)
    weighted_eff_pct = round((ach_dist / ach_rated) * 100.0, 1) if ach_rated >= 1.0 else None

    cycles.reverse()  # Newest first
    return {
        "car_id": car_id,
        "total_cycles": total_cycles_cnt,
        "skipped_pseudo_cycles": skipped_pseudo_cycles,
        "summary": {
            "total_cycles": total_cycles_cnt,
            "total_distance_km": round(sum_cyc_dist, 1),
            "max_distance_km": max_dist_km,
            "max_distance_period": max_dist_period,
            "avg_distance_km": avg_dist_km,
            "weighted_efficiency_pct": weighted_eff_pct,
        },
        "items": cycles[:lim],
    }


# ---------------------------------------------------------------------------
# 3. Charges List, Detail & Stats
# ---------------------------------------------------------------------------


_INVALID_CHARGE_SQL = (
    "(COALESCE(cp.charge_energy_added, 0) <= 0 AND COALESCE(cp.duration_min, 0) < 3)"
)


def list_charges(
    conn: sqlite3.Connection,
    car_id: int = 1,
    page: int = 1,
    page_size: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
    fast_only: bool | None = None,
    geofence_id: int | None = None,
    hide_invalid: bool = True,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Paginated charging process listing with address, efficiency, rate, distance since last charge, and invalid filter."""
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 200))
    tz_mod = _tz_modifier(timezone)

    base_clauses = ["cp.car_id = ?"]
    base_params: list[Any] = [car_id]

    if start_date:
        base_clauses.append("date(datetime(cp.start_date, ?)) >= ?")
        base_params.extend([tz_mod, start_date[:10]])
    if end_date:
        base_clauses.append("date(datetime(cp.start_date, ?)) <= ?")
        base_params.extend([tz_mod, end_date[:10]])
    if geofence_id is not None:
        base_clauses.append("cp.geofence_id = ?")
        base_params.append(int(geofence_id))

    fast_expr = "(COALESCE(cs.is_fast, 0) = 1 OR COALESCE(cs.max_power, 0) >= 25)"
    if fast_only is True:
        base_clauses.append(fast_expr)
    elif fast_only is False:
        base_clauses.append(f"NOT {fast_expr}")

    invalid_expr = _INVALID_CHARGE_SQL
    base_where_sql = " AND ".join(base_clauses)

    charge_agg_cte = """
        WITH charge_agg AS (
            SELECT
                charging_process_id,
                MAX(COALESCE(fast_charger_present, 0)) AS is_fast,
                MAX(COALESCE(charger_power, 0)) AS max_power,
                AVG(CASE WHEN charger_power > 0 THEN charger_power END) AS avg_power,
                MAX(fast_charger_brand) AS charger_brand,
                MAX(fast_charger_type) AS charger_type
            FROM charges
            GROUP BY charging_process_id
        )
    """

    hidden_row = conn.execute(
        f"""
        {charge_agg_cte}
        SELECT COUNT(*) AS cnt
        FROM charging_processes cp
        LEFT JOIN charge_agg cs ON cp.id = cs.charging_process_id
        WHERE {base_where_sql} AND {invalid_expr}
        """,
        base_params,
    ).fetchone()
    hidden_invalid_count = int(hidden_row["cnt"]) if hidden_row else 0

    where_clauses = list(base_clauses)
    params = list(base_params)
    if hide_invalid:
        where_clauses.append(f"NOT {invalid_expr}")
    where_sql = " AND ".join(where_clauses)

    total_row = conn.execute(
        f"""
        {charge_agg_cte}
        SELECT COUNT(*) AS cnt
        FROM charging_processes cp
        LEFT JOIN charge_agg cs ON cp.id = cs.charging_process_id
        WHERE {where_sql}
        """,
        params,
    ).fetchone()
    total = int(total_row["cnt"]) if total_row else 0

    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        {charge_agg_cte}
        SELECT
            cp.id, cp.start_date, cp.end_date, cp.charge_energy_added, cp.charge_energy_used,
            cp.start_battery_level, cp.end_battery_level,
            cp.start_rated_range_km, cp.end_rated_range_km,
            cp.duration_min, cp.outside_temp_avg, cp.cost,
            COALESCE(cp.cost_locked, 0) AS cost_locked,
            cp.cost_note,
            cp.address_id, cp.geofence_id,
            COALESCE(a.name, a.display_name) AS address_name,
            a.display_name AS address_full,
            g.name AS geofence_name,
            COALESCE(cs.is_fast, 0) AS is_fast_flag,
            COALESCE(cs.max_power, 0) AS max_power_kw,
            cs.avg_power AS avg_power_kw,
            cs.charger_brand,
            cs.charger_type
        FROM charging_processes cp
        LEFT JOIN charge_agg cs ON cp.id = cs.charging_process_id
        LEFT JOIN addresses a ON cp.address_id = a.id
        LEFT JOIN geofences g ON cp.geofence_id = g.id
        WHERE {where_sql}
        ORDER BY cp.start_date DESC
        LIMIT ? OFFSET ?
        """,
        [*params, page_size, offset],
    ).fetchall()

    # Precompute previous charge end_date for each charge on this page (lightweight ordered scan)
    all_charge_times = conn.execute(
        """
        SELECT id, start_date, end_date
        FROM charging_processes
        WHERE car_id = ?
          AND start_date IS NOT NULL
          AND NOT (COALESCE(charge_energy_added, 0) <= 0 AND COALESCE(duration_min, 0) < 3)
        ORDER BY start_date ASC
        """,
        (car_id,),
    ).fetchall()
    prev_end_by_id: dict[int, str | None] = {}
    prev_end_ts: str | None = None
    for cr in all_charge_times:
        prev_end_by_id[int(cr["id"])] = prev_end_ts
        prev_end_ts = cr["end_date"] or cr["start_date"]

    items: list[dict[str, Any]] = []
    for r in rows:
        cid = int(r["id"])
        energy = float(r["charge_energy_added"] or 0.0)
        energy_used = float(r["charge_energy_used"]) if r["charge_energy_used"] is not None else None
        cost = round(float(r["cost"]), 2) if r["cost"] is not None else None
        is_fast = bool(r["is_fast_flag"]) or float(r["max_power_kw"] or 0) >= 25.0
        unit_cost = round(cost / energy, 3) if (cost is not None and energy > 0.01) else None
        billed_unit_cost = (
            round(cost / energy_used, 3)
            if (cost is not None and energy_used is not None and energy_used > 0.01)
            else unit_cost
        )
        cost_source = (
            "manual"
            if bool(r["cost_locked"])
            else ("geofence" if r["geofence_id"] is not None else "default")
        )
        dur_min = int(r["duration_min"] or 0)

        efficiency_pct: float | None = None
        if energy_used is not None and energy_used > 0.01 and energy > 0:
            efficiency_pct = round(min(100.0, max(0.0, (energy / energy_used) * 100.0)), 1)

        charge_rate_kmh: float | None = None
        if (
            r["end_rated_range_km"] is not None
            and r["start_rated_range_km"] is not None
            and dur_min > 0
        ):
            rng_gain = float(r["end_rated_range_km"]) - float(r["start_rated_range_km"])
            if rng_gain >= 0:
                charge_rate_kmh = round(rng_gain / (dur_min / 60.0), 1)

        dist_since_last: float | None = None
        prev_end = prev_end_by_id.get(cid)
        if prev_end and r["start_date"] and str(r["start_date"]) >= str(prev_end):
            d_sum_row = conn.execute(
                """
                SELECT COALESCE(SUM(distance), 0.0) AS dist
                FROM drives
                WHERE car_id = ? AND start_date >= ? AND start_date <= ?
                """,
                (car_id, prev_end, r["start_date"]),
            ).fetchone()
            dist_since_last = round(float(d_sum_row["dist"] or 0.0), 2) if d_sum_row else 0.0

        loc_name = r["geofence_name"] or r["address_name"] or "未知地点"
        addr_short_raw = shorten_address(r["address_name"] or r["address_full"]) or ""
        addr_short = r["geofence_name"] or addr_short_raw or "未知地点"
        energy_loss_kwh: float | None = None
        energy_loss_cost_cny: float | None = None
        if energy_used is not None and energy_used > 0.01:
            loss_raw = max(0.0, energy_used - energy)
            energy_loss_kwh = round(loss_raw, 2)
            if billed_unit_cost is not None:
                energy_loss_cost_cny = round(loss_raw * billed_unit_cost, 2)

        items.append(
            {
                "id": cid,
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "start_date_local": _to_local_iso(r["start_date"], timezone),
                "end_date_local": _to_local_iso(r["end_date"], timezone),
                "charge_energy_added": round(energy, 2),
                "charge_energy_used": round(energy_used, 2) if energy_used is not None else None,
                "energy_loss_kwh": energy_loss_kwh,
                "energy_loss_cost_cny": energy_loss_cost_cny,
                "efficiency_pct": efficiency_pct,
                "charge_rate_kmh": charge_rate_kmh,
                "distance_since_last_charge_km": dist_since_last,
                "start_battery_level": r["start_battery_level"],
                "end_battery_level": r["end_battery_level"],
                "start_rated_range_km": r["start_rated_range_km"],
                "end_rated_range_km": r["end_rated_range_km"],
                "duration_min": dur_min,
                "outside_temp_avg": r["outside_temp_avg"],
                "cost": cost,
                "cost_locked": bool(r["cost_locked"]),
                "cost_note": r["cost_note"],
                "unit_cost": unit_cost,
                "billed_unit_cost": billed_unit_cost,
                "cost_source": cost_source,
                "address_id": r["address_id"],
                "geofence_id": r["geofence_id"],
                "location_name": loc_name,
                "address_short": addr_short,
                "address_short_raw": addr_short_raw,
                "address_name": r["address_name"],
                "address_full": r["address_full"],
                "geofence_name": r["geofence_name"],
                "is_fast_charge": is_fast,
                "max_power_kw": r["max_power_kw"],
                "avg_power_kw": round(float(r["avg_power_kw"]), 1) if r["avg_power_kw"] is not None else None,
                "charger_brand": r["charger_brand"],
                "charger_type": r["charger_type"],
            }
        )

    pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "hide_invalid": bool(hide_invalid),
        "hidden_invalid_count": hidden_invalid_count,
    }


def get_fast_charge_stations(
    conn: sqlite3.Connection,
    car_id: int = 1,
) -> dict[str, Any]:
    """Aggregate charging stations using energy-weighted efficiency and coordinates for valid charges."""
    rows = conn.execute(
        f"""
        WITH charge_agg AS (
            SELECT
                charging_process_id,
                MAX(COALESCE(fast_charger_present, 0)) AS is_fast,
                MAX(COALESCE(charger_power, 0)) AS max_power,
                AVG(CASE WHEN charger_power > 0 THEN charger_power END) AS avg_power
            FROM charges
            GROUP BY charging_process_id
        )
        SELECT
            cp.id,
            cp.charge_energy_added,
            cp.charge_energy_used,
            cp.outside_temp_avg,
            COALESCE(cp.cost, 0.0) AS cost,
            cp.geofence_id,
            g.name AS geofence_name,
            g.latitude AS gf_lat,
            g.longitude AS gf_lng,
            COALESCE(a.name, a.display_name) AS address_name,
            a.display_name AS address_full,
            a.latitude AS a_lat,
            a.longitude AS a_lng,
            p.latitude AS p_lat,
            p.longitude AS p_lng,
            COALESCE(cs.is_fast, 0) AS is_fast_flag,
            COALESCE(cs.max_power, 0) AS max_power_kw,
            cs.avg_power AS avg_power_kw
        FROM charging_processes cp
        LEFT JOIN charge_agg cs ON cp.id = cs.charging_process_id
        LEFT JOIN addresses a ON cp.address_id = a.id
        LEFT JOIN geofences g ON cp.geofence_id = g.id
        LEFT JOIN positions p ON cp.position_id = p.id
        WHERE cp.car_id = ?
          AND NOT {_INVALID_CHARGE_SQL}
        """,
        (car_id,),
    ).fetchall()

    acc: dict[str, dict[str, Any]] = {}
    grand_count = 0
    grand_added = 0.0
    grand_used = 0.0
    grand_cost = 0.0
    grand_eff_added = 0.0
    grand_eff_used = 0.0

    for r in rows:
        gf_name = (r["geofence_name"] or "").strip()
        raw_addr = r["address_name"] or r["address_full"] or ""
        short_addr = shorten_address(raw_addr)
        station_name = gf_name or short_addr or "未知充电站"
        display_short = short_addr or station_name

        entry = acc.setdefault(
            station_name,
            {
                "name": station_name,
                "address_short": display_short,
                "geofence_name": gf_name or None,
                "addr_counts": {},
                "count": 0,
                "fast_count": 0,
                "geofence_id": None,
                "avg_powers": [],
                "max_power_kw": 0.0,
                "eff_added_kwh": 0.0,
                "eff_used_kwh": 0.0,
                "temps": [],
                "lats": [],
                "lngs": [],
                "total_energy_added_kwh": 0.0,
                "total_energy_used_kwh": 0.0,
                "total_cost": 0.0,
            },
        )
        added = float(r["charge_energy_added"] or 0.0)
        used = float(r["charge_energy_used"]) if r["charge_energy_used"] is not None else None
        cost = float(r["cost"] or 0.0)
        max_p = float(r["max_power_kw"] or 0.0)
        is_fast = bool(r["is_fast_flag"]) or max_p >= 25.0

        entry["count"] += 1
        grand_count += 1
        if short_addr:
            entry["addr_counts"][short_addr] = entry["addr_counts"].get(short_addr, 0) + 1
        if r["geofence_id"] is not None and entry["geofence_id"] is None:
            entry["geofence_id"] = int(r["geofence_id"])
        if gf_name and not entry["geofence_name"]:
            entry["geofence_name"] = gf_name
        if is_fast:
            entry["fast_count"] += 1
        if r["avg_power_kw"] is not None and float(r["avg_power_kw"]) > 0:
            entry["avg_powers"].append(float(r["avg_power_kw"]))
        elif max_p > 0:
            entry["avg_powers"].append(max_p)
        if max_p > entry["max_power_kw"]:
            entry["max_power_kw"] = max_p
        if used is not None and used > 0.01:
            entry["total_energy_used_kwh"] += used
            grand_used += used
            if added > 0:
                entry["eff_added_kwh"] += added
                entry["eff_used_kwh"] += used
                grand_eff_added += added
                grand_eff_used += used
        if r["outside_temp_avg"] is not None:
            entry["temps"].append(float(r["outside_temp_avg"]))

        lat_val = lng_val = None
        if r["gf_lat"] is not None and r["gf_lng"] is not None:
            lat_val, lng_val = float(r["gf_lat"]), float(r["gf_lng"])
        elif r["p_lat"] is not None and r["p_lng"] is not None:
            lat_val, lng_val = float(r["p_lat"]), float(r["p_lng"])
        elif r["a_lat"] is not None and r["a_lng"] is not None:
            lat_val, lng_val = float(r["a_lat"]), float(r["a_lng"])
        if lat_val is not None and lng_val is not None:
            entry["lats"].append(lat_val)
            entry["lngs"].append(lng_val)

        entry["total_energy_added_kwh"] += added
        entry["total_cost"] += cost
        grand_added += added
        grand_cost += cost

    stations: list[dict[str, Any]] = []
    for st in sorted(
        acc.values(),
        key=lambda x: (-x["count"], -x["total_energy_added_kwh"], x["name"]),
    ):
        weighted_eff = (
            round(min(100.0, max(0.0, (st["eff_added_kwh"] / st["eff_used_kwh"]) * 100.0)), 1)
            if st["eff_used_kwh"] > 0.01
            else None
        )
        addr_names = [
            k for k, _v in sorted(st["addr_counts"].items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        stations.append(
            {
                "name": st["name"],
                "address_short": st["name"] if st["geofence_name"] else st["address_short"],
                "geofence_name": st["geofence_name"],
                "address_names": addr_names,
                "count": st["count"],
                "is_fast_station": st["fast_count"] > 0 or st["max_power_kw"] >= 25.0,
                "geofence_id": st["geofence_id"],
                "latitude": round(sum(st["lats"]) / len(st["lats"]), 6) if st["lats"] else None,
                "longitude": round(sum(st["lngs"]) / len(st["lngs"]), 6) if st["lngs"] else None,
                "avg_power_kw": round(sum(st["avg_powers"]) / len(st["avg_powers"]), 1)
                if st["avg_powers"]
                else None,
                "max_power_kw": round(st["max_power_kw"], 1),
                "avg_efficiency_pct": weighted_eff,
                "avg_outside_temp": round(sum(st["temps"]) / len(st["temps"]), 1)
                if st["temps"]
                else None,
                "total_energy_added_kwh": round(st["total_energy_added_kwh"], 2),
                "total_energy_used_kwh": round(st["total_energy_used_kwh"], 2),
                "total_cost": round(st["total_cost"], 2),
            }
        )

    grand_eff = (
        round(min(100.0, max(0.0, (grand_eff_added / grand_eff_used) * 100.0)), 1)
        if grand_eff_used > 0.01
        else None
    )
    return {
        "car_id": car_id,
        "total_stations": len(stations),
        "stations": stations,
        "summary": {
            "total_charges": grand_count,
            "total_energy_added_kwh": round(grand_added, 2),
            "total_energy_used_kwh": round(grand_used, 2),
            "weighted_efficiency_pct": grand_eff,
            "total_cost": round(grand_cost, 2),
        },
    }


def get_charge_detail(
    conn: sqlite3.Connection,
    charge_id: int,
    max_points: int = 500,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any] | None:
    """Return charging process detail and downsampled power/current/voltage/SOC/temp curve."""
    row = conn.execute(
        """
        SELECT
            cp.*,
            COALESCE(a.name, a.display_name) AS address_name,
            a.display_name AS address_full,
            a.latitude AS addr_lat,
            a.longitude AS addr_lng,
            g.name AS geofence_name,
            g.latitude AS gf_lat,
            g.longitude AS gf_lng,
            p.latitude AS pos_lat,
            p.longitude AS pos_lng
        FROM charging_processes cp
        LEFT JOIN addresses a ON cp.address_id = a.id
        LEFT JOIN geofences g ON cp.geofence_id = g.id
        LEFT JOIN positions p ON cp.position_id = p.id
        WHERE cp.id = ?
        """,
        (charge_id,),
    ).fetchone()
    if row is None:
        return None

    lat = row["pos_lat"] if row["pos_lat"] is not None else (row["addr_lat"] if row["addr_lat"] is not None else row["gf_lat"])
    lng = row["pos_lng"] if row["pos_lng"] is not None else (row["addr_lng"] if row["addr_lng"] is not None else row["gf_lng"])
    coords = _with_gcj02(lat, lng)

    # Safely probe optional columns in charges table (no schema changes)
    c_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(charges)").fetchall()}
    has_heater_col = any(c in c_cols for c in ("battery_heater", "battery_heater_on", "is_battery_heater_on"))
    bh_sel = "battery_heater" if "battery_heater" in c_cols else "NULL AS battery_heater"
    bho_sel = "battery_heater_on" if "battery_heater_on" in c_cols else "NULL AS battery_heater_on"
    ibho_sel = "is_battery_heater_on" if "is_battery_heater_on" in c_cols else "NULL AS is_battery_heater_on"
    inside_sel = "inside_temp" if "inside_temp" in c_cols else "NULL AS inside_temp"
    outside_sel = "outside_temp" if "outside_temp" in c_cols else "NULL AS outside_temp"

    # Indexed via idx_charges_proc_date
    samples = conn.execute(
        f"""
        SELECT id, date, battery_level, usable_battery_level, charge_energy_added,
               charger_power, charger_actual_current, charger_pilot_current,
               charger_voltage, charger_phases, {outside_sel}, {inside_sel},
               {bh_sel}, {bho_sel}, {ibho_sel}, fast_charger_present,
               fast_charger_brand, fast_charger_type, rated_battery_range_km
        FROM charges
        WHERE charging_process_id = ?
        ORDER BY date ASC
        """,
        (charge_id,),
    ).fetchall()

    total_points = len(samples)
    powers = [float(s["charger_power"]) for s in samples if s["charger_power"] is not None and s["charger_power"] > 0]
    voltages = [int(s["charger_voltage"]) for s in samples if s["charger_voltage"] is not None]
    currents = [int(s["charger_actual_current"]) for s in samples if s["charger_actual_current"] is not None]
    outside_vals = [float(s["outside_temp"]) for s in samples if s["outside_temp"] is not None]
    inside_vals = [float(s["inside_temp"]) for s in samples if s["inside_temp"] is not None]
    heater_pts = sum(
        1
        for s in samples
        if bool(s["battery_heater"]) or bool(s["battery_heater_on"]) or bool(s["is_battery_heater_on"])
    )
    is_fast = any(bool(s["fast_charger_present"]) for s in samples) or (max(powers) >= 25.0 if powers else False)

    max_v = max(voltages) if voltages else None
    max_a = max(currents) if currents else None
    has_ac_telemetry = bool(max_v is not None and max_v > 10 and max_a is not None and max_a > 0)

    sampled = _downsample(samples, max_points)
    curve = [
        {
            "id": int(s["id"]),
            "date": s["date"],
            "date_local": _to_local_iso(s["date"], timezone),
            "battery_level": s["battery_level"],
            "usable_battery_level": s["usable_battery_level"],
            "charge_energy_added": s["charge_energy_added"],
            "charger_power": s["charger_power"],
            "charger_actual_current": s["charger_actual_current"],
            "charger_pilot_current": s["charger_pilot_current"],
            "charger_voltage": s["charger_voltage"],
            "charger_phases": s["charger_phases"],
            "outside_temp": s["outside_temp"],
            "battery_heater_on": bool(s["battery_heater"]) or bool(s["battery_heater_on"]) or bool(s["is_battery_heater_on"]),
            "rated_battery_range_km": s["rated_battery_range_km"],
        }
        for s in sampled
    ]

    added = float(row["charge_energy_added"] or 0.0)
    used = float(row["charge_energy_used"]) if row["charge_energy_used"] is not None else None
    cost_raw = float(row["cost"]) if row["cost"] is not None else None
    cost_rounded = round(cost_raw, 2) if cost_raw is not None else None
    dur_min = int(row["duration_min"] or 0)

    has_used = used is not None and used > 0.01
    loss_raw = max(0.0, used - added) if has_used else None
    energy_loss_kwh = round(loss_raw, 2) if loss_raw is not None else None
    charging_eff = (
        round(min(100.0, max(0.0, (added / used) * 100.0)), 1)
        if (has_used and added > 0)
        else None
    )
    loss_ratio_pct = (
        round(min(100.0, max(0.0, (loss_raw / used) * 100.0)), 1)
        if (has_used and loss_raw is not None)
        else None
    )

    billed_unit_raw = (
        (cost_raw / used)
        if (cost_raw is not None and has_used)
        else ((cost_raw / added) if (cost_raw is not None and added > 0.01) else None)
    )
    billed_unit_cost = round(billed_unit_raw, 3) if billed_unit_raw is not None else None
    added_unit_cost = round(cost_raw / added, 3) if (cost_raw is not None and added > 0.01) else None
    added_cost_cny = (
        round(added * billed_unit_raw, 2)
        if (billed_unit_raw is not None and has_used)
        else cost_rounded
    )
    energy_loss_cost_cny = (
        round(loss_raw * billed_unit_raw, 2)
        if (billed_unit_raw is not None and loss_raw is not None)
        else None
    )

    # Distance driven since previous valid charge
    dist_since_last: float | None = None
    if row["start_date"]:
        prev_row = conn.execute(
            """
            SELECT end_date, start_date
            FROM charging_processes
            WHERE car_id = ?
              AND id != ?
              AND start_date IS NOT NULL
              AND start_date < ?
              AND NOT (COALESCE(charge_energy_added, 0) <= 0 AND COALESCE(duration_min, 0) < 3)
            ORDER BY start_date DESC
            LIMIT 1
            """,
            (int(row["car_id"] or 1), charge_id, row["start_date"]),
        ).fetchone()
        if prev_row:
            prev_end = prev_row["end_date"] or prev_row["start_date"]
            if prev_end and str(row["start_date"]) >= str(prev_end):
                d_sum_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(distance), 0.0) AS dist
                    FROM drives
                    WHERE car_id = ? AND start_date >= ? AND start_date <= ?
                    """,
                    (int(row["car_id"] or 1), prev_end, row["start_date"]),
                ).fetchone()
                dist_since_last = round(float(d_sum_row["dist"] or 0.0), 2) if d_sum_row else 0.0

    charge_rate_kmh: float | None = None
    if row["end_rated_range_km"] is not None and row["start_rated_range_km"] is not None and dur_min > 0:
        rng_gain = float(row["end_rated_range_km"]) - float(row["start_rated_range_km"])
        if rng_gain >= 0:
            charge_rate_kmh = round(rng_gain / (dur_min / 60.0), 1)

    row_keys = set(row.keys())
    cost_locked = bool(row["cost_locked"]) if ("cost_locked" in row_keys and row["cost_locked"]) else False
    cost_note = row["cost_note"] if "cost_note" in row_keys else None
    cost_source = "manual" if cost_locked else ("geofence" if row["geofence_id"] is not None else "default")
    charge_type = "直流快充" if is_fast else "交流慢充"
    addr_short_raw = shorten_address(row["address_name"] or row["address_full"]) or ""

    outside_temp_avg = row["outside_temp_avg"]
    if outside_temp_avg is None and outside_vals:
        outside_temp_avg = round(sum(outside_vals) / len(outside_vals), 1)

    battery_heater_active = bool(heater_pts > 0) if (has_heater_col and total_points > 0) else None
    battery_heater_ratio_pct = round((heater_pts / total_points) * 100.0, 1) if (has_heater_col and total_points > 0) else None
    battery_heater_minutes = round(dur_min * (heater_pts / total_points), 1) if (has_heater_col and total_points > 0 and dur_min > 0) else None

    return {
        "charge": {
            "id": int(row["id"]),
            "car_id": int(row["car_id"] or 1),
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "start_date_local": _to_local_iso(row["start_date"], timezone),
            "end_date_local": _to_local_iso(row["end_date"], timezone),
            "charge_type": charge_type,
            "charge_energy_added": round(added, 2),
            "charge_energy_used": round(used, 2) if has_used else None,
            "energy_loss_kwh": energy_loss_kwh,
            "efficiency_pct": charging_eff,
            "loss_ratio_pct": loss_ratio_pct,
            "start_battery_level": row["start_battery_level"],
            "end_battery_level": row["end_battery_level"],
            "start_rated_range_km": row["start_rated_range_km"],
            "end_rated_range_km": row["end_rated_range_km"],
            "duration_min": dur_min,
            "outside_temp_avg": outside_temp_avg,
            "distance_since_last_charge_km": dist_since_last,
            "charge_rate_kmh": charge_rate_kmh,
            "avg_speed_kmh": charge_rate_kmh,
            "cost": cost_rounded,
            "billed_unit_cost": billed_unit_cost,
            "added_unit_cost": added_unit_cost,
            "added_cost_cny": added_cost_cny,
            "energy_loss_cost_cny": energy_loss_cost_cny,
            "cost_source": cost_source,
            "cost_locked": cost_locked,
            "cost_note": cost_note,
            "has_ac_telemetry": has_ac_telemetry,
            "battery_heater_active": battery_heater_active,
            "battery_heater_ratio_pct": battery_heater_ratio_pct,
            "battery_heater_minutes": battery_heater_minutes,
            "inside_temp_avg": round(sum(inside_vals) / len(inside_vals), 1) if inside_vals else None,
            "inside_temp_min": round(min(inside_vals), 1) if inside_vals else None,
            "inside_temp_max": round(max(inside_vals), 1) if inside_vals else None,
            "outside_temp_min": round(min(outside_vals), 1) if outside_vals else None,
            "outside_temp_max": round(max(outside_vals), 1) if outside_vals else None,
            "location_name": row["geofence_name"] or row["address_name"] or "未知地点",
            "address_name": row["address_name"],
            "address_short_raw": addr_short_raw,
            "address_full": row["address_full"],
            "geofence_id": row["geofence_id"],
            "geofence_name": row["geofence_name"],
            "is_fast_charge": is_fast,
            **coords,
        },
        "summary": {
            "max_power_kw": round(max(powers), 1) if powers else 0.0,
            "avg_power_kw": round(sum(powers) / len(powers), 1) if powers else 0.0,
            "max_voltage_v": max_v,
            "max_current_a": max_a,
            "has_ac_telemetry": has_ac_telemetry,
            "charging_efficiency_pct": charging_eff,
            "loss_ratio_pct": loss_ratio_pct,
            "energy_loss_kwh": energy_loss_kwh,
            "added_cost_cny": added_cost_cny,
            "energy_loss_cost_cny": energy_loss_cost_cny,
            "billed_unit_cost": billed_unit_cost,
            "added_unit_cost": added_unit_cost,
            "charge_rate_kmh": charge_rate_kmh,
            "battery_heater_active": battery_heater_active,
            "battery_heater_ratio_pct": battery_heater_ratio_pct,
            "battery_heater_minutes": battery_heater_minutes,
            "is_fast_charge": is_fast,
            "total_points": total_points,
            "returned_points": len(curve),
        },
        "curve": curve,
    }


def get_charge_stats(
    conn: sqlite3.Connection,
    car_id: int = 1,
    months: int = 12,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Monthly charging & cost trend, fast vs slow split, loss transparency, per-geofence costs, and EV vs ICE comparison."""
    months = max(1, min(int(months), 60))
    tz_mod = _tz_modifier(timezone)
    cost_cfg = _get_cost_settings(conn)
    gas_price = float(cost_cfg["gas_price_per_liter"])
    gas_l_100 = float(cost_cfg["gas_consumption_l_per_100km"])

    inv_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM charging_processes cp
        WHERE cp.car_id = ? AND cp.start_date IS NOT NULL AND {_INVALID_CHARGE_SQL}
        """,
        (car_id,),
    ).fetchone()
    invalid_filtered = int(inv_row["cnt"]) if inv_row else 0

    charge_rows = conn.execute(
        f"""
        WITH charge_agg AS (
            SELECT
                charging_process_id,
                MAX(COALESCE(fast_charger_present, 0)) AS is_fast,
                MAX(COALESCE(charger_power, 0)) AS max_power
            FROM charges
            GROUP BY charging_process_id
        )
        SELECT
            strftime('%Y-%m', datetime(cp.start_date, ?)) AS month,
            cp.charge_energy_added,
            cp.charge_energy_used,
            COALESCE(cp.cost, 0.0) AS cost,
            COALESCE(cp.cost_locked, 0) AS cost_locked,
            cp.geofence_id,
            g.name AS geofence_name,
            CASE WHEN COALESCE(cs.is_fast, 0) = 1 OR COALESCE(cs.max_power, 0) >= 25 THEN 1 ELSE 0 END AS is_fast
        FROM charging_processes cp
        LEFT JOIN charge_agg cs ON cp.id = cs.charging_process_id
        LEFT JOIN geofences g ON cp.geofence_id = g.id
        WHERE cp.car_id = ?
          AND cp.start_date IS NOT NULL
          AND NOT {_INVALID_CHARGE_SQL}
        ORDER BY cp.start_date ASC
        """,
        (tz_mod, car_id),
    ).fetchall()

    drive_month_rows = conn.execute(
        """
        SELECT
            strftime('%Y-%m', datetime(start_date, ?)) AS month,
            COALESCE(SUM(distance), 0.0) AS distance_km
        FROM drives
        WHERE car_id = ? AND start_date IS NOT NULL
        GROUP BY month
        ORDER BY month ASC
        """,
        (tz_mod, car_id),
    ).fetchall()

    dist_by_month = {r["month"]: float(r["distance_km"] or 0.0) for r in drive_month_rows if r["month"]}

    monthly_map: dict[str, dict[str, Any]] = {}
    geofence_map: dict[tuple[int | None, str], dict[str, Any]] = {}
    fast_count = slow_count = 0
    fast_energy = slow_energy = 0.0
    fast_cost = slow_cost = 0.0
    total_used_kwh = 0.0
    eff_added_kwh = 0.0
    eff_used_kwh = 0.0
    manual_locked_count = 0

    for r in charge_rows:
        m = r["month"]
        if not m:
            continue
        energy = float(r["charge_energy_added"] or 0.0)
        energy_used = float(r["charge_energy_used"]) if r["charge_energy_used"] is not None else 0.0
        cost = float(r["cost"] or 0.0)
        is_fast = bool(r["is_fast"])
        if bool(r["cost_locked"]):
            manual_locked_count += 1
        if energy_used > 0.01:
            total_used_kwh += energy_used
            if energy > 0:
                eff_added_kwh += energy
                eff_used_kwh += energy_used

        entry = monthly_map.setdefault(
            m,
            {
                "month": m,
                "charge_count": 0,
                "energy_added_kwh": 0.0,
                "cost": 0.0,
                "fast_energy_kwh": 0.0,
                "slow_energy_kwh": 0.0,
                "distance_km": round(dist_by_month.get(m, 0.0), 2),
            },
        )
        entry["charge_count"] += 1
        entry["energy_added_kwh"] += energy
        entry["cost"] += cost
        if is_fast:
            entry["fast_energy_kwh"] += energy
            fast_count += 1
            fast_energy += energy
            fast_cost += cost
        else:
            entry["slow_energy_kwh"] += energy
            slow_count += 1
            slow_energy += energy
            slow_cost += cost

        gf_key = (int(r["geofence_id"]) if r["geofence_id"] is not None else None, r["geofence_name"] or "未匹配围栏")
        gf_entry = geofence_map.setdefault(
            gf_key,
            {
                "geofence_id": gf_key[0],
                "geofence_name": gf_key[1],
                "charge_count": 0,
                "energy_added_kwh": 0.0,
                "cost": 0.0,
            },
        )
        gf_entry["charge_count"] += 1
        gf_entry["energy_added_kwh"] += energy
        gf_entry["cost"] += cost

    # Include drive-only months so monthly chart stays continuous
    for m, dist in dist_by_month.items():
        if m not in monthly_map:
            monthly_map[m] = {
                "month": m,
                "charge_count": 0,
                "energy_added_kwh": 0.0,
                "cost": 0.0,
                "fast_energy_kwh": 0.0,
                "slow_energy_kwh": 0.0,
                "distance_km": round(dist, 2),
            }

    all_months = sorted(monthly_map.keys())
    selected_months = all_months[-months:] if len(all_months) > months else all_months

    monthly_list: list[dict[str, Any]] = []
    for m in selected_months:
        item = monthly_map[m]
        ice_c = _estimate_ice_cost(item["distance_km"], gas_price, gas_l_100)
        ev_c = round(item["cost"], 2)
        monthly_list.append(
            {
                "month": m,
                "charge_count": item["charge_count"],
                "energy_added_kwh": round(item["energy_added_kwh"], 2),
                "cost": ev_c,
                "fast_energy_kwh": round(item["fast_energy_kwh"], 2),
                "slow_energy_kwh": round(item["slow_energy_kwh"], 2),
                "distance_km": round(item["distance_km"], 2),
                "ice_cost_estimate": ice_c,
                "savings_vs_ice": round(ice_c - ev_c, 2),
            }
        )

    total_energy = fast_energy + slow_energy
    total_count = fast_count + slow_count
    fast_ratio = round((fast_energy / total_energy) * 100.0, 1) if total_energy > 0 else 0.0
    slow_ratio = round((slow_energy / total_energy) * 100.0, 1) if total_energy > 0 else 0.0

    by_geofence: list[dict[str, Any]] = []
    for gf in sorted(geofence_map.values(), key=lambda x: x["cost"], reverse=True):
        en = round(gf["energy_added_kwh"], 2)
        co = round(gf["cost"], 2)
        by_geofence.append(
            {
                "geofence_id": gf["geofence_id"],
                "geofence_name": gf["geofence_name"],
                "charge_count": gf["charge_count"],
                "energy_added_kwh": en,
                "cost": co,
                "avg_unit_cost": round(co / en, 3) if en > 0 else 0.0,
            }
        )

    total_dist = round(sum(dist_by_month.values()), 2)
    total_ev_cost_raw = fast_cost + slow_cost
    total_ev_cost = round(total_ev_cost_raw, 2)
    total_ice_cost = _estimate_ice_cost(total_dist, gas_price, gas_l_100)
    total_savings = round(total_ice_cost - total_ev_cost, 2)

    total_loss_kwh_raw = max(0.0, total_used_kwh - total_energy) if total_used_kwh > 0.01 else 0.0
    loss_ratio_pct = round((total_loss_kwh_raw / total_used_kwh) * 100.0, 1) if total_used_kwh > 0.01 else 0.0
    weighted_eff_pct = (
        round(min(100.0, max(0.0, (eff_added_kwh / eff_used_kwh) * 100.0)), 1)
        if eff_used_kwh > 0.01
        else None
    )
    avg_billed_unit_raw = (total_ev_cost_raw / total_used_kwh) if total_used_kwh > 0.01 else 0.0
    avg_billed_unit_cost = round(avg_billed_unit_raw, 3) if total_used_kwh > 0.01 else None
    avg_added_unit_cost = round(total_ev_cost_raw / total_energy, 3) if total_energy > 0.01 else None
    loss_cost_cny = round(total_loss_kwh_raw * avg_billed_unit_raw, 2) if total_used_kwh > 0.01 else 0.0

    summary_obj = {
        "total_charge_count": total_count,
        "invalid_sessions_filtered": invalid_filtered,
        "manual_locked_count": manual_locked_count,
        "total_energy_added_kwh": round(total_energy, 2),
        "total_energy_used_kwh": round(total_used_kwh, 2),
        "total_loss_kwh": round(total_loss_kwh_raw, 2),
        "loss_ratio_pct": loss_ratio_pct,
        "loss_cost_cny": loss_cost_cny,
        "weighted_efficiency_pct": weighted_eff_pct,
        "avg_billed_unit_cost": avg_billed_unit_cost,
        "avg_added_unit_cost": avg_added_unit_cost,
    }

    return {
        "monthly": monthly_list,
        "months_requested": months,
        "month_range": {
            "start": selected_months[0],
            "end": selected_months[-1],
            "count": len(selected_months),
        }
        if selected_months
        else None,
        "summary": summary_obj,
        "invalid_sessions_filtered": invalid_filtered,
        "fast_vs_slow": {
            "fast_count": fast_count,
            "slow_count": slow_count,
            "fast_energy_kwh": round(fast_energy, 2),
            "slow_energy_kwh": round(slow_energy, 2),
            "fast_cost": round(fast_cost, 2),
            "slow_cost": round(slow_cost, 2),
            "fast_ratio_pct": fast_ratio,
            "slow_ratio_pct": slow_ratio,
            "total_count": total_count,
            "weighted_efficiency_pct": weighted_eff_pct,
        },
        "by_geofence": by_geofence,
        "ev_vs_ice": {
            "total_distance_km": total_dist,
            "total_energy_kwh": round(total_energy, 2),
            "total_energy_added_kwh": round(total_energy, 2),
            "total_energy_used_kwh": round(total_used_kwh, 2),
            "total_loss_kwh": round(total_loss_kwh_raw, 2),
            "loss_ratio_pct": loss_ratio_pct,
            "loss_cost_cny": loss_cost_cny,
            "weighted_efficiency_pct": weighted_eff_pct,
            "avg_billed_unit_cost": avg_billed_unit_cost,
            "avg_added_unit_cost": avg_added_unit_cost,
            "manual_locked_count": manual_locked_count,
            "invalid_sessions_filtered": invalid_filtered,
            "ev_cost": total_ev_cost,
            "ice_cost": total_ice_cost,
            "savings": total_savings,
            "savings_pct": round((total_savings / total_ice_cost) * 100.0, 1) if total_ice_cost > 0 else 0.0,
            "ev_cost_per_km": round(total_ev_cost / total_dist, 3) if total_dist > 0 else 0.0,
            "ice_cost_per_km": round(total_ice_cost / total_dist, 3) if total_dist > 0 else 0.0,
            "gas_price_per_liter": gas_price,
            "gas_consumption_l_per_100km": gas_l_100,
            "currency": cost_cfg["currency"],
            "currency_symbol": cost_cfg["currency_symbol"],
        },
    }


# ---------------------------------------------------------------------------
# 4. Batched Geofence & Tariff Recalculation (Anti-Write-Lock)
# ---------------------------------------------------------------------------


def recalculate_geofence_costs(
    db_path: str | Path,
    car_id: int = 1,
    batch_size: int = 50,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Re-match geofences for charging_processes and drives and recalculate TOU/flat costs.

    Uses small batched transactions (<= 50 rows per commit) and yields locks between batches
    so the live telemetry collector is never blocked.
    """
    eff_batch = max(1, min(int(batch_size), 50))
    conn = get_conn(db_path)
    try:
        geofences = [dict(r) for r in conn.execute("SELECT * FROM geofences").fetchall()]
        default_rate = float(get_setting(conn, "default_electricity_rate", 0.52, db_path=db_path) or 0.52)
        tz_name = str(get_setting(conn, "timezone", timezone, db_path=db_path) or timezone)
        tz_mod = _tz_modifier(tz_name)

        cs_row = conn.execute(
            "SELECT free_supercharging FROM car_settings ORDER BY id ASC LIMIT 1"
        ).fetchone()
        free_sc = bool(cs_row["free_supercharging"]) if cs_row else False

        # Step 1: Recalculate charging_processes in small batches (strictly skipping cost_locked = 1)
        locked_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM charging_processes WHERE car_id = ? AND COALESCE(cost_locked, 0) = 1",
            (car_id,),
        ).fetchone()
        charges_skipped_locked = int(locked_row["cnt"]) if locked_row else 0

        charge_rows = conn.execute(
            """
            WITH fast_map AS (
                SELECT charging_process_id,
                       MAX(COALESCE(fast_charger_present, 0)) AS is_fast,
                       MAX(COALESCE(charger_power, 0)) AS max_power
                FROM charges
                GROUP BY charging_process_id
            )
            SELECT
                cp.id, cp.start_date, cp.end_date,
                cp.position_id, cp.charge_energy_added, cp.charge_energy_used,
                cp.geofence_id, cp.cost,
                COALESCE(p.latitude, a.latitude) AS lat,
                COALESCE(p.longitude, a.longitude) AS lng,
                COALESCE(fm.is_fast, 0) AS is_fast,
                COALESCE(fm.max_power, 0) AS max_power
            FROM charging_processes cp
            LEFT JOIN positions p ON cp.position_id = p.id
            LEFT JOIN addresses a ON cp.address_id = a.id
            LEFT JOIN fast_map fm ON cp.id = fm.charging_process_id
            WHERE cp.car_id = ? AND COALESCE(cp.cost_locked, 0) = 0
            ORDER BY cp.id ASC
            """,
            (car_id,),
        ).fetchall()

        def _lookup_nearby_charge_pos(start_str: str | None, end_str: str | None) -> tuple[int | None, float | None, float | None]:
            s_dt = _parse_utc(start_str)
            if s_dt is None:
                return None, None, None
            e_dt = _parse_utc(end_str) or s_dt
            lo_str = (s_dt - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
            hi_str = (e_dt + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S.%f")
            cand_rows = conn.execute(
                """
                SELECT id, date, latitude, longitude
                FROM positions
                WHERE car_id = ? AND date >= ? AND date <= ?
                  AND latitude IS NOT NULL AND longitude IS NOT NULL
                ORDER BY date ASC
                """,
                (car_id, lo_str, hi_str),
            ).fetchall()
            if not cand_rows:
                return None, None, None
            best_row = None
            best_key = (1e18, 1e18)
            for cr in cand_rows:
                c_dt = _parse_utc(cr["date"])
                if c_dt is None:
                    continue
                d_start = abs((c_dt - s_dt).total_seconds())
                d_end = abs((c_dt - e_dt).total_seconds())
                dist_s = min(d_start, d_end)
                # Prefer immediately preceding frame when equidistant
                key = (dist_s, 0 if c_dt <= s_dt else 1)
                if key < best_key:
                    best_key = key
                    best_row = cr
            if best_row is None:
                return None, None, None
            return int(best_row["id"]), float(best_row["latitude"]), float(best_row["longitude"])

        charges_processed = len(charge_rows)
        charges_updated = 0
        positions_backfilled = 0
        batches_committed = 0

        for i in range(0, charges_processed, eff_batch):
            chunk = charge_rows[i : i + eff_batch]
            updates: list[tuple[int | None, float, int | None, int]] = []
            for r in chunk:
                lat = r["lat"]
                lng = r["lng"]
                new_pos_id = int(r["position_id"]) if r["position_id"] is not None else None
                pos_was_backfilled = False
                if lat is None or lng is None or new_pos_id is None:
                    fb_pos_id, fb_lat, fb_lng = _lookup_nearby_charge_pos(r["start_date"], r["end_date"])
                    if fb_pos_id is not None and fb_lat is not None and fb_lng is not None:
                        if lat is None or lng is None:
                            lat, lng = fb_lat, fb_lng
                        if new_pos_id is None:
                            new_pos_id = fb_pos_id
                            pos_was_backfilled = True

                gf = match_geofence(lat, lng, geofences)
                new_gf_id = int(gf["id"]) if gf and gf.get("id") is not None else None
                energy = (
                    float(r["charge_energy_used"])
                    if (r["charge_energy_used"] is not None and float(r["charge_energy_used"]) > 0)
                    else float(r["charge_energy_added"] or 0.0)
                )
                is_fast = bool(r["is_fast"]) or float(r["max_power"] or 0) >= 25.0
                if free_sc and is_fast:
                    new_cost = 0.0
                else:
                    new_cost = calc_tou_cost(
                        r["start_date"],
                        r["end_date"],
                        energy,
                        gf,
                        default_rate=default_rate,
                        timezone_name=tz_name,
                    )
                old_cost = float(r["cost"]) if r["cost"] is not None else None
                if (
                    new_gf_id != r["geofence_id"]
                    or pos_was_backfilled
                    or old_cost is None
                    or abs(new_cost - old_cost) > 1e-4
                ):
                    updates.append((new_gf_id, new_cost, new_pos_id, int(r["id"])))
                    if pos_was_backfilled:
                        positions_backfilled += 1

            if updates:
                with DB_THREAD_LOCK:
                    conn.executemany(
                        """
                        UPDATE charging_processes
                        SET geofence_id = ?, cost = ?, position_id = COALESCE(position_id, ?)
                        WHERE id = ? AND COALESCE(cost_locked, 0) = 0
                        """,
                        updates,
                    )
                    conn.commit()
                charges_updated += len(updates)
                batches_committed += 1
            if i + eff_batch < charges_processed:
                time.sleep(0.002)

        # Step 2: Re-match drives start/end geofences in small batches
        drive_rows = conn.execute(
            """
            SELECT
                d.id, d.start_geofence_id, d.end_geofence_id,
                COALESCE(sp.latitude, sa.latitude) AS start_lat,
                COALESCE(sp.longitude, sa.longitude) AS start_lng,
                COALESCE(ep.latitude, ea.latitude) AS end_lat,
                COALESCE(ep.longitude, ea.longitude) AS end_lng
            FROM drives d
            LEFT JOIN positions sp ON d.start_position_id = sp.id
            LEFT JOIN addresses sa ON d.start_address_id = sa.id
            LEFT JOIN positions ep ON d.end_position_id = ep.id
            LEFT JOIN addresses ea ON d.end_address_id = ea.id
            WHERE d.car_id = ?
            ORDER BY d.id ASC
            """,
            (car_id,),
        ).fetchall()

        drives_processed = len(drive_rows)
        drives_updated = 0

        for i in range(0, drives_processed, eff_batch):
            chunk = drive_rows[i : i + eff_batch]
            d_updates: list[tuple[int | None, int | None, int]] = []
            for r in chunk:
                s_gf = match_geofence(r["start_lat"], r["start_lng"], geofences)
                e_gf = match_geofence(r["end_lat"], r["end_lng"], geofences)
                new_s = int(s_gf["id"]) if s_gf and s_gf.get("id") is not None else None
                new_e = int(e_gf["id"]) if e_gf and e_gf.get("id") is not None else None
                if new_s != r["start_geofence_id"] or new_e != r["end_geofence_id"]:
                    d_updates.append((new_s, new_e, int(r["id"])))

            if d_updates:
                with DB_THREAD_LOCK:
                    conn.executemany(
                        "UPDATE drives SET start_geofence_id = ?, end_geofence_id = ? WHERE id = ?",
                        d_updates,
                    )
                    conn.commit()
                drives_updated += len(d_updates)
                batches_committed += 1
            if i + eff_batch < drives_processed:
                time.sleep(0.002)

        # Step 3: Sync daily_metrics.charge_cost in small batches
        daily_costs = conn.execute(
            """
            SELECT
                date(datetime(start_date, ?)) AS day,
                ROUND(COALESCE(SUM(COALESCE(cost, 0.0)), 0.0), 4) AS total_cost
            FROM charging_processes
            WHERE car_id = ? AND start_date IS NOT NULL
            GROUP BY day
            """,
            (tz_mod, car_id),
        ).fetchall()
        for i in range(0, len(daily_costs), eff_batch):
            chunk = daily_costs[i : i + eff_batch]
            with DB_THREAD_LOCK:
                conn.executemany(
                    "UPDATE daily_metrics SET charge_cost = ? WHERE day = ? AND car_id = ?",
                    [(float(r["total_cost"]), r["day"], car_id) for r in chunk if r["day"]],
                )
                conn.commit()
            batches_committed += 1

        return {
            "car_id": car_id,
            "batch_size": eff_batch,
            "geofences_count": len(geofences),
            "charges_processed": charges_processed,
            "charges_updated": charges_updated,
            "charges_skipped_locked": charges_skipped_locked,
            "positions_backfilled": positions_backfilled,
            "drives_processed": drives_processed,
            "drives_updated": drives_updated,
            "batches": batches_committed,
            "remaining": 0,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Battery Health (LFP-Optimized with Extreme-Cold Noise Filtering)
# ---------------------------------------------------------------------------


def get_battery_health(
    conn: sqlite3.Connection,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
    ma_window: int = 5,
    new_car_usable_kwh: float | None = None,
    include_cold: bool = False,
) -> dict[str, Any]:
    """LFP-optimized battery capacity/range health trend with optional sub-zero cold-soak filtering."""
    window_size = 10 if int(ma_window) == 10 else 5
    efficiency = _get_car_efficiency(conn, car_id)

    raw_cal = new_car_usable_kwh
    if raw_cal is None:
        raw_cal = get_setting(conn, "new_car_usable_kwh", None)
    cal_kwh: float | None = None
    if raw_cal is not None and raw_cal != "":
        try:
            cal_f = float(raw_cal)
            if 30.0 <= cal_f <= 150.0:
                cal_kwh = round(cal_f, 2)
        except (TypeError, ValueError):
            cal_kwh = None

    wm = _get_battery_watermark(conn, car_id)
    cache_key = (
        _get_db_cache_identity(conn),
        int(car_id),
        str(timezone),
        window_size,
        bool(include_cold),
        cal_kwh,
        round(efficiency, 5),
        wm,
    )
    res, _ = _BATTERY_HEALTH_CACHE.get_or_compute(
        cache_key,
        lambda: _compute_battery_health(
            conn,
            car_id=car_id,
            timezone=timezone,
            window_size=window_size,
            efficiency=efficiency,
            cal_kwh=cal_kwh,
            include_cold=include_cold,
        ),
    )
    return res


def _compute_battery_health(
    conn: sqlite3.Connection,
    *,
    car_id: int,
    timezone: str,
    window_size: int,
    efficiency: float,
    cal_kwh: float | None,
    include_cold: bool,
) -> dict[str, Any]:

    cs_row = conn.execute(
        """
        SELECT COALESCE(cs.lfp_battery, 1) AS lfp_battery
        FROM cars c
        LEFT JOIN car_settings cs ON c.settings_id = cs.id
        WHERE c.id = ?
        """,
        (car_id,),
    ).fetchone()
    is_lfp = bool(cs_row["lfp_battery"]) if cs_row else True

    # Prefer full/near-full charges (>= 95%) for LFP calibration accuracy; fallback to >= 80%
    rows_95 = conn.execute(
        """
        SELECT id, end_date, start_date, end_battery_level, end_rated_range_km,
               end_ideal_range_km, outside_temp_avg, charge_energy_added
        FROM charging_processes
        WHERE car_id = ?
          AND end_battery_level >= 95
          AND end_rated_range_km IS NOT NULL
          AND end_rated_range_km > 0
        ORDER BY COALESCE(end_date, start_date) ASC
        """,
        (car_id,),
    ).fetchall()

    if len(rows_95) >= 3:
        raw_rows = rows_95
        soc_threshold = 95
    else:
        raw_rows = conn.execute(
            """
            SELECT id, end_date, start_date, end_battery_level, end_rated_range_km,
                   end_ideal_range_km, outside_temp_avg, charge_energy_added
            FROM charging_processes
            WHERE car_id = ?
              AND end_battery_level >= 80
              AND end_rated_range_km IS NOT NULL
              AND end_rated_range_km > 0
            ORDER BY COALESCE(end_date, start_date) ASC
            """,
            (car_id,),
        ).fetchall()
        soc_threshold = 80

    all_samples: list[dict[str, Any]] = []
    valid_samples: list[dict[str, Any]] = []
    cold_outliers_count = 0

    for r in raw_rows:
        soc = float(r["end_battery_level"])
        rated_km = float(r["end_rated_range_km"])
        est_full = round(rated_km / (soc / 100.0), 2)
        est_kwh = round(est_full * efficiency, 2)
        out_temp = float(r["outside_temp_avg"]) if r["outside_temp_avg"] is not None else None
        is_cold_outlier = out_temp is not None and out_temp < 0.0
        ts = r["end_date"] or r["start_date"]

        sample = {
            "charge_id": int(r["id"]),
            "date": ts,
            "date_local": _to_local_iso(ts, timezone),
            "end_battery_level": int(r["end_battery_level"]),
            "end_rated_range_km": round(rated_km, 2),
            "estimated_full_range_km": est_full,
            "estimated_usable_kwh": est_kwh,
            "outside_temp_avg": out_temp,
            "is_cold_outlier": is_cold_outlier,
        }
        all_samples.append(sample)
        if is_cold_outlier:
            cold_outliers_count += 1
        else:
            valid_samples.append(sample)

    # Include <0°C samples in trend/MA/KPIs when include_cold=True; otherwise filter them out
    use_all = bool(include_cold)
    trend_source = all_samples if (use_all or not valid_samples) else valid_samples

    moving_avg: list[dict[str, Any]] = []
    for idx, s in enumerate(trend_source):
        start_idx = max(0, idx - window_size + 1)
        win = trend_source[start_idx : idx + 1]
        ma_val = round(sum(x["estimated_full_range_km"] for x in win) / len(win), 2)
        ma_kwh = round(ma_val * efficiency, 2)
        moving_avg.append(
            {
                "charge_id": s["charge_id"],
                "date": s["date"],
                "date_local": s["date_local"],
                "estimated_full_range_km": s["estimated_full_range_km"],
                "estimated_usable_kwh": s["estimated_usable_kwh"],
                "moving_avg_range_km": ma_val,
                "moving_avg_usable_kwh": ma_kwh,
                "outside_temp_avg": s["outside_temp_avg"],
                "end_battery_level": s["end_battery_level"],
            }
        )

    reference_new_range: float | None = None
    current_est_range: float | None = None
    current_usable_kwh: float | None = None
    degradation_pct: float | None = None
    health_pct: float | None = None
    calibration_mode = "range_baseline"

    if trend_source:
        early_slice = trend_source[: min(5, len(trend_source))]
        reference_new_range = round(max(x["estimated_full_range_km"] for x in early_slice), 2)
        recent_slice = trend_source[-min(3, len(trend_source)) :]
        current_est_range = round(
            sum(x["estimated_full_range_km"] for x in recent_slice) / len(recent_slice), 2
        )
        current_usable_kwh = round(current_est_range * efficiency, 2)

        if cal_kwh is not None and cal_kwh > 0:
            calibration_mode = "usable_kwh"
            raw_deg = (1.0 - (current_usable_kwh / cal_kwh)) * 100.0
            degradation_pct = round(max(0.0, raw_deg), 2)
            health_pct = round(min(100.0, max(0.0, 100.0 - degradation_pct)), 2)
        elif reference_new_range > 0:
            raw_deg = (1.0 - (current_est_range / reference_new_range)) * 100.0
            degradation_pct = round(max(0.0, raw_deg), 2)
            health_pct = round(min(100.0, max(0.0, 100.0 - degradation_pct)), 2)

    # Equivalent charge cycles = total energy added / CURRENT usable battery capacity
    # (decoupled from new_car_usable_kwh, which is strictly the SOH/degradation denominator)
    tot_en_row = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN charge_energy_added > 0 THEN charge_energy_added ELSE 0 END), 0.0) AS tot_en "
        "FROM charging_processes WHERE car_id = ?",
        (car_id,),
    ).fetchone()
    total_energy_added_all = float(tot_en_row["tot_en"] or 0.0) if tot_en_row else 0.0
    cap_for_cycles = (
        current_usable_kwh
        if (current_usable_kwh is not None and current_usable_kwh > 0)
        else (
            round(reference_new_range * efficiency, 2)
            if (reference_new_range is not None and reference_new_range > 0)
            else 60.0
        )
    )
    equivalent_cycles = (
        round(total_energy_added_all / cap_for_cycles, 1)
        if cap_for_cycles > 0
        else 0.0
    )

    # Unrecorded distance = (max_odo - min_odo) - SUM(drives.distance), using indexed O(log N) boundary probes
    d_odo_row = conn.execute(
        """
        SELECT
            MIN(CASE WHEN start_km > 0 THEN start_km END) AS min_skm,
            MAX(CASE WHEN end_km > 0 THEN end_km END) AS max_ekm,
            COALESCE(SUM(CASE WHEN distance > 0 THEN distance ELSE 0 END), 0.0) AS recorded_dist
        FROM drives
        WHERE car_id = ?
        """,
        (car_id,),
    ).fetchone()
    first_pos_odo = conn.execute(
        "SELECT odometer FROM positions WHERE car_id = ? AND odometer > 0 ORDER BY date ASC LIMIT 1",
        (car_id,),
    ).fetchone()
    last_pos_odo = conn.execute(
        "SELECT odometer FROM positions WHERE car_id = ? AND odometer > 0 ORDER BY date DESC LIMIT 1",
        (car_id,),
    ).fetchone()

    odo_mins = [
        float(v)
        for v in (
            d_odo_row["min_skm"] if d_odo_row else None,
            first_pos_odo["odometer"] if first_pos_odo else None,
        )
        if v is not None and float(v) > 0
    ]
    odo_maxs = [
        float(v)
        for v in (
            d_odo_row["max_ekm"] if d_odo_row else None,
            last_pos_odo["odometer"] if last_pos_odo else None,
        )
        if v is not None and float(v) > 0
    ]
    recorded_dist_km = float(d_odo_row["recorded_dist"] or 0.0) if d_odo_row else 0.0
    unrecorded_distance_km: float | None = None
    if odo_mins and odo_maxs:
        odo_span = max(odo_maxs) - min(odo_mins)
        if 0.0 <= odo_span < 2_000_000.0:
            unrecorded_distance_km = round(max(0.0, odo_span - recorded_dist_km), 1)

    # OTA firmware markers falling within the chart sample window (deduped & thinned for readability)
    ota_markers: list[dict[str, Any]] = []
    if all_samples:
        win_start_ts = all_samples[0]["date"]
        win_end_ts = all_samples[-1]["date"]
        ota_rows = conn.execute(
            """
            SELECT start_date, end_date, version
            FROM updates
            WHERE car_id = ?
              AND version IS NOT NULL
              AND TRIM(version) != ''
              AND COALESCE(end_date, start_date) >= ?
              AND COALESCE(end_date, start_date) <= ?
            ORDER BY COALESCE(end_date, start_date) ASC
            """,
            (car_id, win_start_ts, win_end_ts),
        ).fetchall()
        last_clean_ver = ""
        last_branch = ""
        last_dt: datetime | None = None
        for u in ota_rows:
            raw_v = str(u["version"] or "").strip()
            clean_v = raw_v.split()[0] if raw_v else ""
            if not clean_v or clean_v == last_clean_ver:
                continue
            u_ts = u["end_date"] or u["start_date"]
            u_dt = _parse_utc(u_ts)
            parts = clean_v.split(".")
            branch = ".".join(parts[:2]) if len(parts) >= 2 else clean_v
            # Suppress dense hotfixes within the same major.minor branch (< 30 days apart)
            if last_dt is not None and u_dt is not None and branch == last_branch:
                if (u_dt - last_dt).total_seconds() < 30 * 86400:
                    continue
            # Also suppress different branches upgraded within 10 days (keep the newer milestone)
            if last_dt is not None and u_dt is not None and (u_dt - last_dt).total_seconds() < 10 * 86400 and ota_markers:
                ota_markers[-1] = {
                    "date": u_ts,
                    "date_local": _to_local_iso(u_ts, timezone),
                    "version": clean_v,
                    "raw_version": raw_v,
                }
            else:
                ota_markers.append(
                    {
                        "date": u_ts,
                        "date_local": _to_local_iso(u_ts, timezone),
                        "version": clean_v,
                        "raw_version": raw_v,
                    }
                )
            last_clean_ver = clean_v
            last_branch = branch
            last_dt = u_dt

    return {
        "car_id": car_id,
        "is_lfp": is_lfp,
        "battery_type": "LFP" if is_lfp else "NMC",
        "soc_threshold_used": soc_threshold,
        "cold_filter_threshold_c": 0.0,
        "include_cold": use_all,
        "effective_samples_count": len(trend_source),
        "ma_window": window_size,
        "efficiency_kwh_per_km": efficiency,
        "new_car_usable_kwh": cal_kwh,
        "current_usable_kwh": current_usable_kwh,
        "calibration_mode": calibration_mode,
        "reference_new_range_km": reference_new_range,
        "current_estimated_range_km": current_est_range,
        "degradation_pct": degradation_pct,
        "health_pct": health_pct,
        "equivalent_cycles": equivalent_cycles,
        "unrecorded_distance_km": unrecorded_distance_km,
        "total_samples": len(all_samples),
        "valid_samples_count": len(valid_samples),
        "cold_outliers_count": cold_outliers_count,
        "samples": all_samples,
        "moving_average": moving_avg,
        "ma_series": moving_avg,
        "ota_markers": ota_markers,
    }


def get_soc_comparison(
    conn: sqlite3.Connection,
    days: int = 7,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Compare battery_level vs usable_battery_level (cold snowflake lock diff) over the past N days.

    Filters to aligned frames with non-null ``usable_battery_level`` via ``idx_positions_car_date``
    (avoiding Streaming-only frame skew and temp B-tree GROUP BY) and merges charge telemetry points.
    """
    num_days = max(1, min(int(days), 90))

    max_pos = conn.execute(
        "SELECT date FROM positions WHERE car_id = ? ORDER BY date DESC LIMIT 1",
        (car_id,),
    ).fetchone()
    max_chg = conn.execute(
        """
        SELECT c.date
        FROM charges c
        INNER JOIN charging_processes cp ON c.charging_process_id = cp.id
        WHERE cp.car_id = ?
        ORDER BY c.date DESC
        LIMIT 1
        """,
        (car_id,),
    ).fetchone()

    max_pos_str = str(max_pos["date"]) if (max_pos is not None and max_pos["date"]) else ""
    max_chg_str = str(max_chg["date"]) if (max_chg is not None and max_chg["date"]) else ""
    candidates = [
        _parse_utc(ts)
        for ts in (max_pos_str, max_chg_str)
        if ts
    ]
    valid_cands = [dt for dt in candidates if dt is not None]
    if not valid_cands:
        return {
            "car_id": car_id,
            "days": num_days,
            "points": [],
        }

    cache_key = (
        _get_db_cache_identity(conn),
        int(car_id),
        num_days,
        str(timezone),
        max_pos_str,
        max_chg_str,
    )

    def _compute() -> dict[str, Any]:
        end_dt = max(valid_cands)
        start_dt = end_dt - timedelta(days=num_days)
        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")

        # Stream aligned frames in index order via idx_positions_car_date (no temp B-tree GROUP BY).
        # For multi-week windows (>7d) with >150k rows, stride-sample to keep hourly averages fast.
        soc_step = 1
        if num_days > 7:
            hi_p = conn.execute(
                "SELECT id FROM positions WHERE car_id = ? ORDER BY date DESC LIMIT 1",
                (car_id,),
            ).fetchone()
            lo_p = conn.execute(
                "SELECT id FROM positions WHERE car_id = ? AND date >= ? ORDER BY date ASC LIMIT 1",
                (car_id, start_str),
            ).fetchone()
            if hi_p is not None and lo_p is not None:
                p_span = max(1, int(hi_p["id"]) - int(lo_p["id"]) + 1)
                if p_span > 150_000:
                    soc_step = max(1, p_span // 120_000)

        if soc_step > 1:
            cur = conn.execute(
                """
                SELECT date, battery_level, usable_battery_level, outside_temp
                FROM positions
                WHERE car_id = ?
                  AND date >= ?
                  AND battery_level IS NOT NULL
                  AND usable_battery_level IS NOT NULL
                  AND (id % ? = 0)
                ORDER BY date ASC
                """,
                (car_id, start_str, soc_step),
            )
        else:
            cur = conn.execute(
                """
                SELECT date, battery_level, usable_battery_level, outside_temp
                FROM positions
                WHERE car_id = ?
                  AND date >= ?
                  AND battery_level IS NOT NULL
                  AND usable_battery_level IS NOT NULL
                ORDER BY date ASC
                """,
                (car_id, start_str),
            )

        merged: dict[str, dict[str, Any]] = {}
        cur_bucket: str | None = None
        bl_sum = 0.0
        ul_sum = 0.0
        cnt = 0
        ot_sum = 0.0
        ot_cnt = 0

        def _flush_bucket() -> None:
            if cur_bucket is not None and cnt > 0:
                merged[cur_bucket] = {
                    "ts": cur_bucket,
                    "battery_level": round(bl_sum / cnt, 1),
                    "usable_battery_level": round(ul_sum / cnt, 1),
                    "outside_temp": round(ot_sum / ot_cnt, 1) if ot_cnt > 0 else None,
                }

        for r in cur:
            ds = r[0]
            if not ds or len(ds) < 13:
                continue
            b_ts = ds[:13].replace("T", " ") + ":00:00"
            if b_ts != cur_bucket:
                _flush_bucket()
                cur_bucket = b_ts
                bl_sum = 0.0
                ul_sum = 0.0
                cnt = 0
                ot_sum = 0.0
                ot_cnt = 0
            bl_sum += float(r[1])
            ul_sum += float(r[2])
            cnt += 1
            if r[3] is not None:
                ot_sum += float(r[3])
                ot_cnt += 1
        _flush_bucket()

        # Also pull hourly charge points in the same window
        chg_rows = conn.execute(
            """
            SELECT
                strftime('%Y-%m-%d %H:00:00', c.date) AS bucket_ts,
                AVG(c.battery_level) AS battery_level,
                AVG(c.usable_battery_level) AS usable_battery_level,
                AVG(c.outside_temp) AS outside_temp
            FROM charges c
            INNER JOIN charging_processes cp ON c.charging_process_id = cp.id
            WHERE cp.car_id = ?
              AND c.date >= ?
              AND c.battery_level IS NOT NULL
            GROUP BY bucket_ts
            ORDER BY bucket_ts ASC
            """,
            (car_id, start_str),
        ).fetchall()

        for r in chg_rows:
            ts = r["bucket_ts"]
            if not ts:
                continue
            if ts not in merged:
                merged[ts] = {
                    "ts": ts,
                    "battery_level": round(float(r["battery_level"]), 1) if r["battery_level"] is not None else None,
                    "usable_battery_level": round(float(r["usable_battery_level"]), 1)
                    if r["usable_battery_level"] is not None
                    else None,
                    "outside_temp": round(float(r["outside_temp"]), 1) if r["outside_temp"] is not None else None,
                }
            elif merged[ts]["usable_battery_level"] is None and r["usable_battery_level"] is not None:
                merged[ts]["usable_battery_level"] = round(float(r["usable_battery_level"]), 1)

        tz_obj = _get_tz(timezone)
        points: list[dict[str, Any]] = []
        for ts in sorted(merged.keys()):
            item = merged[ts]
            bat = item["battery_level"]
            usable = item["usable_battery_level"]
            lock_diff = (
                round(max(0.0, bat - usable), 1)
                if (bat is not None and usable is not None)
                else None
            )
            dt_obj = _parse_utc(ts)
            ts_local = dt_obj.astimezone(tz_obj).strftime("%Y-%m-%d %H:%M:%S") if dt_obj is not None else None
            points.append(
                {
                    "ts": ts,
                    "ts_local": ts_local,
                    "battery_level": bat,
                    "usable_battery_level": usable,
                    "lock_diff": lock_diff,
                    "outside_temp": item["outside_temp"],
                }
            )

        return {
            "car_id": car_id,
            "days": num_days,
            "points": points,
        }

    result, _ = _SOC_COMPARISON_CACHE.get_or_compute(cache_key, _compute)
    return result


# ---------------------------------------------------------------------------
# 6. Temperature Efficiency Analysis (Multi-Season Buckets)
# ---------------------------------------------------------------------------


def _classify_temp_bucket(temp: float) -> str:
    if temp < -10.0:
        return "<-10°C"
    if temp < 0.0:
        return "-10~0°C"
    if temp < 10.0:
        return "0~10°C"
    if temp < 20.0:
        return "10~20°C"
    if temp < 30.0:
        return "20~30°C"
    return ">30°C"


def get_temperature_efficiency(conn: sqlite3.Connection, car_id: int = 1) -> dict[str, Any]:
    """Analyze Wh/km, rated range achievement %, and cabin-ambient delta across temperature buckets."""
    efficiency = _get_car_efficiency(conn, car_id)
    wm = _get_battery_watermark(conn, car_id)
    cache_key = (_get_db_cache_identity(conn), int(car_id), round(efficiency, 5), wm[:3])
    res, _ = _TEMP_EFF_CACHE.get_or_compute(
        cache_key,
        lambda: _compute_temperature_efficiency(conn, car_id=car_id, efficiency=efficiency),
    )
    return res


def _compute_temperature_efficiency(
    conn: sqlite3.Connection,
    *,
    car_id: int,
    efficiency: float,
) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT distance, outside_temp_avg, inside_temp_avg,
               start_rated_range_km, end_rated_range_km
        FROM drives
        WHERE car_id = ?
          AND outside_temp_avg IS NOT NULL
          AND distance IS NOT NULL
          AND distance > 0.5
        """,
        (car_id,),
    ).fetchall()

    acc: dict[str, dict[str, Any]] = {
        label: {
            "bucket": label,
            "min_temp": lo,
            "max_temp": hi,
            "drive_count": 0,
            "total_distance_km": 0.0,
            "range_used_km": 0.0,
            "range_dist_km": 0.0,
            "temp_diffs": [],
            "outside_temps": [],
        }
        for label, lo, hi in TEMP_BUCKETS
    }

    for r in rows:
        out_t = float(r["outside_temp_avg"])
        dist = float(r["distance"])
        label = _classify_temp_bucket(out_t)
        b = acc[label]
        b["drive_count"] += 1
        b["total_distance_km"] += dist
        b["outside_temps"].append(out_t)
        if r["inside_temp_avg"] is not None:
            b["temp_diffs"].append(float(r["inside_temp_avg"]) - out_t)
        if r["start_rated_range_km"] is not None and r["end_rated_range_km"] is not None:
            r_used = float(r["start_rated_range_km"]) - float(r["end_rated_range_km"])
            if r_used > 0.1:
                b["range_used_km"] += r_used
                b["range_dist_km"] += dist

    buckets: list[dict[str, Any]] = []
    for label, _, _ in TEMP_BUCKETS:
        b = acc[label]
        avg_wh = (
            round((b["range_used_km"] * efficiency * 1000.0) / b["range_dist_km"], 1)
            if b["range_dist_km"] > 0.1
            else None
        )
        achievement = (
            round((b["range_dist_km"] / b["range_used_km"]) * 100.0, 1)
            if b["range_used_km"] > 0.1
            else None
        )
        avg_diff = (
            round(sum(b["temp_diffs"]) / len(b["temp_diffs"]), 1)
            if b["temp_diffs"]
            else None
        )
        avg_out = (
            round(sum(b["outside_temps"]) / len(b["outside_temps"]), 1)
            if b["outside_temps"]
            else None
        )
        buckets.append(
            {
                "bucket": b["bucket"],
                "min_temp": b["min_temp"],
                "max_temp": b["max_temp"],
                "drive_count": b["drive_count"],
                "total_distance_km": round(b["total_distance_km"], 2),
                "avg_wh_per_km": avg_wh,
                "range_achievement_pct": achievement,
                "avg_temp_diff_c": avg_diff,
                "avg_outside_temp_c": avg_out,
            }
        )

    total_dist_all = sum(b["total_distance_km"] for b in acc.values())
    total_range_used_all = sum(b["range_used_km"] for b in acc.values())
    total_range_dist_all = sum(b["range_dist_km"] for b in acc.values())
    w_diff_num = 0.0
    w_diff_den = 0.0
    for b in buckets:
        if b["avg_temp_diff_c"] is not None and b["total_distance_km"] > 0:
            w_diff_num += float(b["avg_temp_diff_c"]) * float(b["total_distance_km"])
            w_diff_den += float(b["total_distance_km"])

    summary = {
        "total_drives": len(rows),
        "total_distance_km": round(total_dist_all, 1),
        "weighted_avg_wh_per_km": (
            round((total_range_used_all * efficiency * 1000.0) / total_range_dist_all, 1)
            if total_range_dist_all > 0.1
            else None
        ),
        "weighted_range_achievement_pct": (
            round((total_range_dist_all / total_range_used_all) * 100.0, 1)
            if total_range_used_all > 0.1
            else None
        ),
        "weighted_avg_temp_diff_c": (
            round(w_diff_num / w_diff_den, 1)
            if w_diff_den > 0.1
            else None
        ),
    }

    return {
        "car_id": car_id,
        "efficiency_kwh_per_km": efficiency,
        "total_drives_analyzed": len(rows),
        "summary": summary,
        "buckets": buckets,
    }


def get_monthly_efficiency(
    conn: sqlite3.Connection,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
    months: int = 12,
) -> dict[str, Any]:
    """Return rolling N-month energy efficiency aligned with get_temperature_efficiency()."""
    num_months = max(1, min(int(months), 60))
    efficiency = _get_car_efficiency(conn, car_id)
    wm = _get_battery_watermark(conn, car_id)
    cache_key = (
        _get_db_cache_identity(conn),
        int(car_id),
        str(timezone),
        num_months,
        round(efficiency, 5),
        wm[:3],
    )
    res, _ = _MONTHLY_EFF_CACHE.get_or_compute(
        cache_key,
        lambda: _compute_monthly_efficiency(
            conn,
            car_id=car_id,
            timezone=timezone,
            num_months=num_months,
            efficiency=efficiency,
        ),
    )
    return res


def _compute_monthly_efficiency(
    conn: sqlite3.Connection,
    *,
    car_id: int,
    timezone: str,
    num_months: int,
    efficiency: float,
) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT start_date, distance, outside_temp_avg,
               start_rated_range_km, end_rated_range_km
        FROM drives
        WHERE car_id = ?
          AND start_date IS NOT NULL
          AND distance IS NOT NULL
          AND distance > 0.5
        ORDER BY start_date ASC
        """,
        (car_id,),
    ).fetchall()

    acc_by_month: dict[str, dict[str, Any]] = {}
    latest_ym: tuple[int, int] | None = None

    for r in rows:
        local_iso = _to_local_iso(r["start_date"], timezone)
        if not local_iso or len(local_iso) < 7:
            continue
        ym = local_iso[:7]
        try:
            yy, mm = int(ym[:4]), int(ym[5:7])
        except (TypeError, ValueError):
            continue
        if latest_ym is None or (yy, mm) > latest_ym:
            latest_ym = (yy, mm)

        m = acc_by_month.setdefault(
            ym,
            {
                "drive_count": 0,
                "total_distance_km": 0.0,
                "range_used_km": 0.0,
                "range_dist_km": 0.0,
                "temp_dist_num": 0.0,
                "temp_dist_den": 0.0,
            },
        )
        dist = float(r["distance"])
        m["drive_count"] += 1
        m["total_distance_km"] += dist
        if r["outside_temp_avg"] is not None:
            m["temp_dist_num"] += float(r["outside_temp_avg"]) * dist
            m["temp_dist_den"] += dist
        if r["start_rated_range_km"] is not None and r["end_rated_range_km"] is not None:
            r_used = float(r["start_rated_range_km"]) - float(r["end_rated_range_km"])
            if r_used > 0.1:
                m["range_used_km"] += r_used
                m["range_dist_km"] += dist

    if latest_ym is None:
        return {
            "car_id": car_id,
            "months_requested": num_months,
            "efficiency_kwh_per_km": efficiency,
            "months": [],
            "summary": {
                "months_count": 0,
                "total_drives": 0,
                "total_distance_km": 0.0,
                "total_energy_kwh": 0.0,
                "weighted_avg_wh_per_km": None,
                "weighted_range_achievement_pct": None,
                "weighted_avg_outside_temp": None,
                "best_month": None,
                "worst_month": None,
            },
        }

    # Build contiguous chronological list of natural months ending at latest_ym
    month_keys: list[str] = []
    cur_y, cur_m = latest_ym
    for _ in range(num_months):
        month_keys.append(f"{cur_y:04d}-{cur_m:02d}")
        cur_m -= 1
        if cur_m == 0:
            cur_m = 12
            cur_y -= 1
    month_keys.reverse()

    out_months: list[dict[str, Any]] = []
    tot_drives = 0
    tot_dist = 0.0
    tot_range_used = 0.0
    tot_range_dist = 0.0
    tot_temp_num = 0.0
    tot_temp_den = 0.0

    for ym in month_keys:
        m = acc_by_month.get(ym)
        if not m:
            out_months.append(
                {
                    "month": ym,
                    "drive_count": 0,
                    "total_distance_km": 0.0,
                    "total_energy_kwh": 0.0,
                    "avg_wh_per_km": None,
                    "avg_outside_temp": None,
                    "range_achievement_pct": None,
                }
            )
            continue

        d_cnt = int(m["drive_count"])
        dist = float(m["total_distance_km"])
        r_used = float(m["range_used_km"])
        r_dist = float(m["range_dist_km"])
        t_num = float(m["temp_dist_num"])
        t_den = float(m["temp_dist_den"])

        tot_drives += d_cnt
        tot_dist += dist
        tot_range_used += r_used
        tot_range_dist += r_dist
        tot_temp_num += t_num
        tot_temp_den += t_den

        avg_wh = round((r_used * efficiency * 1000.0) / r_dist, 1) if r_dist > 0.1 else None
        ach = round((r_dist / r_used) * 100.0, 1) if r_used > 0.1 else None
        avg_temp = round(t_num / t_den, 1) if t_den > 0.1 else None
        eng_kwh = round(r_used * efficiency, 2) if r_used > 0.0 else 0.0

        out_months.append(
            {
                "month": ym,
                "drive_count": d_cnt,
                "total_distance_km": round(dist, 1),
                "total_energy_kwh": eng_kwh,
                "avg_wh_per_km": avg_wh,
                "avg_outside_temp": avg_temp,
                "range_achievement_pct": ach,
            }
        )

    valid_months = [x for x in out_months if x["avg_wh_per_km"] is not None and x["drive_count"] > 0]
    best_m = min(valid_months, key=lambda x: x["avg_wh_per_km"]) if valid_months else None
    worst_m = max(valid_months, key=lambda x: x["avg_wh_per_km"]) if valid_months else None

    return {
        "car_id": car_id,
        "months_requested": num_months,
        "efficiency_kwh_per_km": efficiency,
        "months": out_months,
        "summary": {
            "months_count": len(out_months),
            "total_drives": tot_drives,
            "total_distance_km": round(tot_dist, 1),
            "total_energy_kwh": round(tot_range_used * efficiency, 2),
            "weighted_avg_wh_per_km": (
                round((tot_range_used * efficiency * 1000.0) / tot_range_dist, 1)
                if tot_range_dist > 0.1
                else None
            ),
            "weighted_range_achievement_pct": (
                round((tot_range_dist / tot_range_used) * 100.0, 1)
                if tot_range_used > 0.1
                else None
            ),
            "weighted_avg_outside_temp": (
                round(tot_temp_num / tot_temp_den, 1)
                if tot_temp_den > 0.1
                else None
            ),
            "best_month": (
                {
                    "month": best_m["month"],
                    "avg_wh_per_km": best_m["avg_wh_per_km"],
                    "avg_outside_temp": best_m["avg_outside_temp"],
                }
                if best_m
                else None
            ),
            "worst_month": (
                {
                    "month": worst_m["month"],
                    "avg_wh_per_km": worst_m["avg_wh_per_km"],
                    "avg_outside_temp": worst_m["avg_outside_temp"],
                }
                if worst_m
                else None
            ),
        },
    }


# ---------------------------------------------------------------------------
# 7. Footprint Heatmap & Places
# ---------------------------------------------------------------------------


_FOOTPRINT_CACHE_LOCK = threading.Lock()
_FOOTPRINT_MEM_CACHE: dict[str, dict[str, Any]] = {}
_FOOTPRINT_CACHE_MAX_ITEMS = 16


def clear_footprint_cache() -> None:
    with _FOOTPRINT_CACHE_LOCK:
        _FOOTPRINT_MEM_CACHE.clear()


def _footprint_cache_sig(conn: sqlite3.Connection, car_id: int = 1) -> tuple[int, str]:
    row = conn.execute(
        "SELECT id, end_date FROM drives WHERE car_id = ? ORDER BY id DESC LIMIT 1",
        (car_id,),
    ).fetchone()
    if not row:
        return 0, ""
    return int(row["id"] or 0), str(row["end_date"] or "")


def _footprint_disk_path(cache_dir: str | Path | None, slot: str) -> Path | None:
    if not cache_dir:
        return None
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", slot)
    return Path(cache_dir) / f"fp_{safe}.json"


def _read_footprint_cache(
    mem_key: str,
    cache_dir: str | Path | None,
    slot: str,
) -> dict[str, Any] | None:
    with _FOOTPRINT_CACHE_LOCK:
        hit = _FOOTPRINT_MEM_CACHE.get(mem_key)
        if hit is not None:
            return dict(hit, cached=True)
    disk_p = _footprint_disk_path(cache_dir, slot)
    if disk_p and disk_p.exists():
        try:
            payload = json.loads(disk_p.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("_cache_key") == mem_key and isinstance(payload.get("data"), dict):
                data = payload["data"]
                with _FOOTPRINT_CACHE_LOCK:
                    if len(_FOOTPRINT_MEM_CACHE) >= _FOOTPRINT_CACHE_MAX_ITEMS:
                        oldest = next(iter(_FOOTPRINT_MEM_CACHE))
                        _FOOTPRINT_MEM_CACHE.pop(oldest, None)
                    _FOOTPRINT_MEM_CACHE[mem_key] = data
                return dict(data, cached=True)
        except Exception:
            pass
    return None


def _write_footprint_cache(
    mem_key: str,
    data: dict[str, Any],
    cache_dir: str | Path | None,
    slot: str,
) -> None:
    with _FOOTPRINT_CACHE_LOCK:
        if len(_FOOTPRINT_MEM_CACHE) >= _FOOTPRINT_CACHE_MAX_ITEMS:
            oldest = next(iter(_FOOTPRINT_MEM_CACHE))
            _FOOTPRINT_MEM_CACHE.pop(oldest, None)
        _FOOTPRINT_MEM_CACHE[mem_key] = data
    disk_p = _footprint_disk_path(cache_dir, slot)
    if disk_p:
        try:
            disk_p.parent.mkdir(parents=True, exist_ok=True)
            tmp = disk_p.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"_cache_key": mem_key, "data": data}, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            tmp.replace(disk_p)
        except Exception:
            pass


def get_footprint_heatmap(
    conn: sqlite3.Connection,
    max_cells: int = 5000,
    compact: bool = False,
    cache_dir: str | Path | None = None,
    car_id: int = 1,
) -> dict[str, Any]:
    """Read pre-aggregated heatmap_cells with memory/disk cache and optional compact array format."""
    lim = max(1, min(int(max_cells), 20000))
    total_row = conn.execute(
        "SELECT COUNT(*) AS cnt, MAX(point_count) AS max_pts FROM heatmap_cells"
    ).fetchone()
    total_cells = int(total_row["cnt"] or 0) if total_row else 0
    max_pts = int(total_row["max_pts"] or 0) if total_row else 0
    latest_id, latest_end = _footprint_cache_sig(conn, car_id=car_id)

    slot = f"heatmap_{car_id}_{lim}_{1 if compact else 0}"
    mem_key = f"{latest_id}|{latest_end}|{total_cells}|{max_pts}|{lim}|{1 if compact else 0}|heatmap"
    cached_res = _read_footprint_cache(mem_key, cache_dir, slot)
    if cached_res is not None:
        return cached_res

    rows = conn.execute(
        """
        SELECT lat_cell, lng_cell, point_count, drive_count
        FROM heatmap_cells
        ORDER BY point_count DESC
        LIMIT ?
        """,
        (lim,),
    ).fetchall()

    log_max = math.log1p(max_pts) if max_pts > 0 else 1.0
    cells: list[Any] = []
    lat_sum = 0.0
    for r in rows:
        lat_c = float(r["lat_cell"])
        lng_c = float(r["lng_cell"])
        lat_sum += lat_c
        gcj_lat, gcj_lng = wgs84_to_gcj02(lat_c, lng_c)
        pts = int(r["point_count"] or 0)
        drvs = int(r["drive_count"] or 0)
        weight = round(math.log1p(pts) / log_max, 4) if log_max > 0 else 0.0
        if compact:
            cells.append([round(lat_c, 5), round(lng_c, 5), round(gcj_lat, 5), round(gcj_lng, 5), pts, drvs, weight])
        else:
            cells.append(
                {
                    "latitude": round(lat_c, 5),
                    "longitude": round(lng_c, 5),
                    "gcj_latitude": round(gcj_lat, 5),
                    "gcj_longitude": round(gcj_lng, 5),
                    "point_count": pts,
                    "drive_count": drvs,
                    "weight": weight,
                }
            )

    # Pre-aggregated heatmap_cells uses a 0.001-degree grid (~111m N-S, ~85m E-W at mid-latitudes)
    grid_step_deg = 0.001
    avg_lat = (lat_sum / len(cells)) if cells else 41.8
    step_ns_m = grid_step_deg * 111320.0
    step_ew_m = step_ns_m * max(0.2, math.cos(math.radians(avg_lat)))
    grid_step_m = int(round((step_ns_m + step_ew_m) * 0.5))

    result = {
        "total_cells": total_cells,
        "returned_cells": len(cells),
        "max_point_count": max_pts,
        "grid_step_deg": grid_step_deg,
        "grid_step_m": grid_step_m,
        "compact": bool(compact),
        "cells": cells,
    }
    _write_footprint_cache(mem_key, result, cache_dir, slot)
    return dict(result, cached=False)


def _douglas_peucker_simplify(
    pts: list[tuple[float, float]],
    epsilon_deg: float,
) -> list[tuple[float, float]]:
    """Iterative Douglas-Peucker polyline simplification in degree space."""
    n = len(pts)
    if n <= 2 or epsilon_deg <= 0:
        return pts
    keep = bytearray(n)
    keep[0] = 1
    keep[n - 1] = 1
    eps_sq = epsilon_deg * epsilon_deg
    stack: list[tuple[int, int]] = [(0, n - 1)]
    while stack:
        s_idx, e_idx = stack.pop()
        if e_idx - s_idx <= 1:
            continue
        ax, ay = pts[s_idx]
        bx, by = pts[e_idx]
        dx = bx - ax
        dy = by - ay
        seg_len_sq = dx * dx + dy * dy
        max_d_sq = -1.0
        far_idx = s_idx
        for i in range(s_idx + 1, e_idx):
            px, py = pts[i]
            if seg_len_sq <= 1e-18:
                d_sq = (px - ax) * (px - ax) + (py - ay) * (py - ay)
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
                if t < 0.0:
                    proj_x, proj_y = ax, ay
                elif t > 1.0:
                    proj_x, proj_y = bx, by
                else:
                    proj_x = ax + t * dx
                    proj_y = ay + t * dy
                d_sq = (px - proj_x) * (px - proj_x) + (py - proj_y) * (py - proj_y)
            if d_sq > max_d_sq:
                max_d_sq = d_sq
                far_idx = i
        if max_d_sq > eps_sq:
            keep[far_idx] = 1
            stack.append((s_idx, far_idx))
            stack.append((far_idx, e_idx))
    return [pts[i] for i in range(n) if keep[i]]


def get_footprint_tracks(
    conn: sqlite3.Connection,
    car_id: int = 1,
    days: int = 90,
    max_points_total: int = 5000,
    timezone: str = "Asia/Shanghai",
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Return server-simplified GCJ-02 track network polylines & real billing summary with smart caching."""
    num_days = max(0, min(int(days), 3650))
    total_budget = max(500, min(int(max_points_total), 15000))
    latest_id, latest_end = _footprint_cache_sig(conn, car_id=car_id)
    slot = f"tracks_{car_id}_{num_days}_{total_budget}"
    mem_key = f"{latest_id}|{latest_end}|{car_id}|{num_days}|{total_budget}|tracks"
    cached_res = _read_footprint_cache(mem_key, cache_dir, slot)
    if cached_res is not None:
        return cached_res

    currency_symbol = str(get_setting(conn, "currency_symbol", "¥") or "¥")

    start_str: str | None = None
    window_label = "全量历史"
    if num_days > 0:
        anchor_row = conn.execute(
            "SELECT MAX(end_date) AS mx FROM drives WHERE car_id = ?",
            (car_id,),
        ).fetchone()
        anchor_raw = anchor_row["mx"] if anchor_row and anchor_row["mx"] else None
        end_dt = _parse_utc(anchor_raw) if anchor_raw else datetime.now(_UTC)
        if end_dt is None:
            end_dt = datetime.now(_UTC)
        start_str = (end_dt - timedelta(days=num_days)).strftime("%Y-%m-%d %H:%M:%S")
        window_label = f"近 {num_days} 天" if num_days < 365 else "近 1 年"

    # Real drives distance & count in window
    if start_str:
        d_rows = conn.execute(
            """
            SELECT id, start_date, end_date, distance
            FROM drives
            WHERE car_id = ? AND start_date >= ? AND COALESCE(distance, 0) > 0.1
            ORDER BY start_date DESC
            LIMIT 450
            """,
            (car_id, start_str),
        ).fetchall()
        d_sum_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(distance), 0.0) AS dist
            FROM drives
            WHERE car_id = ? AND start_date >= ? AND COALESCE(distance, 0) > 0.1
            """,
            (car_id, start_str),
        ).fetchone()
        c_sum_row = conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(charge_energy_added), 0.0) AS added,
                COALESCE(SUM(charge_energy_used), 0.0) AS used,
                COALESCE(SUM(cost), 0.0) AS cost
            FROM charging_processes
            WHERE car_id = ? AND start_date >= ?
              AND NOT (COALESCE(charge_energy_added, 0) <= 0 AND COALESCE(duration_min, 0) < 3)
            """,
            (car_id, start_str),
        ).fetchone()
    else:
        d_rows = conn.execute(
            """
            SELECT id, start_date, end_date, distance
            FROM drives
            WHERE car_id = ? AND COALESCE(distance, 0) > 0.1
            ORDER BY start_date DESC
            LIMIT 450
            """,
            (car_id,),
        ).fetchall()
        d_sum_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(distance), 0.0) AS dist
            FROM drives
            WHERE car_id = ? AND COALESCE(distance, 0) > 0.1
            """,
            (car_id,),
        ).fetchone()
        c_sum_row = conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(charge_energy_added), 0.0) AS added,
                COALESCE(SUM(charge_energy_used), 0.0) AS used,
                COALESCE(SUM(cost), 0.0) AS cost
            FROM charging_processes
            WHERE car_id = ?
              AND NOT (COALESCE(charge_energy_added, 0) <= 0 AND COALESCE(duration_min, 0) < 3)
            """,
            (car_id,),
        ).fetchone()

    drive_count = int(d_sum_row["cnt"] or 0) if d_sum_row else 0
    total_distance_km = round(float(d_sum_row["dist"] or 0.0), 1) if d_sum_row else 0.0
    charge_count = int(c_sum_row["cnt"] or 0) if c_sum_row else 0
    total_added = round(float(c_sum_row["added"] or 0.0), 1) if c_sum_row else 0.0
    total_used = round(float(c_sum_row["used"] or 0.0), 1) if c_sum_row else 0.0
    total_cost = round(float(c_sum_row["cost"] or 0.0), 2) if c_sum_row else 0.0
    eff_pct = round((total_added / total_used) * 100.0, 1) if total_used > 0.01 else None

    num_tracks = len(d_rows)
    per_drive_cap = max(8, min(60, int(total_budget / max(1, num_tracks)) + 4))
    dp_eps = 0.00028 if num_tracks <= 120 else (0.00045 if num_tracks <= 280 else 0.00075)

    tracks: list[dict[str, Any]] = []
    total_pts = 0
    min_lat = 90.0
    max_lat = -90.0
    min_lng = 180.0
    max_lng = -180.0

    # Fast path: batch-read precomputed GCJ-02 track summaries from drive_track_summaries (1 SQL, 0 positions scan)
    precomp_tracks: dict[int, list[list[float]]] = {}
    if d_rows:
        try:
            d_ids = [int(dr["id"]) for dr in d_rows]
            ph_t = ",".join("?" * len(d_ids))
            t_rows = conn.execute(
                f"""
                SELECT drive_id, track_gcj_json
                FROM drive_track_summaries
                WHERE drive_id IN ({ph_t})
                """,
                d_ids,
            ).fetchall()
            for tr in t_rows:
                raw_json = tr["track_gcj_json"]
                if raw_json:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, list):
                        precomp_tracks[int(tr["drive_id"])] = parsed
        except sqlite3.OperationalError:
            precomp_tracks = {}

    for dr in d_rows:
        if total_pts >= total_budget:
            break
        did = int(dr["id"])
        gcj_path: list[list[float]] = []

        if did in precomp_tracks:
            cached_pts = precomp_tracks[did]
            if len(cached_pts) < 2:
                continue
            pts_use = cached_pts
            if len(pts_use) > per_drive_cap:
                s_step = max(1, len(pts_use) // per_drive_cap)
                capped = pts_use[::s_step]
                if capped[-1] != pts_use[-1]:
                    capped.append(pts_use[-1])
                pts_use = capped
            rem = total_budget - total_pts
            if len(pts_use) > rem:
                if rem < 2:
                    break
                r_step = max(1, len(pts_use) // rem)
                clipped = pts_use[::r_step]
                if clipped[-1] != pts_use[-1]:
                    clipped.append(pts_use[-1])
                pts_use = clipped[:rem]
            for pt in pts_use:
                g_lat_r = float(pt[0])
                g_lng_r = float(pt[1])
                if g_lat_r < min_lat:
                    min_lat = g_lat_r
                if g_lat_r > max_lat:
                    max_lat = g_lat_r
                if g_lng_r < min_lng:
                    min_lng = g_lng_r
                if g_lng_r > max_lng:
                    max_lng = g_lng_r
                gcj_path.append([g_lat_r, g_lng_r])
        else:
            raw_pts = conn.execute(
                """
                SELECT latitude, longitude
                FROM positions
                WHERE drive_id = ?
                  AND latitude IS NOT NULL AND longitude IS NOT NULL
                  AND ABS(latitude) > 0.01 AND ABS(longitude) > 0.01
                ORDER BY date ASC
                """,
                (did,),
            ).fetchall()
            n = len(raw_pts)
            if n < 2:
                continue
            # Fast pre-stride before Douglas-Peucker when a single drive has thousands of frames
            if n > 240:
                step = max(1, n // 180)
                sampled = [(float(raw_pts[i]["latitude"]), float(raw_pts[i]["longitude"])) for i in range(0, n, step)]
                last_p = (float(raw_pts[-1]["latitude"]), float(raw_pts[-1]["longitude"]))
                if sampled[-1] != last_p:
                    sampled.append(last_p)
            else:
                sampled = [(float(r["latitude"]), float(r["longitude"])) for r in raw_pts]

            simp = _douglas_peucker_simplify(sampled, dp_eps)
            if len(simp) > per_drive_cap:
                s_step = max(1, len(simp) // per_drive_cap)
                capped = simp[::s_step]
                if capped[-1] != simp[-1]:
                    capped.append(simp[-1])
                simp = capped
            if len(simp) < 2:
                continue
            rem = total_budget - total_pts
            if len(simp) > rem:
                if rem < 2:
                    break
                r_step = max(1, len(simp) // rem)
                clipped = simp[::r_step]
                if clipped[-1] != simp[-1]:
                    clipped.append(simp[-1])
                simp = clipped[:rem]

            for w_lat, w_lng in simp:
                g_lat, g_lng = wgs84_to_gcj02(w_lat, w_lng)
                g_lat_r = round(g_lat, 5)
                g_lng_r = round(g_lng, 5)
                if g_lat_r < min_lat:
                    min_lat = g_lat_r
                if g_lat_r > max_lat:
                    max_lat = g_lat_r
                if g_lng_r < min_lng:
                    min_lng = g_lng_r
                if g_lng_r > max_lng:
                    max_lng = g_lng_r
                gcj_path.append([g_lat_r, g_lng_r])

        tracks.append(
            {
                "id": did,
                "d": round(float(dr["distance"] or 0.0), 1),
                "p": gcj_path,
            }
        )
        total_pts += len(gcj_path)

    bounds = (
        {
            "min_lat": min_lat,
            "max_lat": max_lat,
            "min_lng": min_lng,
            "max_lng": max_lng,
        }
        if tracks
        else None
    )

    result = {
        "car_id": car_id,
        "days": num_days,
        "window_label": window_label,
        "coord_system": "gcj02",
        "drive_count": drive_count,
        "rendered_tracks": len(tracks),
        "total_points": total_pts,
        "bounds": bounds,
        "summary": {
            "total_distance_km": total_distance_km,
            "drive_count": drive_count,
            "total_energy_added_kwh": total_added,
            "total_energy_used_kwh": total_used,
            "charging_efficiency_pct": eff_pct,
            "total_charge_cost": total_cost,
            "charge_count": charge_count,
            "currency_symbol": currency_symbol,
        },
        "tracks": tracks,
    }
    _write_footprint_cache(mem_key, result, cache_dir, slot)
    return dict(result, cached=False)


def get_footprint_places(
    conn: sqlite3.Connection,
    car_id: int = 1,
    limit: int = 20,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Top frequent destinations, visited cities, and district summary based on drives joined with addresses."""
    lim = max(1, min(int(limit), 100))
    latest_id, latest_end = _footprint_cache_sig(conn, car_id=car_id)
    d_cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM drives WHERE car_id = ?", (car_id,)).fetchone()
    d_cnt = int(d_cnt_row["cnt"] or 0) if d_cnt_row else 0
    cache_key = (_get_db_cache_identity(conn), int(car_id), lim, timezone, d_cnt, latest_id, latest_end)

    def _compute() -> dict[str, Any]:
        return _compute_footprint_places(conn, car_id=car_id, lim=lim, timezone=timezone)

    res, _ = _FOOTPRINT_PLACES_CACHE.get_or_compute(cache_key, _compute)
    return res


def _compute_footprint_places(
    conn: sqlite3.Connection,
    *,
    car_id: int,
    lim: int,
    timezone: str,
) -> dict[str, Any]:
    place_rows = conn.execute(
        """
        SELECT
            a.id AS address_id,
            COALESCE(a.name, a.display_name) AS name,
            a.display_name,
            a.city,
            a.county,
            a.state,
            a.latitude,
            a.longitude,
            COUNT(*) AS visit_count,
            COALESCE(SUM(d.distance), 0.0) AS total_distance_km,
            MAX(d.end_date) AS last_visit
        FROM drives d
        INNER JOIN addresses a ON d.end_address_id = a.id
        WHERE d.car_id = ?
        GROUP BY a.id
        ORDER BY visit_count DESC, last_visit DESC
        """,
        (car_id,),
    ).fetchall()

    # Merge duplicate address rows sharing the same normalized short name + administrative district
    merged_places_map: dict[tuple[str, str], dict[str, Any]] = {}
    for r in place_rows:
        addr_short = (shorten_address(r["name"] or r["display_name"]) or str(r["name"] or "")).strip()
        dist_key = _extract_admin_district(r["county"], r["city"], r["state"], r["display_name"])
        norm_name = re.sub(r"[\s·,，]+", "", addr_short).lower()
        merge_key = (norm_name, dist_key)
        vc = int(r["visit_count"] or 0)
        tot_d = float(r["total_distance_km"] or 0.0)
        lv = r["last_visit"]
        if merge_key not in merged_places_map:
            coords = _with_gcj02(r["latitude"], r["longitude"])
            merged_places_map[merge_key] = {
                "address_id": int(r["address_id"]),
                "name": r["name"],
                "address_short": addr_short,
                "display_name": r["display_name"],
                "city": r["city"],
                "county": r["county"],
                "district": dist_key,
                "state": r["state"],
                "visit_count": vc,
                "total_distance_km": tot_d,
                "last_visit": lv,
                "last_visit_local": _to_local_iso(lv, timezone),
                "merged_address_count": 1,
                **coords,
            }
        else:
            cur = merged_places_map[merge_key]
            cur["visit_count"] += vc
            cur["total_distance_km"] += tot_d
            cur["merged_address_count"] += 1
            if lv and (not cur["last_visit"] or str(lv) > str(cur["last_visit"])):
                cur["last_visit"] = lv
                cur["last_visit_local"] = _to_local_iso(lv, timezone)

    top_places = sorted(
        (
            {**p, "total_distance_km": round(float(p["total_distance_km"]), 2)}
            for p in merged_places_map.values()
        ),
        key=lambda x: (-int(x["visit_count"]), str(x["last_visit"] or "")),
    )[:lim]

    city_rows = conn.execute(
        """
        SELECT
            COALESCE(NULLIF(TRIM(a.city), ''), NULLIF(TRIM(a.state), ''), '未知城市') AS city_name,
            MAX(a.state) AS state,
            COUNT(*) AS visit_count,
            MIN(d.start_date) AS first_visit,
            MAX(d.end_date) AS last_visit,
            AVG(a.latitude) AS avg_lat,
            AVG(a.longitude) AS avg_lng
        FROM drives d
        INNER JOIN addresses a ON d.end_address_id = a.id
        WHERE d.car_id = ?
        GROUP BY city_name
        ORDER BY visit_count DESC
        """,
        (car_id,),
    ).fetchall()

    cities: list[dict[str, Any]] = []
    for r in city_rows:
        coords = _with_gcj02(r["avg_lat"], r["avg_lng"])
        cities.append(
            {
                "city": r["city_name"],
                "state": r["state"],
                "visit_count": int(r["visit_count"]),
                "first_visit": r["first_visit"],
                "last_visit": r["last_visit"],
                "first_visit_local": _to_local_iso(r["first_visit"], timezone),
                "last_visit_local": _to_local_iso(r["last_visit"], timezone),
                **coords,
            }
        )

    # Unified district summary: count arrival trips with strict admin-district extraction
    dist_rows = conn.execute(
        """
        SELECT
            a.county,
            a.city,
            a.state,
            a.display_name,
            COUNT(*) AS trip_count,
            COUNT(DISTINCT a.id) AS addr_count
        FROM drives d
        INNER JOIN addresses a ON d.end_address_id = a.id
        WHERE d.car_id = ?
        GROUP BY a.id
        """,
        (car_id,),
    ).fetchall()
    district_trip_counts: dict[str, int] = defaultdict(int)
    district_addr_counts: dict[str, int] = defaultdict(int)
    total_trips = 0
    for ar in dist_rows:
        tc = int(ar["trip_count"] or 0)
        total_trips += tc
        dist_name = _extract_admin_district(ar["county"], ar["city"], ar["state"], ar["display_name"])
        if dist_name:
            district_trip_counts[dist_name] += tc
            district_addr_counts[dist_name] += 1

    districts = [
        {"name": name, "count": cnt, "address_count": district_addr_counts.get(name, 0)}
        for name, cnt in sorted(district_trip_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    return {
        "scope": "all_history",
        "window_label": "全量历史",
        "unit": "趟",
        "total_trips": total_trips,
        "top_places": top_places,
        "top_destinations": top_places[:10],
        "cities": cities,
        "total_cities": len(cities),
        "district_summary": {
            "scope": "all_history",
            "unit": "趟",
            "total_trips": total_trips,
            "total_addresses": len(dist_rows),
            "districts": districts,
        },
    }


# ---------------------------------------------------------------------------
# 8. Parked Drain Analysis
# ---------------------------------------------------------------------------


DRAIN_BREAKDOWN_META: tuple[tuple[str, str, bool], ...] = (
    ("sleep_baseline", "正常休眠底噪", True),
    ("sentry_mode", "哨兵模式", True),
    ("climate_precond", "远程预热/出行准备", True),
    ("cabin_overheat", "座舱过热保护", True),
    ("awake_external", "在线待机", True),
    ("cold_lock", "低温锁电暂扣", False),
)


def _prefetch_positions_by_ids(
    conn: sqlite3.Connection,
    pos_ids: Sequence[int],
    chunk_size: int = 500,
) -> dict[int, dict[str, Any]]:
    """Batch-fetch position snapshots by primary key in chunks to eliminate N+1 queries."""
    unique_ids = sorted({int(pid) for pid in pos_ids if pid is not None})
    if not unique_ids:
        return {}
    select_cols = (
        "id, date, battery_level, usable_battery_level, rated_battery_range_km, "
        "ideal_battery_range_km, outside_temp, inside_temp, is_climate_on, battery_heater_on"
    )
    fallback_cols = (
        "id, date, battery_level, usable_battery_level, rated_battery_range_km, "
        "outside_temp, is_climate_on, battery_heater_on"
    )
    out: dict[int, dict[str, Any]] = {}
    use_fallback = False
    for i in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[i : i + chunk_size]
        ph = ",".join("?" * len(chunk))
        cols = fallback_cols if use_fallback else select_cols
        try:
            rows = conn.execute(f"SELECT {cols} FROM positions WHERE id IN ({ph})", chunk).fetchall()
        except sqlite3.OperationalError:
            use_fallback = True
            rows = conn.execute(f"SELECT {fallback_cols} FROM positions WHERE id IN ({ph})", chunk).fetchall()
        for r in rows:
            d = dict(r)
            pid = int(d.pop("id"))
            out[pid] = d
    return out


def _lookup_pos_snapshot(
    conn: sqlite3.Connection,
    car_id: int,
    position_id: int | None,
    ts: str | None,
    direction: str = "before",
    *,
    bound_min_ts: str | None = None,
    bound_max_ts: str | None = None,
    prefetched: Mapping[int, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Fast indexed lookup of battery/usable/range/temp/climate snapshot with ±120s Streaming-frame backfill.

    When ``position_id`` points to a partial Streaming frame (NULL ``usable_battery_level``,
    ``rated_battery_range_km``, ``outside_temp``, etc.), fills missing fields from the nearest
    complete frame inside ``±120s`` clamped to ``[bound_min_ts, bound_max_ts]`` so it never
    crosses into the opposite side of a parked gap.
    """
    select_cols = (
        "date, battery_level, usable_battery_level, rated_battery_range_km, "
        "ideal_battery_range_km, outside_temp, inside_temp, is_climate_on, battery_heater_on"
    )
    fallback_cols = (
        "date, battery_level, usable_battery_level, rated_battery_range_km, "
        "outside_temp, is_climate_on, battery_heater_on"
    )

    def _query_one(sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        try:
            row = conn.execute(sql.format(cols=select_cols), params).fetchone()
        except sqlite3.OperationalError:
            row = conn.execute(sql.format(cols=fallback_cols), params).fetchone()
        return dict(row) if row is not None else None

    base: dict[str, Any] | None = None
    if position_id is not None:
        if prefetched is not None and int(position_id) in prefetched:
            base = dict(prefetched[int(position_id)])
        else:
            base = _query_one("SELECT {cols} FROM positions WHERE id = ?", (position_id,))

    if base is None and ts:
        if direction == "before":
            base = _query_one(
                "SELECT {cols} FROM positions WHERE car_id = ? AND date <= ? ORDER BY date DESC LIMIT 1",
                (car_id, ts),
            )
        else:
            base = _query_one(
                "SELECT {cols} FROM positions WHERE car_id = ? AND date >= ? ORDER BY date ASC LIMIT 1",
                (car_id, ts),
            )

    if base is None:
        return None

    # Check whether any critical telemetry field is NULL (typical Streaming frame)
    critical_fields = ("battery_level", "usable_battery_level", "rated_battery_range_km", "outside_temp")
    if not any(base.get(f) is None for f in critical_fields):
        return base

    ref_ts = base.get("date") or ts
    ref_dt = _parse_utc(ref_ts) if ref_ts else None
    if ref_dt is None:
        return base

    lo_dt = ref_dt - timedelta(seconds=120)
    hi_dt = ref_dt + timedelta(seconds=120)
    if bound_min_ts:
        b_min = _parse_utc(bound_min_ts)
        if b_min is not None and b_min > lo_dt:
            lo_dt = b_min
    if bound_max_ts:
        b_max = _parse_utc(bound_max_ts)
        if b_max is not None and b_max < hi_dt:
            hi_dt = b_max
    if hi_dt < lo_dt:
        return base

    lo_str = lo_dt.strftime("%Y-%m-%d %H:%M:%S")
    hi_str = hi_dt.strftime("%Y-%m-%d %H:%M:%S.%f")

    try:
        cand_rows = conn.execute(
            f"""
            SELECT {select_cols}
            FROM positions
            WHERE car_id = ? AND date >= ? AND date <= ?
              AND (
                usable_battery_level IS NOT NULL
                OR rated_battery_range_km IS NOT NULL
                OR ideal_battery_range_km IS NOT NULL
                OR outside_temp IS NOT NULL
                OR inside_temp IS NOT NULL
              )
            ORDER BY date ASC
            """,
            (car_id, lo_str, hi_str),
        ).fetchall()
    except sqlite3.OperationalError:
        cand_rows = conn.execute(
            f"""
            SELECT {fallback_cols}
            FROM positions
            WHERE car_id = ? AND date >= ? AND date <= ?
              AND (
                usable_battery_level IS NOT NULL
                OR rated_battery_range_km IS NOT NULL
                OR outside_temp IS NOT NULL
              )
            ORDER BY date ASC
            """,
            (car_id, lo_str, hi_str),
        ).fetchall()

    if not cand_rows:
        return base

    def _cand_sort_key(row_d: dict[str, Any]) -> tuple[int, float]:
        is_complete = (
            row_d.get("usable_battery_level") is not None
            and row_d.get("rated_battery_range_km") is not None
        )
        c_dt = _parse_utc(row_d.get("date"))
        dist_s = abs((c_dt - ref_dt).total_seconds()) if c_dt is not None else 1e9
        return (0 if is_complete else 1, dist_s)

    candidates = sorted((dict(r) for r in cand_rows), key=_cand_sort_key)
    fill_fields = [
        f
        for f in (
            "battery_level",
            "usable_battery_level",
            "rated_battery_range_km",
            "ideal_battery_range_km",
            "outside_temp",
            "inside_temp",
            "is_climate_on",
            "battery_heater_on",
        )
        if f in base and base.get(f) is None
    ]
    for cand in candidates:
        remaining: list[str] = []
        for f in fill_fields:
            if cand.get(f) is not None:
                base[f] = cand[f]
            else:
                remaining.append(f)
        fill_fields = remaining
        if not fill_fields:
            break

    return base


def _parse_block_reasons(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
            if isinstance(val, list):
                return [str(x) for x in val if x]
        except Exception:
            pass
    return []


def _parked_drain_version_sig(conn: sqlite3.Connection, car_id: int) -> tuple[Any, ...]:
    d_row = conn.execute(
        "SELECT COUNT(*) AS c, MAX(id) AS m, MAX(end_date) AS e FROM drives WHERE car_id = ?",
        (car_id,),
    ).fetchone()
    c_row = conn.execute(
        "SELECT COUNT(*) AS c, MAX(id) AS m, MAX(end_date) AS e FROM charging_processes WHERE car_id = ?",
        (car_id,),
    ).fetchone()
    s_row = conn.execute(
        "SELECT COUNT(*) AS c, MAX(id) AS m, MAX(end_date) AS e FROM states WHERE car_id = ?",
        (car_id,),
    ).fetchone()
    try:
        w_row = conn.execute(
            "SELECT COUNT(*) AS c, MAX(id) AS m FROM wake_audit_events WHERE car_id = ?",
            (car_id,),
        ).fetchone()
        w_sig: tuple[Any, ...] = (int(w_row["c"] or 0), int(w_row["m"] or 0)) if w_row else (0, 0)
    except sqlite3.OperationalError:
        w_sig = (0, 0)
    return (
        (int(d_row["c"] or 0), int(d_row["m"] or 0), str(d_row["e"] or "")) if d_row else (0, 0, ""),
        (int(c_row["c"] or 0), int(c_row["m"] or 0), str(c_row["e"] or "")) if c_row else (0, 0, ""),
        (int(s_row["c"] or 0), int(s_row["m"] or 0), str(s_row["e"] or "")) if s_row else (0, 0, ""),
        w_sig,
    )


def get_parked_drain(
    conn: sqlite3.Connection,
    car_id: int = 1,
    limit: int = 0,
    days: int = 30,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Identify parked drain events with time-window filtering, idle/preheat accounting split, and 6-cause breakdown.

    - ``days``: 30, 90, 365, or 0 (all history). Window is anchored to the latest recorded activity timestamp.
    - When a parked gap includes climate/battery preheating, it is split into independent ``idle`` and ``preheat``
      accounting rows so the 6 breakdown cards and stacked bar are always 100% reconciled with the detail table.
    - ``limit``: 0 returns all rows in the time window; >0 truncates returned ``events`` only (summary/breakdown
      always reflect the full time window).
    """
    win_days = int(days) if days is not None else 30
    if win_days not in {0, 30, 90, 365}:
        win_days = max(0, min(win_days, 3650))
    lim = max(0, min(int(limit), 5000)) if limit is not None else 0

    efficiency = _get_car_efficiency(conn, car_id)
    summary_cap_kwh = _get_usable_capacity_kwh(conn, car_id, efficiency)
    ver_sig = _parked_drain_version_sig(conn, car_id)
    cache_key = (
        _get_db_cache_identity(conn),
        int(car_id),
        win_days,
        str(timezone),
        ver_sig,
        round(efficiency, 5),
        round(summary_cap_kwh, 3),
    )

    full_res, _ = _PARKED_DRAIN_CACHE.get_or_compute(
        cache_key,
        lambda: _compute_parked_drain_full(
            conn,
            car_id=car_id,
            win_days=win_days,
            timezone=timezone,
            efficiency=efficiency,
            summary_cap_kwh=summary_cap_kwh,
        ),
    )
    all_events = full_res["events"]
    if lim > 0 and lim < len(all_events):
        return {
            **full_res,
            "events": all_events[:lim],
            "has_more": True,
        }
    return {
        **full_res,
        "events": list(all_events),
        "has_more": False,
    }


def _compute_parked_drain_full(
    conn: sqlite3.Connection,
    *,
    car_id: int,
    win_days: int,
    timezone: str,
    efficiency: float,
    summary_cap_kwh: float,
) -> dict[str, Any]:
    lim = 0

    drives = conn.execute(
        """
        SELECT d.id, d.start_date, d.end_date, d.start_position_id, d.end_position_id,
               d.start_rated_range_km, d.end_rated_range_km, d.outside_temp_avg, d.distance,
               eg.name AS end_gf_name,
               COALESCE(ea.name, ea.display_name) AS end_addr_name
        FROM drives d
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        WHERE d.car_id = ? AND d.start_date IS NOT NULL AND d.end_date IS NOT NULL
        ORDER BY d.start_date ASC
        """,
        (car_id,),
    ).fetchall()

    charges = conn.execute(
        """
        SELECT cp.id, cp.start_date, cp.end_date, cp.position_id,
               cp.start_battery_level, cp.end_battery_level,
               cp.start_rated_range_km, cp.end_rated_range_km, cp.outside_temp_avg,
               g.name AS gf_name,
               COALESCE(a.name, a.display_name) AS addr_name
        FROM charging_processes cp
        LEFT JOIN geofences g ON cp.geofence_id = g.id
        LEFT JOIN addresses a ON cp.address_id = a.id
        WHERE cp.car_id = ? AND cp.start_date IS NOT NULL AND cp.end_date IS NOT NULL
        ORDER BY cp.start_date ASC
        """,
        (car_id,),
    ).fetchall()

    # Build unified chronological activity timeline (defer shorten_address until matched)
    activities: list[dict[str, Any]] = []
    for d in drives:
        end_gf = str(d["end_gf_name"] or "").strip() or None
        end_addr_raw = str(d["end_addr_name"] or "").strip() or None
        activities.append(
            {
                "type": "drive",
                "id": int(d["id"]),
                "start_date": d["start_date"],
                "end_date": d["end_date"],
                "start_pos_id": d["start_position_id"],
                "end_pos_id": d["end_position_id"],
                "start_soc": None,
                "end_soc": None,
                "start_range": d["start_rated_range_km"],
                "end_range": d["end_rated_range_km"],
                "outside_temp": d["outside_temp_avg"],
                "distance_km": round(float(d["distance"]), 1) if d["distance"] is not None else 0.0,
                "end_geofence_name": end_gf,
                "end_address_raw": end_addr_raw,
                "end_address": end_gf,
                "end_address_full": end_gf or end_addr_raw,
            }
        )
    for c in charges:
        c_gf = str(c["gf_name"] or "").strip() or None
        c_addr_raw = str(c["addr_name"] or "").strip() or None
        activities.append(
            {
                "type": "charge",
                "id": int(c["id"]),
                "start_date": c["start_date"],
                "end_date": c["end_date"],
                "start_pos_id": c["position_id"],
                "end_pos_id": c["position_id"],
                "start_soc": c["start_battery_level"],
                "end_soc": c["end_battery_level"],
                "start_range": c["start_rated_range_km"],
                "end_range": c["end_rated_range_km"],
                "outside_temp": c["outside_temp_avg"],
                "distance_km": 0.0,
                "end_geofence_name": c_gf,
                "end_address_raw": c_addr_raw,
                "end_address": c_gf,
                "end_address_full": c_gf or c_addr_raw,
            }
        )

    activities.sort(key=lambda x: x["start_date"])
    _short_addr_cache: dict[str, str | None] = {}

    def _resolve_short_addr(act: dict[str, Any]) -> str | None:
        if act.get("end_address"):
            return act["end_address"]
        raw = act.get("end_address_raw")
        if not raw:
            return None
        if raw not in _short_addr_cache:
            _short_addr_cache[raw] = shorten_address(raw)
        act["end_address"] = _short_addr_cache[raw]
        return act["end_address"]

    # Preload states for fast in-memory interval classification
    state_rows = conn.execute(
        """
        SELECT state, start_date, end_date
        FROM states
        WHERE car_id = ? AND start_date IS NOT NULL
        ORDER BY start_date ASC
        """,
        (car_id,),
    ).fetchall()
    parsed_states: list[tuple[datetime, datetime | None, str]] = []
    for sr in state_rows:
        s_dt = _parse_utc(sr["start_date"])
        e_dt = _parse_utc(sr["end_date"])
        if s_dt is not None:
            parsed_states.append((s_dt, e_dt, str(sr["state"] or "unknown")))
    state_starts: list[datetime] = [s for s, _, _ in parsed_states]

    def _iter_overlapping_states(t_s: datetime, t_e: datetime):
        if not parsed_states:
            return
        idx = bisect.bisect_left(state_starts, t_s)
        while idx > 0:
            prev_end = parsed_states[idx - 1][1]
            if prev_end is None or prev_end > t_s:
                idx -= 1
            else:
                break
        n_st = len(parsed_states)
        while idx < n_st:
            s_dt, e_dt, st_name = parsed_states[idx]
            if s_dt >= t_e:
                break
            if e_dt is None or e_dt > t_s:
                yield s_dt, e_dt, st_name
            idx += 1

    # Preload OTA windows so OTA start/reboot wakes are never falsely flagged as external wakes
    ota_windows_pd = _load_ota_windows(conn, car_id)

    # Preload wake_audit_events (gracefully handle older DBs without the table)
    parsed_wake_events: list[tuple[datetime, datetime | None, str, list[str], bool]] = []
    try:
        wake_rows = conn.execute(
            """
            SELECT event_type, start_time, end_time, block_reasons, is_suspected_external, summary
            FROM wake_audit_events
            WHERE car_id = ?
            ORDER BY start_time ASC
            """,
            (car_id,),
        ).fetchall()
        for wr in wake_rows:
            ws = _parse_utc(wr["start_time"])
            we = _parse_utc(wr["end_time"])
            if ws is not None:
                is_ext_flag = bool(wr["is_suspected_external"])
                ev_type_norm = str(wr["event_type"] or "")
                eff_we = we if (we is not None and we >= ws) else (ws + timedelta(minutes=1))
                if _match_ota_window(ws, eff_we, wr["summary"], ota_windows_pd):
                    is_ext_flag = False
                    if ev_type_norm == "external_wake":
                        ev_type_norm = "ota_update"
                elif _is_preheat_prep_wake(wr["block_reasons"], wr["summary"]):
                    is_ext_flag = False
                    if ev_type_norm == "external_wake":
                        ev_type_norm = "preheat_prep"
                parsed_wake_events.append(
                    (
                        ws,
                        we,
                        ev_type_norm,
                        _parse_block_reasons(wr["block_reasons"]),
                        is_ext_flag,
                    )
                )
    except sqlite3.OperationalError:
        pass
    wake_starts: list[datetime] = [w[0] for w in parsed_wake_events]

    def _iter_overlapping_wakes(t_s: datetime, t_e: datetime):
        if not parsed_wake_events:
            return
        idx = bisect.bisect_left(wake_starts, t_s)
        while idx > 0:
            prev_we = parsed_wake_events[idx - 1][1]
            if prev_we is None or prev_we >= t_s:
                idx -= 1
            else:
                break
        n_wk = len(parsed_wake_events)
        while idx < n_wk:
            ws, we, ev_type, reasons, is_ext = parsed_wake_events[idx]
            if ws > t_e:
                break
            eff_we = we if we is not None else ws
            if eff_we >= t_s:
                yield ws, we, ev_type, reasons, is_ext
            idx += 1

    # Determine window cutoff anchored to latest activity
    anchor_dt: datetime | None = None
    for act in activities:
        end_d = _parse_utc(act["end_date"]) or _parse_utc(act["start_date"])
        if end_d is not None and (anchor_dt is None or end_d > anchor_dt):
            anchor_dt = end_d
    cutoff_dt: datetime | None = (
        anchor_dt - timedelta(days=win_days) if (win_days > 0 and anchor_dt is not None) else None
    )

    def _compute_state_ratios(t_s: datetime, t_e: datetime) -> tuple[int, int, int, int, float]:
        state_secs: dict[str, float] = defaultdict(float)
        for s_dt, e_dt, st_name in _iter_overlapping_states(t_s, t_e):
            eff_end = e_dt if e_dt is not None else t_e
            ov_s = max(t_s, s_dt)
            ov_e = min(t_e, eff_end)
            if ov_e > ov_s:
                state_secs[st_name] += (ov_e - ov_s).total_seconds()
        total_st_sec = sum(state_secs.values())
        if total_st_sec <= 0:
            return 0, 0, 0, 0, 0.0
        off_sec = state_secs.get("offline", 0.0)
        asl_sec = state_secs.get("asleep", 0.0)
        onl_ratio = max(0.0, total_st_sec - off_sec - asl_sec) / total_st_sec
        off_int = int(round((off_sec / total_st_sec) * 100.0))
        asl_int = int(round((asl_sec / total_st_sec) * 100.0))
        onl_int = 100 - off_int - asl_int
        if onl_int < 0:
            if off_int >= asl_int:
                off_int += onl_int
            else:
                asl_int += onl_int
            onl_int = 0
        return off_int, asl_int, onl_int, off_int + asl_int, onl_ratio

    def _correlate_wakes(t_s: datetime, t_e: datetime) -> tuple[set[str], int]:
        reasons_set: set[str] = set()
        ext_wakes = 0
        for ws, we, ev_type, reasons, is_ext in _iter_overlapping_wakes(t_s, t_e):
            if ev_type == "preheat_prep":
                for r_name in reasons:
                    reasons_set.add(r_name)
                continue
            if ev_type == "external_wake" or is_ext:
                ext_wakes += 1
            for r_name in reasons:
                reasons_set.add(r_name)
        return reasons_set, ext_wakes

    def _count_prefix_wakes(t_s: datetime, t_e: datetime) -> int:
        cnt = 0
        for ws, we, ev_type, _, is_ext in _iter_overlapping_wakes(t_s, t_e):
            if ev_type == "external_wake" or is_ext:
                cnt += 1
        return cnt

    def _calc_cold_lock(d_pct: int | None, u_pct: int | None) -> tuple[bool, int]:
        locked = (
            u_pct is not None and u_pct >= 1 and d_pct is not None and d_pct <= 0
        ) or (
            u_pct is not None and d_pct is not None and d_pct <= 1 and (u_pct - d_pct) >= 2
        )
        lock_pct = max(0, u_pct - max(0, d_pct or 0)) if (locked and u_pct is not None) else 0
        return locked, lock_pct

    def _query_sentry_status(seg_s: str, seg_e: str) -> tuple[bool, bool]:
        """Return (has_any_non_null_sentry, any_sentry_on) within [seg_s, seg_e]."""
        if not has_sentry_col:
            return False, False
        try:
            row = conn.execute(
                """
                SELECT
                    COUNT(sentry_mode) AS non_null_cnt,
                    MAX(COALESCE(sentry_mode, 0)) AS any_on
                FROM positions
                WHERE car_id = ? AND date >= ? AND date <= ?
                """,
                (car_id, seg_s, seg_e),
            ).fetchone()
        except sqlite3.OperationalError:
            return False, False
        if row is None:
            return False, False
        return int(row["non_null_cnt"] or 0) > 0, bool(row["any_on"])

    def _classify_non_climate_cause(
        *,
        seg_s: str,
        seg_e: str,
        seg_dur_h: float,
        s_soc: int | None,
        e_soc: int | None,
        s_range: float | None,
        e_range: float | None,
        onl_ratio: float,
        reasons: set[str],
        ext_wakes: int,
    ) -> tuple[str, bool]:
        """Classify a non-climate real-loss segment with layered sentry detection.

        Returns (cause_key, sentry_inferred).
        """
        has_real_sentry, any_sentry_on = _query_sentry_status(seg_s, seg_e)
        if "sentry_mode" in reasons or any_sentry_on:
            return "sentry_mode", False
        if "cabin_overheat_protection" in reasons:
            return "cabin_overheat", False

        # Estimate watts & %/h for historical sentry inference when sentry_mode is completely NULL
        d_pct = (int(s_soc) - int(e_soc)) if (s_soc is not None and e_soc is not None) else None
        d_km = (float(s_range) - float(e_range)) if (s_range is not None and e_range is not None) else None
        pct_per_h = (d_pct / seg_dur_h) if (d_pct is not None and seg_dur_h > 0) else 0.0
        est_cap = _get_usable_capacity_kwh(conn, car_id, efficiency, rated_range_km=s_range, battery_level=s_soc)
        est_kwh = (d_km * efficiency) if (d_km is not None and d_km > 0) else ((d_pct / 100.0 * est_cap) if (d_pct is not None and d_pct > 0) else 0.0)
        est_watts = (est_kwh * 1000.0 / seg_dur_h) if (est_kwh > 0 and seg_dur_h > 0) else 0.0

        if (
            not has_real_sentry
            and ext_wakes == 0
            and onl_ratio >= 0.60
            and seg_dur_h >= 1.0
            and ((170.0 <= est_watts <= 380.0) or pct_per_h >= 0.20)
        ):
            return "sentry_mode", True

        # Unified sleep-first threshold for awake_external:
        # 1) Never misclassify high-sleep (>= 90%) low-power (< 80W or <= 0.15%/h) parks as online standby even with a wake event.
        # 2) Only flag awake_external when online is the majority (sleep < 50%), or an external wake accompanies moderate sleep (< 85%) with >= 80W draw.
        combined_sleep_ratio = max(0.0, 1.0 - onl_ratio)
        if combined_sleep_ratio >= 0.90 and (est_watts < 80.0 or pct_per_h <= 0.15):
            return "sleep_baseline", False
        if combined_sleep_ratio < 0.50 or (ext_wakes > 0 and combined_sleep_ratio < 0.85 and est_watts >= 80.0):
            return "awake_external", False
        return "sleep_baseline", False

    def _make_event_row(
        *,
        seg_start_str: str,
        seg_end_str: str,
        seg_t1: datetime,
        seg_t2: datetime,
        s_soc: int | None,
        e_soc: int | None,
        s_usable: int | None,
        e_usable: int | None,
        s_range: float | None,
        e_range: float | None,
        avg_temp: float | None,
        breakdown_cause: str,
        is_real_loss: bool,
        cold_lock_pct: int,
        category: str,
        off_int: int,
        asl_int: int,
        onl_int: int,
        sleep_int: int,
        ext_wakes: int,
        block_reasons: set[str],
        segment_type: str,
        parent_start_local: str | None = None,
        parent_end_local: str | None = None,
        sentry_inferred: bool = False,
        filtered_idle_hours: float | None = None,
        filtered_idle_type: str | None = None,
        filtered_online_hours: float | None = None,
        filtered_deep_sleep_hours: float | None = None,
        filtered_asleep_hours: float | None = None,
        filtered_sleep_hours: float | None = None,
        filtered_neutral_wake_count: int = 0,
        parent_t1: datetime | None = None,
        parent_t2: datetime | None = None,
        parent_start_soc: int | None = None,
        parent_start_usable: int | None = None,
        parent_start_range: float | None = None,
        is_split_child_override: bool | None = None,
    ) -> dict[str, Any]:
        dur_sec = max(0.0, (seg_t2 - seg_t1).total_seconds())
        dur_h = dur_sec / 3600.0
        raw_d_pct = (int(s_soc) - int(e_soc)) if (s_soc is not None and e_soc is not None) else None
        if raw_d_pct is not None:
            d_pct: int | None = max(0, raw_d_pct)
            soc_rebound_pct = max(0, -raw_d_pct)
        else:
            d_pct = None
            soc_rebound_pct = 0
        u_pct = (int(s_usable) - int(e_usable)) if (s_usable is not None and e_usable is not None) else None
        d_km = round(float(s_range) - float(e_range), 2) if (s_range is not None and e_range is not None) else None

        # Unified kWh conversion aligned 100% with the 6 breakdown cards (integer SOC% / cold lock %)
        if breakdown_cause == "cold_lock":
            approx_kwh = round((max(0, int(cold_lock_pct)) / 100.0) * summary_cap_kwh, 2)
        else:
            approx_kwh = round((max(0, int(d_pct or 0)) / 100.0) * summary_cap_kwh, 2)

        # Reference-only kWh from rated range drop (never summed into reconciliation cards/footer)
        range_approx_kwh = round(d_km * efficiency, 2) if (d_km is not None and d_km > 0) else None

        cap_kwh = _get_usable_capacity_kwh(
            conn,
            car_id,
            efficiency,
            rated_range_km=s_range,
            battery_level=s_soc,
        )
        energy_lost_kwh: float | None = None
        if d_km is not None and d_km > 0:
            energy_lost_kwh = d_km * efficiency
        elif d_pct is not None and d_pct > 0:
            energy_lost_kwh = (d_pct / 100.0) * cap_kwh
        raw_avg_watts = (
            round((energy_lost_kwh * 1000.0) / dur_h, 1)
            if (energy_lost_kwh is not None and energy_lost_kwh > 0 and dur_h > 0)
            else 0.0
        )

        # Guard against fake power on pure cold_lock (non-real loss) and short/cold BMS recalc spikes
        is_short_recalc = bool(dur_sec < 300.0 or raw_avg_watts > 12000.0)
        if breakdown_cause == "cold_lock":
            avg_watts_out: float | None = None
            drain_pct_per_hour_out: float | None = 0.0 if dur_h > 0 else None
            drain_km_per_hour_out: float | None = None
        elif is_short_recalc:
            avg_watts_out = None
            drain_pct_per_hour_out = None
            drain_km_per_hour_out = None
        else:
            avg_watts_out = raw_avg_watts
            drain_pct_per_hour_out = round(d_pct / dur_h, 3) if (d_pct is not None and dur_h > 0) else None
            drain_km_per_hour_out = round(d_km / dur_h, 3) if (d_km is not None and dur_h > 0) else None

        s_local = _to_local_iso(seg_start_str, timezone)
        e_local = _to_local_iso(seg_end_str, timezone)
        is_split_child = (
            bool(is_split_child_override)
            if is_split_child_override is not None
            else (segment_type in {"idle", "preheat"})
        )
        has_filtered_idle = bool(filtered_idle_hours and filtered_idle_hours > 0)
        return {
            "start_date": seg_start_str,
            "end_date": seg_end_str,
            "orig_start_date": _fmt_utc_iso(parent_t1 or seg_t1),
            "start_date_local": s_local,
            "end_date_local": e_local,
            "duration_hours": round(dur_h, 2),
            "duration_min": max(1, int(round(dur_h * 60.0))),
            "start_battery_level": s_soc,
            "end_battery_level": e_soc,
            "start_usable_battery_level": s_usable,
            "end_usable_battery_level": e_usable,
            "drain_pct": d_pct,
            "soc_rebound_pct": soc_rebound_pct,
            "approx_kwh": approx_kwh,
            "range_approx_kwh": range_approx_kwh,
            "usable_drain_pct": u_pct,
            "cold_lock_pct": cold_lock_pct,
            "drain_km": d_km,
            "drain_pct_per_hour": drain_pct_per_hour_out,
            "drain_km_per_hour": drain_km_per_hour_out,
            "avg_outside_temp": avg_temp,
            "offline_ratio_pct": off_int,
            "asleep_ratio_pct": asl_int,
            "sleep_ratio_pct": sleep_int,
            "online_ratio_pct": onl_int,
            "avg_drain_watts": avg_watts_out,
            "is_short_recalc": is_short_recalc,
            "category": category,
            "breakdown_cause": breakdown_cause,
            "breakdown_label": breakdown_acc[breakdown_cause]["label"],
            "is_real_loss": is_real_loss,
            "suspected_external_wakes": ext_wakes,
            "block_reasons": sorted(block_reasons),
            "segment_type": segment_type,
            "is_split_child": is_split_child,
            "parent_start_local": parent_start_local or s_local,
            "parent_end_local": parent_end_local or e_local,
            "filtered_idle_hours": round(float(filtered_idle_hours), 2) if has_filtered_idle else None,
            "filtered_idle_type": filtered_idle_type if has_filtered_idle else None,
            "filtered_online_hours": round(float(filtered_online_hours), 2) if (has_filtered_idle and filtered_online_hours is not None) else None,
            "filtered_deep_sleep_hours": round(float(filtered_deep_sleep_hours), 2) if (has_filtered_idle and filtered_deep_sleep_hours is not None) else None,
            "filtered_asleep_hours": round(float(filtered_asleep_hours), 2) if (has_filtered_idle and filtered_asleep_hours is not None) else None,
            "filtered_sleep_hours": round(float(filtered_sleep_hours), 2) if (has_filtered_idle and filtered_sleep_hours is not None) else None,
            "filtered_neutral_wake_count": int(filtered_neutral_wake_count) if has_filtered_idle else 0,
            "sentry_inferred": bool(sentry_inferred),
            **_build_sub_segments_and_badges(
                parent_t1=parent_t1 or seg_t1,
                parent_t2=parent_t2 or seg_t2,
                seg_t1=seg_t1,
                seg_t2=seg_t2,
                parent_s_soc=parent_start_soc if parent_start_soc is not None else s_soc,
                parent_s_usable=parent_start_usable if parent_start_usable is not None else s_usable,
                parent_s_range=parent_start_range if parent_start_range is not None else s_range,
                seg_s_soc=s_soc,
                seg_e_soc=e_soc,
                seg_s_usable=s_usable,
                seg_e_usable=e_usable,
                seg_s_range=s_range,
                seg_e_range=e_range,
                breakdown_cause=breakdown_cause,
                filtered_idle_hours=filtered_idle_hours if has_filtered_idle else None,
                filtered_wake_cnt=int(filtered_neutral_wake_count) if has_filtered_idle else 0,
                sentry_inferred=bool(sentry_inferred),
            ),
        }

    def _build_sub_segments_and_badges(
        *,
        parent_t1: datetime,
        parent_t2: datetime,
        seg_t1: datetime,
        seg_t2: datetime,
        parent_s_soc: int | None,
        parent_s_usable: int | None,
        parent_s_range: float | None,
        seg_s_soc: int | None,
        seg_e_soc: int | None,
        seg_s_usable: int | None,
        seg_e_usable: int | None,
        seg_s_range: float | None,
        seg_e_range: float | None,
        breakdown_cause: str,
        filtered_idle_hours: float | None,
        filtered_wake_cnt: int,
        sentry_inferred: bool,
    ) -> dict[str, Any]:
        """Build pure in-memory sub_segments and compact composition_badges for one parked drain row."""
        color_map = {
            "offline": ("离线/深睡", "#64748B"),
            "asleep": ("休眠中", "#94A3B8"),
            "sentry_mode": ("哨兵模式", "#8B5CF6"),
            "online": ("在线待机", "#F59E0B"),
            "preheat_prep": ("远程预热/出行准备", "#0EA5E9"),
            "app_or_external_wake": ("App/偶发唤醒", "#84CC16"),
        }
        has_prefix = bool(filtered_idle_hours and filtered_idle_hours > 0 and (seg_t1 - parent_t1).total_seconds() > 2.0)

        raw_slices: list[tuple[datetime, datetime, str, bool]] = []
        for s_dt, e_dt, st_name in _iter_overlapping_states(parent_t1, parent_t2):
            eff_e = e_dt if e_dt is not None else parent_t2
            ov_s = max(parent_t1, s_dt)
            ov_e = min(parent_t2, eff_e)
            if ov_e <= ov_s:
                continue
            st_l = str(st_name or "online").lower()
            norm_st = "offline" if st_l == "offline" else ("asleep" if st_l == "asleep" else "online")
            if has_prefix and ov_s < seg_t1 < ov_e:
                pairs = [(ov_s, seg_t1, True), (seg_t1, ov_e, False)]
            else:
                is_f = bool(has_prefix and ov_e <= seg_t1 + timedelta(seconds=2))
                pairs = [(ov_s, ov_e, is_f)]
            for ps, pe, is_f in pairs:
                if (pe - ps).total_seconds() <= 0.5:
                    continue
                if (
                    raw_slices
                    and raw_slices[-1][2] == norm_st
                    and raw_slices[-1][3] == is_f
                    and abs((ps - raw_slices[-1][1]).total_seconds()) <= 1.0
                ):
                    raw_slices[-1] = (raw_slices[-1][0], pe, norm_st, is_f)
                    continue
                raw_slices.append((ps, pe, norm_st, is_f))

        sub_segments: list[dict[str, Any]] = []
        prefix_jitter_used = False
        main_delta_used = False
        prefix_wake_total = 0
        main_wake_total = 0
        main_slices = [sl for sl in raw_slices if not sl[3]]
        last_main_start = main_slices[-1][0] if main_slices else None

        prefix_r_delta = (
            round(float(seg_s_range) - float(parent_s_range), 2)
            if (has_prefix and parent_s_range is not None and seg_s_range is not None)
            else 0.0
        )
        main_b_delta = (
            int(seg_e_soc) - int(seg_s_soc)
            if (seg_s_soc is not None and seg_e_soc is not None)
            else None
        )
        main_r_delta = (
            round(float(seg_e_range) - float(seg_s_range), 2)
            if (seg_s_range is not None and seg_e_range is not None)
            else None
        )

        for ps, pe, norm_st, is_filt in raw_slices:
            dur_min = round((pe - ps).total_seconds() / 60.0, 1)
            slice_wakes = 0
            for ws, we, ev_type, _, is_ext in _iter_overlapping_wakes(ps, pe):
                eff_we = we if we is not None else ws
                # Half-open [ps, pe) attribution so a wake starting exactly at a state transition is counted once
                if ws < ps:
                    if eff_we <= ps:
                        continue
                if ws >= pe:
                    break
                if ev_type == "external_wake" or is_ext:
                    slice_wakes += 1
            if is_filt:
                prefix_wake_total += slice_wakes
            else:
                main_wake_total += slice_wakes

            if is_filt:
                if norm_st == "online" and slice_wakes > 0:
                    cat = "app_or_external_wake"
                    lbl, col = color_map[cat]
                    det = f"偶发唤醒 {slice_wakes} 次（0 掉电，已过滤）"
                elif norm_st == "online":
                    cat = "online"
                    lbl, col = "在线待机 · 零掉电", color_map["online"][1]
                    det = "前置零掉电待机（已过滤）"
                else:
                    cat = norm_st
                    lbl, col = color_map[cat]
                    det = "前置零掉电静置（已过滤）"
                    if slice_wakes > 0:
                        det = f"偶发唤醒 {slice_wakes} 次（0 掉电，已过滤）"
                r_d = 0.0
                if not prefix_jitter_used and abs(prefix_r_delta) >= 0.05:
                    r_d = prefix_r_delta
                    prefix_jitter_used = True
                sub_segments.append(
                    {
                        "start_local": _to_local_iso(_fmt_utc_iso(ps), timezone),
                        "end_local": _to_local_iso(_fmt_utc_iso(pe), timezone),
                        "duration_min": dur_min,
                        "category": cat,
                        "label": lbl,
                        "color": col,
                        "start_battery_level": parent_s_soc,
                        "end_battery_level": parent_s_soc,
                        "battery_delta": 0,
                        "start_usable_battery_level": parent_s_usable,
                        "end_usable_battery_level": parent_s_usable,
                        "range_delta": r_d,
                        "is_filtered": True,
                        "is_drain_source": False,
                        "detail": det,
                    }
                )
            else:
                if norm_st == "online" and breakdown_cause == "climate_precond":
                    cat = "preheat_prep"
                    lbl, col = color_map[cat]
                elif norm_st == "online" and breakdown_cause == "sentry_mode":
                    cat = "sentry_mode"
                    lbl, col = color_map[cat]
                else:
                    cat = norm_st
                    lbl, col = color_map.get(cat, color_map["online"])
                is_drain_src = False
                b_d: int | None = None
                r_d_m: float | None = None
                s_b, e_b = seg_s_soc, seg_s_soc
                s_u, e_u = seg_s_usable, seg_s_usable
                if (
                    len(main_slices) == 1
                    or (not main_delta_used and cat in {"preheat_prep", "sentry_mode"})
                    or (not main_delta_used and last_main_start is not None and ps == last_main_start)
                ):
                    is_drain_src = True
                    main_delta_used = True
                    s_b, e_b = seg_s_soc, seg_e_soc
                    s_u, e_u = seg_s_usable, seg_e_usable
                    b_d = main_b_delta
                    r_d_m = main_r_delta
                if norm_st == "online" and cat == "online":
                    if is_drain_src:
                        lbl = "在线待机 · 主耗电"
                    elif slice_wakes > 0:
                        cat = "app_or_external_wake"
                        lbl, col = color_map[cat]
                    else:
                        lbl = "在线待机 · 零掉电"
                det = ""
                if cat == "preheat_prep":
                    det = "发车前空调/电池预热耗电"
                elif cat == "sentry_mode":
                    det = "哨兵监控耗电（历史功率推算）" if sentry_inferred else "哨兵监控耗电"
                elif breakdown_cause == "cold_lock" and is_drain_src:
                    det = "低温锁电暂扣（非真实消耗）"
                elif is_drain_src:
                    det = "本段主要耗电区间"
                elif slice_wakes > 0:
                    det = f"偶发唤醒 {slice_wakes} 次"
                sub_segments.append(
                    {
                        "start_local": _to_local_iso(_fmt_utc_iso(ps), timezone),
                        "end_local": _to_local_iso(_fmt_utc_iso(pe), timezone),
                        "duration_min": dur_min,
                        "category": cat,
                        "label": lbl,
                        "color": col,
                        "start_battery_level": s_b,
                        "end_battery_level": e_b,
                        "battery_delta": b_d,
                        "start_usable_battery_level": s_u,
                        "end_usable_battery_level": e_u,
                        "range_delta": r_d_m,
                        "is_filtered": False,
                        "is_drain_source": is_drain_src,
                        "detail": det,
                    }
                )

        composition_badges: list[dict[str, str]] = []
        eff_wake_cnt = max(filtered_wake_cnt, prefix_wake_total)
        if has_prefix and filtered_idle_hours is not None and filtered_idle_hours > 0:
            composition_badges.append(
                {
                    "key": "filtered_idle",
                    "label": f"含静置 {round(float(filtered_idle_hours), 1)}h",
                    "color": "#64748B",
                }
            )
        if eff_wake_cnt > 0:
            composition_badges.append(
                {
                    "key": "neutral_wake",
                    "label": f"含偶发唤醒 {eff_wake_cnt}次",
                    "color": "#84CC16",
                }
            )
        elif main_wake_total > 0 and breakdown_cause == "sleep_baseline":
            composition_badges.append(
                {
                    "key": "neutral_wake",
                    "label": f"含偶发唤醒 {main_wake_total}次",
                    "color": "#84CC16",
                }
            )
        return {
            "sub_segments": sub_segments,
            "composition_badges": composition_badges,
        }

    def _strip_leading_zero_loss_sleep(
        t_start: datetime,
        t_end: datetime,
        s_soc: int | None,
        s_usable: int | None,
        s_range: float | None,
    ) -> dict[str, Any] | None:
        """For non-climate high-online drains (e.g. sentry), strip a leading zero-loss sleep prefix.

        Returns a dict containing wake boundary, telemetry snapshot, and online/deep_sleep/asleep
        duration breakdown, or None when no qualifying zero-loss prefix exists.
        """
        ov: list[tuple[datetime, datetime, str]] = []
        for ss, se, st in _iter_overlapping_states(t_start, t_end):
            ee = se if se is not None else t_end
            ov_s = max(t_start, ss)
            ov_e = min(t_end, ee)
            if ov_e > ov_s:
                ov.append((ov_s, ov_e, str(st or "").lower()))
        if len(ov) < 2:
            return None
        # Find the last transition from sleep (offline/asleep) to online/non-sleep
        last_wake_idx = -1
        for i in range(1, len(ov)):
            prev_st = ov[i - 1][2]
            cur_st = ov[i][2]
            if prev_st in {"offline", "asleep"} and cur_st not in {"offline", "asleep"}:
                last_wake_idx = i
        if last_wake_idx <= 0:
            return None
        wake_dt = ov[last_wake_idx][0]
        # Trailing online stretch must be meaningful (>= 30 min) and never drop into sleep again
        if (t_end - wake_dt).total_seconds() < 1800.0:
            return None
        if any(st in {"offline", "asleep"} for _, _, st in ov[last_wake_idx:]):
            return None
        # Preceding prefix must contain meaningful sleep (>= 15 min)
        off_pre = sum((e - s).total_seconds() for s, e, st in ov[:last_wake_idx] if st == "offline")
        asl_pre = sum((e - s).total_seconds() for s, e, st in ov[:last_wake_idx] if st == "asleep")
        onl_pre = sum((e - s).total_seconds() for s, e, st in ov[:last_wake_idx] if st not in {"offline", "asleep"})
        if (off_pre + asl_pre) < 900.0:
            return None

        # Lookup telemetry snapshot around wake_dt (with per-field backfill for Streaming frames)
        w_lo_dt = max(t_start, wake_dt - timedelta(seconds=10))
        w_hi_dt = min(t_end, wake_dt + timedelta(seconds=120))
        w_lo = w_lo_dt.strftime("%Y-%m-%d %H:%M:%S")
        w_hi = w_hi_dt.strftime("%Y-%m-%d %H:%M:%S.%f")
        w_rows = conn.execute(
            """
            SELECT date, battery_level, usable_battery_level, rated_battery_range_km
            FROM positions
            WHERE car_id = ? AND date >= ? AND date <= ?
            ORDER BY date ASC
            LIMIT 10
            """,
            (car_id, w_lo, w_hi),
        ).fetchall()
        if not w_rows:
            return None
        w_soc: int | None = None
        w_usable: int | None = None
        w_range: float | None = None
        for wr in w_rows:
            if w_soc is None and wr["battery_level"] is not None:
                w_soc = int(wr["battery_level"])
            if w_usable is None and wr["usable_battery_level"] is not None:
                w_usable = int(wr["usable_battery_level"])
            if w_range is None and wr["rated_battery_range_km"] is not None:
                w_range = float(wr["rated_battery_range_km"])
            if w_soc is not None and w_usable is not None and w_range is not None:
                break

        if s_soc is not None and w_soc is not None and w_soc < s_soc:
            return None
        if s_usable is not None and w_usable is not None and w_usable < s_usable:
            return None
        if s_range is not None and w_range is not None and (float(s_range) - w_range) >= 1.0:
            return None

        wake_str = wake_dt.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")
        filtered_hours = round((wake_dt - t_start).total_seconds() / 3600.0, 2)
        filtered_type = "deep_sleep" if off_pre >= asl_pre else "sleep"
        return {
            "wake_dt": wake_dt,
            "wake_str": wake_str,
            "wake_soc": w_soc if w_soc is not None else s_soc,
            "wake_usable": w_usable if w_usable is not None else s_usable,
            "wake_range": w_range if w_range is not None else s_range,
            "filtered_hours": filtered_hours,
            "filtered_online_hours": round(onl_pre / 3600.0, 2),
            "filtered_deep_sleep_hours": round(off_pre / 3600.0, 2),
            "filtered_asleep_hours": round(asl_pre / 3600.0, 2),
            "filtered_sleep_hours": round((off_pre + asl_pre) / 3600.0, 2),
            "filtered_type": filtered_type,
        }

    # Check available V2 columns once for graceful backward compatibility
    try:
        pos_cols = {
            (r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(positions)").fetchall()
        }
    except sqlite3.OperationalError:
        pos_cols = set()
    has_keeper_col = "climate_keeper_mode" in pos_cols
    has_defrost_col = "defrost_mode" in pos_cols
    has_heater_col = "battery_heater" in pos_cols
    has_sentry_col = "sentry_mode" in pos_cols

    events: list[dict[str, Any]] = []
    category_counts: dict[str, int] = {"asleep": 0, "online": 0, "cold_soak": 0, "climate": 0}
    breakdown_acc: dict[str, dict[str, Any]] = {
        key: {
            "key": key,
            "label": label,
            "is_real_loss": is_real,
            "event_count": 0,
            "total_drain_pct": 0,
            "total_usable_drain_pct": 0,
            "total_drain_km": 0.0,
            "total_hours": 0.0,
            "share_pct": 0.0,
        }
        for key, label, is_real in DRAIN_BREAKDOWN_META
    }

    # Collect candidate gaps >= 1 hour inside the requested time window
    gaps: list[tuple[dict[str, Any], dict[str, Any], datetime, datetime, float]] = []
    for idx in range(len(activities) - 1):
        prev_a = activities[idx]
        next_a = activities[idx + 1]
        t1 = _parse_utc(prev_a["end_date"])
        t2 = _parse_utc(next_a["start_date"])
        if t1 is None or t2 is None:
            continue
        if cutoff_dt is not None and t2 < cutoff_dt:
            continue
        dur_hours = (t2 - t1).total_seconds() / 3600.0
        if dur_hours >= 1.0:
            gaps.append((prev_a, next_a, t1, t2, dur_hours))

    # Batch-prefetch all boundary position snapshots for candidate gaps in chunks of 500 PKs
    gap_pos_ids: list[int] = []
    for prev_a, next_a, _, _, _ in gaps:
        if prev_a["end_pos_id"] is not None:
            gap_pos_ids.append(int(prev_a["end_pos_id"]))
        if next_a["start_pos_id"] is not None:
            gap_pos_ids.append(int(next_a["start_pos_id"]))
    prefetched_pos = _prefetch_positions_by_ids(conn, gap_pos_ids)

    # Process from newest to oldest
    for prev_a, next_a, t1, t2, dur_hours in reversed(gaps):
        snap_start = _lookup_pos_snapshot(
            conn,
            car_id,
            prev_a["end_pos_id"],
            prev_a["end_date"],
            "before",
            bound_min_ts=prev_a["start_date"],
            bound_max_ts=next_a["start_date"],
            prefetched=prefetched_pos,
        )
        snap_end = _lookup_pos_snapshot(
            conn,
            car_id,
            next_a["start_pos_id"],
            next_a["start_date"],
            "after",
            bound_min_ts=prev_a["end_date"],
            bound_max_ts=next_a["end_date"],
            prefetched=prefetched_pos,
        )

        start_soc = prev_a["end_soc"] if prev_a["end_soc"] is not None else (snap_start["battery_level"] if snap_start else None)
        end_soc = next_a["start_soc"] if next_a["start_soc"] is not None else (snap_end["battery_level"] if snap_end else None)
        start_usable = snap_start.get("usable_battery_level") if snap_start else None
        end_usable = snap_end.get("usable_battery_level") if snap_end else None
        start_range = prev_a["end_range"] if prev_a["end_range"] is not None else (snap_start["rated_battery_range_km"] if snap_start else None)
        end_range = next_a["start_range"] if next_a["start_range"] is not None else (snap_end["rated_battery_range_km"] if snap_end else None)

        drain_pct = (int(start_soc) - int(end_soc)) if (start_soc is not None and end_soc is not None) else None
        usable_drain_pct = (
            (int(start_usable) - int(end_usable))
            if (start_usable is not None and end_usable is not None)
            else None
        )
        drain_km = (
            round(float(start_range) - float(end_range), 2)
            if (start_range is not None and end_range is not None)
            else None
        )

        is_cold_lock, cold_lock_pct = _calc_cold_lock(drain_pct, usable_drain_pct)
        has_drain = (
            (drain_pct is not None and drain_pct > 0)
            or (drain_km is not None and drain_km >= 1.0)
            or is_cold_lock
        )
        if not has_drain:
            continue

        # Check climate/heater activity during parked interval
        clim_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_pos,
                MAX(COALESCE(is_climate_on, 0)) AS any_climate,
                MAX(CASE WHEN COALESCE(battery_heater, 0) = 1 OR COALESCE(battery_heater_on, 0) = 1 THEN 1 ELSE 0 END) AS any_heater,
                SUM(CASE WHEN COALESCE(is_climate_on, 0) = 1 OR COALESCE(battery_heater, 0) = 1 OR COALESCE(battery_heater_on, 0) = 1 THEN 1 ELSE 0 END) AS climate_pos,
                AVG(outside_temp) AS avg_temp
            FROM positions
            WHERE car_id = ? AND date > ? AND date < ?
            """,
            (car_id, prev_a["end_date"], next_a["start_date"]),
        ).fetchone()

        any_climate = bool(clim_row["any_climate"]) if (clim_row and clim_row["any_climate"] is not None) else False
        any_heater = bool(clim_row["any_heater"]) if (clim_row and clim_row["any_heater"] is not None) else False
        total_pos_in_gap = int(clim_row["total_pos"] or 0) if clim_row else 0
        climate_pos_in_gap = int(clim_row["climate_pos"] or 0) if clim_row else 0
        climate_pos_ratio = (climate_pos_in_gap / total_pos_in_gap) if total_pos_in_gap > 0 else 0.0

        temps: list[float] = []
        if clim_row and clim_row["avg_temp"] is not None:
            temps.append(float(clim_row["avg_temp"]))
        if snap_start and snap_start.get("outside_temp") is not None:
            temps.append(float(snap_start["outside_temp"]))
        if snap_end and snap_end.get("outside_temp") is not None:
            temps.append(float(snap_end["outside_temp"]))
        if not temps:
            for fallback_t in (prev_a["outside_temp"], next_a["outside_temp"]):
                if fallback_t is not None:
                    temps.append(float(fallback_t))
        avg_temp = round(sum(temps) / len(temps), 1) if temps else None

        parent_start_local = _to_local_iso(prev_a["end_date"], timezone)
        parent_end_local = _to_local_iso(next_a["start_date"], timezone)

        full_off_int, full_asl_int, full_onl_int, full_sleep_int, full_online_ratio = _compute_state_ratios(t1, t2)
        full_sleep_ratio = full_sleep_int / 100.0

        # Cluster climate/heater active positions to distinguish real preheat vs. brief entry/exit climate
        valid_preheat_date: str | None = None
        valid_preheat_dt: datetime | None = None
        has_sustained_climate = False
        if any_climate or any_heater:
            clim_dates_rows = conn.execute(
                """
                SELECT date
                FROM positions
                WHERE car_id = ? AND date > ? AND date < ?
                  AND (COALESCE(is_climate_on, 0) = 1 OR COALESCE(battery_heater, 0) = 1 OR COALESCE(battery_heater_on, 0) = 1)
                ORDER BY date ASC
                """,
                (car_id, prev_a["end_date"], next_a["start_date"]),
            ).fetchall()
            clusters: list[tuple[datetime, str, datetime, str, int]] = []
            for cr in clim_dates_rows:
                ds = str(cr["date"])
                dt = _parse_utc(ds)
                if dt is None:
                    continue
                if not clusters or (dt - clusters[-1][2]).total_seconds() > 900.0:
                    clusters.append((dt, ds, dt, ds, 1))
                else:
                    cs, cs_s, _, _, cnt = clusters[-1]
                    clusters[-1] = (cs, cs_s, dt, ds, cnt + 1)

            if clusters:
                last_cs, last_cs_s, last_ce, _, _ = clusters[-1]
                to_end_s = (t2 - last_ce).total_seconds()
                span_to_end_s = (t2 - last_cs).total_seconds()
                # Rule 1: pre-departure preheat must last >= 120s and end within 20 min of departure
                if to_end_s <= 1200.0 and span_to_end_s >= 120.0:
                    valid_preheat_dt = last_cs
                    valid_preheat_date = last_cs_s
                # Rule 2: sustained online climate (e.g. dog/camp mode) requires sleep ratio <= 50%
                elif full_sleep_ratio <= 0.50 and climate_pos_ratio >= 0.50:
                    has_sustained_climate = True

        # Fallback: detect trailing preheat from wake_audit_events (when Streaming missed is_climate_on=1 in positions)
        if valid_preheat_dt is None and not has_sustained_climate:
            for ws, we, ev_type, w_reasons, _ in reversed(parsed_wake_events):
                if we is not None and we < t1:
                    break
                if ws >= t2:
                    continue
                if ev_type == "preheat_prep" and (set(w_reasons) & {"is_preconditioning", "is_climate_on"}):
                    eff_we = we if we is not None else t2
                    if t1 < ws < t2 and (t2 - eff_we).total_seconds() <= 1200.0 and (t2 - ws).total_seconds() >= 120.0:
                        valid_preheat_dt = ws
                        valid_preheat_date = ws.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")
                        break

        can_split = (
            valid_preheat_dt is not None
            and valid_preheat_date is not None
            and t1 < valid_preheat_dt < t2
            and (valid_preheat_dt - t1).total_seconds() >= 60.0
        )

        if can_split and valid_preheat_dt is not None and valid_preheat_date is not None:
            first_on_dt = valid_preheat_dt
            first_preheat_date = valid_preheat_date
            # Find telemetry snapshot immediately before preheating started (with per-field backfill for partial frames)
            mid_rows = conn.execute(
                """
                SELECT battery_level, usable_battery_level, rated_battery_range_km
                FROM positions
                WHERE car_id = ? AND date >= ? AND date < ?
                ORDER BY date DESC
                LIMIT 10
                """,
                (car_id, prev_a["end_date"], first_preheat_date),
            ).fetchall()
            mid_soc: int | None = None
            mid_usable: int | None = None
            mid_range: float | None = None
            for mr in mid_rows:
                if mid_soc is None and mr["battery_level"] is not None:
                    mid_soc = int(mr["battery_level"])
                if mid_usable is None and mr["usable_battery_level"] is not None:
                    mid_usable = int(mr["usable_battery_level"])
                if mid_range is None and mr["rated_battery_range_km"] is not None:
                    mid_range = float(mr["rated_battery_range_km"])
                if mid_soc is not None and mid_usable is not None and mid_range is not None:
                    break
            if mid_soc is None and mid_usable is None and mid_range is None:
                mid_fwd_rows = conn.execute(
                    """
                    SELECT battery_level, usable_battery_level, rated_battery_range_km
                    FROM positions
                    WHERE car_id = ? AND date >= ? AND date <= ?
                    ORDER BY date ASC
                    LIMIT 10
                    """,
                    (car_id, first_preheat_date, next_a["start_date"]),
                ).fetchall()
                for mr in mid_fwd_rows:
                    if mid_soc is None and mr["battery_level"] is not None:
                        mid_soc = int(mr["battery_level"])
                    if mid_usable is None and mr["usable_battery_level"] is not None:
                        mid_usable = int(mr["usable_battery_level"])
                    if mid_range is None and mr["rated_battery_range_km"] is not None:
                        mid_range = float(mr["rated_battery_range_km"])
                    if mid_soc is not None and mid_usable is not None and mid_range is not None:
                        break
            if mid_soc is None and start_soc is not None:
                mid_soc = int(start_soc)
            if mid_usable is None and start_usable is not None:
                mid_usable = int(start_usable)
            if mid_range is None and start_range is not None:
                mid_range = float(start_range)

            # Segment A: idle [t1, first_on_dt]
            idle_d_pct = (int(start_soc) - mid_soc) if (start_soc is not None and mid_soc is not None) else None
            idle_u_pct = (int(start_usable) - mid_usable) if (start_usable is not None and mid_usable is not None) else None
            idle_d_km = round(float(start_range) - mid_range, 2) if (start_range is not None and mid_range is not None) else None
            idle_locked, idle_lock_pct = _calc_cold_lock(idle_d_pct, idle_u_pct)
            idle_has_real_soc = idle_d_pct is not None and idle_d_pct > 0
            # Filter out zero-loss perfect sleep idle segments (no real drain, no cold lock, |Δkm| <= 0.5 km jitter tolerance)
            idle_keep = idle_has_real_soc or idle_locked or (idle_d_km is not None and idle_d_km > 0.5)

            # Segment B: preheat [first_on_dt, t2]
            pre_d_pct = (mid_soc - int(end_soc)) if (mid_soc is not None and end_soc is not None) else None
            pre_u_pct = (mid_usable - int(end_usable)) if (mid_usable is not None and end_usable is not None) else None
            pre_d_km = round(mid_range - float(end_range), 2) if (mid_range is not None and end_range is not None) else None
            pre_locked, pre_lock_pct = _calc_cold_lock(pre_d_pct, pre_u_pct)
            pre_has_loss = (pre_d_pct is not None and pre_d_pct > 0) or pre_locked or (pre_d_km is not None and pre_d_km >= 0.1)
            pre_keep = pre_has_loss or not idle_keep

            if pre_keep:
                p_off, p_asl, p_onl, p_slp, _ = _compute_state_ratios(first_on_dt, t2)
                p_reasons, p_ext = _correlate_wakes(first_on_dt, t2)
                filtered_pre_idle_h = (
                    round((first_on_dt - t1).total_seconds() / 3600.0, 2)
                    if not idle_keep
                    else None
                )
                pre_off_h: float | None = None
                pre_asl_h: float | None = None
                pre_onl_h: float | None = None
                pre_slp_h: float | None = None
                if filtered_pre_idle_h is not None:
                    off_s = 0.0
                    asl_s = 0.0
                    onl_s = 0.0
                    for ss, se, st in _iter_overlapping_states(t1, first_on_dt):
                        ee = se if se is not None else first_on_dt
                        ov_s = max(t1, ss)
                        ov_e = min(first_on_dt, ee)
                        if ov_e <= ov_s:
                            continue
                        sec = (ov_e - ov_s).total_seconds()
                        st_l = str(st or "").lower()
                        if st_l == "offline":
                            off_s += sec
                        elif st_l == "asleep":
                            asl_s += sec
                        else:
                            onl_s += sec
                    if (off_s + asl_s + onl_s) > 0:
                        pre_off_h = round(off_s / 3600.0, 2)
                        pre_asl_h = round(asl_s / 3600.0, 2)
                        pre_onl_h = round(onl_s / 3600.0, 2)
                        pre_slp_h = round((off_s + asl_s) / 3600.0, 2)
                events.append(
                    _make_event_row(
                        seg_start_str=first_preheat_date,
                        seg_end_str=next_a["start_date"],
                        seg_t1=first_on_dt,
                        seg_t2=t2,
                        s_soc=mid_soc,
                        e_soc=int(end_soc) if end_soc is not None else None,
                        s_usable=mid_usable,
                        e_usable=int(end_usable) if end_usable is not None else None,
                        s_range=mid_range,
                        e_range=float(end_range) if end_range is not None else None,
                        avg_temp=avg_temp,
                        breakdown_cause="climate_precond",
                        is_real_loss=True,
                        cold_lock_pct=pre_lock_pct,
                        category="climate",
                        off_int=p_off,
                        asl_int=p_asl,
                        onl_int=p_onl,
                        sleep_int=p_slp,
                        ext_wakes=p_ext,
                        block_reasons=p_reasons,
                        segment_type="preheat",
                        parent_start_local=parent_start_local,
                        parent_end_local=parent_end_local,
                        filtered_idle_hours=filtered_pre_idle_h,
                        filtered_idle_type="idle" if filtered_pre_idle_h else None,
                        filtered_online_hours=pre_onl_h,
                        filtered_deep_sleep_hours=pre_off_h,
                        filtered_asleep_hours=pre_asl_h,
                        filtered_sleep_hours=pre_slp_h,
                        filtered_neutral_wake_count=_count_prefix_wakes(t1, first_on_dt) if filtered_pre_idle_h else 0,
                        parent_t1=t1,
                        parent_t2=t2,
                        parent_start_soc=int(start_soc) if start_soc is not None else None,
                        parent_start_usable=int(start_usable) if start_usable is not None else None,
                        parent_start_range=float(start_range) if start_range is not None else None,
                    )
                )

            if idle_keep:
                i_start_str = prev_a["end_date"]
                i_t1 = t1
                i_s_soc = int(start_soc) if start_soc is not None else None
                i_s_usable = int(start_usable) if start_usable is not None else None
                i_s_range = float(start_range) if start_range is not None else None
                i_filtered_h: float | None = None
                i_filtered_type: str | None = None
                i_filtered_onl_h: float | None = None
                i_filtered_off_h: float | None = None
                i_filtered_asl_h: float | None = None
                i_filtered_slp_h: float | None = None

                i_off, i_asl, i_onl, i_slp, i_onl_ratio = _compute_state_ratios(i_t1, first_on_dt)
                i_reasons, i_ext = _correlate_wakes(i_t1, first_on_dt)
                i_sentry_inferred = False
                if idle_locked and not idle_has_real_soc:
                    i_cause = "cold_lock"
                    i_is_real = False
                    i_cat = "cold_soak"
                else:
                    i_dur_h = max(0.0, (first_on_dt - i_t1).total_seconds() / 3600.0)
                    i_cause, i_sentry_inferred = _classify_non_climate_cause(
                        seg_s=i_start_str,
                        seg_e=first_preheat_date,
                        seg_dur_h=i_dur_h,
                        s_soc=i_s_soc,
                        e_soc=mid_soc,
                        s_range=i_s_range,
                        e_range=mid_range,
                        onl_ratio=i_onl_ratio,
                        reasons=i_reasons,
                        ext_wakes=i_ext,
                    )
                    if i_cause in {"sentry_mode", "awake_external"}:
                        stripped = _strip_leading_zero_loss_sleep(i_t1, first_on_dt, i_s_soc, i_s_usable, i_s_range)
                        if stripped is not None:
                            i_t1 = stripped["wake_dt"]
                            i_start_str = stripped["wake_str"]
                            i_s_soc = stripped["wake_soc"]
                            i_s_usable = stripped["wake_usable"]
                            i_s_range = stripped["wake_range"]
                            i_filtered_h = stripped["filtered_hours"]
                            i_filtered_type = stripped["filtered_type"]
                            i_filtered_onl_h = stripped["filtered_online_hours"]
                            i_filtered_off_h = stripped["filtered_deep_sleep_hours"]
                            i_filtered_asl_h = stripped["filtered_asleep_hours"]
                            i_filtered_slp_h = stripped["filtered_sleep_hours"]
                            i_off, i_asl, i_onl, i_slp, i_onl_ratio = _compute_state_ratios(i_t1, first_on_dt)
                            i_reasons, i_ext = _correlate_wakes(i_t1, first_on_dt)
                            i_dur_h = max(0.0, (first_on_dt - i_t1).total_seconds() / 3600.0)
                            i_cause, i_sentry_inferred = _classify_non_climate_cause(
                                seg_s=i_start_str,
                                seg_e=first_preheat_date,
                                seg_dur_h=i_dur_h,
                                s_soc=i_s_soc,
                                e_soc=mid_soc,
                                s_range=i_s_range,
                                e_range=mid_range,
                                onl_ratio=i_onl_ratio,
                                reasons=i_reasons,
                                ext_wakes=i_ext,
                            )
                    i_is_real = True
                    if i_cause in {"sentry_mode", "awake_external"}:
                        i_cat = "online"
                    elif i_cause == "cabin_overheat":
                        i_cat = "climate"
                    else:
                        i_cat = "cold_soak" if (avg_temp is not None and avg_temp < 0.0) else "asleep"

                events.append(
                    _make_event_row(
                        seg_start_str=i_start_str,
                        seg_end_str=first_preheat_date,
                        seg_t1=i_t1,
                        seg_t2=first_on_dt,
                        s_soc=i_s_soc,
                        e_soc=mid_soc,
                        s_usable=i_s_usable,
                        e_usable=mid_usable,
                        s_range=i_s_range,
                        e_range=mid_range,
                        avg_temp=avg_temp,
                        breakdown_cause=i_cause,
                        is_real_loss=i_is_real,
                        cold_lock_pct=idle_lock_pct,
                        category=i_cat,
                        off_int=i_off,
                        asl_int=i_asl,
                        onl_int=i_onl,
                        sleep_int=i_slp,
                        ext_wakes=i_ext,
                        block_reasons=i_reasons,
                        segment_type="idle",
                        parent_start_local=parent_start_local,
                        parent_end_local=parent_end_local,
                        filtered_idle_hours=i_filtered_h,
                        filtered_idle_type=i_filtered_type,
                        filtered_online_hours=i_filtered_onl_h,
                        filtered_deep_sleep_hours=i_filtered_off_h,
                        filtered_asleep_hours=i_filtered_asl_h,
                        filtered_sleep_hours=i_filtered_slp_h,
                        filtered_neutral_wake_count=_count_prefix_wakes(t1, i_t1) if i_filtered_h else 0,
                        parent_t1=t1,
                        parent_t2=first_on_dt,
                        parent_start_soc=int(start_soc) if start_soc is not None else None,
                        parent_start_usable=int(start_usable) if start_usable is not None else None,
                        parent_start_range=float(start_range) if start_range is not None else None,
                        sentry_inferred=i_sentry_inferred,
                    )
                )
        else:
            off_int, asl_int, onl_int, sleep_int, online_ratio = (
                full_off_int,
                full_asl_int,
                full_onl_int,
                full_sleep_int,
                full_online_ratio,
            )
            gap_block_reasons, suspected_external_wakes = _correlate_wakes(t1, t2)
            has_real_climate_flag = (
                has_sustained_climate
                or (valid_preheat_dt is not None)
                or (
                    full_sleep_ratio <= 0.50
                    and (
                        "is_preconditioning" in gap_block_reasons
                        or "climate_keeper_mode" in gap_block_reasons
                    )
                )
            )

            has_real_soc_drain = drain_pct is not None and drain_pct > 0
            f_sentry_inferred = False
            f_start_str = prev_a["end_date"]
            f_t1 = t1
            f_s_soc = int(start_soc) if start_soc is not None else None
            f_s_usable = int(start_usable) if start_usable is not None else None
            f_s_range = float(start_range) if start_range is not None else None
            f_filtered_h: float | None = None
            f_filtered_type: str | None = None
            f_filtered_onl_h: float | None = None
            f_filtered_off_h: float | None = None
            f_filtered_asl_h: float | None = None
            f_filtered_slp_h: float | None = None

            if has_real_climate_flag:
                primary_real_cause = "climate_precond"
                category = "climate"
            else:
                primary_real_cause, f_sentry_inferred = _classify_non_climate_cause(
                    seg_s=f_start_str,
                    seg_e=next_a["start_date"],
                    seg_dur_h=dur_hours,
                    s_soc=f_s_soc,
                    e_soc=int(end_soc) if end_soc is not None else None,
                    s_range=f_s_range,
                    e_range=float(end_range) if end_range is not None else None,
                    onl_ratio=online_ratio,
                    reasons=gap_block_reasons,
                    ext_wakes=suspected_external_wakes,
                )
                # Strip leading zero-loss deep-sleep prefix for sentry/awake drains so timestamps match timeline
                if primary_real_cause in {"sentry_mode", "awake_external"}:
                    stripped = _strip_leading_zero_loss_sleep(f_t1, t2, f_s_soc, f_s_usable, f_s_range)
                    if stripped is not None:
                        f_t1 = stripped["wake_dt"]
                        f_start_str = stripped["wake_str"]
                        f_s_soc = stripped["wake_soc"]
                        f_s_usable = stripped["wake_usable"]
                        f_s_range = stripped["wake_range"]
                        f_filtered_h = stripped["filtered_hours"]
                        f_filtered_type = stripped["filtered_type"]
                        f_filtered_onl_h = stripped["filtered_online_hours"]
                        f_filtered_off_h = stripped["filtered_deep_sleep_hours"]
                        f_filtered_asl_h = stripped["filtered_asleep_hours"]
                        f_filtered_slp_h = stripped["filtered_sleep_hours"]
                        off_int, asl_int, onl_int, sleep_int, online_ratio = _compute_state_ratios(f_t1, t2)
                        gap_block_reasons, suspected_external_wakes = _correlate_wakes(f_t1, t2)
                        eff_dur_h = max(0.0, (t2 - f_t1).total_seconds() / 3600.0)
                        primary_real_cause, f_sentry_inferred = _classify_non_climate_cause(
                            seg_s=f_start_str,
                            seg_e=next_a["start_date"],
                            seg_dur_h=eff_dur_h,
                            s_soc=f_s_soc,
                            e_soc=int(end_soc) if end_soc is not None else None,
                            s_range=f_s_range,
                            e_range=float(end_range) if end_range is not None else None,
                            onl_ratio=online_ratio,
                            reasons=gap_block_reasons,
                            ext_wakes=suspected_external_wakes,
                        )
                if online_ratio >= 0.5 or suspected_external_wakes > 0:
                    category = "online"
                elif is_cold_lock or (avg_temp is not None and avg_temp < 0.0):
                    category = "cold_soak"
                else:
                    category = "asleep"

            if is_cold_lock and not has_real_soc_drain:
                breakdown_cause = "cold_lock"
                is_real_loss = False
                f_sentry_inferred = False
            else:
                breakdown_cause = primary_real_cause
                is_real_loss = True

            events.append(
                _make_event_row(
                    seg_start_str=f_start_str,
                    seg_end_str=next_a["start_date"],
                    seg_t1=f_t1,
                    seg_t2=t2,
                    s_soc=f_s_soc,
                    e_soc=int(end_soc) if end_soc is not None else None,
                    s_usable=f_s_usable,
                    e_usable=int(end_usable) if end_usable is not None else None,
                    s_range=f_s_range,
                    e_range=float(end_range) if end_range is not None else None,
                    avg_temp=avg_temp,
                    breakdown_cause=breakdown_cause,
                    is_real_loss=is_real_loss,
                    cold_lock_pct=cold_lock_pct,
                    category=category,
                    off_int=off_int,
                    asl_int=asl_int,
                    onl_int=onl_int,
                    sleep_int=sleep_int,
                    ext_wakes=suspected_external_wakes,
                    block_reasons=gap_block_reasons,
                    segment_type="full",
                    parent_start_local=parent_start_local,
                    parent_end_local=parent_end_local,
                    filtered_idle_hours=f_filtered_h,
                    filtered_idle_type=f_filtered_type,
                    filtered_online_hours=f_filtered_onl_h,
                    filtered_deep_sleep_hours=f_filtered_off_h,
                    filtered_asleep_hours=f_filtered_asl_h,
                    filtered_sleep_hours=f_filtered_slp_h,
                    filtered_neutral_wake_count=_count_prefix_wakes(t1, f_t1) if f_filtered_h else 0,
                    parent_t1=t1,
                    parent_t2=t2,
                    parent_start_soc=int(start_soc) if start_soc is not None else None,
                    parent_start_usable=int(start_usable) if start_usable is not None else None,
                    parent_start_range=float(start_range) if start_range is not None else None,
                    is_split_child_override=bool(f_filtered_h and f_filtered_h > 0),
                    sentry_inferred=f_sentry_inferred,
                )
            )

    # Sort split & full rows newest-first (preheat comes before its paired idle when same parent)
    events.sort(
        key=lambda e: (e["start_date"], 1 if e["segment_type"] == "preheat" else 0),
        reverse=True,
    )

    # Check available V2 climate columns once for graceful backward compatibility
    # (pos_cols/has_* flags already populated above)

    def _query_climate_sub_badges(seg_s: str, seg_e: str) -> list[dict[str, str]]:
        if not (has_keeper_col or has_defrost_col or has_heater_col):
            return []
        sel_parts = [
            "MAX(CASE WHEN LOWER(COALESCE(climate_keeper_mode, '')) = 'dog' THEN 1 ELSE 0 END) AS has_dog"
            if has_keeper_col
            else "0 AS has_dog",
            "MAX(CASE WHEN LOWER(COALESCE(climate_keeper_mode, '')) = 'camp' THEN 1 ELSE 0 END) AS has_camp"
            if has_keeper_col
            else "0 AS has_camp",
            "MAX(CASE WHEN LOWER(COALESCE(climate_keeper_mode, '')) = 'on' THEN 1 ELSE 0 END) AS has_keep_on"
            if has_keeper_col
            else "0 AS has_keep_on",
            "MAX(CASE WHEN COALESCE(defrost_mode, 0) > 0 THEN 1 ELSE 0 END) AS has_defrost"
            if has_defrost_col
            else "0 AS has_defrost",
            "MAX(CASE WHEN COALESCE(battery_heater, 0) = 1 AND COALESCE(is_climate_on, 0) = 0 THEN 1 ELSE 0 END) AS has_bat_only"
            if has_heater_col
            else "0 AS has_bat_only",
        ]
        try:
            row = conn.execute(
                f"""
                SELECT {", ".join(sel_parts)}
                FROM positions
                WHERE car_id = ? AND date >= ? AND date <= ?
                """,
                (car_id, seg_s, seg_e),
            ).fetchone()
        except sqlite3.OperationalError:
            return []
        if row is None:
            return []
        badges: list[dict[str, str]] = []
        if row["has_dog"]:
            badges.append({"key": "dog", "label": "宠物模式"})
        if row["has_camp"]:
            badges.append({"key": "camp", "label": "露营模式"})
        if row["has_keep_on"]:
            badges.append({"key": "keep_on", "label": "保持空调"})
        if row["has_defrost"]:
            badges.append({"key": "defrost", "label": "强力除霜"})
        if row["has_bat_only"]:
            badges.append({"key": "battery_heater_only", "label": "纯电池加热"})
        return badges

    # Attach park_location, prev_drive, and next_drive purely in-memory using pre-strip original entry time
    drive_acts = [a for a in activities if a["type"] == "drive"]
    drive_ends_parsed: list[tuple[datetime, dict[str, Any]]] = []
    drive_starts_parsed: list[tuple[datetime, dict[str, Any]]] = []
    for da in drive_acts:
        de_dt = _parse_utc(da["end_date"])
        ds_dt = _parse_utc(da["start_date"])
        if de_dt is not None:
            drive_ends_parsed.append((de_dt, da))
        if ds_dt is not None:
            drive_starts_parsed.append((ds_dt, da))
    drive_ends_parsed.sort(key=lambda x: x[0])
    drive_starts_parsed.sort(key=lambda x: x[0])
    drive_end_ts = [x[0] for x in drive_ends_parsed]
    drive_start_ts = [x[0] for x in drive_starts_parsed]

    charge_ends_parsed: list[tuple[datetime, dict[str, Any]]] = []
    for ca in activities:
        if ca["type"] == "charge":
            ce_dt = _parse_utc(ca["end_date"])
            if ce_dt is not None:
                charge_ends_parsed.append((ce_dt, ca))
    charge_ends_parsed.sort(key=lambda x: x[0])
    charge_end_ts = [x[0] for x in charge_ends_parsed]

    def _serialize_drive_ref(da: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(da["id"]),
            "start_time": da["start_date"],
            "end_time": da["end_date"],
            "end_time_local": _to_local_iso(da["end_date"], timezone),
            "end_address": _resolve_short_addr(da) or da.get("end_address_full") or "未知地点",
            "distance_km": da.get("distance_km") or 0.0,
        }

    # Aggregate 6 cards & summary strictly from the exact full list of accounting rows
    for ev in events:
        if ev["breakdown_cause"] == "climate_precond":
            ev["climate_sub_badges"] = _query_climate_sub_badges(ev["start_date"], ev["end_date"])
        else:
            ev["climate_sub_badges"] = []
        ev["cold_lock_trace"] = None

        # Match prev_drive / next_drive & park_location using ORIGINAL (pre-strip) start timestamp via bisect
        orig_dt = _parse_utc(ev.get("orig_start_date") or ev.get("start_date"))
        end_dt_ev = _parse_utc(ev.get("end_date"))
        prev_d = None
        if orig_dt is not None and drive_end_ts:
            pos_idx = bisect.bisect_right(drive_end_ts, orig_dt + timedelta(seconds=120)) - 1
            if pos_idx >= 0:
                prev_d = drive_ends_parsed[pos_idx][1]
        next_d = None
        if end_dt_ev is not None and drive_start_ts:
            pos_idx = bisect.bisect_left(drive_start_ts, end_dt_ev - timedelta(seconds=120))
            if pos_idx < len(drive_starts_parsed):
                next_d = drive_starts_parsed[pos_idx][1]
        prev_c = None
        if orig_dt is not None and charge_end_ts:
            pos_idx = bisect.bisect_right(charge_end_ts, orig_dt + timedelta(seconds=120)) - 1
            if pos_idx >= 0:
                prev_c = charge_ends_parsed[pos_idx][1]
        park_loc = None
        park_loc_full = None
        prev_d_addr = _resolve_short_addr(prev_d) if prev_d is not None else None
        prev_c_addr = _resolve_short_addr(prev_c) if prev_c is not None else None
        if prev_d and prev_d.get("end_geofence_name"):
            park_loc = prev_d["end_geofence_name"]
            park_loc_full = prev_d["end_address_full"] or park_loc
        elif prev_c and prev_c.get("end_geofence_name") and (
            prev_d is None or (_parse_utc(prev_c["end_date"]) or datetime.min.replace(tzinfo=_UTC)) >= (_parse_utc(prev_d["end_date"]) or datetime.min.replace(tzinfo=_UTC))
        ):
            park_loc = prev_c["end_geofence_name"]
            park_loc_full = prev_c["end_address_full"] or park_loc
        elif prev_d and prev_d_addr:
            park_loc = prev_d_addr
            park_loc_full = prev_d["end_address_full"] or park_loc
        elif prev_c and prev_c_addr:
            park_loc = prev_c_addr
            park_loc_full = prev_c["end_address_full"] or park_loc

        ev["park_location"] = park_loc
        ev["park_location_full"] = park_loc_full
        ev["prev_drive"] = _serialize_drive_ref(prev_d) if prev_d is not None else None
        ev["next_drive"] = _serialize_drive_ref(next_d) if next_d is not None else None
        cat = ev["category"]
        category_counts[cat] = category_counts.get(cat, 0) + 1
        bc = ev["breakdown_cause"]
        b_entry = breakdown_acc[bc]
        b_entry["event_count"] += 1
        d_pct = ev["drain_pct"]
        u_pct = ev["usable_drain_pct"]
        d_km = ev["drain_km"]
        b_entry["total_drain_pct"] += (
            ev["cold_lock_pct"] if bc == "cold_lock" else (max(0, d_pct) if d_pct is not None else 0)
        )
        b_entry["total_usable_drain_pct"] += max(0, u_pct) if u_pct is not None else 0
        b_entry["total_drain_km"] += max(0.0, d_km) if d_km is not None else 0.0
        b_entry["total_hours"] += float(ev["duration_hours"] or 0.0)

    # FIFO forward trace for cold lock thaw/release reconciliation (in-memory activity scan + indexed seeks only)
    lock_events = [e for e in events if int(e.get("cold_lock_pct") or 0) > 0]
    cold_lock_released_pct = 0
    cold_lock_full_count = 0
    cold_lock_partial_count = 0
    cold_lock_pending_count = 0
    if lock_events:
        lock_events.sort(
            key=lambda e: (e["end_date"], 0 if e.get("segment_type") == "idle" else 1, e["start_date"])
        )
        earliest_lock_dt = _parse_utc(lock_events[0]["start_date"]) or _parse_utc(lock_events[0]["end_date"])
        trace_acts: list[dict[str, Any]] = []
        for act in activities:
            a_end_dt = _parse_utc(act["end_date"]) or _parse_utc(act["start_date"])
            if earliest_lock_dt is not None and a_end_dt is not None and a_end_dt < earliest_lock_dt:
                continue
            trace_acts.append(act)

        trace_missing_pids = [
            int(pid)
            for act in trace_acts
            for pid in (act["start_pos_id"], act["end_pos_id"])
            if pid is not None and int(pid) not in prefetched_pos
        ]
        if trace_missing_pids:
            prefetched_pos.update(_prefetch_positions_by_ids(conn, trace_missing_pids))

        gap_cache: dict[tuple[str, int, str], int | None] = {}

        def _activity_gap(act: dict[str, Any], side: str) -> int | None:
            ckey = (str(act["type"]), int(act["id"]), side)
            if ckey in gap_cache:
                return gap_cache[ckey]
            val: int | None = None
            if act["type"] == "drive":
                pid = act["start_pos_id"] if side == "start" else act["end_pos_id"]
                ts = act["start_date"] if side == "start" else act["end_date"]
                direction = "after" if side == "start" else "before"
                snap = _lookup_pos_snapshot(
                    conn,
                    car_id,
                    pid,
                    ts,
                    direction,
                    bound_min_ts=act["start_date"],
                    bound_max_ts=act["end_date"],
                    prefetched=prefetched_pos,
                )
                if snap and snap.get("battery_level") is not None and snap.get("usable_battery_level") is not None:
                    val = max(0, int(snap["battery_level"]) - int(snap["usable_battery_level"]))
            else:
                ord_dir = "ASC" if side == "start" else "DESC"
                disp_soc = act["start_soc"] if side == "start" else act["end_soc"]
                ch_row = None
                try:
                    ch_row = conn.execute(
                        f"""
                        SELECT battery_level, usable_battery_level
                        FROM charges
                        WHERE charging_process_id = ? AND usable_battery_level IS NOT NULL
                        ORDER BY date {ord_dir}, id {ord_dir}
                        LIMIT 1
                        """,
                        (act["id"],),
                    ).fetchone()
                except sqlite3.OperationalError:
                    ch_row = None
                if ch_row is not None and ch_row["usable_battery_level"] is not None:
                    d_v = disp_soc if disp_soc is not None else ch_row["battery_level"]
                    if d_v is not None:
                        val = max(0, int(d_v) - int(ch_row["usable_battery_level"]))
                else:
                    pid = act["start_pos_id"] if side == "start" else act["end_pos_id"]
                    ts = act["start_date"] if side == "start" else act["end_date"]
                    snap = _lookup_pos_snapshot(
                        conn,
                        car_id,
                        pid,
                        ts,
                        "after" if side == "start" else "before",
                        bound_min_ts=act["start_date"],
                        bound_max_ts=act["end_date"],
                    )
                    if snap and snap.get("usable_battery_level") is not None:
                        d_v = disp_soc if disp_soc is not None else snap.get("battery_level")
                        if d_v is not None:
                            val = max(0, int(d_v) - int(snap["usable_battery_level"]))
            gap_cache[ckey] = val
            return val

        def _fmt_release_label(rel_type: str, ts_utc: str) -> str:
            loc = _to_local_iso(ts_utc, timezone)
            t_label = {"drive": "行程", "charge": "充电", "park": "停放/预热"}.get(rel_type, rel_type)
            return f"{loc[5:16]} {t_label}"

        trace_map: dict[int, dict[str, Any]] = {
            id(ev): {
                "locked_pct": int(ev["cold_lock_pct"]),
                "released_pct": 0,
                "status": "pending",
                "events": [],
            }
            for ev in lock_events
        }
        pending_fifo: list[list[Any]] = []
        ev_ptr = 0

        def _enqueue_up_to(ts_utc: str | None) -> None:
            nonlocal ev_ptr
            ref_dt = _parse_utc(ts_utc) if ts_utc else None
            while ev_ptr < len(lock_events):
                lev = lock_events[ev_ptr]
                lev_end_dt = _parse_utc(lev["end_date"])
                if ref_dt is None or (lev_end_dt is not None and (lev_end_dt - ref_dt).total_seconds() <= 5.0):
                    pending_fifo.append([lev, int(lev["cold_lock_pct"])])
                    ev_ptr += 1
                else:
                    break

        def _consume_release(
            amount: int,
            rel_type: str,
            ref_id: int | None,
            s_ts: str,
            e_ts: str,
        ) -> None:
            rem = int(amount)
            if rem <= 0 or not pending_fifo:
                return
            s_dt = _parse_utc(s_ts)
            e_dt = _parse_utc(e_ts)
            s_iso = _fmt_utc_iso(s_dt) if s_dt is not None else s_ts
            e_iso = _fmt_utc_iso(e_dt) if e_dt is not None else e_ts
            s_loc = _to_local_iso(s_ts, timezone)
            e_loc = _to_local_iso(e_ts, timezone)
            lbl = _fmt_release_label(rel_type, s_ts)
            for slot in pending_fifo:
                if rem <= 0:
                    break
                lev, left = slot
                if left <= 0:
                    continue
                take = min(left, rem)
                slot[1] -= take
                rem -= take
                tr = trace_map[id(lev)]
                tr["released_pct"] += take
                tr["events"].append(
                    {
                        "type": rel_type,
                        "ref_id": ref_id,
                        "start_time": s_iso,
                        "end_time": e_iso,
                        "start_time_local": s_loc,
                        "end_time_local": e_loc,
                        "released_pct": take,
                        "label": lbl,
                    }
                )

        prev_act: dict[str, Any] | None = None
        prev_end_gap: int | None = None
        for act in trace_acts:
            s_gap = _activity_gap(act, "start")
            e_gap = _activity_gap(act, "end")
            if prev_act is not None and prev_end_gap is not None and s_gap is not None and s_gap < prev_end_gap:
                _enqueue_up_to(prev_act["end_date"])
                _consume_release(prev_end_gap - s_gap, "park", None, prev_act["end_date"], act["start_date"])
            _enqueue_up_to(act["start_date"])
            if s_gap is not None and e_gap is not None and e_gap < s_gap:
                _consume_release(s_gap - e_gap, str(act["type"]), int(act["id"]), act["start_date"], act["end_date"])
            prev_act = act
            prev_end_gap = e_gap if e_gap is not None else s_gap

        _enqueue_up_to(None)
        for lev in lock_events:
            tr = trace_map[id(lev)]
            if tr["released_pct"] >= tr["locked_pct"]:
                tr["status"] = "full"
                cold_lock_full_count += 1
            elif tr["released_pct"] > 0:
                tr["status"] = "partial"
                cold_lock_partial_count += 1
            else:
                tr["status"] = "pending"
                cold_lock_pending_count += 1
            cold_lock_released_pct += int(tr["released_pct"])
            lev["cold_lock_trace"] = tr

    total_drain_pct = sum(e["drain_pct"] for e in events if e["drain_pct"] is not None and e["drain_pct"] > 0)
    real_drain_pct = sum(
        e["drain_pct"] for e in events if e["is_real_loss"] and e["drain_pct"] is not None and e["drain_pct"] > 0
    )
    cold_lock_total_pct = sum(e["cold_lock_pct"] for e in events)
    cold_lock_pending_pct = max(0, int(cold_lock_total_pct) - int(cold_lock_released_pct))
    cold_lock_mixed_count = sum(1 for e in events if e["is_real_loss"] and e["cold_lock_pct"] > 0)
    breakdown_acc["cold_lock"]["released_pct"] = int(cold_lock_released_pct)
    breakdown_acc["cold_lock"]["pending_pct"] = int(cold_lock_pending_pct)
    breakdown_acc["cold_lock"]["full_count"] = int(cold_lock_full_count)
    breakdown_acc["cold_lock"]["partial_count"] = int(cold_lock_partial_count)
    breakdown_acc["cold_lock"]["pending_count"] = int(cold_lock_pending_count)
    total_drain_km = round(sum(e["drain_km"] for e in events if e["drain_km"] is not None and e["drain_km"] > 0), 2)
    total_hours = sum(e["duration_hours"] for e in events)
    avg_pct_per_day = round((real_drain_pct / total_hours) * 24.0, 2) if total_hours > 0 else 0.0

    # Compute share_pct, approx_kwh, and per-event avg for breakdown buckets
    real_keys: list[str] = []
    for key, b_entry in breakdown_acc.items():
        b_entry["total_drain_km"] = round(b_entry["total_drain_km"], 2)
        b_entry["total_hours"] = round(b_entry["total_hours"], 2)
        ev_cnt = int(b_entry["event_count"] or 0)
        d_pct = float(b_entry["total_drain_pct"] or 0.0)
        b_entry["avg_drain_pct_per_event"] = round(d_pct / ev_cnt, 2) if ev_cnt > 0 else 0.0
        b_entry["approx_kwh"] = round((d_pct / 100.0) * summary_cap_kwh, 2)
        if b_entry["is_real_loss"] and real_drain_pct > 0:
            b_entry["share_pct"] = round((d_pct / real_drain_pct) * 100.0, 1)
            real_keys.append(key)
        else:
            b_entry["share_pct"] = 0.0

    # Ensure the 5 real drain categories strictly sum to 100.0% when real_drain_pct > 0
    if real_keys:
        share_sum = round(sum(float(breakdown_acc[k]["share_pct"]) for k in real_keys), 1)
        diff = round(100.0 - share_sum, 1)
        if diff != 0.0:
            largest_key = max(real_keys, key=lambda k: float(breakdown_acc[k]["total_drain_pct"]))
            breakdown_acc[largest_key]["share_pct"] = round(
                max(0.0, float(breakdown_acc[largest_key]["share_pct"]) + diff), 1
            )

    # Derive explicit window metadata
    win_start_local = events[-1]["start_date_local"] if events else (
        _to_local_iso(_fmt_utc_iso(cutoff_dt), timezone) if cutoff_dt else None
    )
    win_end_local = events[0]["end_date_local"] if events else (
        _to_local_iso(_fmt_utc_iso(anchor_dt), timezone) if anchor_dt else None
    )
    if win_days == 0:
        period_prefix = "全部历史"
    elif win_days == 365:
        period_prefix = "近 1 年"
    else:
        period_prefix = f"近 {win_days} 天"

    if win_start_local and win_end_local:
        window_label = f"{period_prefix} · {win_start_local[:10]} ~ {win_end_local[:10]}（共 {len(events)} 条分段）"
    else:
        window_label = f"{period_prefix}（共 {len(events)} 条分段）"

    returned_events = events[:lim] if lim > 0 else events
    return {
        "events": returned_events,
        "total_events": len(events),
        "days": win_days,
        "has_more": len(returned_events) < len(events),
        "breakdown": breakdown_acc,
        "summary": {
            "total_events": len(events),
            "days": win_days,
            "total_drain_pct": total_drain_pct,
            "real_drain_pct": real_drain_pct,
            "cold_lock_total_pct": cold_lock_total_pct,
            "cold_lock_released_pct": int(cold_lock_released_pct),
            "cold_lock_pending_pct": int(cold_lock_pending_pct),
            "cold_lock_full_count": int(cold_lock_full_count),
            "cold_lock_partial_count": int(cold_lock_partial_count),
            "cold_lock_pending_count": int(cold_lock_pending_count),
            "cold_lock_mixed_count": cold_lock_mixed_count,
            "total_drain_km": total_drain_km,
            "avg_drain_pct_per_day": avg_pct_per_day,
            "usable_capacity_kwh": round(summary_cap_kwh, 2),
            "window_start": win_start_local,
            "window_end": win_end_local,
            "window_label": window_label,
            "by_category": category_counts,
            "breakdown": breakdown_acc,
        },
    }


# ---------------------------------------------------------------------------
# 9. Summary Report (Annual / Monthly Card)
# ---------------------------------------------------------------------------


def get_summary_report(
    conn: sqlite3.Connection,
    car_id: int = 1,
    year: int | None = None,
    month: int | None = None,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Generate annual or monthly usage report card metrics with sleep breakdown & 1-12 monthly breakdown."""
    tz_mod = _tz_modifier(timezone)
    efficiency = _get_car_efficiency(conn, car_id)
    cost_cfg = _get_cost_settings(conn)

    if year is None:
        latest_row = conn.execute(
            "SELECT strftime('%Y', datetime(MAX(start_date), ?)) AS yr FROM drives WHERE car_id = ?",
            (tz_mod, car_id),
        ).fetchone()
        if latest_row and latest_row["yr"]:
            year = int(latest_row["yr"])
        else:
            year = datetime.now(_get_tz(timezone)).year

    if month is not None:
        period = f"{int(year):04d}-{int(month):02d}"
        period_type = "month"
        date_filter = "strftime('%Y-%m', datetime(start_date, ?)) = ?"
        d_date_filter = "strftime('%Y-%m', datetime(d.start_date, ?)) = ?"
    else:
        period = f"{int(year):04d}"
        period_type = "year"
        date_filter = "strftime('%Y', datetime(start_date, ?)) = ?"
        d_date_filter = "strftime('%Y', datetime(d.start_date, ?)) = ?"

    kpi = _query_kpi_window(conn, car_id, efficiency, cost_cfg, tz_mod, period)

    # Estimated total energy consumed from drives
    en_row = conn.execute(
        f"""
        SELECT
            COALESCE(SUM(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND (start_rated_range_km - end_rated_range_km) > 0
                        THEN (start_rated_range_km - end_rated_range_km) * ?
                    ELSE 0.0
                END
            ), 0.0) AS energy_consumed_kwh,
            COALESCE(SUM(
                CASE
                    WHEN distance >= 0.5
                         AND start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND (start_rated_range_km - end_rated_range_km) > 0
                        THEN distance
                    ELSE 0.0
                END
            ), 0.0) AS ach_dist_km,
            COALESCE(SUM(
                CASE
                    WHEN distance >= 0.5
                         AND start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND (start_rated_range_km - end_rated_range_km) > 0
                        THEN (start_rated_range_km - end_rated_range_km)
                    ELSE 0.0
                END
            ), 0.0) AS ach_range_used_km
        FROM drives
        WHERE car_id = ? AND {date_filter}
        """,
        (efficiency, car_id, tz_mod, period),
    ).fetchone()
    total_energy_consumed = round(float(en_row["energy_consumed_kwh"] or 0.0), 2)
    ach_dist_km = float(en_row["ach_dist_km"] or 0.0)
    ach_range_used_km = float(en_row["ach_range_used_km"] or 0.0)
    range_achievement_pct: float | None = (
        round((ach_dist_km / ach_range_used_km) * 100.0, 1)
        if ach_range_used_km >= 1.0 and ach_dist_km > 0.0
        else None
    )

    # Longest single drive
    longest_row = conn.execute(
        f"""
        SELECT d.id, d.distance, d.duration_min, d.start_date,
               COALESCE(sg.name, sa.name, sa.display_name) AS start_addr,
               COALESCE(eg.name, ea.name, ea.display_name) AS end_addr
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE d.car_id = ? AND {d_date_filter} AND d.distance IS NOT NULL
        ORDER BY d.distance DESC
        LIMIT 1
        """,
        (car_id, tz_mod, period),
    ).fetchone()

    # Coldest departure
    coldest_row = conn.execute(
        f"""
        SELECT d.id, d.outside_temp_avg, d.distance, d.start_date,
               COALESCE(sg.name, sa.name, sa.display_name) AS start_addr,
               COALESCE(eg.name, ea.name, ea.display_name) AS end_addr
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE d.car_id = ? AND {d_date_filter} AND d.outside_temp_avg IS NOT NULL
        ORDER BY d.outside_temp_avg ASC
        LIMIT 1
        """,
        (car_id, tz_mod, period),
    ).fetchone()

    # Hottest departure
    hottest_row = conn.execute(
        f"""
        SELECT d.id, d.outside_temp_avg, d.distance, d.start_date,
               COALESCE(sg.name, sa.name, sa.display_name) AS start_addr,
               COALESCE(eg.name, ea.name, ea.display_name) AS end_addr
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE d.car_id = ? AND {d_date_filter} AND d.outside_temp_avg IS NOT NULL
        ORDER BY d.outside_temp_avg DESC
        LIMIT 1
        """,
        (car_id, tz_mod, period),
    ).fetchone()

    # Max speed
    fastest_row = conn.execute(
        f"""
        SELECT d.id, d.speed_max, d.distance, d.start_date,
               COALESCE(sg.name, sa.name, sa.display_name) AS start_addr,
               COALESCE(eg.name, ea.name, ea.display_name) AS end_addr
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE d.car_id = ? AND {d_date_filter} AND d.speed_max IS NOT NULL
        ORDER BY d.speed_max DESC
        LIMIT 1
        """,
        (car_id, tz_mod, period),
    ).fetchone()

    # Most visited destination (with coords + full address + last visit date)
    top_place_row = conn.execute(
        f"""
        SELECT a.id AS address_id,
               COALESCE(a.name, a.display_name) AS name,
               a.display_name,
               a.latitude,
               a.longitude,
               MAX(d.start_date) AS last_visit_date,
               COUNT(*) AS visit_count
        FROM drives d
        INNER JOIN addresses a ON d.end_address_id = a.id
        WHERE d.car_id = ? AND {d_date_filter}
        GROUP BY a.id
        ORDER BY visit_count DESC
        LIMIT 1
        """,
        (car_id, tz_mod, period),
    ).fetchone()

    top_place_obj: dict[str, Any] | None = None
    if top_place_row:
        tp_lat = top_place_row["latitude"]
        tp_lng = top_place_row["longitude"]
        if tp_lat is None or tp_lng is None or (float(tp_lat) == 0.0 and float(tp_lng) == 0.0):
            fb_pos = conn.execute(
                """
                SELECT p.latitude, p.longitude
                FROM drives d
                INNER JOIN positions p ON p.drive_id = d.id
                WHERE d.car_id = ?
                  AND d.end_address_id = ?
                  AND p.latitude IS NOT NULL
                  AND p.longitude IS NOT NULL
                ORDER BY p.date DESC
                LIMIT 1
                """,
                (car_id, int(top_place_row["address_id"])),
            ).fetchone()
            if fb_pos:
                tp_lat = fb_pos["latitude"]
                tp_lng = fb_pos["longitude"]
        tp_lat_f = float(tp_lat) if tp_lat is not None else None
        tp_lng_f = float(tp_lng) if tp_lng is not None else None
        top_place_obj = {
            "address_id": int(top_place_row["address_id"]),
            "name": top_place_row["name"],
            "address_short": shorten_address(top_place_row["name"] or top_place_row["display_name"]),
            "display_name": top_place_row["display_name"],
            "full_address": top_place_row["display_name"] or top_place_row["name"],
            "visit_count": int(top_place_row["visit_count"]),
            "last_visit_date": _to_local_iso(top_place_row["last_visit_date"], timezone) if top_place_row["last_visit_date"] else None,
            "latitude": tp_lat_f,
            "longitude": tp_lng_f,
        }

    # Fast vs slow charge counts in period
    charge_split_rows = conn.execute(
        f"""
        WITH charge_agg AS (
            SELECT charging_process_id,
                   MAX(COALESCE(fast_charger_present, 0)) AS is_fast,
                   MAX(COALESCE(charger_power, 0)) AS max_power
            FROM charges
            GROUP BY charging_process_id
        )
        SELECT
            CASE WHEN COALESCE(cs.is_fast, 0) = 1 OR COALESCE(cs.max_power, 0) >= 25 THEN 1 ELSE 0 END AS is_fast,
            COUNT(*) AS cnt,
            COALESCE(SUM(cp.charge_energy_added), 0.0) AS energy_kwh
        FROM charging_processes cp
        LEFT JOIN charge_agg cs ON cp.id = cs.charging_process_id
        WHERE cp.car_id = ? AND {date_filter.replace('start_date', 'cp.start_date')}
        GROUP BY is_fast
        """,
        (car_id, tz_mod, period),
    ).fetchall()

    fast_cnt = slow_cnt = 0
    fast_en = slow_en = 0.0
    for r in charge_split_rows:
        if r["is_fast"]:
            fast_cnt = int(r["cnt"])
            fast_en = float(r["energy_kwh"] or 0.0)
        else:
            slow_cnt = int(r["cnt"])
            slow_en = float(r["energy_kwh"] or 0.0)
    tot_en = fast_en + slow_en

    # Sleep ratio from states in period: merge asleep + offline into effective sleep duration
    state_rows = conn.execute(
        f"""
        SELECT state, start_date, end_date
        FROM states
        WHERE car_id = ? AND {date_filter} AND end_date IS NOT NULL
        """,
        (car_id, tz_mod, period),
    ).fetchall()
    asleep_sec = 0.0
    offline_sec = 0.0
    tracked_sec = 0.0
    for sr in state_rows:
        t1 = _parse_utc(sr["start_date"])
        t2 = _parse_utc(sr["end_date"])
        if t1 and t2 and t2 > t1:
            sec = (t2 - t1).total_seconds()
            tracked_sec += sec
            st = str(sr["state"] or "").strip().lower()
            if st == "asleep":
                asleep_sec += sec
            elif st == "offline":
                offline_sec += sec

    sleep_sec = asleep_sec + offline_sec
    sleep_ratio_pct = round((sleep_sec / tracked_sec) * 100.0, 1) if tracked_sec > 0 else None
    asleep_pct = round((asleep_sec / tracked_sec) * 100.0, 1) if tracked_sec > 0 else None
    offline_pct = round((offline_sec / tracked_sec) * 100.0, 1) if tracked_sec > 0 else None
    asleep_hours = round(asleep_sec / 3600.0, 1)
    offline_hours = round(offline_sec / 3600.0, 1)

    # Monthly breakdown (1..12) for the target year
    year_str = f"{int(year):04d}"
    m_drive_rows = conn.execute(
        """
        SELECT
            CAST(strftime('%m', datetime(start_date, ?)) AS INTEGER) AS m,
            COUNT(*) AS drive_count,
            COALESCE(SUM(distance), 0.0) AS distance_km,
            AVG(outside_temp_avg) AS avg_outside_temp,
            COALESCE(SUM(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND distance IS NOT NULL AND distance > 0.1
                         AND (start_rated_range_km - end_rated_range_km) > 0
                        THEN (start_rated_range_km - end_rated_range_km)
                    ELSE 0.0
                END
            ), 0.0) AS range_used_km,
            COALESCE(SUM(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND distance IS NOT NULL AND distance > 0.1
                         AND (start_rated_range_km - end_rated_range_km) > 0
                        THEN distance
                    ELSE 0.0
                END
            ), 0.0) AS range_dist_km
        FROM drives
        WHERE car_id = ? AND strftime('%Y', datetime(start_date, ?)) = ?
        GROUP BY m
        """,
        (tz_mod, car_id, tz_mod, year_str),
    ).fetchall()
    m_drive_map = {int(r["m"]): r for r in m_drive_rows if r["m"] is not None}

    m_charge_rows = conn.execute(
        """
        SELECT
            CAST(strftime('%m', datetime(start_date, ?)) AS INTEGER) AS m,
            COALESCE(SUM(charge_energy_added), 0.0) AS energy_added_kwh,
            COALESCE(SUM(COALESCE(cost, 0.0)), 0.0) AS charge_cost,
            AVG(outside_temp_avg) AS avg_outside_temp
        FROM charging_processes
        WHERE car_id = ? AND strftime('%Y', datetime(start_date, ?)) = ?
        GROUP BY m
        """,
        (tz_mod, car_id, tz_mod, year_str),
    ).fetchall()
    m_charge_map = {int(r["m"]): r for r in m_charge_rows if r["m"] is not None}

    monthly_breakdown: list[dict[str, Any]] = []
    for m_idx in range(1, 13):
        dr = m_drive_map.get(m_idx)
        cr = m_charge_map.get(m_idx)
        dist_m = round(float(dr["distance_km"] or 0.0), 2) if dr else 0.0
        dcnt_m = int(dr["drive_count"] or 0) if dr else 0
        en_m = round(float(cr["energy_added_kwh"] or 0.0), 2) if cr else 0.0
        cost_m = round(float(cr["charge_cost"] or 0.0), 2) if cr else 0.0
        wh_m: float | None = None
        if dr and float(dr["range_dist_km"] or 0.0) > 0.1:
            wh_m = round((float(dr["range_used_km"]) * efficiency * 1000.0) / float(dr["range_dist_km"]), 1)
        elif dist_m > 0.1 and en_m > 0:
            wh_m = round((en_m * 1000.0) / dist_m, 1)
        temp_m: float | None = None
        if dr and dr["avg_outside_temp"] is not None:
            temp_m = round(float(dr["avg_outside_temp"]), 1)
        elif cr and cr["avg_outside_temp"] is not None:
            temp_m = round(float(cr["avg_outside_temp"]), 1)
        monthly_breakdown.append(
            {
                "month": m_idx,
                "month_label": f"{int(year):04d}-{m_idx:02d}",
                "distance_km": dist_m,
                "drive_count": dcnt_m,
                "energy_added_kwh": en_m,
                "charge_cost": cost_m,
                "avg_wh_per_km": wh_m,
                "avg_outside_temp": temp_m,
            }
        )

    # Latest OTA version in period (cleaned)
    upd_row = conn.execute(
        f"""
        SELECT version
        FROM updates
        WHERE car_id = ? AND {date_filter}
        ORDER BY start_date DESC
        LIMIT 1
        """,
        (car_id, tz_mod, period),
    ).fetchone()
    raw_fw = upd_row["version"] if upd_row else None

    return {
        "car_id": car_id,
        "period_type": period_type,
        "period": period,
        "year": int(year),
        "month": int(month) if month is not None else None,
        "total_distance_km": kpi["distance_km"],
        "drive_count": kpi["drive_count"],
        "drive_duration_min": kpi["drive_duration_min"],
        "total_energy_consumed_kwh": total_energy_consumed,
        "avg_wh_per_km": kpi["avg_wh_per_km"],
        "avg_consumption_kwh_per_100km": (
            round(float(kpi["avg_wh_per_km"]) / 10.0, 1)
            if kpi["avg_wh_per_km"] is not None
            else None
        ),
        "range_achievement_pct": range_achievement_pct,
        "total_energy_added_kwh": kpi["energy_added_kwh"],
        "charge_count": kpi["charge_count"],
        "total_charge_cost": kpi["charge_cost"],
        "ice_cost_estimate": kpi["ice_cost_estimate"],
        "savings_vs_ice": kpi["savings_vs_ice"],
        "longest_drive": {
            "drive_id": int(longest_row["id"]),
            "distance_km": round(float(longest_row["distance"]), 2),
            "duration_min": int(longest_row["duration_min"] or 0),
            "start_date_local": _to_local_iso(longest_row["start_date"], timezone),
            "start_address": longest_row["start_addr"],
            "end_address": longest_row["end_addr"],
            "start_address_short": shorten_address(longest_row["start_addr"]),
            "end_address_short": shorten_address(longest_row["end_addr"]),
        }
        if longest_row
        else None,
        "coldest_drive": {
            "drive_id": int(coldest_row["id"]),
            "outside_temp_avg": coldest_row["outside_temp_avg"],
            "distance_km": round(float(coldest_row["distance"]), 2) if coldest_row["distance"] is not None else 0.0,
            "start_date_local": _to_local_iso(coldest_row["start_date"], timezone),
            "start_address": coldest_row["start_addr"],
            "end_address": coldest_row["end_addr"],
            "start_address_short": shorten_address(coldest_row["start_addr"]),
            "end_address_short": shorten_address(coldest_row["end_addr"]),
        }
        if coldest_row
        else None,
        "hottest_drive": {
            "drive_id": int(hottest_row["id"]),
            "outside_temp_avg": hottest_row["outside_temp_avg"],
            "distance_km": round(float(hottest_row["distance"]), 2) if hottest_row["distance"] is not None else 0.0,
            "start_date_local": _to_local_iso(hottest_row["start_date"], timezone),
            "start_address": hottest_row["start_addr"],
            "end_address": hottest_row["end_addr"],
            "start_address_short": shorten_address(hottest_row["start_addr"]),
            "end_address_short": shorten_address(hottest_row["end_addr"]),
        }
        if hottest_row
        else None,
        "max_speed_drive": {
            "drive_id": int(fastest_row["id"]),
            "speed_max": int(fastest_row["speed_max"]),
            "distance_km": round(float(fastest_row["distance"]), 2) if fastest_row["distance"] is not None else 0.0,
            "start_date_local": _to_local_iso(fastest_row["start_date"], timezone),
            "start_address": fastest_row["start_addr"],
            "end_address": fastest_row["end_addr"],
            "start_address_short": shorten_address(fastest_row["start_addr"]),
            "end_address_short": shorten_address(fastest_row["end_addr"]),
        }
        if fastest_row
        else None,
        "most_visited_place": top_place_obj,
        "top_place": top_place_obj,
        "fast_charge_count": fast_cnt,
        "slow_charge_count": slow_cnt,
        "fast_charge_ratio_pct": round((fast_en / tot_en) * 100.0, 1) if tot_en > 0 else 0.0,
        "slow_charge_ratio_pct": round((slow_en / tot_en) * 100.0, 1) if tot_en > 0 else 0.0,
        "sleep_ratio_pct": sleep_ratio_pct,
        "sleep_rate_pct": sleep_ratio_pct,
        "asleep_pct": asleep_pct,
        "offline_pct": offline_pct,
        "asleep_hours": asleep_hours,
        "offline_hours": offline_hours,
        "latest_firmware_version": clean_ota_version(raw_fw) if raw_fw else None,
        "raw_firmware_version": raw_fw,
        "monthly_breakdown": monthly_breakdown,
        "currency": cost_cfg["currency"],
        "currency_symbol": cost_cfg["currency_symbol"],
    }


# ---------------------------------------------------------------------------
# 10. OTA Updates Timeline
# ---------------------------------------------------------------------------


def _format_interval_cn(days_val: float | None) -> str | None:
    """Format a day span cleanly in Chinese, e.g. '1 个月 1 周', '12 天', '1 年 2 个月'."""
    if days_val is None or days_val < 0:
        return None
    d = int(round(days_val))
    if d < 1:
        return "< 1 天"
    if d < 7:
        return f"{d} 天"
    if d < 30:
        weeks = d // 7
        rem_d = d % 7
        return f"{weeks} 周 {rem_d} 天" if rem_d > 0 else f"{weeks} 周"
    if d < 365:
        months = d // 30
        weeks = (d % 30) // 7
        return f"{months} 个月 {weeks} 周" if weeks > 0 else f"{months} 个月"
    years = d // 365
    months = (d % 365) // 30
    return f"{years} 年 {months} 个月" if months > 0 else f"{years} 年"


def get_updates_timeline(
    conn: sqlite3.Connection,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Return chronological OTA firmware update history with interval, range & ambient temp diagnostics."""
    rows = conn.execute(
        """
        SELECT id, version, start_date, end_date
        FROM updates
        WHERE car_id = ?
        ORDER BY start_date DESC
        """,
        (car_id,),
    ).fetchall()

    # Preload charges & drives once for fast in-memory window aggregation per OTA version (zero positions scan)
    charge_rows = conn.execute(
        """
        SELECT start_date, end_date, end_battery_level, end_rated_range_km, charge_energy_added, outside_temp_avg
        FROM charging_processes
        WHERE car_id = ? AND start_date IS NOT NULL
        ORDER BY start_date ASC
        """,
        (car_id,),
    ).fetchall()
    drive_temp_rows = conn.execute(
        """
        SELECT start_date, outside_temp_avg
        FROM drives
        WHERE car_id = ? AND start_date IS NOT NULL AND outside_temp_avg IS NOT NULL
        ORDER BY start_date ASC
        """,
        (car_id,),
    ).fetchall()

    now_utc = datetime.now(_UTC)
    gap_days_list: list[float] = []
    items: list[dict[str, Any]] = []
    # rows are ordered DESC; rows[i-1].start_date is the next newer update's start_date; rows[i+1] is previous older update
    for idx, r in enumerate(rows):
        t1 = _parse_utc(r["start_date"])
        t2 = _parse_utc(r["end_date"])
        dur_min = max(0, int(round((t2 - t1).total_seconds() / 60.0))) if (t1 and t2 and t2 >= t1) else None
        raw_v = r["version"]
        clean_v = clean_ota_version(raw_v)

        win_start = str(r["start_date"] or "")
        win_end = str(rows[idx - 1]["start_date"]) if idx > 0 and rows[idx - 1]["start_date"] else None
        win_end_dt = _parse_utc(win_end) if win_end else now_utc
        service_days: float | None = None
        if t1 and win_end_dt and win_end_dt >= t1:
            service_days = round((win_end_dt - t1).total_seconds() / 86400.0, 1)

        gap_from_prev_days: float | None = None
        prev_version: str | None = None
        if idx + 1 < len(rows):
            prev_raw_v = rows[idx + 1]["version"]
            prev_clean_v = clean_ota_version(prev_raw_v)
            prev_version = prev_clean_v or (str(prev_raw_v).strip() if prev_raw_v else None)
            prev_t = _parse_utc(rows[idx + 1]["start_date"])
            if t1 and prev_t and t1 >= prev_t:
                gap_from_prev_days = round((t1 - prev_t).total_seconds() / 86400.0, 1)
                gap_days_list.append(gap_from_prev_days)

        full_ranges: list[float] = []
        charge_cnt = 0
        charge_temps: list[float] = []
        for cr in charge_rows:
            c_ts = str(cr["start_date"] or "")
            if win_start and c_ts < win_start:
                continue
            if win_end and c_ts >= win_end:
                continue
            if cr["charge_energy_added"] is None or float(cr["charge_energy_added"] or 0.0) > 0:
                charge_cnt += 1
            if cr["outside_temp_avg"] is not None:
                charge_temps.append(float(cr["outside_temp_avg"]))
            if (
                cr["end_battery_level"] is not None
                and int(cr["end_battery_level"]) >= 95
                and cr["end_rated_range_km"] is not None
                and float(cr["end_rated_range_km"]) > 0
            ):
                soc_f = float(cr["end_battery_level"])
                full_ranges.append(float(cr["end_rated_range_km"]) / (soc_f / 100.0))

        drive_temps: list[float] = []
        for dtr in drive_temp_rows:
            d_ts = str(dtr["start_date"] or "")
            if win_start and d_ts < win_start:
                continue
            if win_end and d_ts >= win_end:
                continue
            drive_temps.append(float(dtr["outside_temp_avg"]))

        avg_full_range = round(sum(full_ranges) / len(full_ranges), 1) if full_ranges else None
        temp_pool = drive_temps if drive_temps else charge_temps
        avg_outside_temp = round(sum(temp_pool) / len(temp_pool), 1) if temp_pool else None
        ver_str = clean_v or raw_v or ""
        rn_url = (
            f"https://www.notateslaapp.com/software-updates/version/{ver_str}/release-notes"
            if re.match(r"^\d{4}\.\d+(?:\.\d+)*$", str(ver_str))
            else None
        )

        items.append(
            {
                "id": int(r["id"]),
                "version": clean_v or raw_v,
                "raw_version": raw_v,
                "prev_version": prev_version,
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "start_date_local": _to_local_iso(r["start_date"], timezone),
                "end_date_local": _to_local_iso(r["end_date"], timezone),
                "duration_min": dur_min,
                "gap_from_prev_days": gap_from_prev_days,
                "gap_from_prev_label": _format_interval_cn(gap_from_prev_days),
                "service_days": service_days,
                "service_label": _format_interval_cn(service_days),
                "avg_full_rated_range_km": avg_full_range,
                "avg_outside_temp": avg_outside_temp,
                "temp_sample_count": len(temp_pool),
                "charge_count": charge_cnt,
                "release_notes_url": rn_url,
            }
        )

    avg_gap: float | None = None
    median_gap: float | None = None
    if gap_days_list:
        avg_gap = round(sum(gap_days_list) / len(gap_days_list), 1)
        s_gaps = sorted(gap_days_list)
        mid = len(s_gaps) // 2
        median_gap = (
            round((s_gaps[mid - 1] + s_gaps[mid]) / 2.0, 1)
            if len(s_gaps) % 2 == 0
            else round(s_gaps[mid], 1)
        )

    return {
        "car_id": car_id,
        "total_updates": len(items),
        "current_version": items[0]["version"] if items else None,
        "raw_current_version": items[0]["raw_version"] if items else None,
        "avg_interval_days": avg_gap,
        "avg_interval_label": _format_interval_cn(avg_gap),
        "median_interval_days": median_gap,
        "median_interval_label": _format_interval_cn(median_gap),
        "items": items,
    }


# ---------------------------------------------------------------------------
# 11. Audit Module: State & Wake Timeline, Access Stats, Drain Diagnostics
# ---------------------------------------------------------------------------

TIMELINE_CATEGORY_LABELS: dict[str, str] = {
    "offline": "离线/深睡",
    "asleep": "休眠中",
    "driving": "驾驶中",
    "charging": "充电中",
    "sentry_mode": "哨兵模式",
    "online": "在线待机",
    "ota_update": "OTA 系统更新",
    "short_move": "短时用车/挪车",
    "preheat_prep": "远程预热/出行准备",
    "app_or_external_wake": "App/偶发唤醒（无掉电）",
    "external_wake": "异常外部唤醒",
}

_PREHEAT_PREP_REASONS = frozenset({"is_preconditioning", "is_climate_on", "is_user_present"})
_USER_ACTIVITY_BLOCK_REASONS = frozenset({"is_user_present", "door_open", "trunk_open", "frunk_open", "unlocked"})
_OTA_PRE_MARGIN_MIN = 5.0
_OTA_POST_MARGIN_MIN = 30.0
_MILES_TO_KM_FACTOR = 1.609344


def _is_preheat_prep_wake(block_reasons: Any, summary: Any) -> bool:
    """Return True when a wake event is normal preconditioning/climate prep before driving."""
    reasons = set(_parse_block_reasons(block_reasons))
    if reasons & _PREHEAT_PREP_REASONS:
        return True
    if "started_driving" in str(summary or "").lower():
        return True
    return False


def _load_ota_windows(
    conn: sqlite3.Connection,
    car_id: int,
    win_start_str: str | None = None,
    win_end_str: str | None = None,
) -> list[tuple[datetime, datetime, str]]:
    """Return expanded OTA update windows [(start - 5m, end + 30m, label), ...] for a vehicle."""
    windows: list[tuple[datetime, datetime, str]] = []
    pre_pad = timedelta(minutes=_OTA_PRE_MARGIN_MIN)
    post_pad = timedelta(minutes=_OTA_POST_MARGIN_MIN)
    try:
        rows = conn.execute(
            "SELECT version, start_date, end_date FROM updates WHERE car_id = ? AND start_date IS NOT NULL ORDER BY start_date ASC",
            (car_id,),
        ).fetchall()
        for r in rows:
            s_dt = _parse_utc(r["start_date"])
            if s_dt is None:
                continue
            e_dt = _parse_utc(r["end_date"]) if r["end_date"] else (s_dt + timedelta(minutes=60))
            if e_dt is None or e_dt < s_dt:
                e_dt = s_dt + timedelta(minutes=60)
            ver = clean_ota_version(r["version"]) or str(r["version"] or "OTA")
            windows.append((s_dt - pre_pad, e_dt + post_pad, ver))
    except sqlite3.OperationalError:
        pass
    try:
        st_sql = "SELECT start_date, end_date FROM states WHERE car_id = ? AND state = 'updating' AND start_date IS NOT NULL"
        st_params: list[Any] = [car_id]
        if win_start_str and win_end_str:
            st_sql += " AND start_date <= ? AND (end_date IS NULL OR end_date >= ?)"
            ws_pad = _parse_utc(win_start_str)
            we_pad = _parse_utc(win_end_str)
            st_params.append(_fmt_utc_iso(we_pad + timedelta(hours=1))[:19].replace("T", " ") if we_pad else win_end_str)
            st_params.append(_fmt_utc_iso(ws_pad - timedelta(hours=1))[:19].replace("T", " ") if ws_pad else win_start_str)
        st_rows = conn.execute(st_sql, tuple(st_params)).fetchall()
        for r in st_rows:
            s_dt = _parse_utc(r["start_date"])
            if s_dt is None:
                continue
            e_dt = _parse_utc(r["end_date"]) if r["end_date"] else (s_dt + timedelta(minutes=60))
            if e_dt is None or e_dt < s_dt:
                e_dt = s_dt + timedelta(minutes=60)
            windows.append((s_dt - pre_pad, e_dt + post_pad, "OTA"))
    except sqlite3.OperationalError:
        pass
    return windows


def _match_ota_window(
    cs: datetime,
    ce: datetime,
    summary: Any,
    ota_windows: list[tuple[datetime, datetime, str]],
) -> str | None:
    """Return OTA version/label if the wake interval overlaps an OTA update or reboot window."""
    if "software_update" in str(summary or "").lower():
        for w_s, w_e, ver in ota_windows:
            if cs <= w_e and ce >= w_s and ver != "OTA":
                return ver
        return "OTA"
    for w_s, w_e, ver in ota_windows:
        if cs <= w_e and ce >= w_s:
            return ver
    return None


def _detect_user_activity_for_wake(
    conn: sqlite3.Connection,
    car_id: int,
    cs: datetime,
    ce: datetime,
    block_reasons: list[str],
    summary: Any,
) -> str | None:
    """Detect whether a wake interval corresponds to a short car move or physical user interaction.

    Uses only indexed small-table lookups (drives + telemetry_raw_archives); never full-scans positions.
    Returns a Chinese reason string if user activity/short move is detected, else None.
    """
    reasons_set = set(block_reasons or [])
    if reasons_set & _USER_ACTIVITY_BLOCK_REASONS:
        return "车内/车门交互操作"

    # 1. Check overlapping short drives (including < 0.1 km drives)
    drv_s = (cs - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    drv_e = (ce + timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        drv_row = conn.execute(
            """
            SELECT id, distance FROM drives
            WHERE car_id = ? AND start_date <= ? AND (end_date IS NULL OR end_date >= ?)
            LIMIT 1
            """,
            (car_id, drv_e, drv_s),
        ).fetchone()
        if drv_row is not None:
            dist = float(drv_row["distance"] or 0.0)
            return f"关联短程移动 ({dist:.2f} km)" if dist > 0 else "关联短时用车"
    except sqlite3.OperationalError:
        pass

    # 2. Check indexed telemetry_raw_archives around the wake window
    arch_s = (cs - timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
    arch_e = (ce + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        prev_arch = conn.execute(
            """
            SELECT payload_zlib FROM telemetry_raw_archives
            WHERE car_id = ? AND date < ?
            ORDER BY date DESC LIMIT 1
            """,
            (car_id, arch_s),
        ).fetchone()
        win_archs = conn.execute(
            """
            SELECT payload_zlib FROM telemetry_raw_archives
            WHERE car_id = ? AND date >= ? AND date <= ?
            ORDER BY date ASC LIMIT 24
            """,
            (car_id, arch_s, arch_e),
        ).fetchall()
    except sqlite3.OperationalError:
        return None

    if not win_archs:
        return None

    def _unpack_raw(blob: Any) -> dict[str, Any]:
        if not blob:
            return {}
        try:
            return json.loads(zlib.decompress(blob).decode("utf-8"))
        except Exception:
            return {}

    base_odo_km: float | None = None
    if prev_arch is not None:
        bp = _unpack_raw(prev_arch["payload_zlib"])
        b_odo = (bp.get("vehicle_state") or {}).get("odometer")
        if b_odo is not None:
            try:
                base_odo_km = float(b_odo) * _MILES_TO_KM_FACTOR
            except (TypeError, ValueError):
                base_odo_km = None

    saw_unlock = False
    saw_user_present = False
    saw_door_open = False
    saw_climate = False
    max_odo_delta_km = 0.0
    first_win_odo_km: float | None = None

    for ar in win_archs:
        p = _unpack_raw(ar["payload_zlib"])
        if not p:
            continue
        vs = p.get("vehicle_state") or {}
        cl = p.get("climate_state") or {}
        if vs.get("is_user_present") is True:
            saw_user_present = True
        if vs.get("locked") is False:
            saw_unlock = True
        if any(bool(vs.get(k)) for k in ("df", "dr", "pf", "pr", "ft", "rt")):
            saw_door_open = True
        if cl.get("is_climate_on") is True:
            saw_climate = True
        raw_odo = vs.get("odometer")
        if raw_odo is not None:
            try:
                cur_odo_km = float(raw_odo) * _MILES_TO_KM_FACTOR
                if first_win_odo_km is None:
                    first_win_odo_km = cur_odo_km
                ref_odo = base_odo_km if base_odo_km is not None else first_win_odo_km
                if ref_odo is not None and cur_odo_km > ref_odo:
                    max_odo_delta_km = max(max_odo_delta_km, cur_odo_km - ref_odo)
            except (TypeError, ValueError):
                pass

    tags: list[str] = []
    if max_odo_delta_km >= 0.002:
        tags.append(f"短时挪车 (+{int(round(max_odo_delta_km * 1000))} m)")
    elif saw_unlock and max_odo_delta_km >= 0.0005:
        tags.append(f"短时挪车/解锁 (+{int(round(max_odo_delta_km * 1000))} m)")
    if saw_door_open:
        tags.append("车门/后备箱开启")
    if saw_user_present:
        tags.append("车内有人")
    if saw_unlock and not any("解锁" in t for t in tags):
        tags.append("车辆解锁")
    if saw_climate:
        tags.append("开启空调")

    if tags:
        return " · ".join(tags)
    return None

VEHICLE_DRAIN_CHECKLIST: tuple[dict[str, str], ...] = (
    {
        "key": "keep_accessory_power",
        "title": "保持附件电源开启（Keep Accessory Power On）",
        "description": "2025+ 固件新增开关，开启后即使停车锁车，中控 USB 与 12V 点烟器仍持续供电，车辆难以深度休眠，日均多耗电 2%~5%。",
        "check_path": "车机 → 控制 → 充电 / 附件电源（确认关闭）",
    },
    {
        "key": "summon_standby",
        "title": "召唤待机（Summon Standby）",
        "description": "开启后车辆持续维持视觉与计算模块待机以响应召唤，极易阻止休眠。",
        "check_path": "车机 → 控制 → Autopilot 自动辅助驾驶 → 自定义召唤 → 召唤待机（建议关闭或按地点排除）",
    },
    {
        "key": "weak_wifi_reconnect",
        "title": "地库弱 Wi-Fi 反复重连",
        "description": "地库边缘信号时断时续会导致车机反复尝试握手与拉取 OTA，触发高频唤醒。",
        "check_path": "车机 → Wi-Fi 设置 → 对弱信号热点勾选“行驶中保持连接”关闭或直接忘记该弱热点",
    },
    {
        "key": "third_party_apps",
        "title": "官方第三方授权清理入口",
        "description": "若本程序访问自证日志显示零全量请求但仍频繁出现外部唤醒，多为其他 App/小程序或车联网插件在轮询。",
        "check_path": "Tesla 官网账户 → 安全 → 第三方应用程序管理（移除不再使用的授权，必要时修改账户密码以吊销旧 Token）",
    },
)


def _fmt_utc_iso(dt: datetime) -> str:
    return dt.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_state_timeline(
    conn: sqlite3.Connection,
    hours: int = 24,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Merge states, drives, charging_processes, and wake_audit_events into a normalized timeline."""
    hrs = max(1, min(int(hours), 720))
    end_dt = now_utc.astimezone(_UTC) if now_utc is not None else datetime.now(_UTC)
    start_dt = end_dt - timedelta(hours=hrs)
    win_start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    win_end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    win_start_iso = _fmt_utc_iso(start_dt)
    win_end_iso = _fmt_utc_iso(end_dt)

    intervals: list[dict[str, Any]] = []

    def _clip(ts_s: str | None, ts_e: str | None) -> tuple[datetime, datetime] | None:
        s_d = _parse_utc(ts_s)
        if s_d is None:
            return None
        e_d = _parse_utc(ts_e) if ts_e else end_dt
        if e_d is None:
            e_d = end_dt
        cs = max(start_dt, s_d)
        ce = min(end_dt, e_d)
        if ce <= cs:
            return None
        return cs, ce

    # 1. Drives (also keep pre-window latest drive for parked timeline provenance)
    drive_rows = conn.execute(
        """
        SELECT d.id, d.start_date, d.end_date, d.distance, d.duration_min,
               COALESCE(sg.name, sa.name, sa.display_name) AS start_addr,
               COALESCE(eg.name, ea.name, ea.display_name) AS end_addr,
               eg.name AS end_gf_name
        FROM drives d
        LEFT JOIN addresses sa ON d.start_address_id = sa.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        LEFT JOIN geofences sg ON d.start_geofence_id = sg.id
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        WHERE d.car_id = ?
          AND d.start_date <= ?
          AND (d.end_date IS NULL OR d.end_date >= ?)
        ORDER BY d.start_date ASC
        """,
        (car_id, win_end_str, win_start_str),
    ).fetchall()
    tl_drive_refs: list[tuple[datetime, dict[str, Any]]] = []
    for dr_r in drive_rows:
        dr_end = _parse_utc(dr_r["end_date"] or dr_r["start_date"])
        if dr_end is not None:
            e_gf = str(dr_r["end_gf_name"] or "").strip() or None
            e_raw = str(dr_r["end_addr"] or "").strip() or None
            e_short = e_gf or (shorten_address(e_raw) if e_raw else None)
            tl_drive_refs.append((dr_end, {
                "id": int(dr_r["id"]),
                "end_date": dr_r["end_date"],
                "end_local": _to_local_iso(dr_r["end_date"], timezone),
                "distance_km": round(float(dr_r["distance"] or 0.0), 1),
                "location": e_short,
                "location_full": e_gf or e_raw,
            }))
    # Indexed lookup of the single latest drive ending before window start
    pre_win_drv = conn.execute(
        """
        SELECT d.id, d.start_date, d.end_date, d.distance,
               eg.name AS end_gf_name,
               COALESCE(ea.name, ea.display_name) AS end_addr
        FROM drives d
        LEFT JOIN geofences eg ON d.end_geofence_id = eg.id
        LEFT JOIN addresses ea ON d.end_address_id = ea.id
        WHERE d.car_id = ? AND d.end_date IS NOT NULL AND d.end_date < ?
        ORDER BY d.end_date DESC
        LIMIT 1
        """,
        (car_id, win_start_str),
    ).fetchone()
    if pre_win_drv is not None:
        pd_end = _parse_utc(pre_win_drv["end_date"])
        if pd_end is not None:
            pe_gf = str(pre_win_drv["end_gf_name"] or "").strip() or None
            pe_raw = str(pre_win_drv["end_addr"] or "").strip() or None
            pe_short = pe_gf or (shorten_address(pe_raw) if pe_raw else None)
            tl_drive_refs.append((pd_end, {
                "id": int(pre_win_drv["id"]),
                "end_date": pre_win_drv["end_date"],
                "end_local": _to_local_iso(pre_win_drv["end_date"], timezone),
                "distance_km": round(float(pre_win_drv["distance"] or 0.0), 1),
                "location": pe_short,
                "location_full": pe_gf or pe_raw,
            }))
    tl_drive_refs.sort(key=lambda x: x[0])
    for r in drive_rows:
        clipped = _clip(r["start_date"], r["end_date"])
        if clipped is None:
            continue
        cs, ce = clipped
        dur_min = round((ce - cs).total_seconds() / 60.0, 1)
        dist = round(float(r["distance"] or 0.0), 1)
        s_a = r["start_addr"] or "起点"
        e_a = r["end_addr"] or "终点"
        intervals.append(
            {
                "start": _fmt_utc_iso(cs),
                "end": _fmt_utc_iso(ce),
                "start_local": _to_local_iso(_fmt_utc_iso(cs), timezone),
                "end_local": _to_local_iso(_fmt_utc_iso(ce), timezone),
                "duration_min": dur_min,
                "category": "driving",
                "label": TIMELINE_CATEGORY_LABELS["driving"],
                "detail": f"{s_a} → {e_a} ({dist} km)",
                "is_suspected_external": False,
                "battery_delta": None,
                "usable_delta": None,
                "_priority": 3,
            }
        )

    # 2. Charging processes
    charge_rows = conn.execute(
        """
        SELECT cp.id, cp.start_date, cp.end_date, cp.charge_energy_added,
               cp.start_battery_level, cp.end_battery_level,
               cp.start_rated_range_km, cp.end_rated_range_km,
               COALESCE(g.name, a.name, a.display_name) AS loc_name
        FROM charging_processes cp
        LEFT JOIN addresses a ON cp.address_id = a.id
        LEFT JOIN geofences g ON cp.geofence_id = g.id
        WHERE cp.car_id = ?
          AND cp.start_date <= ?
          AND (cp.end_date IS NULL OR cp.end_date >= ?)
        ORDER BY cp.start_date ASC
        """,
        (car_id, win_end_str, win_start_str),
    ).fetchall()
    charge_cp_list: list[dict[str, Any]] = []
    for r in charge_rows:
        clipped = _clip(r["start_date"], r["end_date"])
        if clipped is None:
            continue
        cs, ce = clipped
        dur_min = round((ce - cs).total_seconds() / 60.0, 1)
        kwh = round(float(r["charge_energy_added"] or 0.0), 1)
        bat_delta = (
            int(r["end_battery_level"]) - int(r["start_battery_level"])
            if (r["start_battery_level"] is not None and r["end_battery_level"] is not None)
            else None
        )
        # Fetch first/last usable_battery_level & rated range from charges table for exact anchor
        cp_start_usable: int | None = None
        cp_end_usable: int | None = None
        cp_start_range: float | None = round(float(r["start_rated_range_km"]), 2) if r["start_rated_range_km"] is not None else None
        cp_end_range: float | None = round(float(r["end_rated_range_km"]), 2) if r["end_rated_range_km"] is not None else None
        try:
            ch_first = conn.execute(
                """
                SELECT usable_battery_level, rated_battery_range_km
                FROM charges
                WHERE charging_process_id = ? AND usable_battery_level IS NOT NULL
                ORDER BY date ASC, id ASC
                LIMIT 1
                """,
                (r["id"],),
            ).fetchone()
            ch_last = conn.execute(
                """
                SELECT usable_battery_level, rated_battery_range_km
                FROM charges
                WHERE charging_process_id = ? AND usable_battery_level IS NOT NULL
                ORDER BY date DESC, id DESC
                LIMIT 1
                """,
                (r["id"],),
            ).fetchone()
            if ch_first is not None:
                cp_start_usable = int(ch_first["usable_battery_level"])
                if cp_start_range is None and ch_first["rated_battery_range_km"] is not None:
                    cp_start_range = round(float(ch_first["rated_battery_range_km"]), 2)
            if ch_last is not None:
                cp_end_usable = int(ch_last["usable_battery_level"])
                if cp_end_range is None and ch_last["rated_battery_range_km"] is not None:
                    cp_end_range = round(float(ch_last["rated_battery_range_km"]), 2)
        except sqlite3.OperationalError:
            pass
        raw_cs = _parse_utc(r["start_date"])
        raw_ce = _parse_utc(r["end_date"]) if r["end_date"] else end_dt
        charge_cp_list.append(
            {
                "cs": cs,
                "ce": ce,
                "covers_full_start": raw_cs is not None and raw_cs >= start_dt,
                "covers_full_end": raw_ce is not None and r["end_date"] is not None and raw_ce <= end_dt,
                "start_battery_level": int(r["start_battery_level"]) if r["start_battery_level"] is not None else None,
                "end_battery_level": int(r["end_battery_level"]) if r["end_battery_level"] is not None else None,
                "start_usable_battery_level": cp_start_usable,
                "end_usable_battery_level": cp_end_usable,
                "start_rated_range_km": cp_start_range,
                "end_rated_range_km": cp_end_range,
            }
        )
        loc = r["loc_name"] or "充电站"
        intervals.append(
            {
                "start": _fmt_utc_iso(cs),
                "end": _fmt_utc_iso(ce),
                "start_local": _to_local_iso(_fmt_utc_iso(cs), timezone),
                "end_local": _to_local_iso(_fmt_utc_iso(ce), timezone),
                "duration_min": dur_min,
                "category": "charging",
                "label": TIMELINE_CATEGORY_LABELS["charging"],
                "detail": f"{loc} (+{kwh} kWh)",
                "is_suspected_external": False,
                "battery_delta": bat_delta,
                "usable_delta": (
                    cp_end_usable - cp_start_usable
                    if (cp_start_usable is not None and cp_end_usable is not None)
                    else None
                ),
                "_priority": 3,
            }
        )

    # 3. External wake & sleep_blocked events from wake_audit_events
    #    Graded with exemptions: ota_update / preheat_prep / short_move / neutral / severe
    external_wake_count = 0
    neutral_wake_count = 0
    severe_wake_count = 0
    preheat_prep_count = 0
    ota_wake_count = 0
    short_move_wake_count = 0
    tz_obj = _get_tz(timezone)
    ota_windows = _load_ota_windows(conn, car_id, win_start_str, win_end_str)
    try:
        wake_rows = conn.execute(
            """
            SELECT id, event_type, start_time, end_time, duration_min,
                   start_battery_level, end_battery_level,
                   start_usable_battery_level, end_usable_battery_level,
                   block_reasons, is_suspected_external, summary
            FROM wake_audit_events
            WHERE car_id = ?
              AND REPLACE(start_time, 'T', ' ') <= ?
              AND (end_time IS NULL OR REPLACE(end_time, 'T', ' ') >= ?)
            ORDER BY start_time ASC
            """,
            (car_id, win_end_str + ".999999", win_start_str),
        ).fetchall()
    except sqlite3.OperationalError:
        wake_rows = []

    raw_wakes: list[dict[str, Any]] = []
    for r in wake_rows:
        ev_type = str(r["event_type"] or "")
        if ev_type != "external_wake" and not bool(r["is_suspected_external"]):
            continue
        s_d = _parse_utc(r["start_time"])
        if s_d is None:
            continue
        e_d = _parse_utc(r["end_time"]) if r["end_time"] else min(end_dt, s_d + timedelta(minutes=max(1.0, float(r["duration_min"] or 5.0))))
        if e_d is None or e_d <= s_d:
            e_d = s_d + timedelta(minutes=1)
        cs = max(start_dt, s_d)
        ce = min(end_dt, e_d)
        if ce <= cs:
            continue
        dur_min = round((ce - cs).total_seconds() / 60.0, 1)
        b_delta = (
            round(float(r["end_battery_level"]) - float(r["start_battery_level"]), 1)
            if (r["start_battery_level"] is not None and r["end_battery_level"] is not None)
            else None
        )
        u_delta = (
            round(float(r["end_usable_battery_level"]) - float(r["start_usable_battery_level"]), 1)
            if (r["start_usable_battery_level"] is not None and r["end_usable_battery_level"] is not None)
            else None
        )
        parsed_br = _parse_block_reasons(r["block_reasons"])
        ota_ver = _match_ota_window(s_d, e_d, r["summary"], ota_windows)
        is_prep = False if ota_ver else _is_preheat_prep_wake(r["block_reasons"], r["summary"])
        user_act = (
            None
            if (ota_ver or is_prep)
            else _detect_user_activity_for_wake(conn, car_id, s_d, e_d, parsed_br, r["summary"])
        )
        raw_wakes.append(
            {
                "cs": cs,
                "ce": ce,
                "dur_min": dur_min,
                "b_delta": b_delta,
                "u_delta": u_delta,
                "s_bat": int(round(float(r["start_battery_level"]))) if r["start_battery_level"] is not None else None,
                "e_bat": int(round(float(r["end_battery_level"]))) if r["end_battery_level"] is not None else None,
                "s_usable": int(round(float(r["start_usable_battery_level"]))) if r["start_usable_battery_level"] is not None else None,
                "e_usable": int(round(float(r["end_usable_battery_level"]))) if r["end_usable_battery_level"] is not None else None,
                "block_reasons": parsed_br,
                "summary": r["summary"],
                "local_hour": cs.astimezone(tz_obj).hour,
                "ota_ver": ota_ver,
                "is_preheat_prep": is_prep,
                "user_activity": user_act,
            }
        )

    unattributed_wakes = [
        rw for rw in raw_wakes
        if not rw["ota_ver"] and not rw["is_preheat_prep"] and not rw["user_activity"]
    ]
    for rw in raw_wakes:
        cs = rw["cs"]
        ce = rw["ce"]
        dur_min = rw["dur_min"]
        b_delta = rw["b_delta"]
        u_delta = rw["u_delta"]
        if rw["ota_ver"]:
            ota_wake_count += 1
            ver_tag = f" {rw['ota_ver']}" if rw["ota_ver"] != "OTA" else ""
            w_detail = f"OTA 系统更新{ver_tag}（含安装前准备与升级后重启待睡窗口），不计入异常唤醒"
            intervals.append(
                {
                    "start": _fmt_utc_iso(cs),
                    "end": _fmt_utc_iso(ce),
                    "start_local": _to_local_iso(_fmt_utc_iso(cs), timezone),
                    "end_local": _to_local_iso(_fmt_utc_iso(ce), timezone),
                    "duration_min": dur_min,
                    "category": "ota_update",
                    "label": TIMELINE_CATEGORY_LABELS["ota_update"],
                    "detail": w_detail,
                    "is_suspected_external": False,
                    "is_neutral_wake": True,
                    "is_preheat_prep": False,
                    "start_battery_level": rw["s_bat"],
                    "end_battery_level": rw["e_bat"],
                    "start_usable_battery_level": rw["s_usable"],
                    "end_usable_battery_level": rw["e_usable"],
                    "battery_delta": b_delta,
                    "usable_delta": u_delta,
                    "_priority": 4,
                }
            )
            continue

        if rw["is_preheat_prep"]:
            preheat_prep_count += 1
            reason_zh_map = {
                "is_preconditioning": "电池/车厢预热",
                "is_climate_on": "远程空调",
                "is_user_present": "车内有人",
            }
            prep_tags = [reason_zh_map[k] for k in rw["block_reasons"] if k in reason_zh_map]
            if "started_driving" in str(rw["summary"] or "").lower():
                prep_tags.append("随后发车")
            w_detail = f"正常出行准备（{' · '.join(prep_tags) if prep_tags else '预热/准备'}），不计入异常唤醒"
            intervals.append(
                {
                    "start": _fmt_utc_iso(cs),
                    "end": _fmt_utc_iso(ce),
                    "start_local": _to_local_iso(_fmt_utc_iso(cs), timezone),
                    "end_local": _to_local_iso(_fmt_utc_iso(ce), timezone),
                    "duration_min": dur_min,
                    "category": "preheat_prep",
                    "label": TIMELINE_CATEGORY_LABELS["preheat_prep"],
                    "detail": w_detail,
                    "is_suspected_external": False,
                    "is_neutral_wake": True,
                    "is_preheat_prep": True,
                    "start_battery_level": rw["s_bat"],
                    "end_battery_level": rw["e_bat"],
                    "start_usable_battery_level": rw["s_usable"],
                    "end_usable_battery_level": rw["e_usable"],
                    "battery_delta": b_delta,
                    "usable_delta": u_delta,
                    "_priority": 4,
                }
            )
            continue

        if rw["user_activity"]:
            short_move_wake_count += 1
            w_detail = f"正常用车/挪车（{rw['user_activity']}），不计入异常外部唤醒"
            intervals.append(
                {
                    "start": _fmt_utc_iso(cs),
                    "end": _fmt_utc_iso(ce),
                    "start_local": _to_local_iso(_fmt_utc_iso(cs), timezone),
                    "end_local": _to_local_iso(_fmt_utc_iso(ce), timezone),
                    "duration_min": dur_min,
                    "category": "short_move",
                    "label": TIMELINE_CATEGORY_LABELS["short_move"],
                    "detail": w_detail,
                    "is_suspected_external": False,
                    "is_neutral_wake": True,
                    "is_preheat_prep": False,
                    "start_battery_level": rw["s_bat"],
                    "end_battery_level": rw["e_bat"],
                    "start_usable_battery_level": rw["s_usable"],
                    "end_usable_battery_level": rw["e_usable"],
                    "battery_delta": b_delta,
                    "usable_delta": u_delta,
                    "_priority": 4,
                }
            )
            continue

        same_24h = sum(1 for o in unattributed_wakes if abs((o["cs"] - cs).total_seconds()) <= 86400)
        is_late_night = 0 <= rw["local_hour"] < 6
        has_soc_drop = b_delta is not None and b_delta <= -1.0
        is_severe = same_24h > 2 or dur_min > 15.0 or is_late_night or has_soc_drop
        external_wake_count += 1
        if is_severe:
            severe_wake_count += 1
            w_cat = "external_wake"
            w_label = TIMELINE_CATEGORY_LABELS["external_wake"]
            w_detail = rw["summary"] or "异常外部唤醒（高频/深夜/长时或伴随掉电）"
        else:
            neutral_wake_count += 1
            w_cat = "app_or_external_wake"
            w_label = TIMELINE_CATEGORY_LABELS["app_or_external_wake"]
            w_detail = "偶发短时唤醒（≤15 分钟、白天、无掉电），通常为官方 App 或云端查询"
        intervals.append(
            {
                "start": _fmt_utc_iso(cs),
                "end": _fmt_utc_iso(ce),
                "start_local": _to_local_iso(_fmt_utc_iso(cs), timezone),
                "end_local": _to_local_iso(_fmt_utc_iso(ce), timezone),
                "duration_min": dur_min,
                "category": w_cat,
                "label": w_label,
                "detail": w_detail,
                "is_suspected_external": is_severe,
                "is_neutral_wake": not is_severe,
                "is_preheat_prep": False,
                "start_battery_level": rw["s_bat"],
                "end_battery_level": rw["e_bat"],
                "start_usable_battery_level": rw["s_usable"],
                "end_usable_battery_level": rw["e_usable"],
                "battery_delta": b_delta,
                "usable_delta": u_delta,
                "_priority": 4,
            }
        )

    # 4. States table intervals
    state_rows = conn.execute(
        """
        SELECT state, start_date, end_date
        FROM states
        WHERE car_id = ?
          AND start_date <= ?
          AND (end_date IS NULL OR end_date >= ?)
        ORDER BY start_date ASC
        """,
        (car_id, win_end_str, win_start_str),
    ).fetchall()
    state_map = {
        "driving": "driving",
        "charging": "charging",
        "suspending": "online",
        "suspended": "online",
        "asleep": "asleep",
        "offline": "offline",
        "online": "online",
        "updating": "ota_update",
    }
    for r in state_rows:
        clipped = _clip(r["start_date"], r["end_date"])
        if clipped is None:
            continue
        cs, ce = clipped
        raw_st = str(r["state"] or "online").strip().lower()
        cat = state_map.get(raw_st, "online")
        detail_str = f"状态: {raw_st}"
        if cat == "online" and _match_ota_window(cs, ce, "", ota_windows):
            cat = "ota_update"
            detail_str = f"OTA 升级及重启待睡窗口 ({raw_st})"
        dur_min = round((ce - cs).total_seconds() / 60.0, 1)
        intervals.append(
            {
                "start": _fmt_utc_iso(cs),
                "end": _fmt_utc_iso(ce),
                "start_local": _to_local_iso(_fmt_utc_iso(cs), timezone),
                "end_local": _to_local_iso(_fmt_utc_iso(ce), timezone),
                "duration_min": dur_min,
                "category": cat,
                "label": TIMELINE_CATEGORY_LABELS.get(cat, cat),
                "detail": detail_str,
                "is_suspected_external": False,
                "battery_delta": None,
                "usable_delta": None,
                "_priority": 1,
            }
        )

    intervals.sort(key=lambda x: (x["start"], -x["_priority"]))

    # Separate overlay events (external wakes / preheat_prep / short_move / ota wake overlays) from base states
    # so base states NEVER overlap and sum strictly <= (hours * 60) minutes.
    _OVERLAY_WAKE_CATS = {"external_wake", "app_or_external_wake", "preheat_prep", "short_move"}
    overlay_events: list[dict[str, Any]] = []
    base_raw: list[tuple[datetime, datetime, int, dict[str, Any]]] = []
    for idx, item in enumerate(intervals):
        prio = int(item.pop("_priority", 1))
        if item.get("category") in _OVERLAY_WAKE_CATS or (item.get("category") == "ota_update" and prio == 4):
            overlay_events.append(item)
            continue
        s_d = _parse_utc(item["start"])
        e_d = _parse_utc(item["end"])
        if s_d is None or e_d is None or e_d <= s_d:
            continue
        # Newer state row (higher idx) wins ties within the same priority tier
        base_raw.append((s_d, e_d, prio * 100000 + idx, item))

    flat_base = _flatten_non_overlapping_segments(base_raw, start_dt, end_dt)

    # Split real/inferred sentry_mode out of online segments with strict duration conservation
    try:
        tl_pos_cols = {
            (r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(positions)").fetchall()
        }
    except sqlite3.OperationalError:
        tl_pos_cols = set()
    tl_has_sentry_col = "sentry_mode" in tl_pos_cols

    drain_sentry_windows: list[tuple[datetime, datetime, bool]] = []
    if any(str(p.get("category")) == "online" for _, _, p in flat_base):
        try:
            drain_days = max(30, int(math.ceil(hrs / 24.0)) + 2)
            drain_res = get_parked_drain(
                conn,
                car_id=car_id,
                timezone=timezone,
                limit=0,
                days=drain_days,
            )
            for ev in drain_res.get("events", []):
                if ev.get("breakdown_cause") != "sentry_mode":
                    continue
                ev_s = _parse_utc(ev.get("start_date"))
                ev_e = _parse_utc(ev.get("end_date"))
                if ev_s is not None and ev_e is not None and ev_e > ev_s:
                    drain_sentry_windows.append((ev_s, ev_e, bool(ev.get("sentry_inferred"))))
        except Exception:
            drain_sentry_windows = []

    def _split_online_slice_by_spans(
        cs: datetime,
        ce: datetime,
        payload: dict[str, Any],
        spans: list[tuple[datetime, datetime, str]],
    ) -> list[tuple[datetime, datetime, dict[str, Any]]]:
        clipped_spans: list[tuple[datetime, datetime, str]] = []
        for ss, se, det in sorted(spans, key=lambda x: x[0]):
            s_c = max(cs, ss)
            e_c = min(ce, se)
            if e_c <= s_c:
                continue
            if clipped_spans and s_c <= clipped_spans[-1][1] and det == clipped_spans[-1][2]:
                prev_s, prev_e, prev_d = clipped_spans[-1]
                clipped_spans[-1] = (prev_s, max(prev_e, e_c), prev_d)
            elif clipped_spans and s_c < clipped_spans[-1][1]:
                s_c = clipped_spans[-1][1]
                if e_c > s_c:
                    clipped_spans.append((s_c, e_c, det))
            else:
                clipped_spans.append((s_c, e_c, det))

        if not clipped_spans:
            return [(cs, ce, payload)]

        out: list[tuple[datetime, datetime, dict[str, Any]]] = []
        cursor = cs
        for s_c, e_c, det in clipped_spans:
            if (s_c - cursor).total_seconds() > 2.0:
                rem_p = dict(payload)
                rem_p["category"] = "online"
                rem_p["label"] = TIMELINE_CATEGORY_LABELS["online"]
                out.append((cursor, s_c, rem_p))
            else:
                s_c = cursor
            s_p = dict(payload)
            s_p["category"] = "sentry_mode"
            s_p["label"] = TIMELINE_CATEGORY_LABELS["sentry_mode"]
            s_p["detail"] = det
            out.append((s_c, e_c, s_p))
            cursor = e_c

        if (ce - cursor).total_seconds() > 2.0:
            tail_p = dict(payload)
            tail_p["category"] = "online"
            tail_p["label"] = TIMELINE_CATEGORY_LABELS["online"]
            out.append((cursor, ce, tail_p))
        elif out:
            prev_s, _, prev_p = out[-1]
            out[-1] = (prev_s, ce, prev_p)
        return out

    def _split_online_by_telemetry_or_drain(
        flat_items: list[tuple[datetime, datetime, dict[str, Any]]],
    ) -> list[tuple[datetime, datetime, dict[str, Any]]]:
        result: list[tuple[datetime, datetime, dict[str, Any]]] = []
        for cs, ce, payload in flat_items:
            if str(payload.get("category")) != "online":
                result.append((cs, ce, payload))
                continue

            # Priority 1: real telemetry sentry_mode = 1 in positions
            real_spans: list[tuple[datetime, datetime, str]] = []
            has_any_real_sentry = False
            if tl_has_sentry_col:
                try:
                    cs_str = cs.strftime("%Y-%m-%d %H:%M:%S")
                    ce_str = ce.strftime("%Y-%m-%d %H:%M:%S.%f")
                    s_rows = conn.execute(
                        """
                        SELECT date, sentry_mode
                        FROM positions
                        WHERE car_id = ? AND date >= ? AND date <= ? AND sentry_mode IS NOT NULL
                        ORDER BY date ASC
                        """,
                        (car_id, cs_str, ce_str),
                    ).fetchall()
                except sqlite3.OperationalError:
                    s_rows = []
                if s_rows:
                    has_any_real_sentry = True
                    pts: list[tuple[datetime, int]] = []
                    for sr in s_rows:
                        r_dt = _parse_utc(sr["date"])
                        if r_dt is not None:
                            pts.append((r_dt, 1 if int(sr["sentry_mode"] or 0) else 0))
                    if pts:
                        run_val = pts[0][1]
                        run_start = cs if run_val == 1 else pts[0][0]
                        for i in range(1, len(pts)):
                            p_dt, p_val = pts[i]
                            if p_val != run_val:
                                if run_val == 1:
                                    real_spans.append((run_start, p_dt, "哨兵模式运行中（实测标记）"))
                                run_val = p_val
                                run_start = p_dt
                        if run_val == 1:
                            real_spans.append((run_start, ce, "哨兵模式运行中（实测标记）"))

            if has_any_real_sentry:
                if real_spans:
                    result.extend(_split_online_slice_by_spans(cs, ce, payload, real_spans))
                else:
                    result.append((cs, ce, payload))
                continue

            # Priority 2: align with get_parked_drain() sentry_mode events (incl. historical inference)
            drain_spans: list[tuple[datetime, datetime, str]] = []
            for ev_s, ev_e, is_inf in drain_sentry_windows:
                if ev_e <= cs or ev_s >= ce:
                    continue
                det = (
                    "哨兵模式运行中（历史功率推算）"
                    if is_inf
                    else "哨兵模式运行中（与掉电归因对齐）"
                )
                drain_spans.append((ev_s, ev_e, det))
            if drain_spans:
                result.extend(_split_online_slice_by_spans(cs, ce, payload, drain_spans))
            else:
                result.append((cs, ce, payload))
        return result

    flat_base = _split_online_by_telemetry_or_drain(flat_base)

    # Preload charges points in [start_dt - 30d, end_dt + 120s] once to eliminate N+1 temp B-tree sorts
    _ch_fields = ("battery_level", "usable_battery_level", "rated_battery_range_km")
    _ch_ts_map: dict[str, list[datetime]] = {f: [] for f in _ch_fields}
    _ch_val_map: dict[str, list[Any]] = {f: [] for f in _ch_fields}
    try:
        ch_lo_str = (start_dt - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        ch_hi_str = (end_dt + timedelta(seconds=125)).strftime("%Y-%m-%d %H:%M:%S.%f")
        ch_pre_rows = conn.execute(
            """
            SELECT ch.date, ch.battery_level, ch.usable_battery_level, ch.rated_battery_range_km
            FROM charges ch
            JOIN charging_processes cp ON ch.charging_process_id = cp.id
            WHERE cp.car_id = ? AND ch.date >= ? AND ch.date <= ?
            ORDER BY ch.date ASC
            """,
            (car_id, ch_lo_str, ch_hi_str),
        ).fetchall()
        # Ensure we also have the latest charge point prior to ch_lo_str if any
        ch_prior = conn.execute(
            """
            SELECT ch.date, ch.battery_level, ch.usable_battery_level, ch.rated_battery_range_km
            FROM charges ch
            JOIN charging_processes cp ON ch.charging_process_id = cp.id
            WHERE cp.car_id = ? AND ch.date < ?
            ORDER BY ch.date DESC
            LIMIT 1
            """,
            (car_id, ch_lo_str),
        ).fetchone()
        all_ch_rows = ([ch_prior] if ch_prior is not None else []) + list(ch_pre_rows)
        for cr in all_ch_rows:
            c_dt = _parse_utc(cr["date"])
            if c_dt is None:
                continue
            for f in _ch_fields:
                v = cr[f]
                if v is not None:
                    _ch_ts_map[f].append(c_dt)
                    _ch_val_map[f].append(v)
    except sqlite3.OperationalError:
        pass

    def _charge_anchor_le(field: str, ts_hi: datetime) -> tuple[datetime, Any] | None:
        ts_list = _ch_ts_map.get(field)
        if not ts_list:
            return None
        idx = bisect.bisect_right(ts_list, ts_hi) - 1
        if idx >= 0:
            return ts_list[idx], _ch_val_map[field][idx]
        return None

    def _charge_anchor_gt_le(field: str, ts_lo: datetime, ts_hi: datetime) -> tuple[datetime, Any] | None:
        ts_list = _ch_ts_map.get(field)
        if not ts_list:
            return None
        idx = bisect.bisect_right(ts_list, ts_lo)
        if idx < len(ts_list) and ts_list[idx] <= ts_hi:
            return ts_list[idx], _ch_val_map[field][idx]
        return None

    def _pos_single_le(field: str, bound_a: str) -> tuple[datetime, Any] | None:
        r_pos = conn.execute(
            f"""
            SELECT date, {field} AS val
            FROM positions
            WHERE car_id = ? AND date <= ? AND {field} IS NOT NULL
            ORDER BY date DESC
            LIMIT 1
            """,
            (car_id, bound_a),
        ).fetchone()
        if r_pos is not None and r_pos["val"] is not None:
            r_dt = _parse_utc(r_pos["date"])
            if r_dt is not None:
                return r_dt, r_pos["val"]
        return None

    def _pos_single_gt_le(field: str, bound_a: str, bound_b: str) -> tuple[datetime, Any] | None:
        r_pos = conn.execute(
            f"""
            SELECT date, {field} AS val
            FROM positions
            WHERE car_id = ? AND date > ? AND date <= ? AND {field} IS NOT NULL
            ORDER BY date ASC
            LIMIT 1
            """,
            (car_id, bound_a, bound_b),
        ).fetchone()
        if r_pos is not None and r_pos["val"] is not None:
            r_dt = _parse_utc(r_pos["date"])
            if r_dt is not None:
                return r_dt, r_pos["val"]
        return None

    def _pick_pair(
        c1: tuple[datetime, Any] | None,
        c2: tuple[datetime, Any] | None,
        pick_latest: bool,
    ) -> tuple[datetime, Any] | None:
        if c1 is None:
            return c2
        if c2 is None:
            return c1
        if pick_latest:
            return c1 if c1[0] >= c2[0] else c2
        return c1 if c1[0] <= c2[0] else c2

    def _anchor_bundle_at(
        ts_dt: datetime,
        allow_forward_from: datetime | None = None,
        need_fields: tuple[str, ...] = _ch_fields,
    ) -> dict[str, int | float | None]:
        ts_exact_dt = ts_dt + timedelta(seconds=2)
        ts_exact_plus = ts_exact_dt.strftime("%Y-%m-%d %H:%M:%S.%f")
        fwd_end_dt = ts_dt + timedelta(seconds=120)
        fwd_end = fwd_end_dt.strftime("%Y-%m-%d %H:%M:%S.%f")

        pos_le: dict[str, tuple[datetime, Any] | None] = {f: None for f in need_fields}
        try:
            # One combined indexed query covers all 3 fields in the common case
            p_rows = conn.execute(
                """
                SELECT date, battery_level, usable_battery_level, rated_battery_range_km
                FROM positions
                WHERE car_id = ? AND date <= ?
                ORDER BY date DESC
                LIMIT 10
                """,
                (car_id, ts_exact_plus),
            ).fetchall()
            for pr in p_rows:
                p_dt = _parse_utc(pr["date"])
                if p_dt is None:
                    continue
                for f in need_fields:
                    if pos_le[f] is None and pr[f] is not None:
                        pos_le[f] = (p_dt, pr[f])
                if all(pos_le[f] is not None for f in need_fields):
                    break
            # Fallback single-field lookup only if any field was NULL in all 10 recent frames
            for f in need_fields:
                if pos_le[f] is None:
                    pos_le[f] = _pos_single_le(f, ts_exact_plus)
        except sqlite3.OperationalError:
            return {f: None for f in need_fields}

        out_vals: dict[str, int | float | None] = {}
        fwd_pos_cache: list[Any] | None = None

        def _get_fwd_pos(field: str) -> tuple[datetime, Any] | None:
            nonlocal fwd_pos_cache
            if fwd_pos_cache is None:
                try:
                    fwd_pos_cache = conn.execute(
                        """
                        SELECT date, battery_level, usable_battery_level, rated_battery_range_km
                        FROM positions
                        WHERE car_id = ? AND date > ? AND date <= ?
                        ORDER BY date ASC
                        LIMIT 10
                        """,
                        (car_id, ts_exact_plus, fwd_end),
                    ).fetchall()
                except sqlite3.OperationalError:
                    fwd_pos_cache = []
            for pr in fwd_pos_cache:
                if pr[field] is not None:
                    p_dt = _parse_utc(pr["date"])
                    if p_dt is not None:
                        return p_dt, pr[field]
            return _pos_single_gt_le(field, ts_exact_plus, fwd_end)

        for f in need_fields:
            best = _pick_pair(pos_le[f], _charge_anchor_le(f, ts_exact_dt), pick_latest=True)
            as_float = f == "rated_battery_range_km"
            conv = (lambda v: round(float(v), 2)) if as_float else (lambda v: int(v))
            if best is not None:
                if allow_forward_from is not None and best[0] < allow_forward_from:
                    fwd_best = _pick_pair(
                        _get_fwd_pos(f),
                        _charge_anchor_gt_le(f, ts_exact_dt, fwd_end_dt),
                        pick_latest=False,
                    )
                    if fwd_best is not None:
                        out_vals[f] = conv(fwd_best[1])
                        continue
                out_vals[f] = conv(best[1])
            else:
                fwd_best = _pick_pair(
                    _get_fwd_pos(f),
                    _charge_anchor_gt_le(f, ts_exact_dt, fwd_end_dt),
                    pick_latest=False,
                )
                out_vals[f] = conv(fwd_best[1]) if fwd_best is not None else None
        return out_vals

    def _anchor_value_at(
        ts_dt: datetime,
        field: str,
        allow_forward_from: datetime | None = None,
        as_float: bool = False,
    ) -> int | float | None:
        return _anchor_bundle_at(ts_dt, allow_forward_from=allow_forward_from, need_fields=(field,)).get(field)

    tl_drive_end_ts = [d_end_dt for d_end_dt, _ in tl_drive_refs]

    clean_base_intervals: list[dict[str, Any]] = []
    cat_minutes: dict[str, float] = {
        k: 0.0
        for k in TIMELINE_CATEGORY_LABELS
        if k not in {"external_wake", "app_or_external_wake", "preheat_prep", "short_move"}
    }
    prev_ce: datetime | None = None
    prev_end_bat: int | None = None
    prev_end_usable: int | None = None
    prev_end_range: float | None = None
    for cs, ce, payload in flat_base:
        dur_min = round((ce - cs).total_seconds() / 60.0, 1)
        if dur_min <= 0:
            continue
        cat = str(payload["category"])
        cat_minutes[cat] = cat_minutes.get(cat, 0.0) + dur_min
        s_iso = _fmt_utc_iso(cs)
        e_iso = _fmt_utc_iso(ce)

        matched_cp: dict[str, Any] | None = None
        if cat == "charging":
            for cp_info in charge_cp_list:
                if (
                    cp_info["covers_full_start"]
                    and abs((cp_info["cs"] - cs).total_seconds()) <= 5.0
                    and abs((cp_info["ce"] - ce).total_seconds()) <= 5.0
                ):
                    matched_cp = cp_info
                    break

        # Share exact boundary anchor with immediately preceding slice for mathematical continuity
        can_reuse_prev = prev_ce is not None and abs((cs - prev_ce).total_seconds()) <= 1.0
        need_s_fields: list[str] = []
        s_bat: int | None = None
        s_usable: int | None = None
        s_range: float | None = None

        if matched_cp is not None and matched_cp["start_battery_level"] is not None:
            s_bat = int(matched_cp["start_battery_level"])
        elif can_reuse_prev and prev_end_bat is not None:
            s_bat = prev_end_bat
        else:
            need_s_fields.append("battery_level")

        if matched_cp is not None and matched_cp["start_usable_battery_level"] is not None:
            s_usable = int(matched_cp["start_usable_battery_level"])
        elif can_reuse_prev and prev_end_usable is not None:
            s_usable = prev_end_usable
        else:
            need_s_fields.append("usable_battery_level")

        if matched_cp is not None and matched_cp["start_rated_range_km"] is not None:
            s_range = float(matched_cp["start_rated_range_km"])
        elif can_reuse_prev and prev_end_range is not None:
            s_range = prev_end_range
        else:
            need_s_fields.append("rated_battery_range_km")

        if need_s_fields:
            s_bundle = _anchor_bundle_at(cs, need_fields=tuple(need_s_fields))
            if "battery_level" in need_s_fields and s_bundle.get("battery_level") is not None:
                s_bat = int(s_bundle["battery_level"])  # type: ignore[arg-type]
            if "usable_battery_level" in need_s_fields and s_bundle.get("usable_battery_level") is not None:
                s_usable = int(s_bundle["usable_battery_level"])  # type: ignore[arg-type]
            if "rated_battery_range_km" in need_s_fields and s_bundle.get("rated_battery_range_km") is not None:
                s_range = float(s_bundle["rated_battery_range_km"])  # type: ignore[arg-type]

        need_e_fields: list[str] = []
        e_bat: int | None = None
        e_usable: int | None = None
        e_range: float | None = None

        if matched_cp is not None and matched_cp["covers_full_end"] and matched_cp["end_battery_level"] is not None:
            e_bat = int(matched_cp["end_battery_level"])
        else:
            need_e_fields.append("battery_level")

        if matched_cp is not None and matched_cp["covers_full_end"] and matched_cp["end_usable_battery_level"] is not None:
            e_usable = int(matched_cp["end_usable_battery_level"])
        else:
            need_e_fields.append("usable_battery_level")

        if matched_cp is not None and matched_cp["covers_full_end"] and matched_cp["end_rated_range_km"] is not None:
            e_range = float(matched_cp["end_rated_range_km"])
        else:
            need_e_fields.append("rated_battery_range_km")

        if need_e_fields:
            e_bundle = _anchor_bundle_at(ce, allow_forward_from=cs, need_fields=tuple(need_e_fields))
            if "battery_level" in need_e_fields and e_bundle.get("battery_level") is not None:
                e_bat = int(e_bundle["battery_level"])  # type: ignore[arg-type]
            if "usable_battery_level" in need_e_fields and e_bundle.get("usable_battery_level") is not None:
                e_usable = int(e_bundle["usable_battery_level"])  # type: ignore[arg-type]
            if "rated_battery_range_km" in need_e_fields and e_bundle.get("rated_battery_range_km") is not None:
                e_range = float(e_bundle["rated_battery_range_km"])  # type: ignore[arg-type]

        b_delta = (e_bat - s_bat) if (s_bat is not None and e_bat is not None) else payload.get("battery_delta")
        u_delta = (e_usable - s_usable) if (s_usable is not None and e_usable is not None) else payload.get("usable_delta")
        r_delta = round(e_range - s_range, 2) if (s_range is not None and e_range is not None) else payload.get("range_delta")

        prev_ce = ce
        prev_end_bat = e_bat
        prev_end_usable = e_usable
        prev_end_range = e_range

        # Attach park_location & prev_drive for non-driving intervals (pure in-memory bisect)
        tl_park_loc: str | None = None
        tl_park_loc_full: str | None = None
        tl_prev_drv_id: int | None = None
        tl_prev_drv_label: str | None = None
        if cat != "driving" and tl_drive_end_ts:
            d_idx = bisect.bisect_right(tl_drive_end_ts, cs + timedelta(seconds=120)) - 1
            matched_d_ref = tl_drive_refs[d_idx][1] if d_idx >= 0 else None
            if matched_d_ref is not None:
                tl_park_loc = matched_d_ref.get("location")
                tl_park_loc_full = matched_d_ref.get("location_full") or tl_park_loc
                tl_prev_drv_id = matched_d_ref.get("id")
                end_hm = (matched_d_ref.get("end_local") or "")[5:16]
                tl_prev_drv_label = f"{end_hm} 行程 ({matched_d_ref.get('distance_km', 0)} km)" if end_hm else f"行程 #{tl_prev_drv_id}"

        clean_base_intervals.append(
            {
                "start": s_iso,
                "end": e_iso,
                "start_local": _to_local_iso(s_iso, timezone),
                "end_local": _to_local_iso(e_iso, timezone),
                "duration_min": dur_min,
                "category": cat,
                "label": payload["label"],
                "detail": payload["detail"],
                "is_suspected_external": False,
                "start_battery_level": s_bat,
                "end_battery_level": e_bat,
                "battery_delta": b_delta,
                "start_usable_battery_level": s_usable,
                "end_usable_battery_level": e_usable,
                "usable_delta": u_delta,
                "start_rated_range_km": s_range,
                "end_rated_range_km": e_range,
                "range_delta": r_delta,
                "park_location": tl_park_loc,
                "park_location_full": tl_park_loc_full,
                "prev_drive_id": tl_prev_drv_id,
                "prev_drive_label": tl_prev_drv_label,
            }
        )

    # Also populate rated range anchor on overlay wake events when positions exist
    for ev in overlay_events:
        ev_s = _parse_utc(ev.get("start"))
        ev_e = _parse_utc(ev.get("end"))
        if ev_s is not None and ev_e is not None:
            w_sr = _anchor_value_at(ev_s, "rated_battery_range_km", as_float=True)
            w_er = _anchor_value_at(ev_e, "rated_battery_range_km", allow_forward_from=ev_s, as_float=True)
            ev["start_rated_range_km"] = float(w_sr) if w_sr is not None else None
            ev["end_rated_range_km"] = float(w_er) if w_er is not None else None
            ev["range_delta"] = round(float(w_er) - float(w_sr), 2) if (w_sr is not None and w_er is not None) else None
        else:
            ev.setdefault("start_rated_range_km", None)
            ev.setdefault("end_rated_range_km", None)
            ev.setdefault("range_delta", None)

    max_window_minutes = round(float(hrs) * 60.0, 1)
    total_minutes = round(min(max_window_minutes, sum(cat_minutes.values())), 1)

    by_category: dict[str, dict[str, Any]] = {}
    for cat, label in TIMELINE_CATEGORY_LABELS.items():
        if cat in {"preheat_prep", "external_wake", "app_or_external_wake", "short_move"}:
            ov_evs = [ev for ev in overlay_events if ev.get("category") == cat]
            ov_mins = round(sum(float(ev["duration_min"]) for ev in ov_evs), 1)
            by_category[cat] = {
                "label": label,
                "minutes": ov_mins,
                "ratio_pct": 0.0,
                "count": len(ov_evs),
            }
            continue
        if cat == "ota_update":
            ov_ota = [ev for ev in overlay_events if ev.get("category") == "ota_update"]
            base_mins = round(cat_minutes.get(cat, 0.0), 1)
            ov_mins = round(sum(float(ev["duration_min"]) for ev in ov_ota), 1)
            mins = base_mins if base_mins > 0 else ov_mins
            ratio = round((base_mins / total_minutes) * 100.0, 1) if (total_minutes > 0 and base_mins > 0) else 0.0
            by_category[cat] = {
                "label": label,
                "minutes": mins,
                "ratio_pct": ratio,
                "count": len(ov_ota) + (1 if base_mins > 0 and not ov_ota else 0),
            }
            continue
        mins = round(cat_minutes.get(cat, 0.0), 1)
        ratio = round((mins / total_minutes) * 100.0, 1) if total_minutes > 0 else 0.0
        by_category[cat] = {
            "label": label,
            "minutes": mins,
            "ratio_pct": ratio,
        }

    # Combine base intervals + external_wake overlay markers sorted chronologically
    combined_intervals = sorted(clean_base_intervals + overlay_events, key=lambda x: x["start"])

    return {
        "car_id": car_id,
        "hours": hrs,
        "window_start": win_start_iso,
        "window_end": win_end_iso,
        "intervals": combined_intervals,
        "summary": {
            "total_minutes": total_minutes,
            "external_wake_count": severe_wake_count,
            "neutral_wake_count": neutral_wake_count,
            "preheat_prep_count": preheat_prep_count,
            "ota_wake_count": ota_wake_count,
            "short_move_wake_count": short_move_wake_count,
            "total_wake_count": external_wake_count,
            "by_category": by_category,
        },
    }


def get_access_stats(
    conn: sqlite3.Connection,
    hours: int = 24,
    timezone: str = "Asia/Shanghai",
    now_utc: datetime | None = None,
    filter_mode: str = "all",
    limit: int = 200,
) -> dict[str, Any]:
    """Return aggregated self-proof collector API access statistics (newest first)."""
    hrs = max(1, min(int(hours), 720))
    lim = max(10, min(int(limit), 1000))
    fmode = "non_light" if str(filter_mode or "").lower() in {"non_light", "full", "important"} else "all"
    end_dt = now_utc.astimezone(_UTC) if now_utc is not None else datetime.now(_UTC)
    start_dt = end_dt - timedelta(hours=hrs)
    win_start_iso = _fmt_utc_iso(start_dt)
    win_end_iso = _fmt_utc_iso(end_dt)

    try:
        rows = conn.execute(
            """
            SELECT minute_bucket, request_type, count, note
            FROM collector_access_stats
            WHERE minute_bucket >= ? AND minute_bucket <= ?
            ORDER BY minute_bucket DESC
            """,
            (win_start_iso, win_end_iso),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    # Preload drives, charging_processes, and states inside window for plain-language notes
    win_start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    win_end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    drive_spans: list[tuple[datetime, datetime]] = []
    charge_spans: list[tuple[datetime, datetime]] = []
    try:
        for dr in conn.execute(
            "SELECT start_date, end_date FROM drives WHERE start_date <= ? AND (end_date IS NULL OR end_date >= ?)",
            (win_end_str, win_start_str),
        ).fetchall():
            sd = _parse_utc(dr["start_date"])
            ed = _parse_utc(dr["end_date"]) if dr["end_date"] else end_dt
            if sd and ed:
                drive_spans.append((sd, ed))
        for cr in conn.execute(
            "SELECT start_date, end_date FROM charging_processes WHERE start_date <= ? AND (end_date IS NULL OR end_date >= ?)",
            (win_end_str, win_start_str),
        ).fetchall():
            sd = _parse_utc(cr["start_date"])
            ed = _parse_utc(cr["end_date"]) if cr["end_date"] else end_dt
            if sd and ed:
                charge_spans.append((sd, ed))
    except sqlite3.OperationalError:
        pass

    def _friendly_access_note(rtype: str, mb_str: str) -> str:
        if rtype == "vehicles_light":
            return "云端轻量查态（不唤醒车辆）"
        if rtype == "token_refresh":
            return "云端定时续期（不触达车辆）"
        if rtype == "stream_start":
            return "车辆在线·开启实时流（不主动唤醒）"
        if rtype == "stream_stop":
            return "停车/休眠·关闭实时流"
        if rtype == "vehicle_data_full":
            mb_dt = _parse_utc(mb_str)
            if mb_dt is not None:
                mb_end = mb_dt + timedelta(minutes=1)
                if any(sd <= mb_end and ed >= mb_dt for sd, ed in drive_spans):
                    return "车辆行驶中·顺带采集（无额外耗电）"
                if any(sd <= mb_end and ed >= mb_dt for sd, ed in charge_spans):
                    return "车辆充电中·顺带采集（无额外耗电）"
            return "车已处于在线态·顺带采集（未主动唤醒，到点自动退让）"
        return "正常记录"

    by_type: dict[str, int] = {
        "vehicles_light": 0,
        "vehicle_data_full": 0,
        "stream_start": 0,
        "stream_stop": 0,
        "token_refresh": 0,
        "wake_up": 0,
    }
    buckets: list[dict[str, Any]] = []
    last_access_at: str | None = None

    for r in rows:
        rtype = str(r["request_type"] or "")
        cnt = int(r["count"] or 0)
        mb = str(r["minute_bucket"])
        by_type[rtype] = by_type.get(rtype, 0) + cnt
        if last_access_at is None or mb > last_access_at:
            last_access_at = mb
        if fmode == "non_light" and rtype == "vehicles_light":
            continue
        if len(buckets) < lim:
            buckets.append(
                {
                    "minute_bucket": mb,
                    "minute_bucket_local": _to_local_iso(mb, timezone),
                    "request_type": rtype,
                    "count": cnt,
                    "note": r["note"],
                    "friendly_note": _friendly_access_note(rtype, mb),
                }
            )

    total_requests = sum(by_type.values())
    return {
        "hours": hrs,
        "filter_mode": fmode,
        "window_start": win_start_iso,
        "window_end": win_end_iso,
        "total_requests": total_requests,
        "active_wake_requests": by_type.get("wake_up", 0),
        "full_data_requests": by_type.get("vehicle_data_full", 0),
        "light_check_requests": by_type.get("vehicles_light", 0),
        "stream_sessions": by_type.get("stream_start", 0),
        "token_refreshes": by_type.get("token_refresh", 0),
        "by_type": by_type,
        "last_access_at": last_access_at,
        "last_access_local": _to_local_iso(last_access_at, timezone) if last_access_at else None,
        "buckets": buckets,
    }


def get_drain_diagnostics(
    conn: sqlite3.Connection,
    days: int = 7,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Automated N-day vampire-drain & sleep-trap health check with vehicle checklist."""
    num_days = max(1, min(int(days), 90))
    end_dt = now_utc.astimezone(_UTC) if now_utc is not None else datetime.now(_UTC)
    start_dt = end_dt - timedelta(days=num_days)
    win_start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    win_start_iso = _fmt_utc_iso(start_dt)

    # 1. Sleep ratio from states over last N days
    state_rows = conn.execute(
        """
        SELECT state, start_date, end_date
        FROM states
        WHERE car_id = ?
          AND (end_date IS NULL OR end_date >= ?)
        ORDER BY start_date ASC
        """,
        (car_id, win_start_str),
    ).fetchall()
    parked_sec = 0.0
    asleep_sec = 0.0
    for sr in state_rows:
        s_d = _parse_utc(sr["start_date"])
        e_d = _parse_utc(sr["end_date"]) if sr["end_date"] else end_dt
        if s_d is None or e_d is None:
            continue
        cs = max(start_dt, s_d)
        ce = min(end_dt, e_d)
        if ce <= cs:
            continue
        dur = (ce - cs).total_seconds()
        st = str(sr["state"] or "").lower()
        if st in {"asleep", "offline", "online", "suspending"}:
            parked_sec += dur
        if st in {"asleep", "offline"}:
            asleep_sec += dur
    sleep_ratio_pct = round((asleep_sec / parked_sec) * 100.0, 1) if parked_sec > 0 else None

    # 2. Wake audit events over last N days (graded external wakes, OTA/preheat/short_move exemptions)
    external_wake_count = 0
    neutral_external_wake_count = 0
    severe_external_wake_count = 0
    preheat_prep_wake_count = 0
    ota_wake_count = 0
    short_move_wake_count = 0
    sleep_timeout_count = 0
    max_sleep_enter_min = 0.0
    block_reason_counts: dict[str, int] = defaultdict(int)
    ext_wake_items: list[dict[str, Any]] = []
    tz_obj = _get_tz(timezone)
    diag_ota_windows = _load_ota_windows(conn, car_id, win_start_str, end_dt.strftime("%Y-%m-%d %H:%M:%S"))
    try:
        wake_rows = conn.execute(
            """
            SELECT start_time, end_time, event_type, duration_min,
                   start_battery_level, end_battery_level, block_reasons,
                   is_suspected_external, summary
            FROM wake_audit_events
            WHERE car_id = ? AND REPLACE(start_time, 'T', ' ') >= ?
            ORDER BY start_time ASC
            """,
            (car_id, win_start_str),
        ).fetchall()
    except sqlite3.OperationalError:
        wake_rows = []

    for wr in wake_rows:
        ev_type = str(wr["event_type"] or "")
        dur = float(wr["duration_min"] or 0.0)
        if ev_type == "external_wake" or bool(wr["is_suspected_external"]):
            s_dt = _parse_utc(wr["start_time"])
            e_dt = _parse_utc(wr["end_time"]) if wr["end_time"] else (
                (s_dt + timedelta(minutes=max(1.0, dur))) if s_dt is not None else None
            )
            if s_dt is not None and e_dt is not None and _match_ota_window(s_dt, e_dt, wr["summary"], diag_ota_windows):
                ota_wake_count += 1
                continue
            if _is_preheat_prep_wake(wr["block_reasons"], wr["summary"]):
                preheat_prep_wake_count += 1
                for reason in _parse_block_reasons(wr["block_reasons"]):
                    block_reason_counts[reason] += 1
                continue
            parsed_br = _parse_block_reasons(wr["block_reasons"])
            if s_dt is not None and e_dt is not None and _detect_user_activity_for_wake(
                conn, car_id, s_dt, e_dt, parsed_br, wr["summary"]
            ):
                short_move_wake_count += 1
                continue
            external_wake_count += 1
            local_hour = s_dt.astimezone(tz_obj).hour if s_dt is not None else 12
            has_soc_drop = (
                wr["start_battery_level"] is not None
                and wr["end_battery_level"] is not None
                and (float(wr["end_battery_level"]) - float(wr["start_battery_level"])) <= -1.0
            )
            is_late_night = 0 <= local_hour < 6
            ext_wake_items.append(
                {
                    "s_dt": s_dt,
                    "dur": dur,
                    "is_late_night": is_late_night,
                    "has_soc_drop": has_soc_drop,
                }
            )
        elif ev_type == "sleep_entered":
            if dur > max_sleep_enter_min:
                max_sleep_enter_min = dur
            if dur > 45.0:
                sleep_timeout_count += 1
        elif ev_type == "sleep_blocked":
            if dur >= 30.0:
                sleep_timeout_count += 1
            for reason in _parse_block_reasons(wr["block_reasons"]):
                block_reason_counts[reason] += 1

    # Grade each external wake: neutral (<=2 in 24h, <=15min, daytime, no SOC drop) vs severe
    for item in ext_wake_items:
        s_dt = item["s_dt"]
        same_24h = sum(
            1
            for other in ext_wake_items
            if s_dt is not None and other["s_dt"] is not None and abs((other["s_dt"] - s_dt).total_seconds()) <= 86400
        ) if s_dt is not None else external_wake_count
        if same_24h > 2 or item["dur"] > 15.0 or item["is_late_night"] or item["has_soc_drop"]:
            severe_external_wake_count += 1
        else:
            neutral_external_wake_count += 1

    # 3. Daily parked drain over last N days
    #    Exclude cold_lock (non-real loss), user-initiated climate_precond, AND active sentry_mode
    drain_data = get_parked_drain(conn, car_id=car_id, days=max(30, num_days), limit=0, timezone=timezone)
    recent_unexpected_pct = 0.0
    recent_precond_pct = 0.0
    recent_sentry_pct = 0.0
    recent_hours = 0.0
    for ev in drain_data["events"]:
        ev_start = _parse_utc(ev["start_date"])
        if ev_start is not None and ev_start >= start_dt:
            recent_hours += float(ev["duration_hours"] or 0.0)
            if ev["is_real_loss"] and ev["drain_pct"] is not None and ev["drain_pct"] > 0:
                cause = ev.get("breakdown_cause")
                if cause == "climate_precond":
                    recent_precond_pct += float(ev["drain_pct"])
                elif cause == "sentry_mode":
                    recent_sentry_pct += float(ev["drain_pct"])
                else:
                    recent_unexpected_pct += float(ev["drain_pct"])
    avg_daily_drain_pct = round((recent_unexpected_pct / recent_hours) * 24.0, 2) if recent_hours > 0 else 0.0

    # Score & checks with explicit transparent deduction breakdown
    base_score = 100
    score_breakdown: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []

    def _deduct(key: str, label: str, points: int) -> None:
        if points > 0:
            score_breakdown.append({"key": key, "label": label, "points": int(points)})

    # Check 1: sleep_timeout
    if sleep_timeout_count >= 3:
        st_status, st_sev = "fail", "high"
        _deduct("sleep_timeout", "入睡超时/阻塞", 20)
        st_msg = f"近 {num_days} 天发生 {sleep_timeout_count} 次入睡超时或长时阻塞（最长入睡耗时 {round(max_sleep_enter_min, 1)} 分钟）。"
    elif sleep_timeout_count >= 1:
        st_status, st_sev = "warn", "medium"
        _deduct("sleep_timeout", "入睡超时/阻塞", 10)
        st_msg = f"近 {num_days} 天发生 {sleep_timeout_count} 次入睡超时或阻塞，建议检查哨兵/空调/附件电源设置。"
    else:
        st_status, st_sev = "pass", "low"
        st_msg = f"近 {num_days} 天未检测到异常入睡超时。"
    checks.append(
        {
            "key": "sleep_timeout",
            "title": "入睡耗时与休眠阻塞",
            "status": st_status,
            "severity": st_sev,
            "value": sleep_timeout_count,
            "threshold": 1,
            "message": st_msg,
        }
    )

    # Check 2: low_sleep_ratio
    if sleep_ratio_pct is None:
        sr_status, sr_sev = "pass", "low"
        sr_msg = "近窗口暂无足够停放状态样本，暂跳过休眠/离线占比评估。"
    elif sleep_ratio_pct < 50.0:
        sr_status, sr_sev = "fail", "high"
        _deduct("low_sleep_ratio", "低休眠/离线占比", 25)
        sr_msg = f"休眠/离线占比仅 {sleep_ratio_pct}%（低于 50%），车辆长时间处于在线清醒状态。"
    elif sleep_ratio_pct < 70.0:
        sr_status, sr_sev = "warn", "medium"
        _deduct("low_sleep_ratio", "休眠/离线占比偏低", 12)
        sr_msg = f"休眠/离线占比 {sleep_ratio_pct}%（建议 >= 70%），可进一步排查唤醒源。"
    else:
        sr_status, sr_sev = "pass", "low"
        sr_msg = f"休眠/离线占比 {sleep_ratio_pct}%，省电表现良好。"
    checks.append(
        {
            "key": "low_sleep_ratio",
            "title": "休眠/离线占比",
            "status": sr_status,
            "severity": sr_sev,
            "value": sleep_ratio_pct,
            "threshold": 70.0,
            "message": sr_msg,
        }
    )

    # Check 3: graded external_wake (only deduct for severe wakes; exempt OTA, preheat_prep, short_move)
    exempt_wake_parts: list[str] = []
    if ota_wake_count > 0:
        exempt_wake_parts.append(f"{ota_wake_count} 次 OTA 系统更新")
    if preheat_prep_wake_count > 0:
        exempt_wake_parts.append(f"{preheat_prep_wake_count} 次远程预热/出行准备")
    if short_move_wake_count > 0:
        exempt_wake_parts.append(f"{short_move_wake_count} 次短时用车/挪车")
    prep_note = f"（另有 {'、'.join(exempt_wake_parts)} 已自动豁免）" if exempt_wake_parts else ""
    if severe_external_wake_count >= 5:
        ew_status, ew_sev = "fail", "high"
        _deduct("external_wake", "异常外部唤醒", 30)
        ew_msg = f"近 {num_days} 天侦测到 {severe_external_wake_count} 次异常外部唤醒（高频/深夜/长时或伴随掉电），建议检查第三方 App 授权。{prep_note}"
    elif severe_external_wake_count >= 1:
        ew_status, ew_sev = "warn", "medium"
        _deduct("external_wake", "异常外部唤醒", 15)
        ew_msg = f"近 {num_days} 天侦测到 {severe_external_wake_count} 次异常外部唤醒（另有 {neutral_external_wake_count} 次偶发短时无掉电），请结合访问自证日志排查。{prep_note}"
    elif neutral_external_wake_count >= 1:
        ew_status, ew_sev = "pass", "low"
        ew_msg = f"App/偶发唤醒·无掉电：近 {num_days} 天仅 {neutral_external_wake_count} 次偶发短时唤醒（≤15 分钟、白天、零掉电），不扣分。{prep_note}"
    elif exempt_wake_parts:
        ew_status, ew_sev = "pass", "low"
        ew_msg = f"近 {num_days} 天无异常外部唤醒（含 {'、'.join(exempt_wake_parts)}，已自动豁免不扣分）。"
    else:
        ew_status, ew_sev = "pass", "low"
        ew_msg = f"近 {num_days} 天未侦测到外部唤醒。"
    checks.append(
        {
            "key": "external_wake",
            "title": "外部唤醒分级侦测",
            "status": ew_status,
            "severity": ew_sev,
            "value": severe_external_wake_count,
            "neutral_count": neutral_external_wake_count,
            "preheat_prep_count": preheat_prep_wake_count,
            "ota_wake_count": ota_wake_count,
            "short_move_wake_count": short_move_wake_count,
            "threshold": 1,
            "message": ew_msg,
        }
    )

    # Check 4: high_daily_drain (unexpected only, excluding user preheating AND sentry mode)
    exempt_parts: list[str] = []
    if recent_precond_pct > 0:
        exempt_parts.append(f"预热 {round(recent_precond_pct, 1)}%")
    if recent_sentry_pct > 0:
        exempt_parts.append(f"哨兵 {round(recent_sentry_pct, 1)}%")
    precond_note = f"（已剔除主动{'与'.join(exempt_parts)}）" if exempt_parts else ""
    if avg_daily_drain_pct >= 3.0:
        hd_status, hd_sev = "fail", "high"
        _deduct("high_daily_drain", "非预期日均掉电", 25)
        hd_msg = f"非预期日均停放掉电 {avg_daily_drain_pct}%{precond_note}（高于 3%/天 警戒线），请重点排查附件电源/异常在线待机/外部唤醒。"
    elif avg_daily_drain_pct >= 1.5:
        hd_status, hd_sev = "warn", "medium"
        _deduct("high_daily_drain", "非预期日均掉电", 12)
        hd_msg = f"非预期日均停放掉电 {avg_daily_drain_pct}%{precond_note}（高于 1.5%/天），略偏高。"
    else:
        hd_status, hd_sev = "pass", "low"
        hd_msg = f"非预期日均停放掉电 {avg_daily_drain_pct}%{precond_note}，处于正常休眠底噪范围。"
    checks.append(
        {
            "key": "high_daily_drain",
            "title": "日均停放掉电速率",
            "status": hd_status,
            "severity": hd_sev,
            "value": avg_daily_drain_pct,
            "precond_drain_pct": round(recent_precond_pct, 1),
            "sentry_drain_pct": round(recent_sentry_pct, 1),
            "threshold": 1.5,
            "message": hd_msg,
        }
    )

    total_deduction = sum(int(item["points"]) for item in score_breakdown)
    score = max(0, min(base_score, base_score - total_deduction))
    if score >= 80:
        overall_status = "healthy"
    elif score >= 55:
        overall_status = "warning"
    else:
        overall_status = "attention"

    return {
        "car_id": car_id,
        "days": num_days,
        "base_score": base_score,
        "total_deduction": total_deduction,
        "score": score,
        "score_breakdown": score_breakdown,
        "status": overall_status,
        "metrics": {
            "sleep_ratio_pct": sleep_ratio_pct,
            "external_wake_count": external_wake_count,
            "neutral_external_wake_count": neutral_external_wake_count,
            "severe_external_wake_count": severe_external_wake_count,
            "preheat_prep_wake_count": preheat_prep_wake_count,
            "sleep_timeout_count": sleep_timeout_count,
            "max_sleep_enter_min": round(max_sleep_enter_min, 1),
            "avg_daily_drain_pct": avg_daily_drain_pct,
            "precond_drain_pct": round(recent_precond_pct, 1),
            "sentry_drain_pct": round(recent_sentry_pct, 1),
            "top_block_reasons": dict(sorted(block_reason_counts.items(), key=lambda kv: kv[1], reverse=True)),
        },
        "checks": checks,
        "vehicle_checklist": [dict(item) for item in VEHICLE_DRAIN_CHECKLIST],
    }


# ---------------------------------------------------------------------------
# 12. P1 Analytics: Speed-Efficiency, Charge SOC Distribution, DB Stats
# ---------------------------------------------------------------------------

SPEED_BUCKETS: tuple[tuple[str, float, float | None], ...] = (
    ("0-30", 0.0, 30.0),
    ("30-50", 30.0, 50.0),
    ("50-70", 50.0, 70.0),
    ("70-90", 70.0, 90.0),
    ("90-110", 90.0, 110.0),
    ("110+", 110.0, None),
)

INSTANT_SPEED_BUCKETS: tuple[tuple[str, str, float, float | None], ...] = (
    ("20-40", "20–40 km/h", 20.0, 40.0),
    ("40-60", "40–60 km/h", 40.0, 60.0),
    ("60-80", "60–80 km/h", 60.0, 80.0),
    ("80-100", "80–100 km/h", 80.0, 100.0),
    ("100-120", "100–120 km/h", 100.0, 120.0),
    ("120+", "120+ km/h", 120.0, None),
)


def _classify_speed_bucket(avg_speed_kmh: float) -> str:
    if avg_speed_kmh < 30.0:
        return "0-30"
    if avg_speed_kmh < 50.0:
        return "30-50"
    if avg_speed_kmh < 70.0:
        return "50-70"
    if avg_speed_kmh < 90.0:
        return "70-90"
    if avg_speed_kmh < 110.0:
        return "90-110"
    return "110+"


def _classify_instant_speed_bucket(speed_kmh: float) -> str:
    if speed_kmh < 40.0:
        return "20-40"
    if speed_kmh < 60.0:
        return "40-60"
    if speed_kmh < 80.0:
        return "60-80"
    if speed_kmh < 100.0:
        return "80-100"
    if speed_kmh < 120.0:
        return "100-120"
    return "120+"


def _get_speed_efficiency_legacy_drives(conn: sqlite3.Connection, car_id: int, efficiency: float) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT distance, duration_min, start_rated_range_km, end_rated_range_km
        FROM drives
        WHERE car_id = ?
          AND distance IS NOT NULL AND distance > 0.5
          AND duration_min IS NOT NULL AND duration_min > 0
        """,
        (car_id,),
    ).fetchall()

    acc: dict[str, dict[str, Any]] = {
        label: {
            "bucket": label,
            "min_speed_kmh": lo,
            "max_speed_kmh": hi,
            "drive_count": 0,
            "total_distance_km": 0.0,
            "range_used_km": 0.0,
            "range_dist_km": 0.0,
        }
        for label, lo, hi in SPEED_BUCKETS
    }

    analyzed = 0
    for r in rows:
        dist = float(r["distance"])
        dur_min = float(r["duration_min"])
        avg_spd = dist / (dur_min / 60.0)
        if avg_spd <= 0 or avg_spd > 260.0:
            continue
        analyzed += 1
        label = _classify_speed_bucket(avg_spd)
        b = acc[label]
        b["drive_count"] += 1
        b["total_distance_km"] += dist
        if r["start_rated_range_km"] is not None and r["end_rated_range_km"] is not None:
            r_used = float(r["start_rated_range_km"]) - float(r["end_rated_range_km"])
            if r_used > 0.1:
                b["range_used_km"] += r_used
                b["range_dist_km"] += dist

    buckets: list[dict[str, Any]] = []
    for label, _, _ in SPEED_BUCKETS:
        b = acc[label]
        avg_wh = (
            round((b["range_used_km"] * efficiency * 1000.0) / b["range_dist_km"], 1)
            if b["range_dist_km"] > 0.1
            else None
        )
        buckets.append(
            {
                "bucket": b["bucket"],
                "label": f"{b['bucket']} km/h",
                "range": b["bucket"],
                "min_speed_kmh": b["min_speed_kmh"],
                "max_speed_kmh": b["max_speed_kmh"],
                "drive_count": b["drive_count"],
                "sample_count": b["drive_count"],
                "total_distance_km": round(b["total_distance_km"], 2),
                "avg_wh_per_km": avg_wh,
                "min_wh_per_km": avg_wh,
                "max_wh_per_km": avg_wh,
            }
        )

    return {
        "car_id": car_id,
        "method": "drive_average_fallback",
        "efficiency_kwh_per_km": efficiency,
        "total_drives_analyzed": analyzed,
        "total_samples": analyzed,
        "buckets": buckets,
    }


_SPEED_EFF_CACHE_SCHEMA = 1


def get_speed_efficiency(conn: sqlite3.Connection, car_id: int = 1) -> dict[str, Any]:
    """Compute speed-band energy efficiency using single-pass indexed instant cruising samples.

    Uses 6 speed buckets (20-40, 40-60, 60-80, 80-100, 100-120, 120+ km/h) over the most recent
    365-day window (or 180-day window on multi-million-row tables), backed by a singleflight
    memory + atomic disk cache keyed by completed-drive fingerprint and local calendar date.
    """
    efficiency = _get_car_efficiency(conn, car_id)
    fp = _get_completed_drives_fingerprint(conn, car_id)
    drv_pos_sig = _get_latest_drive_pos_sig(conn, car_id, fp["max_completed_drive_id"])
    today_local_date = datetime.now(_get_tz("Asia/Shanghai")).strftime("%Y-%m-%d")

    cache_key = (
        _get_db_cache_identity(conn),
        int(car_id),
        _SPEED_EFF_CACHE_SCHEMA,
        fp["completed_drive_count"],
        fp["min_completed_drive_id"],
        fp["max_completed_drive_id"],
        fp["latest_completed_end_date"],
        drv_pos_sig,
        today_local_date,
        round(efficiency, 5),
    )

    def _try_precomputed_speed() -> dict[str, Any] | None:
        from backend.energy_precompute import (
            ENERGY_STATS_SCHEMA_VERSION,
            compute_drive_energy_batch,
            has_energy_stats_table,
        )

        if not has_energy_stats_table(conn) or fp["completed_drive_count"] <= 0:
            return None
        latest_end = _parse_utc(fp["latest_completed_end_date"])
        if latest_end is None:
            return None
        start_str = (latest_end - timedelta(days=365)).strftime("%Y-%m-%d %H:%M:%S")
        drv_in_win = conn.execute(
            """
            SELECT d.id, s.drive_id AS stat_id, s.has_speed_sample, s.speed_buckets_json
            FROM drives d
            LEFT JOIN drive_energy_stats s
              ON s.drive_id = d.id AND s.schema_version >= ?
            WHERE d.car_id = ?
              AND d.end_date IS NOT NULL
              AND d.start_date >= ?
            """,
            (ENERGY_STATS_SCHEMA_VERSION, car_id, start_str),
        ).fetchall()
        if not drv_in_win:
            return None
        missing_ids = [int(r["id"]) for r in drv_in_win if r["stat_id"] is None]
        precomputed_cnt = len(drv_in_win) - len(missing_ids)
        # Only use precomputed path once backfill/incremental stats are populated (and <=10 missing)
        if precomputed_cnt == 0 or len(missing_ids) > 10:
            return None

        by_bucket: dict[str, dict[str, Any]] = {}
        unique_drive_count = 0

        def _merge_bmap(bmap: dict[str, Any] | None) -> None:
            nonlocal unique_drive_count
            if not bmap:
                return
            has_any = False
            for bk, vals in bmap.items():
                if not isinstance(vals, list) or len(vals) < 8:
                    continue
                s_cnt = int(vals[0] or 0)
                if s_cnt <= 0:
                    continue
                has_any = True
                acc = by_bucket.get(bk)
                if acc is None:
                    acc = {
                        "sample_count": 0,
                        "drive_count": 0,
                        "neg_power_count": 0,
                        "neg_power_sum": 0.0,
                        "pos_power_sum": 0.0,
                        "speed_sum": 0.0,
                        "power_sum": 0.0,
                        "min_wh_per_km": None,
                        "max_wh_per_km": None,
                    }
                    by_bucket[bk] = acc
                acc["sample_count"] += s_cnt
                acc["drive_count"] += 1
                acc["neg_power_count"] += int(vals[1] or 0)
                acc["neg_power_sum"] += float(vals[2] or 0.0)
                acc["pos_power_sum"] += float(vals[3] or 0.0)
                acc["speed_sum"] += float(vals[4] or 0.0)
                acc["power_sum"] += float(vals[5] or 0.0)
                mn, mx = vals[6], vals[7]
                if mn is not None:
                    mn_f = float(mn)
                    acc["min_wh_per_km"] = mn_f if acc["min_wh_per_km"] is None else min(acc["min_wh_per_km"], mn_f)
                if mx is not None:
                    mx_f = float(mx)
                    acc["max_wh_per_km"] = mx_f if acc["max_wh_per_km"] is None else max(acc["max_wh_per_km"], mx_f)
            if has_any:
                unique_drive_count += 1

        for r in drv_in_win:
            if r["stat_id"] is None:
                continue
            raw_j = r["speed_buckets_json"]
            if not raw_j or raw_j == "{}":
                continue
            try:
                _merge_bmap(json.loads(raw_j))
            except Exception:
                continue

        if missing_ids:
            for row_t in compute_drive_energy_batch(conn, car_id, missing_ids):
                try:
                    _merge_bmap(json.loads(row_t[7]))
                except Exception:
                    continue

        total_samples = sum(int(acc["sample_count"]) for acc in by_bucket.values())
        if total_samples == 0:
            return None

        buckets: list[dict[str, Any]] = []
        total_drives_set_approx = 0
        for key, label, lo, hi in INSTANT_SPEED_BUCKETS:
            acc = by_bucket.get(key)
            if acc and int(acc["sample_count"]) > 0:
                s_cnt = int(acc["sample_count"])
                d_cnt = int(acc["drive_count"])
                neg_cnt = int(acc["neg_power_count"])
                neg_sum = float(acc["neg_power_sum"])
                pos_sum = float(acc["pos_power_sum"])
                regen_time_ratio_pct = round((neg_cnt * 100.0) / s_cnt, 1) if s_cnt > 0 else 0.0
                regen_energy_ratio_pct = round((neg_sum * 100.0) / pos_sum, 1) if pos_sum > 0 else 0.0
                low_sample = bool(d_cnt < 10 or s_cnt < 50)
                total_drives_set_approx += d_cnt
                avg_spd = float(acc["speed_sum"]) / s_cnt
                avg_pwr = float(acc["power_sum"]) / s_cnt
                raw_wh = (avg_pwr / avg_spd) * 1000.0 if avg_spd > 0 else None
                avg_wh = round(max(40.0, min(600.0, raw_wh)), 1) if raw_wh is not None else None
                min_wh = round(float(acc["min_wh_per_km"]), 1) if acc["min_wh_per_km"] is not None else avg_wh
                max_wh = round(float(acc["max_wh_per_km"]), 1) if acc["max_wh_per_km"] is not None else avg_wh
                buckets.append(
                    {
                        "bucket": key,
                        "range": key,
                        "label": label,
                        "min_speed_kmh": lo,
                        "max_speed_kmh": hi,
                        "sample_count": s_cnt,
                        "drive_count": d_cnt,
                        "regen_ratio_pct": regen_time_ratio_pct,
                        "regen_time_ratio_pct": regen_time_ratio_pct,
                        "regen_energy_ratio_pct": regen_energy_ratio_pct,
                        "low_sample": low_sample,
                        "sampled": False,
                        "avg_speed_kmh": round(avg_spd, 1),
                        "avg_power_kw": round(avg_pwr, 2),
                        "avg_wh_per_km": avg_wh,
                        "min_wh_per_km": min_wh,
                        "max_wh_per_km": max_wh,
                    }
                )
            else:
                buckets.append(
                    {
                        "bucket": key,
                        "range": key,
                        "label": label,
                        "min_speed_kmh": lo,
                        "max_speed_kmh": hi,
                        "sample_count": 0,
                        "drive_count": 0,
                        "regen_ratio_pct": 0.0,
                        "regen_time_ratio_pct": 0.0,
                        "regen_energy_ratio_pct": 0.0,
                        "low_sample": True,
                        "sampled": False,
                        "avg_speed_kmh": None,
                        "avg_power_kw": None,
                        "avg_wh_per_km": None,
                        "min_wh_per_km": None,
                        "max_wh_per_km": None,
                    }
                )
        return {
            "car_id": car_id,
            "method": "precomputed_per_drive",
            "sampling_step": 1,
            "high_speed_unsampled": True,
            "efficiency_kwh_per_km": efficiency,
            "total_samples": total_samples,
            "unique_drive_count": unique_drive_count,
            "total_drives_analyzed": total_drives_set_approx,
            "buckets": buckets,
        }

    def _compute() -> dict[str, Any]:
        pre_res = _try_precomputed_speed()
        if pre_res is not None:
            return pre_res

        cache_dir = _get_derived_cache_dir(conn)
        disk_path = (cache_dir / f".cache_speed_eff_c{int(car_id)}.json") if cache_dir else None
        disk_payload = _read_derived_json(disk_path)
        if (
            disk_payload is not None
            and disk_payload.get("schema_version") == _SPEED_EFF_CACHE_SCHEMA
            and disk_payload.get("fingerprint") == fp
            and disk_payload.get("drv_pos_sig") == list(drv_pos_sig)
            and disk_payload.get("today_local_date") == today_local_date
            and disk_payload.get("efficiency") == round(efficiency, 5)
            and isinstance(disk_payload.get("data"), dict)
        ):
            return disk_payload["data"]

        # O(log N) boundary probe via idx_positions_car_date
        latest_pos = conn.execute(
            "SELECT id, date FROM positions WHERE car_id = ? ORDER BY date DESC LIMIT 1",
            (car_id,),
        ).fetchone()

        by_bucket: dict[str, dict[str, Any]] = {}
        unique_drive_ids: set[int] = set()
        step = 1

        if latest_pos and latest_pos["date"]:
            end_dt = _parse_utc(latest_pos["date"]) or datetime.now(_UTC)
            start_dt = end_dt - timedelta(days=365)
            start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            first_in_win = conn.execute(
                "SELECT id FROM positions WHERE car_id = ? AND date >= ? ORDER BY date ASC LIMIT 1",
                (car_id, start_str),
            ).fetchone()
            max_id = int(latest_pos["id"])
            min_id = int(first_in_win["id"]) if first_in_win else 0
            span = max(1, max_id - min_id + 1)

            # If 365-day window exceeds 3M rows, tighten to 180 days for fast cold scan
            if span > 3_000_000:
                start_dt = end_dt - timedelta(days=180)
                start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
                first_in_win = conn.execute(
                    "SELECT id FROM positions WHERE car_id = ? AND date >= ? ORDER BY date ASC LIMIT 1",
                    (car_id, start_str),
                ).fetchone()
                min_id = int(first_in_win["id"]) if first_in_win else 0
                span = max(1, max_id - min_id + 1)

            step = max(1, span // 120_000) if span > 150_000 else 1

            # Merged bucket scan: low/mid stride-sampled + high-speed unsampled in 1 pass (~900ms cold)
            rows = conn.execute(
                """
                SELECT
                    CASE
                        WHEN speed < 40 THEN '20-40'
                        WHEN speed < 60 THEN '40-60'
                        WHEN speed < 80 THEN '60-80'
                        WHEN speed < 100 THEN '80-100'
                        WHEN speed < 120 THEN '100-120'
                        ELSE '120+'
                    END AS bucket,
                    COUNT(*) AS sample_count,
                    COUNT(DISTINCT drive_id) AS drive_count,
                    SUM(CASE WHEN power < 0 THEN 1 ELSE 0 END) AS neg_power_count,
                    SUM(CASE WHEN power < 0 THEN -power ELSE 0.0 END) AS neg_power_sum,
                    SUM(CASE WHEN power > 0 THEN power ELSE 0.0 END) AS pos_power_sum,
                    AVG(speed) AS avg_speed_kmh,
                    AVG(power) AS avg_power_kw,
                    MIN(CASE WHEN (power * 1000.0 / speed) BETWEEN 40.0 AND 600.0 THEN (power * 1000.0 / speed) END) AS min_wh_per_km,
                    MAX(CASE WHEN (power * 1000.0 / speed) BETWEEN 40.0 AND 600.0 THEN (power * 1000.0 / speed) END) AS max_wh_per_km
                FROM positions
                WHERE car_id = ?
                  AND date >= ?
                  AND drive_id IS NOT NULL
                  AND speed >= 20 AND speed <= 220
                  AND power IS NOT NULL AND power > -80 AND power < 250
                  AND (speed >= 100 OR (id % ? = 0))
                GROUP BY bucket
                """,
                (car_id, start_str, step),
            ).fetchall()

            for r in rows:
                s_cnt = int(r["sample_count"] or 0)
                if s_cnt <= 0:
                    continue
                by_bucket[str(r["bucket"])] = {
                    "sample_count": s_cnt,
                    "drive_count": int(r["drive_count"] or 0),
                    "neg_power_count": int(r["neg_power_count"] or 0),
                    "neg_power_sum": float(r["neg_power_sum"] or 0.0),
                    "pos_power_sum": float(r["pos_power_sum"] or 0.0),
                    "speed_sum": float(r["avg_speed_kmh"] or 0.0) * s_cnt,
                    "power_sum": float(r["avg_power_kw"] or 0.0) * s_cnt,
                    "min_wh_per_km": float(r["min_wh_per_km"]) if r["min_wh_per_km"] is not None else None,
                    "max_wh_per_km": float(r["max_wh_per_km"]) if r["max_wh_per_km"] is not None else None,
                }

            uniq_row = conn.execute(
                """
                SELECT COUNT(DISTINCT drive_id) AS uniq_cnt
                FROM positions
                WHERE car_id = ?
                  AND date >= ?
                  AND drive_id IS NOT NULL
                  AND speed >= 20 AND speed <= 220
                  AND power IS NOT NULL AND power > -80 AND power < 250
                """,
                (car_id, start_str),
            ).fetchone()
            unique_drive_count = int(uniq_row["uniq_cnt"] or 0) if uniq_row else 0
        else:
            unique_drive_count = 0

        total_samples = sum(int(acc["sample_count"]) for acc in by_bucket.values())

        if total_samples == 0:
            has_drives = conn.execute(
                "SELECT 1 FROM drives WHERE car_id = ? AND distance > 0.5 AND duration_min > 0 LIMIT 1",
                (car_id,),
            ).fetchone()
            if has_drives is not None:
                return _get_speed_efficiency_legacy_drives(conn, car_id, efficiency)

        buckets: list[dict[str, Any]] = []
        total_drives_set_approx = 0
        for key, label, lo, hi in INSTANT_SPEED_BUCKETS:
            acc = by_bucket.get(key)
            is_sampled = lo < 100 and step > 1
            if acc and int(acc["sample_count"]) > 0:
                s_cnt = int(acc["sample_count"])
                d_cnt = int(acc["drive_count"])
                neg_cnt = int(acc["neg_power_count"])
                neg_sum = float(acc["neg_power_sum"])
                pos_sum = float(acc["pos_power_sum"])
                regen_time_ratio_pct = round((neg_cnt * 100.0) / s_cnt, 1) if s_cnt > 0 else 0.0
                regen_energy_ratio_pct = round((neg_sum * 100.0) / pos_sum, 1) if pos_sum > 0 else 0.0
                regen_ratio_pct = regen_time_ratio_pct
                low_sample = bool(d_cnt < 10 or s_cnt < 50)
                total_drives_set_approx += d_cnt
                avg_spd = float(acc["speed_sum"]) / s_cnt
                avg_pwr = float(acc["power_sum"]) / s_cnt
                raw_wh = (avg_pwr / avg_spd) * 1000.0 if avg_spd > 0 else None
                avg_wh = round(max(40.0, min(600.0, raw_wh)), 1) if raw_wh is not None else None
                min_wh = round(float(acc["min_wh_per_km"]), 1) if acc["min_wh_per_km"] is not None else avg_wh
                max_wh = round(float(acc["max_wh_per_km"]), 1) if acc["max_wh_per_km"] is not None else avg_wh
                buckets.append(
                    {
                        "bucket": key,
                        "range": key,
                        "label": label,
                        "min_speed_kmh": lo,
                        "max_speed_kmh": hi,
                        "sample_count": s_cnt,
                        "drive_count": d_cnt,
                        "regen_ratio_pct": regen_ratio_pct,
                        "regen_time_ratio_pct": regen_time_ratio_pct,
                        "regen_energy_ratio_pct": regen_energy_ratio_pct,
                        "low_sample": low_sample,
                        "sampled": is_sampled,
                        "avg_speed_kmh": round(avg_spd, 1),
                        "avg_power_kw": round(avg_pwr, 2),
                        "avg_wh_per_km": avg_wh,
                        "min_wh_per_km": min_wh,
                        "max_wh_per_km": max_wh,
                    }
                )
            else:
                buckets.append(
                    {
                        "bucket": key,
                        "range": key,
                        "label": label,
                        "min_speed_kmh": lo,
                        "max_speed_kmh": hi,
                        "sample_count": 0,
                        "drive_count": 0,
                        "regen_ratio_pct": 0.0,
                        "regen_time_ratio_pct": 0.0,
                        "regen_energy_ratio_pct": 0.0,
                        "low_sample": True,
                        "sampled": is_sampled,
                        "avg_speed_kmh": None,
                        "avg_power_kw": None,
                        "avg_wh_per_km": None,
                        "min_wh_per_km": None,
                        "max_wh_per_km": None,
                    }
                )

        res = {
            "car_id": car_id,
            "method": "instant_sampling",
            "sampling_step": step,
            "high_speed_unsampled": True,
            "efficiency_kwh_per_km": efficiency,
            "total_samples": total_samples,
            "unique_drive_count": unique_drive_count,
            "total_drives_analyzed": total_drives_set_approx,
            "buckets": buckets,
        }
        if disk_path is not None and fp["completed_drive_count"] > 0:
            _atomic_write_json(
                disk_path,
                {
                    "schema_version": _SPEED_EFF_CACHE_SCHEMA,
                    "fingerprint": fp,
                    "drv_pos_sig": list(drv_pos_sig),
                    "today_local_date": today_local_date,
                    "efficiency": round(efficiency, 5),
                    "data": res,
                },
            )
        return res

    result, _ = _SPEED_EFF_CACHE.get_or_compute(cache_key, _compute)
    return result


_REGEN_SAVINGS_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_REGEN_BREAKDOWNS_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_REGEN_SAVINGS_CACHE_LOCK = threading.Lock()
_REGEN_SAVINGS_CACHE_MAX = 64
_DEFAULT_ELECTRICITY_UNIT_PRICE = 0.55
_REGEN_DT_CAP_SECONDS = 15.0
_REGEN_TARGET_POINTS = 600_000
_REGEN_PER_DRIVE_SCHEMA = 1


def _clear_regen_savings_cache() -> None:
    with _REGEN_SAVINGS_CACHE_LOCK:
        _REGEN_SAVINGS_CACHE.clear()
        _REGEN_BREAKDOWNS_CACHE.clear()
    _REGEN_STORE_CACHE.clear()


def _get_db_cache_identity(conn: sqlite3.Connection) -> str:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for r in rows:
            name = r[1] if isinstance(r, tuple) else r["name"]
            db_file = r[2] if isinstance(r, tuple) else r["file"]
            if name == "main" and db_file:
                return str(db_file)
    except Exception:
        pass
    return f"mem:{id(conn)}"


def _query_regen_per_drive_metrics(
    conn: sqlite3.Connection,
    car_id: int,
    *,
    step: int = 1,
    drive_ids: Sequence[int] | None = None,
    start_str: str | None = None,
) -> dict[int, list[float]]:
    """Aggregate regen energy/duration/climate-zone metrics per drive_id in one SQL pass."""
    where_parts = [
        "p.car_id = ?",
        "p.drive_id IS NOT NULL",
        "p.power IS NOT NULL",
        "p.power BETWEEN -100 AND 300",
    ]
    params: list[Any] = [car_id]

    if drive_ids is not None:
        ids_clean = sorted({int(d) for d in drive_ids if d is not None})
        if not ids_clean:
            return {}
        out_all: dict[int, list[float]] = {}
        for i in range(0, len(ids_clean), 200):
            chunk = ids_clean[i : i + 200]
            ph = ",".join("?" * len(chunk))
            sub_where = [
                f"p.drive_id IN ({ph})",
                "p.car_id = ?",
                "p.power IS NOT NULL",
                "p.power BETWEEN -100 AND 300",
            ]
            sub_params: list[Any] = list(chunk) + [car_id]
            if step > 1:
                sub_where.append("(p.id % ? = 0)")
                sub_params.append(step)
            sql = _build_regen_per_drive_sql(" AND ".join(sub_where))
            for r in conn.execute(sql, sub_params + [_REGEN_DT_CAP_SECONDS]).fetchall():
                out_all[int(r[0])] = [float(r[j] or 0.0) for j in range(1, 30)]
        return out_all

    if start_str:
        where_parts.append("p.date >= ?")
        params.append(start_str)
    if step > 1:
        where_parts.append("(p.id % ? = 0)")
        params.append(step)

    sql = _build_regen_per_drive_sql(" AND ".join(where_parts))
    rows = conn.execute(sql, params + [_REGEN_DT_CAP_SECONDS]).fetchall()
    return {int(r[0]): [float(r[j] or 0.0) for j in range(1, 30)] for r in rows}


def _build_regen_per_drive_sql(where_sql: str) -> str:
    return f"""
        WITH seq AS (
            SELECT
                p.drive_id,
                julianday(p.date) * 86400.0 AS ts_s,
                p.power,
                COALESCE(p.outside_temp, d.outside_temp_avg) AS eff_temp,
                LAG(julianday(p.date) * 86400.0) OVER (PARTITION BY p.drive_id ORDER BY p.date, p.id) AS prev_ts_s,
                LAG(p.power) OVER (PARTITION BY p.drive_id ORDER BY p.date, p.id) AS prev_power,
                LAG(COALESCE(p.outside_temp, d.outside_temp_avg)) OVER (PARTITION BY p.drive_id ORDER BY p.date, p.id) AS prev_temp
            FROM positions p
            LEFT JOIN drives d ON p.drive_id = d.id
            WHERE {where_sql}
        )
        SELECT
            drive_id,
            COUNT(*) AS step_count,
            SUM(CASE WHEN prev_power < 0 THEN (-prev_power) * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_power > 0 THEN prev_power * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_power < 0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(ts_s - prev_ts_s),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_power < 0 THEN (-prev_power) * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_power > 0 THEN prev_power * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_power < 0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 10.0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp < 0.0 THEN 1 ELSE 0 END),
            SUM(CASE WHEN prev_temp < 0.0 AND prev_power < 0 THEN (-prev_power) * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp < 0.0 AND prev_power > 0 THEN prev_power * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp < 0.0 AND prev_power < 0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp < 0.0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 0.0 AND prev_temp < 10.0 THEN 1 ELSE 0 END),
            SUM(CASE WHEN prev_temp >= 0.0 AND prev_temp < 10.0 AND prev_power < 0 THEN (-prev_power) * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 0.0 AND prev_temp < 10.0 AND prev_power > 0 THEN prev_power * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 0.0 AND prev_temp < 10.0 AND prev_power < 0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 0.0 AND prev_temp < 10.0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_temp <= 30.0 THEN 1 ELSE 0 END),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_temp <= 30.0 AND prev_power < 0 THEN (-prev_power) * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_temp <= 30.0 AND prev_power > 0 THEN prev_power * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_temp <= 30.0 AND prev_power < 0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp >= 10.0 AND prev_temp <= 30.0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp > 30.0 THEN 1 ELSE 0 END),
            SUM(CASE WHEN prev_temp > 30.0 AND prev_power < 0 THEN (-prev_power) * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp > 30.0 AND prev_power > 0 THEN prev_power * (ts_s - prev_ts_s) / 3600.0 ELSE 0.0 END),
            SUM(CASE WHEN prev_temp > 30.0 AND prev_power < 0 THEN (ts_s - prev_ts_s) ELSE 0.0 END),
            SUM(CASE WHEN prev_temp > 30.0 THEN (ts_s - prev_ts_s) ELSE 0.0 END)
        FROM seq
        WHERE prev_ts_s IS NOT NULL
          AND (ts_s - prev_ts_s) > 0.0
          AND (ts_s - prev_ts_s) <= ?
        GROUP BY drive_id
    """


def _load_or_build_regen_store(
    conn: sqlite3.Connection,
    car_id: int,
    fp: dict[str, Any],
    drv_pos_sig: tuple[int, int, str],
) -> dict[str, Any]:
    """Load, incrementally update, or build the unified per-drive regen store (memory + atomic disk)."""
    db_id = _get_db_cache_identity(conn)
    store_key = (
        db_id,
        int(car_id),
        _REGEN_PER_DRIVE_SCHEMA,
        fp["completed_drive_count"],
        fp["min_completed_drive_id"],
        fp["max_completed_drive_id"],
        fp["latest_completed_end_date"],
        drv_pos_sig,
    )

    def _compute() -> dict[str, Any]:
        # 0. Fast path: read directly from precomputed drive_energy_stats table (zero positions scan)
        from backend.energy_precompute import ENERGY_STATS_SCHEMA_VERSION, has_energy_stats_table

        if has_energy_stats_table(conn) and fp["completed_drive_count"] > 0:
            stat_rows = conn.execute(
                """
                SELECT d.id, s.drive_id AS stat_id, s.regen_metrics_json
                FROM drives d
                LEFT JOIN drive_energy_stats s
                  ON s.drive_id = d.id AND s.schema_version >= ?
                WHERE d.car_id = ? AND d.end_date IS NOT NULL
                """,
                (ENERGY_STATS_SCHEMA_VERSION, car_id),
            ).fetchall()
            missing_ids = [int(r["id"]) for r in stat_rows if r["stat_id"] is None]
            precomputed_cnt = len(stat_rows) - len(missing_ids)
            if stat_rows and precomputed_cnt > 0 and len(missing_ids) <= 10:
                per_d: dict[int, list[float]] = {}
                for r in stat_rows:
                    if r["stat_id"] is None:
                        continue
                    raw_j = r["regen_metrics_json"]
                    if not raw_j or raw_j == "[]":
                        continue
                    try:
                        arr = json.loads(raw_j)
                        if isinstance(arr, list) and len(arr) == 29:
                            per_d[int(r["id"])] = [float(x) for x in arr]
                    except Exception:
                        continue
                if missing_ids:
                    per_d.update(_query_regen_per_drive_metrics(conn, car_id, step=1, drive_ids=missing_ids))
                open_did = int(drv_pos_sig[0] or 0)
                if open_did > 0:
                    per_d.update(_query_regen_per_drive_metrics(conn, car_id, step=1, drive_ids=[open_did]))
                return {
                    "sampling_step": 1,
                    "recent_30d_exact_cutoff": None,
                    "per_drive": per_d,
                }

        cache_dir = _get_derived_cache_dir(conn)
        disk_path = (cache_dir / f".cache_regen_drives_c{int(car_id)}.json") if cache_dir else None
        disk_payload = _read_derived_json(disk_path)

        # 1. Exact disk cache hit
        if (
            disk_payload is not None
            and disk_payload.get("schema_version") == _REGEN_PER_DRIVE_SCHEMA
            and disk_payload.get("fingerprint") == fp
            and disk_payload.get("drv_pos_sig") == list(drv_pos_sig)
            and isinstance(disk_payload.get("per_drive"), dict)
        ):
            per_d = {int(k): v for k, v in disk_payload["per_drive"].items() if isinstance(v, list) and len(v) == 29}
            return {
                "sampling_step": int(disk_payload.get("sampling_step") or 1),
                "recent_30d_exact_cutoff": disk_payload.get("recent_30d_exact_cutoff"),
                "per_drive": per_d,
            }

        # 2. Check safe incremental append on top of existing disk cache
        if (
            disk_payload is not None
            and disk_payload.get("schema_version") == _REGEN_PER_DRIVE_SCHEMA
            and isinstance(disk_payload.get("fingerprint"), dict)
            and isinstance(disk_payload.get("per_drive"), dict)
        ):
            old_fp = disk_payload["fingerprint"]
            old_max_id = int(old_fp.get("max_completed_drive_id") or 0)
            old_cnt = int(old_fp.get("completed_drive_count") or 0)
            old_end = str(old_fp.get("latest_completed_end_date") or "")
            if (
                old_max_id > 0
                and old_fp.get("car_id") == fp["car_id"]
                and old_fp.get("min_completed_drive_id") == fp["min_completed_drive_id"]
                and fp["max_completed_drive_id"] >= old_max_id
                and fp["completed_drive_count"] >= old_cnt
            ):
                chk = conn.execute(
                    "SELECT end_date FROM drives WHERE id = ? AND car_id = ?",
                    (old_max_id, car_id),
                ).fetchone()
                if chk is not None and str(chk["end_date"] or "") == old_end:
                    per_d = {
                        int(k): v
                        for k, v in disk_payload["per_drive"].items()
                        if isinstance(v, list) and len(v) == 29
                    }
                    new_rows = conn.execute(
                        "SELECT id FROM drives WHERE car_id = ? AND end_date IS NOT NULL AND id > ?",
                        (car_id, old_max_id),
                    ).fetchall()
                    delta_ids = [int(r["id"]) for r in new_rows]
                    # Also refresh old_max_id if new positions were appended to it
                    if not delta_ids and disk_payload.get("drv_pos_sig") != list(drv_pos_sig):
                        delta_ids.append(old_max_id)
                    if delta_ids:
                        per_d.update(_query_regen_per_drive_metrics(conn, car_id, step=1, drive_ids=delta_ids))
                    # Persist completed drives atomically
                    if disk_path is not None and fp["completed_drive_count"] > 0:
                        _atomic_write_json(
                            disk_path,
                            {
                                "schema_version": _REGEN_PER_DRIVE_SCHEMA,
                                "fingerprint": fp,
                                "drv_pos_sig": list(drv_pos_sig),
                                "sampling_step": int(disk_payload.get("sampling_step") or 1),
                                "recent_30d_exact_cutoff": disk_payload.get("recent_30d_exact_cutoff"),
                                "per_drive": {str(k): v for k, v in per_d.items()},
                            },
                        )
                    # Merge any currently open drive in memory only (not persisted until closed)
                    open_did = int(drv_pos_sig[0] or 0)
                    if open_did > 0:
                        per_d.update(_query_regen_per_drive_metrics(conn, car_id, step=1, drive_ids=[open_did]))
                    return {
                        "sampling_step": int(disk_payload.get("sampling_step") or 1),
                        "recent_30d_exact_cutoff": disk_payload.get("recent_30d_exact_cutoff"),
                        "per_drive": per_d,
                    }

        # 3. Full initial build (single SQL pass across all history + optional exact recent 30d)
        latest_pos = conn.execute(
            "SELECT id, date FROM positions WHERE car_id = ? ORDER BY date DESC LIMIT 1",
            (car_id,),
        ).fetchone()
        if not latest_pos or not latest_pos["date"]:
            return {"sampling_step": 1, "recent_30d_exact_cutoff": None, "per_drive": {}}

        first_pos = conn.execute(
            "SELECT id FROM positions WHERE car_id = ? ORDER BY date ASC LIMIT 1",
            (car_id,),
        ).fetchone()
        max_pos_id = int(latest_pos["id"])
        min_pos_id = int(first_pos["id"]) if first_pos else 0
        span = max(1, max_pos_id - min_pos_id + 1)
        step = 1 if span <= _REGEN_TARGET_POINTS else max(1, span // _REGEN_TARGET_POINTS)

        per_d = _query_regen_per_drive_metrics(conn, car_id, step=step)
        recent_cutoff: str | None = None
        if step > 1:
            end_dt = _parse_utc(latest_pos["date"]) or datetime.now(_UTC)
            recent_cutoff = (end_dt - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            # Sequential range scan via idx_positions_car_date (~1.5s vs 11s random drive seeks)
            per_d.update(_query_regen_per_drive_metrics(conn, car_id, step=1, start_str=recent_cutoff))

        if disk_path is not None and fp["completed_drive_count"] > 0:
            open_did = int(drv_pos_sig[0] or 0)
            persist_map = {str(k): v for k, v in per_d.items() if k != open_did}
            _atomic_write_json(
                disk_path,
                {
                    "schema_version": _REGEN_PER_DRIVE_SCHEMA,
                    "fingerprint": fp,
                    "drv_pos_sig": list(drv_pos_sig),
                    "sampling_step": step,
                    "recent_30d_exact_cutoff": recent_cutoff,
                    "per_drive": persist_map,
                },
            )
        return {
            "sampling_step": step,
            "recent_30d_exact_cutoff": recent_cutoff,
            "per_drive": per_d,
        }

    store, _ = _REGEN_STORE_CACHE.get_or_compute(store_key, _compute)
    return store


def get_regen_savings(
    conn: sqlite3.Connection,
    car_id: int = 1,
    days: int = 365,
) -> dict[str, Any]:
    """Compute regenerative braking energy savings via time-stepped power integration.

    Backed by a unified per-drive incremental persistent cache (keyed by completed-drive
    fingerprint and driving telemetry signature so parked positions never bust the cache).
    """
    t0 = time.perf_counter()
    days_norm = int(days) if int(days) in (0, 30, 90, 365) else 365
    efficiency = _get_car_efficiency(conn, car_id)

    fp = _get_completed_drives_fingerprint(conn, car_id)
    drv_pos_sig = _get_latest_drive_pos_sig(conn, car_id, fp["max_completed_drive_id"])

    cache_key = (
        _get_db_cache_identity(conn),
        int(car_id),
        days_norm,
        fp["completed_drive_count"],
        fp["min_completed_drive_id"],
        fp["max_completed_drive_id"],
        fp["latest_completed_end_date"],
        drv_pos_sig,
    )

    cached_raw: dict[str, Any] | None = None
    with _REGEN_SAVINGS_CACHE_LOCK:
        hit = _REGEN_SAVINGS_CACHE.get(cache_key)
        if hit is not None:
            cached_raw = dict(hit)

    cache_hit = cached_raw is not None

    if cached_raw is None:
        latest_pos = conn.execute(
            "SELECT id, date FROM positions WHERE car_id = ? ORDER BY date DESC LIMIT 1",
            (car_id,),
        ).fetchone()
        end_str = str(latest_pos["date"]) if latest_pos and latest_pos["date"] else None

        if not latest_pos or not end_str:
            cached_raw = {
                "step_count": 0,
                "drive_count": 0,
                "sampling_step": 1,
                "window_start": None,
                "window_end": None,
                "regen_kwh": 0.0,
                "drive_output_kwh": 0.0,
                "regen_duration_sec": 0.0,
                "total_duration_sec": 0.0,
                "warm_regen_kwh": 0.0,
                "warm_output_kwh": 0.0,
                "warm_regen_duration_sec": 0.0,
                "warm_total_duration_sec": 0.0,
                "zone_stats": {
                    k: {"steps": 0, "regen_kwh": 0.0, "output_kwh": 0.0, "regen_dur": 0.0, "total_dur": 0.0}
                    for k in ("cold", "cool", "comfort", "hot")
                },
                "total_distance_km": 0.0,
                "drives_avg_wh_per_km": None,
            }
        else:
            store = _load_or_build_regen_store(conn, car_id, fp, drv_pos_sig)
            per_drive: dict[int, list[float]] = store["per_drive"]
            end_dt = _parse_utc(end_str) or datetime.now(_UTC)
            if days_norm > 0:
                start_dt = end_dt - timedelta(days=days_norm)
                start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
                drv_start_clause = "AND start_date >= ?"
                drv_start_params: tuple[Any, ...] = (start_str,)
                window_start: str | None = start_str
            else:
                first_pos = conn.execute(
                    "SELECT date FROM positions WHERE car_id = ? ORDER BY date ASC LIMIT 1",
                    (car_id,),
                ).fetchone()
                drv_start_clause = ""
                drv_start_params = ()
                window_start = str(first_pos["date"]) if first_pos and first_pos["date"] else None

            drv_rows = conn.execute(
                f"""
                SELECT id, distance, start_rated_range_km, end_rated_range_km
                FROM drives
                WHERE car_id = ?
                  {drv_start_clause}
                """,
                (car_id,) + drv_start_params,
            ).fetchall()

            win_drive_ids: set[int] = set()
            r_used_sum = 0.0
            r_dist_sum = 0.0
            tot_dist_sum = 0.0
            for dr in drv_rows:
                win_drive_ids.add(int(dr["id"]))
                if dr["distance"] is not None and float(dr["distance"]) > 0.5:
                    d_val = float(dr["distance"])
                    tot_dist_sum += d_val
                    if dr["start_rated_range_km"] is not None and dr["end_rated_range_km"] is not None:
                        ru = float(dr["start_rated_range_km"]) - float(dr["end_rated_range_km"])
                        if ru > 0.1:
                            r_used_sum += ru
                            r_dist_sum += d_val
            drives_avg_wh = (
                (r_used_sum * efficiency * 1000.0) / r_dist_sum
                if r_dist_sum > 0.1
                else None
            )

            target_dids = win_drive_ids if days_norm > 0 else set(per_drive.keys())
            tot = [0.0] * 29
            drv_cnt = 0
            for did in target_dids:
                vec = per_drive.get(did)
                if vec is None or vec[0] <= 0:
                    continue
                drv_cnt += 1
                for j in range(29):
                    tot[j] += vec[j]

            eff_step = 1 if (days_norm == 30 and store.get("recent_30d_exact_cutoff")) else int(store["sampling_step"])
            cached_raw = {
                "step_count": int(round(tot[0])),
                "drive_count": drv_cnt,
                "sampling_step": eff_step,
                "window_start": window_start,
                "window_end": end_str,
                "regen_kwh": tot[1],
                "drive_output_kwh": tot[2],
                "regen_duration_sec": tot[3],
                "total_duration_sec": tot[4],
                "warm_regen_kwh": tot[5],
                "warm_output_kwh": tot[6],
                "warm_regen_duration_sec": tot[7],
                "warm_total_duration_sec": tot[8],
                "zone_stats": {
                    "cold": {"steps": int(round(tot[9])), "regen_kwh": tot[10], "output_kwh": tot[11], "regen_dur": tot[12], "total_dur": tot[13]},
                    "cool": {"steps": int(round(tot[14])), "regen_kwh": tot[15], "output_kwh": tot[16], "regen_dur": tot[17], "total_dur": tot[18]},
                    "comfort": {"steps": int(round(tot[19])), "regen_kwh": tot[20], "output_kwh": tot[21], "regen_dur": tot[22], "total_dur": tot[23]},
                    "hot": {"steps": int(round(tot[24])), "regen_kwh": tot[25], "output_kwh": tot[26], "regen_dur": tot[27], "total_dur": tot[28]},
                },
                "total_distance_km": tot_dist_sum,
                "drives_avg_wh_per_km": drives_avg_wh,
            }

        with _REGEN_SAVINGS_CACHE_LOCK:
            if len(_REGEN_SAVINGS_CACHE) >= _REGEN_SAVINGS_CACHE_MAX:
                _REGEN_SAVINGS_CACHE.pop(next(iter(_REGEN_SAVINGS_CACHE)), None)
            _REGEN_SAVINGS_CACHE[cache_key] = dict(cached_raw)

    # Compute calibration- and price-dependent derived values fresh on every call
    regen_kwh = cached_raw["regen_kwh"]
    drive_output_kwh = cached_raw["drive_output_kwh"]
    regen_ratio_pct = (regen_kwh / drive_output_kwh * 100.0) if drive_output_kwh > 0 else 0.0
    regen_dur_sec = cached_raw["regen_duration_sec"]
    total_dur_sec = cached_raw["total_duration_sec"]
    regen_time_ratio_pct = (regen_dur_sec / total_dur_sec * 100.0) if total_dur_sec > 0 else 0.0
    total_dist_km = cached_raw["total_distance_km"]
    regen_kwh_per_100km = (regen_kwh / total_dist_km * 100.0) if total_dist_km > 0.1 else None

    usable_capacity_kwh = _get_usable_capacity_kwh(conn, car_id, efficiency)
    equivalent_full_charges = (regen_kwh / usable_capacity_kwh) if usable_capacity_kwh > 0 else 0.0

    eff_wh_per_km = (
        float(cached_raw["drives_avg_wh_per_km"])
        if cached_raw["drives_avg_wh_per_km"] is not None and cached_raw["drives_avg_wh_per_km"] > 0
        else efficiency * 1000.0
    )
    eff_source = "drives" if cached_raw["drives_avg_wh_per_km"] is not None else "rated"
    equivalent_km = (regen_kwh * 1000.0 / eff_wh_per_km) if eff_wh_per_km > 0 else 0.0

    price_row = conn.execute(
        """
        SELECT SUM(cost) AS total_cost, SUM(charge_energy_used) AS total_kwh
        FROM charging_processes
        WHERE car_id = ?
          AND cost IS NOT NULL AND cost > 0
          AND charge_energy_used IS NOT NULL AND charge_energy_used > 0
        """,
        (car_id,),
    ).fetchone()
    if price_row and price_row["total_cost"] is not None and price_row["total_kwh"] and float(price_row["total_kwh"]) > 0:
        avg_unit_price = float(price_row["total_cost"]) / float(price_row["total_kwh"])
        price_source = "actual"
    else:
        avg_unit_price = _DEFAULT_ELECTRICITY_UNIT_PRICE
        price_source = "default"
    saved_cost_cny = regen_kwh * avg_unit_price

    zone_stats = cached_raw["zone_stats"]
    zone_defs = (
        ("cold", "严寒低温", "<0°C"),
        ("cool", "微凉过渡", "0~10°C"),
        ("comfort", "舒适常温", "10~30°C"),
        ("hot", "高温酷暑", ">30°C"),
    )
    comfort_raw = zone_stats["comfort"]
    comfort_has_data = comfort_raw["output_kwh"] >= 0.5 and comfort_raw["steps"] >= 5
    comfort_ratio_raw = (
        (comfort_raw["regen_kwh"] / comfort_raw["output_kwh"]) * 100.0
        if comfort_has_data and comfort_raw["output_kwh"] > 0
        else None
    )

    zones: list[dict[str, Any]] = []
    for z_key, z_label, z_range in zone_defs:
        zs = zone_stats[z_key]
        has_data = zs["output_kwh"] >= 0.5 and zs["steps"] >= 5
        z_ratio = round((zs["regen_kwh"] / zs["output_kwh"]) * 100.0, 1) if has_data and zs["output_kwh"] > 0 else None
        z_time_ratio = round((zs["regen_dur"] / zs["total_dur"]) * 100.0, 1) if has_data and zs["total_dur"] > 0 else None
        is_base = z_key == "comfort"

        delta_pp: float | None = None
        z_retention: float | None = None
        z_discount: float | None = None
        z_boost: float | None = None
        if has_data and z_ratio is not None and comfort_has_data and comfort_ratio_raw and comfort_ratio_raw > 0:
            base_r = round(comfort_ratio_raw, 1)
            if is_base:
                delta_pp = 0.0
                z_retention = 100.0
                z_discount = 0.0
                z_boost = 0.0
            else:
                delta_pp = round(z_ratio - base_r, 1)
                raw_ret = (z_ratio / base_r) * 100.0
                z_retention = round(raw_ret, 1)
                if z_ratio < base_r:
                    z_discount = round(100.0 - raw_ret, 1)
                    z_boost = 0.0
                else:
                    z_discount = 0.0
                    z_boost = round(raw_ret - 100.0, 1)

        zones.append(
            {
                "key": z_key,
                "label": z_label,
                "temp_range": z_range,
                "is_baseline": is_base,
                "has_data": has_data,
                "step_count": int(zs["steps"]),
                "regen_kwh": round(zs["regen_kwh"], 2),
                "drive_output_kwh": round(zs["output_kwh"], 2),
                "regen_ratio_pct": z_ratio,
                "regen_energy_ratio_pct": z_ratio,
                "regen_time_ratio_pct": z_time_ratio,
                "regen_duration_sec": round(zs["regen_dur"], 1),
                "total_duration_sec": round(zs["total_dur"], 1),
                "delta_pp": delta_pp,
                "retention_pct": z_retention,
                "discount_pct": z_discount,
                "boost_pct": z_boost,
            }
        )

    # Legacy warm/cold summary fields kept for backward compatibility
    warm_r = cached_raw["warm_regen_kwh"]
    warm_o = cached_raw["warm_output_kwh"]
    warm_rd = cached_raw["warm_regen_duration_sec"]
    warm_td = cached_raw["warm_total_duration_sec"]
    cold_zs = zone_stats["cold"]
    cold_r, cold_o, cold_rd, cold_td = cold_zs["regen_kwh"], cold_zs["output_kwh"], cold_zs["regen_dur"], cold_zs["total_dur"]
    warm_ratio = round(warm_r / warm_o * 100.0, 1) if warm_o > 0 else None
    cold_ratio = round(cold_r / cold_o * 100.0, 1) if cold_o > 0 else None
    warm_time_ratio = round(warm_rd / warm_td * 100.0, 1) if warm_td > 0 else None
    cold_time_ratio = round(cold_rd / cold_td * 100.0, 1) if cold_td > 0 else None
    limited_drop_pp = (
        round(warm_ratio - cold_ratio, 1)
        if warm_ratio is not None and cold_ratio is not None
        else None
    )
    limited_drop_rel_pct = (
        round(((warm_ratio - cold_ratio) / warm_ratio) * 100.0, 1)
        if warm_ratio is not None and cold_ratio is not None and warm_ratio > 0
        else None
    )
    retention_pct = (
        round((cold_ratio / warm_ratio) * 100.0, 1)
        if warm_ratio is not None and cold_ratio is not None and warm_ratio > 0
        else None
    )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "car_id": car_id,
        "days": days_norm,
        "window_start": cached_raw["window_start"],
        "window_end": cached_raw["window_end"],
        "integration_method": "left_endpoint",
        "dt_cap_seconds": _REGEN_DT_CAP_SECONDS,
        "sampling_step": int(cached_raw["sampling_step"]),
        "is_sampled": int(cached_raw["sampling_step"]) > 1,
        "step_count": int(cached_raw["step_count"]),
        "drive_count": int(cached_raw["drive_count"]),
        "total_distance_km": round(total_dist_km, 1),
        "regen_kwh": round(regen_kwh, 2),
        "drive_output_kwh": round(drive_output_kwh, 2),
        "regen_ratio_pct": round(regen_ratio_pct, 1),
        "regen_energy_ratio_pct": round(regen_ratio_pct, 1),
        "regen_time_ratio_pct": round(regen_time_ratio_pct, 1),
        "regen_duration_sec": round(regen_dur_sec, 1),
        "total_duration_sec": round(total_dur_sec, 1),
        "regen_kwh_per_100km": round(regen_kwh_per_100km, 1) if regen_kwh_per_100km is not None else None,
        "usable_capacity_kwh": round(usable_capacity_kwh, 2),
        "equivalent_full_charges": round(equivalent_full_charges, 1),
        "avg_wh_per_km": round(eff_wh_per_km, 1),
        "efficiency_source": eff_source,
        "equivalent_km": round(equivalent_km, 1),
        "avg_unit_price": round(avg_unit_price, 2),
        "price_source": price_source,
        "saved_cost_cny": round(saved_cost_cny, 2),
        "climate_comparison": {
            "baseline_key": "comfort",
            "baseline_has_data": comfort_has_data,
            "zones": zones,
            "warm": {
                "label": "常温 (≥10°C)",
                "regen_kwh": round(warm_r, 2),
                "drive_output_kwh": round(warm_o, 2),
                "regen_ratio_pct": warm_ratio,
                "regen_energy_ratio_pct": warm_ratio,
                "regen_time_ratio_pct": warm_time_ratio,
                "regen_duration_sec": round(warm_rd, 1),
                "total_duration_sec": round(warm_td, 1),
            },
            "cold": {
                "label": "严寒 (<0°C)",
                "regen_kwh": round(cold_r, 2),
                "drive_output_kwh": round(cold_o, 2),
                "regen_ratio_pct": cold_ratio,
                "regen_energy_ratio_pct": cold_ratio,
                "regen_time_ratio_pct": cold_time_ratio,
                "regen_duration_sec": round(cold_rd, 1),
                "total_duration_sec": round(cold_td, 1),
            },
            "drop_pct_points": limited_drop_pp,
            "drop_relative_pct": limited_drop_rel_pct,
            "retention_pct": retention_pct,
        },
        "cache_hit": cache_hit,
        "query_ms": elapsed_ms,
    }


def get_regen_breakdowns(
    conn: sqlite3.Connection,
    car_id: int = 1,
    timezone: str = "Asia/Shanghai",
    months: int = 12,
) -> dict[str, Any]:
    """Per-drive regen integration aggregated into temperature buckets & rolling months.

    Reuses the unified per-drive incremental persistent store so breakdowns cost <5ms.
    Aligns strictly with get_temperature_efficiency() (drives.distance > 0.5, drives.outside_temp_avg
    not NULL) and get_monthly_efficiency() (drives.distance > 0.5, local YYYY-MM of start_date).
    """
    t0 = time.perf_counter()
    num_months = max(1, min(int(months), 60))

    fp = _get_completed_drives_fingerprint(conn, car_id)
    drv_pos_sig = _get_latest_drive_pos_sig(conn, car_id, fp["max_completed_drive_id"])

    cache_key = (
        _get_db_cache_identity(conn),
        int(car_id),
        str(timezone),
        fp["completed_drive_count"],
        fp["min_completed_drive_id"],
        fp["max_completed_drive_id"],
        fp["latest_completed_end_date"],
        drv_pos_sig,
    )

    cached_raw: dict[str, Any] | None = None
    with _REGEN_SAVINGS_CACHE_LOCK:
        hit = _REGEN_BREAKDOWNS_CACHE.get(cache_key)
        if hit is not None:
            cached_raw = hit

    cache_hit = cached_raw is not None

    if cached_raw is None:
        store = _load_or_build_regen_store(conn, car_id, fp, drv_pos_sig)
        store_per_drive: dict[int, list[float]] = store["per_drive"]
        if not store_per_drive:
            cached_raw = {
                "sampling_step": 1,
                "step_count": 0,
                "drive_count": 0,
                "per_drive": {},
                "drive_meta": {},
                "latest_ym": None,
            }
        else:
            drv_rows = conn.execute(
                """
                SELECT id, start_date, outside_temp_avg
                FROM drives
                WHERE car_id = ?
                  AND start_date IS NOT NULL
                  AND distance IS NOT NULL
                  AND distance > 0.5
                """,
                (car_id,),
            ).fetchall()
            tz_obj = _get_tz(timezone)
            drive_meta: dict[int, tuple[str, float | None]] = {}
            latest_ym: tuple[int, int] | None = None
            for dr in drv_rows:
                s_dt = _parse_utc(dr["start_date"])
                if s_dt is None:
                    continue
                loc_dt = s_dt.astimezone(tz_obj)
                yy, mm = loc_dt.year, loc_dt.month
                ym = f"{yy:04d}-{mm:02d}"
                if latest_ym is None or (yy, mm) > latest_ym:
                    latest_ym = (yy, mm)
                ot = float(dr["outside_temp_avg"]) if dr["outside_temp_avg"] is not None else None
                drive_meta[int(dr["id"])] = (ym, ot)

            per_drive: dict[int, tuple[float, float, float, float, int]] = {}
            total_steps = 0
            for did, vec in store_per_drive.items():
                if did not in drive_meta:
                    continue
                sc = int(round(vec[0]))
                if sc <= 0:
                    continue
                total_steps += sc
                per_drive[did] = (vec[1], vec[2], vec[3], vec[4], sc)

            cached_raw = {
                "sampling_step": int(store["sampling_step"]),
                "step_count": total_steps,
                "drive_count": len(per_drive),
                "per_drive": per_drive,
                "drive_meta": drive_meta,
                "latest_ym": latest_ym,
            }

        with _REGEN_SAVINGS_CACHE_LOCK:
            if len(_REGEN_BREAKDOWNS_CACHE) >= _REGEN_SAVINGS_CACHE_MAX:
                _REGEN_BREAKDOWNS_CACHE.pop(next(iter(_REGEN_BREAKDOWNS_CACHE)), None)
            _REGEN_BREAKDOWNS_CACHE[cache_key] = cached_raw

    per_drive = cached_raw["per_drive"]
    drive_meta = cached_raw["drive_meta"]
    latest_ym = cached_raw["latest_ym"]

    # 1) Temperature bucket aggregation (matches get_temperature_efficiency: outside_temp_avg NOT NULL)
    temp_acc: dict[str, list[float]] = {label: [0.0, 0.0, 0.0, 0.0, 0.0] for label, _, _ in TEMP_BUCKETS}
    # [regen_kwh, out_kwh, regen_dur, total_dur, drive_count]
    month_acc: dict[str, list[float]] = {}

    for did, (rk, ok, rd, td, _sc) in per_drive.items():
        meta = drive_meta.get(did)
        if not meta:
            continue
        ym, ot = meta
        m = month_acc.setdefault(ym, [0.0, 0.0, 0.0, 0.0, 0.0])
        m[0] += rk
        m[1] += ok
        m[2] += rd
        m[3] += td
        m[4] += 1.0
        if ot is not None:
            t_label = _classify_temp_bucket(ot)
            tb = temp_acc[t_label]
            tb[0] += rk
            tb[1] += ok
            tb[2] += rd
            tb[3] += td
            tb[4] += 1.0

    def _pack(vals: list[float]) -> dict[str, Any]:
        rk, ok, rd, td, dc = vals
        return {
            "drive_count": int(dc),
            "regen_kwh": round(rk, 2),
            "drive_output_kwh": round(ok, 2),
            "regen_ratio_pct": round((rk / ok * 100.0), 1) if ok > 0 else None,
            "regen_time_ratio_pct": round((rd / td * 100.0), 1) if td > 0 else None,
            "regen_duration_sec": round(rd, 1),
            "total_duration_sec": round(td, 1),
        }

    by_temp_bucket: list[dict[str, Any]] = []
    t_tot = [0.0, 0.0, 0.0, 0.0, 0.0]
    for label, _, _ in TEMP_BUCKETS:
        vals = temp_acc[label]
        for i in range(5):
            t_tot[i] += vals[i]
        entry = {"bucket": label}
        entry.update(_pack(vals))
        by_temp_bucket.append(entry)

    by_month: list[dict[str, Any]] = []
    m_tot = [0.0, 0.0, 0.0, 0.0, 0.0]
    if latest_ym is not None:
        cur_y, cur_m = latest_ym
        m_keys: list[str] = []
        for _ in range(num_months):
            m_keys.append(f"{cur_y:04d}-{cur_m:02d}")
            cur_m -= 1
            if cur_m == 0:
                cur_m = 12
                cur_y -= 1
        m_keys.reverse()
        for ym in m_keys:
            vals = month_acc.get(ym, [0.0, 0.0, 0.0, 0.0, 0.0])
            for i in range(5):
                m_tot[i] += vals[i]
            entry = {"month": ym}
            entry.update(_pack(vals))
            by_month.append(entry)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "car_id": car_id,
        "months_requested": num_months,
        "dt_cap_seconds": _REGEN_DT_CAP_SECONDS,
        "sampling_step": int(cached_raw["sampling_step"]),
        "is_sampled": int(cached_raw["sampling_step"]) > 1,
        "step_count": int(cached_raw["step_count"]),
        "drive_count": int(cached_raw["drive_count"]),
        "by_temp_bucket": by_temp_bucket,
        "temp_summary": _pack(t_tot),
        "by_month": by_month,
        "monthly_summary": _pack(m_tot),
        "cache_hit": cache_hit,
        "query_ms": elapsed_ms,
    }


def get_charge_soc_distribution(conn: sqlite3.Connection, car_id: int = 1) -> dict[str, Any]:
    """Return start/end SOC histogram (0-10% .. 90-100%) and averages for valid charges."""
    inv_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM charging_processes cp
        WHERE cp.car_id = ? AND {_INVALID_CHARGE_SQL}
        """,
        (car_id,),
    ).fetchone()
    invalid_filtered = int(inv_row["cnt"]) if inv_row else 0

    rows = conn.execute(
        f"""
        SELECT cp.start_battery_level, cp.end_battery_level
        FROM charging_processes cp
        WHERE cp.car_id = ?
          AND NOT {_INVALID_CHARGE_SQL}
          AND (cp.start_battery_level IS NOT NULL OR cp.end_battery_level IS NOT NULL)
        """,
        (car_id,),
    ).fetchall()

    bins: list[dict[str, Any]] = [
        {
            "range": f"{i * 10}-{(i + 1) * 10}%",
            "min_soc": i * 10,
            "max_soc": (i + 1) * 10,
            "start_count": 0,
            "end_count": 0,
        }
        for i in range(10)
    ]

    start_vals: list[int] = []
    end_vals: list[int] = []
    full_charge_count = 0

    def _bin_idx(soc: int) -> int:
        if soc <= 0:
            return 0
        if soc >= 100:
            return 9
        return min(9, max(0, soc // 10))

    for r in rows:
        if r["start_battery_level"] is not None:
            s_soc = int(r["start_battery_level"])
            start_vals.append(s_soc)
            bins[_bin_idx(s_soc)]["start_count"] += 1
        if r["end_battery_level"] is not None:
            e_soc = int(r["end_battery_level"])
            end_vals.append(e_soc)
            bins[_bin_idx(e_soc)]["end_count"] += 1
            if e_soc >= 95:
                full_charge_count += 1

    total_charges = len(rows)
    avg_start = round(sum(start_vals) / len(start_vals), 1) if start_vals else None
    avg_end = round(sum(end_vals) / len(end_vals), 1) if end_vals else None
    full_ratio = round((full_charge_count / len(end_vals)) * 100.0, 1) if end_vals else 0.0

    return {
        "car_id": car_id,
        "total_charges": total_charges,
        "invalid_sessions_filtered": invalid_filtered,
        "avg_start_soc": avg_start,
        "avg_end_soc": avg_end,
        "full_charge_count": full_charge_count,
        "full_charge_ratio_pct": full_ratio,
        "bins": bins,
    }


CORE_DB_STATS_TABLES: tuple[str, ...] = (
    "cars",
    "drives",
    "charging_processes",
    "charges",
    "positions",
    "states",
    "updates",
    "addresses",
    "geofences",
    "heatmap_cells",
    "daily_metrics",
    "collector_access_stats",
    "wake_audit_events",
)


_LARGE_ESTIMATED_TABLES: frozenset[str] = frozenset({"positions", "charges"})
_EXACT_COUNT_SPAN_THRESHOLD = 20_000


def _table_max_id(conn: sqlite3.Connection, table: str) -> int:
    try:
        row = conn.execute(f"SELECT id FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except sqlite3.OperationalError:
        return 0


def _fast_table_row_count(conn: sqlite3.Connection, table: str) -> tuple[int, bool]:
    """Return (row_count, is_estimated) without full-scanning multi-million-row tables.

    For large append-only tables (positions, charges), uses O(log N) PK endpoints
    when the ID span exceeds _EXACT_COUNT_SPAN_THRESHOLD; smaller tables and test DBs
    use exact COUNT(*).
    """
    if table in _LARGE_ESTIMATED_TABLES:
        try:
            max_row = conn.execute(f"SELECT id FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
            if not max_row or max_row[0] is None:
                return 0, False
            min_row = conn.execute(f"SELECT id FROM {table} ORDER BY id ASC LIMIT 1").fetchone()
            max_id = int(max_row[0])
            min_id = int(min_row[0]) if (min_row and min_row[0] is not None) else 1
            span = max(0, max_id - min_id + 1)
            if span > _EXACT_COUNT_SPAN_THRESHOLD:
                return span, True
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            return (int(row[0]) if row else 0), False
        except sqlite3.OperationalError:
            return 0, False
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return (int(row[0]) if row else 0), False
    except sqlite3.OperationalError:
        return 0, False


def _fast_raw_archive_stats(conn: sqlite3.Connection, db_ident: str) -> dict[str, Any]:
    """Compute telemetry_raw_archives totals incrementally by PK watermark."""
    zero = {
        "row_count": 0,
        "raw_bytes": 0,
        "compressed_bytes": 0,
        "compressed_mb": 0.0,
        "compression_ratio_pct": 0.0,
    }
    try:
        max_id = _table_max_id(conn, "telemetry_raw_archives")
        if max_id <= 0:
            with _RAW_ARCHIVE_AGG_LOCK:
                _RAW_ARCHIVE_AGG_STATE.pop(db_ident, None)
            return zero

        with _RAW_ARCHIVE_AGG_LOCK:
            prev = _RAW_ARCHIVE_AGG_STATE.get(db_ident)

        if prev is not None and prev[0] == max_id:
            a_cnt, a_raw, a_comp = prev[1], prev[2], prev[3]
        elif prev is not None and 0 < prev[0] < max_id:
            ar = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(raw_bytes), 0) AS raw_b,
                       COALESCE(SUM(compressed_bytes), 0) AS comp_b
                FROM telemetry_raw_archives
                WHERE id > ? AND id <= ?
                """,
                (prev[0], max_id),
            ).fetchone()
            a_cnt = prev[1] + int(ar[0] or 0) if ar else prev[1]
            a_raw = prev[2] + int(ar[1] or 0) if ar else prev[2]
            a_comp = prev[3] + int(ar[2] or 0) if ar else prev[3]
            with _RAW_ARCHIVE_AGG_LOCK:
                _RAW_ARCHIVE_AGG_STATE[db_ident] = (max_id, a_cnt, a_raw, a_comp)
        else:
            ar = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(raw_bytes), 0) AS raw_b,
                       COALESCE(SUM(compressed_bytes), 0) AS comp_b
                FROM telemetry_raw_archives
                WHERE id <= ?
                """,
                (max_id,),
            ).fetchone()
            a_cnt = int(ar[0] or 0) if ar else 0
            a_raw = int(ar[1] or 0) if ar else 0
            a_comp = int(ar[2] or 0) if ar else 0
            with _RAW_ARCHIVE_AGG_LOCK:
                _RAW_ARCHIVE_AGG_STATE[db_ident] = (max_id, a_cnt, a_raw, a_comp)

        ratio = round((1.0 - (a_comp / a_raw)) * 100.0, 1) if a_raw > 0 else 0.0
        return {
            "row_count": a_cnt,
            "raw_bytes": a_raw,
            "compressed_bytes": a_comp,
            "compressed_mb": round(a_comp / (1024.0 * 1024.0), 2),
            "compression_ratio_pct": max(0.0, ratio),
        }
    except sqlite3.OperationalError:
        return zero


def get_database_stats(conn: sqlite3.Connection, db_path: str | Path | None = None) -> dict[str, Any]:
    """Return SQLite DB file size (MB) and fast row counts across all 13 core tables."""
    resolved_path: Path | None = None
    if db_path is not None and str(db_path) != ":memory:":
        resolved_path = Path(db_path)
    else:
        try:
            db_list = conn.execute("PRAGMA database_list").fetchall()
            for item in db_list:
                if item[1] == "main" and item[2]:
                    resolved_path = Path(item[2])
                    break
        except Exception:
            resolved_path = None

    db_size_bytes = 0
    if resolved_path is not None and resolved_path.exists():
        try:
            db_size_bytes = os.path.getsize(resolved_path)
            # Include WAL file size if present for accurate on-disk footprint
            wal_path = Path(f"{resolved_path}-wal")
            if wal_path.exists():
                db_size_bytes += os.path.getsize(wal_path)
        except OSError:
            db_size_bytes = 0
    else:
        try:
            pc = conn.execute("PRAGMA page_count").fetchone()
            ps = conn.execute("PRAGMA page_size").fetchone()
            if pc and ps:
                db_size_bytes = int(pc[0]) * int(ps[0])
        except Exception:
            db_size_bytes = 0

    db_ident = _get_db_cache_identity(conn)
    watermark = (
        db_ident,
        _table_max_id(conn, "positions"),
        _table_max_id(conn, "charges"),
        _table_max_id(conn, "drives"),
        _table_max_id(conn, "states"),
        _table_max_id(conn, "telemetry_raw_archives"),
        int(time.monotonic() // 15),
    )

    def _compute_table_stats() -> dict[str, Any]:
        tables: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        total_rows = 0
        for tbl in CORE_DB_STATS_TABLES:
            cnt, is_est = _fast_table_row_count(conn, tbl)
            entry: dict[str, Any] = {"table": tbl, "row_count": cnt}
            if is_est:
                entry["estimated"] = True
            tables.append(entry)
            counts[tbl] = cnt
            total_rows += cnt
        raw_archive_stats = _fast_raw_archive_stats(conn, db_ident)
        return {
            "total_rows": total_rows,
            "tables": tables,
            "counts": counts,
            "raw_archive_stats": raw_archive_stats,
        }

    if db_ident.startswith("mem:"):
        cached_stats = _compute_table_stats()
    else:
        cached_stats, _ = _DB_STATS_CACHE.get_or_compute(watermark, _compute_table_stats)

    latest_backup: dict[str, Any] | None = None
    if resolved_path is not None:
        backup_dir = resolved_path.parent / "backups"
        if backup_dir.exists() and backup_dir.is_dir():
            try:
                candidates = [p for p in backup_dir.glob("*.db") if p.is_file() and not p.name.startswith(".")]
                if candidates:
                    newest = max(candidates, key=lambda p: p.stat().st_mtime)
                    st = newest.stat()
                    latest_backup = {
                        "filename": newest.name,
                        "size_bytes": int(st.st_size),
                        "size_mb": round(st.st_size / (1024.0 * 1024.0), 2),
                        "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    }
            except OSError:
                latest_backup = None

    return {
        "db_size_bytes": db_size_bytes,
        "db_size_mb": round(db_size_bytes / (1024.0 * 1024.0), 2),
        "total_rows": cached_stats["total_rows"],
        "tables": cached_stats["tables"],
        "counts": cached_stats["counts"],
        "raw_archive_stats": cached_stats["raw_archive_stats"],
        "latest_backup": latest_backup,
    }
