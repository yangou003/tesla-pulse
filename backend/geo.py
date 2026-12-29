from __future__ import annotations

import json
import math
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime, time, timedelta, timezone
from typing import Any, Mapping, Sequence

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

_PI = math.pi
_A = 6378245.0  # Krasovsky 1940 semi-major axis
_EE = 0.00669342162296594323  # Krasovsky 1940 eccentricity squared
_EARTH_RADIUS_M = 6371000.0


def out_of_china(lat: float, lng: float) -> bool:
    """Return True if WGS-84/GCJ-02 coordinate is outside mainland China bounds."""
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = (
        -100.0
        + 2.0 * x
        + 3.0 * y
        + 0.2 * y * y
        + 0.1 * x * y
        + 0.2 * math.sqrt(abs(x))
    )
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(x: float, y: float) -> float:
    ret = (
        300.0
        + x
        + 2.0 * y
        + 0.1 * x * x
        + 0.1 * x * y
        + 0.1 * math.sqrt(abs(x))
    )
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def _delta(lat: float, lng: float) -> tuple[float, float]:
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlng = (dlng * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return dlat, dlng


def wgs84_to_gcj02(lat: float, lng: float) -> tuple[float, float]:
    """Convert WGS-84 (lat, lng) to GCJ-02. Coordinates outside China are unchanged."""
    if out_of_china(lat, lng):
        return (lat, lng)
    dlat, dlng = _delta(lat, lng)
    return (lat + dlat, lng + dlng)


def gcj02_to_wgs84(lat: float, lng: float) -> tuple[float, float]:
    """Convert GCJ-02 (lat, lng) to WGS-84 using iterative refinement (< 0.01m error)."""
    if out_of_china(lat, lng):
        return (lat, lng)
    wgs_lat, wgs_lng = lat, lng
    for _ in range(6):
        est_lat, est_lng = wgs84_to_gcj02(wgs_lat, wgs_lng)
        dlat = est_lat - lat
        dlng = est_lng - lng
        wgs_lat -= dlat
        wgs_lng -= dlng
        if abs(dlat) < 1e-10 and abs(dlng) < 1e-10:
            break
    return (wgs_lat, wgs_lng)


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate great-circle distance in meters between two WGS-84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * _EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def match_geofence(
    lat: float | None,
    lng: float | None,
    geofences: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Return the closest matching geofence containing (lat, lng), or None."""
    if lat is None or lng is None or not geofences:
        return None
    best_gf: dict[str, Any] | None = None
    best_dist = float("inf")
    best_radius = float("inf")
    for gf in geofences:
        gf_lat = gf.get("latitude")
        gf_lng = gf.get("longitude")
        radius = gf.get("radius")
        if gf_lat is None or gf_lng is None or radius is None:
            continue
        dist = haversine_m(float(lat), float(lng), float(gf_lat), float(gf_lng))
        rad_f = float(radius)
        if dist <= rad_f and (dist < best_dist or (dist == best_dist and rad_f < best_radius)):
            best_dist = dist
            best_radius = rad_f
            best_gf = dict(gf)
            best_gf["distance_m"] = dist
    return best_gf


def _get_tz(timezone_name: str) -> Any:
    if ZoneInfo is not None:
        try:
            return ZoneInfo(timezone_name)
        except Exception:
            pass
    if timezone_name == "Asia/Shanghai":
        return timezone(timedelta(hours=8))
    return timezone.utc


def _parse_iso_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_hhmm(hhmm: str) -> int:
    """Parse 'HH:MM' (including '24:00') into minutes from midnight."""
    parts = hhmm.strip().split(":")
    hour = int(parts[0])
    minute = int(parts[1]) if len(parts) > 1 else 0
    if hour == 24 and minute == 0:
        return 24 * 60
    return hour * 60 + minute


def _parse_tou_config(
    raw_config: Any,
    fallback_rate: float,
) -> tuple[list[tuple[int, int, float]], float]:
    """Parse TOU config JSON into a list of daily (start_min, end_min, rate) segments."""
    if not raw_config:
        return [], fallback_rate
    cfg = json.loads(raw_config) if isinstance(raw_config, str) else raw_config
    if isinstance(cfg, list):
        periods = cfg
        tou_default = fallback_rate
    elif isinstance(cfg, dict):
        periods = cfg.get("periods") or cfg.get("tiers") or cfg.get("slots") or []
        raw_def = cfg.get("default_rate")
        tou_default = float(raw_def) if raw_def is not None else fallback_rate
    else:
        return [], fallback_rate

    segments: list[tuple[int, int, float]] = []
    for item in periods:
        if not isinstance(item, Mapping):
            continue
        start_str = item.get("start")
        end_str = item.get("end")
        rate_val = item.get("rate") if item.get("rate") is not None else item.get("price")
        if start_str is None or end_str is None or rate_val is None:
            continue
        s_min = _parse_hhmm(str(start_str))
        e_min = _parse_hhmm(str(end_str))
        rate = float(rate_val)
        if s_min == e_min:
            continue
        if s_min < e_min:
            segments.append((s_min, e_min, rate))
        else:
            # Cross-midnight interval (e.g., 22:00 -> 06:00)
            segments.append((s_min, 24 * 60, rate))
            if e_min > 0:
                segments.append((0, e_min, rate))
    return segments, tou_default


def calc_tou_cost(
    start_iso: str | None,
    end_iso: str | None,
    energy_kwh: float | None,
    geofence: Mapping[str, Any] | None,
    default_rate: float = 0.52,
    timezone_name: str = "Asia/Shanghai",
) -> float:
    """Calculate charging cost supporting flat and Time-of-Use (TOU) tariffs.

    Splits energy proportionally by duration spent in each local-timezone tariff slot,
    properly handling cross-midnight and multi-day charging sessions.
    """
    if energy_kwh is None or energy_kwh <= 0:
        return 0.0

    energy = float(energy_kwh)
    session_fee = float(geofence.get("session_fee") or 0.0) if geofence else 0.0
    tariff_mode = str(geofence.get("tariff_mode") or "flat").strip().lower() if geofence else "flat"
    gf_rate = geofence.get("cost_per_unit") if geofence else None
    fallback_rate = float(gf_rate) if gf_rate is not None else float(default_rate)

    if tariff_mode != "tou" or not geofence or not start_iso or not end_iso:
        return round(energy * fallback_rate + session_fee, 4)

    segments, tou_default = _parse_tou_config(geofence.get("tou_config_json"), fallback_rate)
    if not segments:
        return round(energy * fallback_rate + session_fee, 4)

    tz = _get_tz(timezone_name)
    start_dt = _parse_iso_utc(start_iso).astimezone(tz)
    end_dt = _parse_iso_utc(end_iso).astimezone(tz)

    total_seconds = (end_dt - start_dt).total_seconds()
    if total_seconds <= 0:
        minute_of_day = start_dt.hour * 60 + start_dt.minute + start_dt.second / 60.0
        matched_rate = tou_default
        for s_min, e_min, rate in segments:
            if s_min <= minute_of_day < e_min:
                matched_rate = rate
                break
        return round(energy * matched_rate + session_fee, 4)

    weighted_rate_seconds = 0.0
    covered_seconds = 0.0

    current_day = start_dt.date()
    last_day = end_dt.date()
    while current_day <= last_day:
        day_start = datetime.combine(current_day, time(0, 0), tzinfo=tz)
        for s_min, e_min, rate in segments:
            seg_start = day_start + timedelta(minutes=s_min)
            seg_end = day_start + timedelta(minutes=e_min)
            overlap_start = max(start_dt, seg_start)
            overlap_end = min(end_dt, seg_end)
            if overlap_end > overlap_start:
                overlap_sec = (overlap_end - overlap_start).total_seconds()
                weighted_rate_seconds += overlap_sec * rate
                covered_seconds += overlap_sec
        current_day += timedelta(days=1)

    uncovered_seconds = max(0.0, total_seconds - covered_seconds)
    weighted_rate_seconds += uncovered_seconds * tou_default

    avg_rate = weighted_rate_seconds / total_seconds
    return round(energy * avg_rate + session_fee, 4)


def _lookup_cached_address(
    conn: sqlite3.Connection,
    lat: float,
    lng: float,
    cache_radius_m: float = 150.0,
) -> dict[str, Any] | None:
    lat_pad = cache_radius_m / 111000.0 + 0.0005
    cos_lat = max(0.1, math.cos(math.radians(lat)))
    lng_pad = cache_radius_m / (111000.0 * cos_lat) + 0.0005

    cur = conn.execute(
        """
        SELECT id, display_name, latitude, longitude, name, house_number, road,
               neighbourhood, city, county, postcode, state, state_district,
               country, osm_id, osm_type
        FROM addresses
        WHERE latitude BETWEEN ? AND ?
          AND longitude BETWEEN ? AND ?
        """,
        (lat - lat_pad, lat + lat_pad, lng - lng_pad, lng + lng_pad),
    )
    best: dict[str, Any] | None = None
    best_dist = float("inf")
    for row in cur.fetchall():
        r_lat = row["latitude"] if isinstance(row, sqlite3.Row) else row[2]
        r_lng = row["longitude"] if isinstance(row, sqlite3.Row) else row[3]
        if r_lat is None or r_lng is None:
            continue
        dist = haversine_m(lat, lng, float(r_lat), float(r_lng))
        if dist <= cache_radius_m and dist < best_dist:
            best_dist = dist
            best = dict(row) if isinstance(row, sqlite3.Row) else {
                "id": row[0],
                "display_name": row[1],
                "latitude": row[2],
                "longitude": row[3],
                "name": row[4],
                "house_number": row[5],
                "road": row[6],
                "neighbourhood": row[7],
                "city": row[8],
                "county": row[9],
                "postcode": row[10],
                "state": row[11],
                "state_district": row[12],
                "country": row[13],
                "osm_id": row[14],
                "osm_type": row[15],
            }
    return best


def _http_get_json(url: str, headers: dict[str, str] | None = None, timeout: float = 5.0) -> Any:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "TeslaPulse/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _regeo_amap(lat: float, lng: float, amap_web_key: str, timeout: float) -> dict[str, Any] | None:
    gcj_lat, gcj_lng = wgs84_to_gcj02(lat, lng)
    params = urllib.parse.urlencode(
        {
            "location": f"{gcj_lng:.6f},{gcj_lat:.6f}",
            "key": amap_web_key,
            "extensions": "base",
            "output": "JSON",
        }
    )
    data = _http_get_json(f"https://restapi.amap.com/v3/geocode/regeo?{params}", timeout=timeout)
    if str(data.get("status")) != "1":
        return None
    regeo = data.get("regeocode") or {}
    formatted = regeo.get("formatted_address")
    if not formatted:
        return None
    comp = regeo.get("addressComponent") or {}
    city = comp.get("city")
    if isinstance(city, list):
        city = comp.get("province") or ""
    street = comp.get("streetNumber") or {}
    road = street.get("street") if isinstance(street, dict) else ""
    house_number = street.get("number") if isinstance(street, dict) else ""
    neighborhood = comp.get("neighborhood") or {}
    nb_name = neighborhood.get("name") if isinstance(neighborhood, dict) else ""
    if isinstance(nb_name, list):
        nb_name = ""
    return {
        "display_name": formatted,
        "name": nb_name or formatted,
        "house_number": house_number or None,
        "road": road or None,
        "neighbourhood": nb_name or None,
        "city": city or None,
        "county": comp.get("district") or None,
        "state": comp.get("province") or None,
        "country": comp.get("country") or "中国",
        "raw": json.dumps(data, ensure_ascii=False),
    }


def _regeo_mapbox(lat: float, lng: float, token: str, timeout: float) -> dict[str, Any] | None:
    params = urllib.parse.urlencode({"access_token": token, "language": "zh-Hans,en", "limit": "1"})
    url = f"https://api.mapbox.com/geocoding/v5/mapbox.places/{lng:.6f},{lat:.6f}.json?{params}"
    data = _http_get_json(url, timeout=timeout)
    features = data.get("features") or []
    if not features:
        return None
    feat = features[0]
    place_name = feat.get("place_name")
    if not place_name:
        return None
    ctx = {c.get("id", "").split(".")[0]: c.get("text") for c in (feat.get("context") or [])}
    return {
        "display_name": place_name,
        "name": feat.get("text") or place_name,
        "house_number": feat.get("address"),
        "road": feat.get("text"),
        "neighbourhood": ctx.get("neighborhood"),
        "city": ctx.get("place"),
        "county": ctx.get("district"),
        "state": ctx.get("region"),
        "country": ctx.get("country"),
        "raw": json.dumps(feat, ensure_ascii=False),
    }


def _regeo_osm(lat: float, lng: float, timeout: float) -> dict[str, Any] | None:
    params = urllib.parse.urlencode(
        {"format": "jsonv2", "lat": f"{lat:.6f}", "lon": f"{lng:.6f}", "accept-language": "zh-CN,en"}
    )
    url = f"https://nominatim.openstreetmap.org/reverse?{params}"
    data = _http_get_json(url, headers={"User-Agent": "TeslaPulse/1.0 (self-hosted)"}, timeout=timeout)
    display_name = data.get("display_name")
    if not display_name:
        return None
    addr = data.get("address") or {}
    return {
        "display_name": display_name,
        "name": data.get("name") or addr.get("amenity") or addr.get("road") or display_name,
        "house_number": addr.get("house_number"),
        "road": addr.get("road"),
        "neighbourhood": addr.get("neighbourhood") or addr.get("suburb"),
        "city": addr.get("city") or addr.get("town") or addr.get("village"),
        "county": addr.get("county") or addr.get("city_district"),
        "postcode": addr.get("postcode"),
        "state": addr.get("state"),
        "state_district": addr.get("state_district"),
        "country": addr.get("country"),
        "osm_id": data.get("osm_id"),
        "osm_type": data.get("osm_type"),
        "raw": json.dumps(data, ensure_ascii=False),
    }


def reverse_geocode(
    lat: float | None,
    lng: float | None,
    conn: sqlite3.Connection | None,
    settings: Mapping[str, Any] | None = None,
    cache_radius_m: float = 150.0,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Resolve WGS-84 (lat, lng) to an address using local cache first, then configured APIs.

    Gracefully returns None if no provider key is configured or the network is unavailable.
    Never called during historical dump import.
    """
    if lat is None or lng is None:
        return None

    lat_f, lng_f = float(lat), float(lng)
    if conn is not None:
        cached = _lookup_cached_address(conn, lat_f, lng_f, cache_radius_m=cache_radius_m)
        if cached is not None:
            return cached

    cfg = dict(settings or {})
    if cfg.get("offline_mode"):
        return None

    result: dict[str, Any] | None = None
    amap_web_key = str(cfg.get("amap_web_key") or "").strip()
    mapbox_token = str(cfg.get("mapbox_token") or "").strip()
    osm_enabled = bool(cfg.get("osm_nominatim_enabled", False))

    try:
        if amap_web_key:
            result = _regeo_amap(lat_f, lng_f, amap_web_key, timeout=timeout)
        if result is None and mapbox_token:
            result = _regeo_mapbox(lat_f, lng_f, mapbox_token, timeout=timeout)
        if result is None and osm_enabled:
            result = _regeo_osm(lat_f, lng_f, timeout=timeout)
    except Exception:
        return None

    if result is None:
        return None

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    record = {
        "display_name": result.get("display_name"),
        "latitude": lat_f,
        "longitude": lng_f,
        "name": result.get("name"),
        "house_number": result.get("house_number"),
        "road": result.get("road"),
        "neighbourhood": result.get("neighbourhood"),
        "city": result.get("city"),
        "county": result.get("county"),
        "postcode": result.get("postcode"),
        "state": result.get("state"),
        "state_district": result.get("state_district"),
        "country": result.get("country"),
        "raw": result.get("raw"),
        "inserted_at": now_iso,
        "updated_at": now_iso,
        "osm_id": result.get("osm_id"),
        "osm_type": result.get("osm_type"),
    }

    if conn is not None:
        cur = conn.execute(
            """
            INSERT INTO addresses (
                display_name, latitude, longitude, name, house_number, road,
                neighbourhood, city, county, postcode, state, state_district,
                country, raw, inserted_at, updated_at, osm_id, osm_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["display_name"],
                record["latitude"],
                record["longitude"],
                record["name"],
                record["house_number"],
                record["road"],
                record["neighbourhood"],
                record["city"],
                record["county"],
                record["postcode"],
                record["state"],
                record["state_district"],
                record["country"],
                record["raw"],
                record["inserted_at"],
                record["updated_at"],
                record["osm_id"],
                record["osm_type"],
            ),
        )
        conn.commit()
        record["id"] = cur.lastrowid

    return record
