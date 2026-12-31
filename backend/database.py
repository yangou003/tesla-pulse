from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from backend.config import (
    DEFAULT_RUNTIME_SETTINGS,
    decrypt_secret,
    encrypt_secret,
)

DB_WRITE_LOCK: asyncio.Lock = asyncio.Lock()
DB_THREAD_LOCK: threading.RLock = threading.RLock()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cars (
    id INTEGER PRIMARY KEY,
    eid INTEGER,
    vid INTEGER,
    model TEXT,
    efficiency REAL,
    inserted_at TEXT,
    updated_at TEXT,
    vin TEXT,
    name TEXT,
    trim_badging TEXT,
    settings_id INTEGER,
    exterior_color TEXT,
    spoiler_type TEXT,
    wheel_type TEXT,
    display_priority INTEGER,
    marketing_name TEXT
);

CREATE TABLE IF NOT EXISTS car_settings (
    id INTEGER PRIMARY KEY,
    suspend_min INTEGER NOT NULL DEFAULT 21,
    suspend_after_idle_min INTEGER NOT NULL DEFAULT 15,
    req_not_unlocked INTEGER NOT NULL DEFAULT 0,
    free_supercharging INTEGER NOT NULL DEFAULT 0,
    use_streaming_api INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 0,
    lfp_battery INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY,
    unit_of_length TEXT DEFAULT 'km',
    unit_of_temperature TEXT DEFAULT 'C',
    preferred_range TEXT DEFAULT 'rated',
    base_url TEXT,
    grafana_url TEXT,
    language TEXT DEFAULT 'zh',
    unit_of_pressure TEXT DEFAULT 'bar'
);

CREATE TABLE IF NOT EXISTS addresses (
    id INTEGER PRIMARY KEY,
    display_name TEXT,
    latitude REAL,
    longitude REAL,
    name TEXT,
    house_number TEXT,
    road TEXT,
    neighbourhood TEXT,
    city TEXT,
    county TEXT,
    postcode TEXT,
    state TEXT,
    state_district TEXT,
    country TEXT,
    raw TEXT,
    inserted_at TEXT,
    updated_at TEXT,
    osm_id INTEGER,
    osm_type TEXT
);

CREATE TABLE IF NOT EXISTS geofences (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    radius REAL NOT NULL DEFAULT 50,
    inserted_at TEXT,
    updated_at TEXT,
    cost_per_unit REAL,
    session_fee REAL DEFAULT 0,
    billing_type TEXT DEFAULT 'per_kwh',
    tariff_mode TEXT NOT NULL DEFAULT 'flat',
    tou_config_json TEXT
);

CREATE TABLE IF NOT EXISTS drives (
    id INTEGER PRIMARY KEY,
    start_date TEXT,
    end_date TEXT,
    outside_temp_avg REAL,
    speed_max INTEGER,
    power_max INTEGER,
    power_min INTEGER,
    start_ideal_range_km REAL,
    end_ideal_range_km REAL,
    start_km REAL,
    end_km REAL,
    distance REAL,
    duration_min INTEGER,
    car_id INTEGER,
    inside_temp_avg REAL,
    start_address_id INTEGER,
    end_address_id INTEGER,
    start_rated_range_km REAL,
    end_rated_range_km REAL,
    start_position_id INTEGER,
    end_position_id INTEGER,
    start_geofence_id INTEGER,
    end_geofence_id INTEGER
);

CREATE TABLE IF NOT EXISTS charging_processes (
    id INTEGER PRIMARY KEY,
    start_date TEXT,
    end_date TEXT,
    charge_energy_added REAL,
    start_ideal_range_km REAL,
    end_ideal_range_km REAL,
    start_battery_level INTEGER,
    end_battery_level INTEGER,
    duration_min INTEGER,
    outside_temp_avg REAL,
    car_id INTEGER,
    position_id INTEGER,
    address_id INTEGER,
    start_rated_range_km REAL,
    end_rated_range_km REAL,
    geofence_id INTEGER,
    charge_energy_used REAL,
    cost REAL,
    cost_locked INTEGER DEFAULT 0,
    cost_note TEXT
);

CREATE TABLE IF NOT EXISTS charges (
    id INTEGER PRIMARY KEY,
    date TEXT,
    battery_heater_on INTEGER,
    battery_level INTEGER,
    charge_energy_added REAL,
    charger_actual_current INTEGER,
    charger_phases INTEGER,
    charger_pilot_current INTEGER,
    charger_power INTEGER,
    charger_voltage INTEGER,
    fast_charger_present INTEGER,
    conn_charge_cable TEXT,
    fast_charger_brand TEXT,
    fast_charger_type TEXT,
    ideal_battery_range_km REAL,
    not_enough_power_to_heat INTEGER,
    outside_temp REAL,
    charging_process_id INTEGER,
    battery_heater INTEGER,
    battery_heater_no_power INTEGER,
    rated_battery_range_km REAL,
    usable_battery_level INTEGER
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY,
    date TEXT,
    latitude REAL,
    longitude REAL,
    speed INTEGER,
    power INTEGER,
    odometer REAL,
    ideal_battery_range_km REAL,
    battery_level INTEGER,
    outside_temp REAL,
    elevation INTEGER,
    fan_status INTEGER,
    driver_temp_setting REAL,
    passenger_temp_setting REAL,
    is_climate_on INTEGER,
    is_rear_defroster_on INTEGER,
    is_front_defroster_on INTEGER,
    car_id INTEGER,
    drive_id INTEGER,
    inside_temp REAL,
    battery_heater INTEGER,
    battery_heater_on INTEGER,
    battery_heater_no_power INTEGER,
    est_battery_range_km REAL,
    rated_battery_range_km REAL,
    usable_battery_level INTEGER,
    tpms_pressure_fl REAL,
    tpms_pressure_fr REAL,
    tpms_pressure_rl REAL,
    tpms_pressure_rr REAL,
    climate_keeper_mode TEXT,
    is_preconditioning INTEGER,
    defrost_mode INTEGER,
    cabin_overheat_protection TEXT,
    seat_heater_left INTEGER,
    seat_heater_right INTEGER,
    seat_heater_rear_left INTEGER,
    seat_heater_rear_center INTEGER,
    seat_heater_rear_right INTEGER,
    steering_wheel_heater INTEGER,
    auto_seat_climate_left INTEGER,
    auto_seat_climate_right INTEGER,
    sentry_mode INTEGER,
    locked INTEGER,
    is_user_present INTEGER,
    valet_mode INTEGER,
    dashcam_state TEXT,
    feature_keep_accessory_power INTEGER,
    fd_window INTEGER,
    fp_window INTEGER,
    rd_window INTEGER,
    rp_window INTEGER,
    df INTEGER,
    pf INTEGER,
    dr INTEGER,
    pr INTEGER,
    ft INTEGER,
    rt INTEGER,
    charge_limit_soc INTEGER,
    time_to_full_charge REAL,
    charger_phases INTEGER,
    preconditioning_enabled INTEGER,
    scheduled_charging_mode TEXT,
    off_peak_charging_enabled INTEGER,
    active_route_destination TEXT,
    active_route_energy_at_arrival INTEGER,
    active_route_miles_to_arrival REAL
);

CREATE TABLE IF NOT EXISTS states (
    id INTEGER PRIMARY KEY,
    state TEXT,
    start_date TEXT,
    end_date TEXT,
    car_id INTEGER
);

CREATE TABLE IF NOT EXISTS updates (
    id INTEGER PRIMARY KEY,
    start_date TEXT,
    end_date TEXT,
    version TEXT,
    car_id INTEGER
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    is_secret INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS collector_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    event_type TEXT NOT NULL,
    state TEXT,
    message TEXT,
    meta_json TEXT
);

CREATE TABLE IF NOT EXISTS heatmap_cells (
    lat_cell REAL NOT NULL,
    lng_cell REAL NOT NULL,
    point_count INTEGER NOT NULL DEFAULT 0,
    drive_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    PRIMARY KEY (lat_cell, lng_cell)
);

CREATE TABLE IF NOT EXISTS daily_metrics (
    day TEXT NOT NULL,
    car_id INTEGER NOT NULL,
    drive_count INTEGER NOT NULL DEFAULT 0,
    distance_km REAL NOT NULL DEFAULT 0,
    energy_added_kwh REAL NOT NULL DEFAULT 0,
    charge_cost REAL NOT NULL DEFAULT 0,
    avg_outside_temp REAL,
    min_outside_temp REAL,
    max_outside_temp REAL,
    drive_duration_min INTEGER NOT NULL DEFAULT 0,
    charge_duration_min INTEGER NOT NULL DEFAULT 0,
    max_speed INTEGER,
    avg_wh_per_km REAL,
    max_rated_range_km REAL,
    end_odometer_km REAL,
    PRIMARY KEY (day, car_id)
);

CREATE INDEX IF NOT EXISTS idx_positions_drive_date ON positions(drive_id, date);
CREATE INDEX IF NOT EXISTS idx_positions_car_date ON positions(car_id, date);
CREATE INDEX IF NOT EXISTS idx_drives_start ON drives(start_date);
CREATE INDEX IF NOT EXISTS idx_drives_car_start ON drives(car_id, start_date);
CREATE INDEX IF NOT EXISTS idx_charging_processes_car_start ON charging_processes(car_id, start_date);
CREATE INDEX IF NOT EXISTS idx_charges_proc_date ON charges(charging_process_id, date);
CREATE TABLE IF NOT EXISTS collector_access_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    minute_bucket TEXT NOT NULL,
    request_type TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    UNIQUE(minute_bucket, request_type)
);

CREATE TABLE IF NOT EXISTS wake_audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER DEFAULT 1,
    event_type TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT,
    duration_min REAL,
    start_battery_level REAL,
    end_battery_level REAL,
    start_usable_battery_level REAL,
    end_usable_battery_level REAL,
    block_reasons TEXT,
    is_suspected_external INTEGER DEFAULT 0,
    summary TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS ota_release_notes (
    version TEXT PRIMARY KEY,
    title TEXT,
    release_date TEXT,
    highlights_json TEXT,
    source_url TEXT,
    fetched_at TEXT,
    is_fallback INTEGER NOT NULL DEFAULT 0,
    custom_note TEXT
);

CREATE TABLE IF NOT EXISTS telemetry_raw_archives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER NOT NULL DEFAULT 1,
    date TEXT NOT NULL,
    trigger_reason TEXT NOT NULL,
    software_version TEXT,
    payload_sha256 TEXT NOT NULL,
    changed_keys_json TEXT,
    raw_bytes INTEGER NOT NULL,
    compressed_bytes INTEGER NOT NULL,
    payload_zlib BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS drive_energy_stats (
    drive_id INTEGER PRIMARY KEY,
    car_id INTEGER NOT NULL DEFAULT 1,
    start_date TEXT,
    end_date TEXT,
    schema_version INTEGER NOT NULL DEFAULT 1,
    sampling_step INTEGER NOT NULL DEFAULT 1,
    has_speed_sample INTEGER NOT NULL DEFAULT 0,
    speed_buckets_json TEXT,
    regen_metrics_json TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS drive_track_summaries (
    drive_id INTEGER PRIMARY KEY,
    car_id INTEGER NOT NULL DEFAULT 1,
    start_date TEXT,
    end_date TEXT,
    schema_version INTEGER NOT NULL DEFAULT 1,
    point_count INTEGER NOT NULL DEFAULT 0,
    min_lat REAL,
    max_lat REAL,
    min_lng REAL,
    max_lng REAL,
    track_gcj_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS drive_audit_dismissals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER NOT NULL DEFAULT 1,
    issue_key TEXT NOT NULL,
    issue_type TEXT NOT NULL,
    drive_id INTEGER,
    prev_drive_id INTEGER,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(car_id, issue_key)
);

CREATE INDEX IF NOT EXISTS idx_states_start ON states(start_date);
CREATE INDEX IF NOT EXISTS idx_states_car_start ON states(car_id, start_date);
CREATE INDEX IF NOT EXISTS idx_addresses_lat_lng ON addresses(latitude, longitude);
CREATE INDEX IF NOT EXISTS idx_collector_logs_ts ON collector_logs(ts);
CREATE INDEX IF NOT EXISTS idx_collector_access_stats_bucket ON collector_access_stats(minute_bucket);
CREATE INDEX IF NOT EXISTS idx_collector_access_stats_type_bucket ON collector_access_stats(request_type, minute_bucket);
CREATE INDEX IF NOT EXISTS idx_wake_audit_events_car_start ON wake_audit_events(car_id, start_time);
CREATE INDEX IF NOT EXISTS idx_wake_audit_events_type_start ON wake_audit_events(event_type, start_time);
CREATE INDEX IF NOT EXISTS idx_raw_archives_car_date ON telemetry_raw_archives(car_id, date);
CREATE INDEX IF NOT EXISTS idx_raw_archives_car_reason_date ON telemetry_raw_archives(car_id, trigger_reason, date);
CREATE INDEX IF NOT EXISTS idx_drive_energy_stats_car_start ON drive_energy_stats(car_id, start_date);
CREATE INDEX IF NOT EXISTS idx_drive_track_summaries_car_start ON drive_track_summaries(car_id, start_date);
CREATE INDEX IF NOT EXISTS idx_drive_audit_dismissals_car ON drive_audit_dismissals(car_id);
"""

POSITION_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    # Climate & thermal
    ("climate_keeper_mode", "TEXT"),
    ("is_preconditioning", "INTEGER"),
    ("defrost_mode", "INTEGER"),
    ("cabin_overheat_protection", "TEXT"),
    ("seat_heater_left", "INTEGER"),
    ("seat_heater_right", "INTEGER"),
    ("seat_heater_rear_left", "INTEGER"),
    ("seat_heater_rear_center", "INTEGER"),
    ("seat_heater_rear_right", "INTEGER"),
    ("steering_wheel_heater", "INTEGER"),
    ("auto_seat_climate_left", "INTEGER"),
    ("auto_seat_climate_right", "INTEGER"),
    ("fan_status", "INTEGER"),
    ("battery_heater", "INTEGER"),
    # Security, body & drain audit
    ("sentry_mode", "INTEGER"),
    ("locked", "INTEGER"),
    ("is_user_present", "INTEGER"),
    ("valet_mode", "INTEGER"),
    ("dashcam_state", "TEXT"),
    ("feature_keep_accessory_power", "INTEGER"),
    ("fd_window", "INTEGER"),
    ("fp_window", "INTEGER"),
    ("rd_window", "INTEGER"),
    ("rp_window", "INTEGER"),
    ("df", "INTEGER"),
    ("pf", "INTEGER"),
    ("dr", "INTEGER"),
    ("pr", "INTEGER"),
    ("ft", "INTEGER"),
    ("rt", "INTEGER"),
    # Four-wheel TPMS (bar)
    ("tpms_pressure_fl", "REAL"),
    ("tpms_pressure_fr", "REAL"),
    ("tpms_pressure_rl", "REAL"),
    ("tpms_pressure_rr", "REAL"),
    # Battery, charging & navigation context
    ("charge_limit_soc", "INTEGER"),
    ("time_to_full_charge", "REAL"),
    ("charger_phases", "INTEGER"),
    ("preconditioning_enabled", "INTEGER"),
    ("scheduled_charging_mode", "TEXT"),
    ("off_peak_charging_enabled", "INTEGER"),
    ("active_route_destination", "TEXT"),
    ("active_route_energy_at_arrival", "INTEGER"),
    ("active_route_miles_to_arrival", "REAL"),
)

_SENSITIVE_ARCHIVE_KEYS: frozenset[str] = frozenset(
    {
        "vin",
        "access_token",
        "refresh_token",
        "tokens",
        "id_s",
        "id_token",
        "authorization",
        "client_secret",
        "token",
    }
)


def redact_telemetry_payload(obj: Any) -> Any:
    """Recursively strip sensitive identity/auth keys while keeping all vehicle fields verbatim."""
    if isinstance(obj, dict):
        return {
            k: redact_telemetry_payload(v)
            for k, v in obj.items()
            if str(k).lower() not in _SENSITIVE_ARCHIVE_KEYS
        }
    if isinstance(obj, list):
        return [redact_telemetry_payload(item) for item in obj]
    return obj


def read_raw_archives(
    conn: sqlite3.Connection,
    car_id: int = 1,
    start_date: str | None = None,
    end_date: str | None = None,
    trigger_reason: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Read and decompress raw telemetry archive snapshots back into Python dicts."""
    lim = max(1, min(int(limit), 5000))
    clauses = ["car_id = ?"]
    params: list[Any] = [int(car_id)]
    if start_date:
        clauses.append("date >= ?")
        params.append(str(start_date))
    if end_date:
        clauses.append("date <= ?")
        params.append(str(end_date))
    if trigger_reason:
        clauses.append("trigger_reason = ?")
        params.append(str(trigger_reason))
    params.append(lim)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT id, car_id, date, trigger_reason, software_version,
               payload_sha256, changed_keys_json, raw_bytes, compressed_bytes, payload_zlib
        FROM telemetry_raw_archives
        WHERE {where_sql}
        ORDER BY date DESC, id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()

    results: list[dict[str, Any]] = []
    for r in rows:
        blob = r["payload_zlib"] if isinstance(r, sqlite3.Row) else r[9]
        payload: dict[str, Any] = {}
        if blob:
            raw = zlib.decompress(bytes(blob))
            payload = json.loads(raw.decode("utf-8"))
        changed_raw = r["changed_keys_json"] if isinstance(r, sqlite3.Row) else r[6]
        changed_keys: list[str] = []
        if changed_raw:
            try:
                parsed = json.loads(changed_raw)
                if isinstance(parsed, list):
                    changed_keys = [str(x) for x in parsed]
            except Exception:
                changed_keys = []
        results.append(
            {
                "id": int(r["id"] if isinstance(r, sqlite3.Row) else r[0]),
                "car_id": int(r["car_id"] if isinstance(r, sqlite3.Row) else r[1]),
                "date": r["date"] if isinstance(r, sqlite3.Row) else r[2],
                "trigger_reason": r["trigger_reason"] if isinstance(r, sqlite3.Row) else r[3],
                "software_version": r["software_version"] if isinstance(r, sqlite3.Row) else r[4],
                "payload_sha256": r["payload_sha256"] if isinstance(r, sqlite3.Row) else r[5],
                "changed_keys": changed_keys,
                "raw_bytes": int(r["raw_bytes"] if isinstance(r, sqlite3.Row) else r[7]),
                "compressed_bytes": int(r["compressed_bytes"] if isinstance(r, sqlite3.Row) else r[8]),
                "payload": payload,
            }
        )
    return results


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _resolve_conn_db_path(conn: sqlite3.Connection) -> str | None:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            name = row[1]
            filepath = row[2]
            if name == "main" and filepath:
                return str(filepath)
    except Exception:
        pass
    return None


def get_conn(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL, NORMAL sync, 15s busy_timeout, and FK ON."""
    db_str = str(db_path)
    if db_str != ":memory:" and not db_str.startswith("file::memory:"):
        Path(db_str).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_str, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: str | Path) -> sqlite3.Connection:
    """Initialize all Tesla Pulse tables, indexes, and default non-secret settings."""
    conn = get_conn(db_path)
    with DB_THREAD_LOCK:
        conn.executescript(SCHEMA_SQL)
        # Re-apply pragmas after executescript to guarantee active settings
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")

        # Idempotently add new columns to existing charging_processes tables
        cp_cols = {
            (row["name"] if isinstance(row, sqlite3.Row) else row[1])
            for row in conn.execute("PRAGMA table_info(charging_processes)").fetchall()
        }
        if "cost_locked" not in cp_cols:
            conn.execute("ALTER TABLE charging_processes ADD COLUMN cost_locked INTEGER DEFAULT 0")
        if "cost_note" not in cp_cols:
            conn.execute("ALTER TABLE charging_processes ADD COLUMN cost_note TEXT")

        # Idempotently widen positions table with V2 high-frequency scalar columns
        pos_cols = {
            (row["name"] if isinstance(row, sqlite3.Row) else row[1])
            for row in conn.execute("PRAGMA table_info(positions)").fetchall()
        }
        for col_name, col_type in POSITION_EXTRA_COLUMNS:
            if col_name not in pos_cols:
                conn.execute(f"ALTER TABLE positions ADD COLUMN {col_name} {col_type}")

        now = _utc_now_iso()
        for key, val in DEFAULT_RUNTIME_SETTINGS.items():
            raw = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
            conn.execute(
                """
                INSERT OR IGNORE INTO app_settings (key, value, is_secret, updated_at)
                VALUES (?, ?, 0, ?)
                """,
                (key, raw, now),
            )
        conn.commit()
    return conn


def set_setting(
    conn: sqlite3.Connection,
    key: str,
    value: Any,
    is_secret: bool = False,
    db_path: str | Path | None = None,
) -> None:
    """Persist an application setting, encrypting with Fernet when is_secret=True."""
    if value is None:
        stored_val = None
    else:
        raw_str = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        stored_val = raw_str
        if is_secret:
            resolved_db = db_path if db_path is not None else _resolve_conn_db_path(conn)
            stored_val = encrypt_secret(raw_str, db_path=resolved_db)

    now = _utc_now_iso()
    with DB_THREAD_LOCK:
        conn.execute(
            """
            INSERT INTO app_settings (key, value, is_secret, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                is_secret = excluded.is_secret,
                updated_at = excluded.updated_at
            """,
            (key, stored_val, 1 if is_secret else 0, now),
        )
        conn.commit()


def get_setting(
    conn: sqlite3.Connection,
    key: str,
    default: Any = None,
    db_path: str | Path | None = None,
) -> Any:
    """Read an application setting, automatically decrypting secret values."""
    row = conn.execute(
        "SELECT value, is_secret FROM app_settings WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return default

    val = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    is_secret = bool(row["is_secret"] if isinstance(row, sqlite3.Row) else row[1])
    if val is None:
        return default

    if is_secret:
        resolved_db = db_path if db_path is not None else _resolve_conn_db_path(conn)
        return decrypt_secret(str(val), db_path=resolved_db)

    if isinstance(val, str):
        stripped = val.strip()
        if stripped == "null":
            return default
        if stripped in {"true", "false"}:
            return stripped == "true"
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except Exception:
                return val
        try:
            if "." in stripped:
                return float(stripped)
            if stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit()):
                return int(stripped)
        except ValueError:
            pass
    return val


def rebuild_aggregates(
    conn: sqlite3.Connection,
    car_id: int = 1,
    tz_offset_hours: int = 8,
    chunk_size: int = 200000,
) -> dict[str, int]:
    """Rebuild heatmap_cells (0.001 deg grid) and daily_metrics using short batched transactions."""
    now = _utc_now_iso()
    tz_modifier = f"{tz_offset_hours:+d} hours"

    # 1. Rebuild heatmap_cells in read-only ID chunks to avoid long write locks
    cell_points: dict[tuple[float, float], int] = defaultdict(int)
    cell_drives: dict[tuple[float, float], set[int]] = defaultdict(set)

    last_id = 0
    while True:
        rows = conn.execute(
            """
            SELECT id, latitude, longitude, drive_id
            FROM positions
            WHERE id > ? AND car_id = ?
              AND latitude IS NOT NULL AND longitude IS NOT NULL
            ORDER BY id ASC
            LIMIT ?
            """,
            (last_id, car_id, chunk_size),
        ).fetchall()
        if not rows:
            break
        for row in rows:
            last_id = row[0]
            lat_cell = round(float(row[1]), 3)
            lng_cell = round(float(row[2]), 3)
            key = (lat_cell, lng_cell)
            cell_points[key] += 1
            if row[3] is not None:
                cell_drives[key].add(int(row[3]))

    heatmap_rows = [
        (lat_c, lng_c, pt_cnt, len(cell_drives.get((lat_c, lng_c), ())), now)
        for (lat_c, lng_c), pt_cnt in cell_points.items()
    ]

    with DB_THREAD_LOCK:
        conn.execute("DELETE FROM heatmap_cells")
        for i in range(0, len(heatmap_rows), 5000):
            conn.executemany(
                """
                INSERT INTO heatmap_cells (lat_cell, lng_cell, point_count, drive_count, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                heatmap_rows[i : i + 5000],
            )
            conn.commit()
        if not heatmap_rows:
            conn.commit()

    # 2. Rebuild daily_metrics for car_id
    car_row = conn.execute("SELECT efficiency FROM cars WHERE id = ?", (car_id,)).fetchone()
    car_efficiency = float(car_row[0]) if (car_row and car_row[0] is not None) else None

    drive_rows = conn.execute(
        """
        SELECT
            date(datetime(start_date, ?)) AS day,
            COUNT(*) AS drive_count,
            COALESCE(SUM(distance), 0.0) AS distance_km,
            COALESCE(SUM(duration_min), 0) AS drive_duration_min,
            MAX(speed_max) AS max_speed,
            MAX(end_km) AS end_odometer_km,
            AVG(outside_temp_avg) AS avg_outside_temp,
            MIN(outside_temp_avg) AS min_outside_temp,
            MAX(outside_temp_avg) AS max_outside_temp,
            MAX(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                        THEN MAX(start_rated_range_km, end_rated_range_km)
                    ELSE COALESCE(start_rated_range_km, end_rated_range_km)
                END
            ) AS max_rated_range_km,
            SUM(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND distance IS NOT NULL AND distance > 0
                        THEN (start_rated_range_km - end_rated_range_km)
                    ELSE 0.0
                END
            ) AS range_used_km,
            SUM(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                         AND distance IS NOT NULL AND distance > 0
                        THEN distance
                    ELSE 0.0
                END
            ) AS range_dist_km
        FROM drives
        WHERE car_id = ? AND start_date IS NOT NULL
        GROUP BY day
        """,
        (tz_modifier, car_id),
    ).fetchall()

    charge_rows = conn.execute(
        """
        SELECT
            date(datetime(start_date, ?)) AS day,
            COALESCE(SUM(charge_energy_added), 0.0) AS energy_added_kwh,
            COALESCE(SUM(COALESCE(cost, 0.0)), 0.0) AS charge_cost,
            COALESCE(SUM(COALESCE(duration_min, 0)), 0) AS charge_duration_min,
            AVG(outside_temp_avg) AS avg_outside_temp,
            MIN(outside_temp_avg) AS min_outside_temp,
            MAX(outside_temp_avg) AS max_outside_temp,
            MAX(
                CASE
                    WHEN start_rated_range_km IS NOT NULL AND end_rated_range_km IS NOT NULL
                        THEN MAX(start_rated_range_km, end_rated_range_km)
                    ELSE COALESCE(start_rated_range_km, end_rated_range_km)
                END
            ) AS max_rated_range_km
        FROM charging_processes
        WHERE car_id = ? AND start_date IS NOT NULL
        GROUP BY day
        """,
        (tz_modifier, car_id),
    ).fetchall()

    daily_map: dict[str, dict[str, Any]] = {}
    for r in drive_rows:
        day = r["day"]
        if not day:
            continue
        avg_wh_per_km = None
        if car_efficiency is not None and r["range_dist_km"] and r["range_dist_km"] > 0:
            avg_wh_per_km = round((r["range_used_km"] * car_efficiency * 1000.0) / r["range_dist_km"], 2)
        daily_map[day] = {
            "day": day,
            "car_id": car_id,
            "drive_count": int(r["drive_count"] or 0),
            "distance_km": round(float(r["distance_km"] or 0.0), 3),
            "energy_added_kwh": 0.0,
            "charge_cost": 0.0,
            "avg_outside_temp": round(float(r["avg_outside_temp"]), 2) if r["avg_outside_temp"] is not None else None,
            "min_outside_temp": float(r["min_outside_temp"]) if r["min_outside_temp"] is not None else None,
            "max_outside_temp": float(r["max_outside_temp"]) if r["max_outside_temp"] is not None else None,
            "drive_duration_min": int(r["drive_duration_min"] or 0),
            "charge_duration_min": 0,
            "max_speed": int(r["max_speed"]) if r["max_speed"] is not None else None,
            "avg_wh_per_km": avg_wh_per_km,
            "max_rated_range_km": float(r["max_rated_range_km"]) if r["max_rated_range_km"] is not None else None,
            "end_odometer_km": float(r["end_odometer_km"]) if r["end_odometer_km"] is not None else None,
        }

    for r in charge_rows:
        day = r["day"]
        if not day:
            continue
        entry = daily_map.get(day)
        if entry is None:
            daily_map[day] = {
                "day": day,
                "car_id": car_id,
                "drive_count": 0,
                "distance_km": 0.0,
                "energy_added_kwh": round(float(r["energy_added_kwh"] or 0.0), 3),
                "charge_cost": round(float(r["charge_cost"] or 0.0), 4),
                "avg_outside_temp": round(float(r["avg_outside_temp"]), 2) if r["avg_outside_temp"] is not None else None,
                "min_outside_temp": float(r["min_outside_temp"]) if r["min_outside_temp"] is not None else None,
                "max_outside_temp": float(r["max_outside_temp"]) if r["max_outside_temp"] is not None else None,
                "drive_duration_min": 0,
                "charge_duration_min": int(r["charge_duration_min"] or 0),
                "max_speed": None,
                "avg_wh_per_km": None,
                "max_rated_range_km": float(r["max_rated_range_km"]) if r["max_rated_range_km"] is not None else None,
                "end_odometer_km": None,
            }
        else:
            entry["energy_added_kwh"] = round(float(r["energy_added_kwh"] or 0.0), 3)
            entry["charge_cost"] = round(float(r["charge_cost"] or 0.0), 4)
            entry["charge_duration_min"] = int(r["charge_duration_min"] or 0)
            if r["min_outside_temp"] is not None:
                c_min = float(r["min_outside_temp"])
                entry["min_outside_temp"] = c_min if entry["min_outside_temp"] is None else min(entry["min_outside_temp"], c_min)
            if r["max_outside_temp"] is not None:
                c_max = float(r["max_outside_temp"])
                entry["max_outside_temp"] = c_max if entry["max_outside_temp"] is None else max(entry["max_outside_temp"], c_max)
            if entry["avg_outside_temp"] is None and r["avg_outside_temp"] is not None:
                entry["avg_outside_temp"] = round(float(r["avg_outside_temp"]), 2)
            if r["max_rated_range_km"] is not None:
                c_rng = float(r["max_rated_range_km"])
                entry["max_rated_range_km"] = c_rng if entry["max_rated_range_km"] is None else max(entry["max_rated_range_km"], c_rng)

    daily_tuples = [
        (
            d["day"],
            d["car_id"],
            d["drive_count"],
            d["distance_km"],
            d["energy_added_kwh"],
            d["charge_cost"],
            d["avg_outside_temp"],
            d["min_outside_temp"],
            d["max_outside_temp"],
            d["drive_duration_min"],
            d["charge_duration_min"],
            d["max_speed"],
            d["avg_wh_per_km"],
            d["max_rated_range_km"],
            d["end_odometer_km"],
        )
        for d in sorted(daily_map.values(), key=lambda x: x["day"])
    ]

    with DB_THREAD_LOCK:
        conn.execute("DELETE FROM daily_metrics WHERE car_id = ?", (car_id,))
        for i in range(0, len(daily_tuples), 2000):
            conn.executemany(
                """
                INSERT INTO daily_metrics (
                    day, car_id, drive_count, distance_km, energy_added_kwh, charge_cost,
                    avg_outside_temp, min_outside_temp, max_outside_temp,
                    drive_duration_min, charge_duration_min, max_speed,
                    avg_wh_per_km, max_rated_range_km, end_odometer_km
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                daily_tuples[i : i + 2000],
            )
            conn.commit()
        if not daily_tuples:
            conn.commit()

    return {
        "heatmap_cells": len(heatmap_rows),
        "daily_metrics": len(daily_tuples),
    }


def online_backup(
    src_db_path: str | Path,
    dst_db_path: str | Path,
    pages: int = 250,
    sleep_sec: float = 0.0,
) -> dict[str, Any]:
    """Perform a safe hot backup using SQLite Online Backup API (src.backup(dst)).

    Strictly forbids raw file copying to prevent WAL corruption.
    When sleep_sec > 0, briefly yields between page batches so concurrent writers stay responsive.
    """
    src_path = Path(src_db_path).expanduser().resolve()
    dst_path = Path(dst_db_path).expanduser().resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"Source database not found: {src_path}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    pause = max(0.0, float(sleep_sec))

    def _progress(_status: int, remaining: int, _total: int) -> None:
        if pause > 0.0 and remaining > 0:
            time.sleep(pause)

    started = time.monotonic()
    src_conn = sqlite3.connect(str(src_path), timeout=15.0)
    dst_conn = sqlite3.connect(str(dst_path), timeout=15.0)
    try:
        src_conn.execute("PRAGMA busy_timeout=15000;")
        if pause > 0.0:
            src_conn.backup(dst_conn, pages=pages, progress=_progress)
        else:
            src_conn.backup(dst_conn, pages=pages)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()

    elapsed = round(time.monotonic() - started, 4)
    return {
        "src": str(src_path),
        "dst": str(dst_path),
        "bytes": dst_path.stat().st_size if dst_path.exists() else 0,
        "elapsed_sec": elapsed,
    }


def log_collector_event(
    conn: sqlite3.Connection,
    level: str,
    event_type: str,
    state: str | None,
    message: str,
    meta: dict[str, Any] | None = None,
    max_rows: int = 5000,
) -> int:
    """Append a structured collector event and roll off entries older than max_rows."""
    ts = _utc_now_iso()
    meta_json = json.dumps(meta, ensure_ascii=False) if meta is not None else None
    with DB_THREAD_LOCK:
        cur = conn.execute(
            """
            INSERT INTO collector_logs (ts, level, event_type, state, message, meta_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ts, level.upper(), event_type, state, message, meta_json),
        )
        row_id = int(cur.lastrowid or 0)
        if max_rows > 0:
            conn.execute(
                """
                DELETE FROM collector_logs
                WHERE id NOT IN (
                    SELECT id FROM collector_logs ORDER BY id DESC LIMIT ?
                )
                """,
                (max_rows,),
            )
        conn.commit()
    return row_id


def prune_audit_tables(
    conn: sqlite3.Connection,
    keep_days: int = 30,
) -> dict[str, int]:
    """Prune collector_access_stats and wake_audit_events rows older than keep_days."""
    days = max(1, int(keep_days))
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_sql = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
    with DB_THREAD_LOCK:
        cur_stats = conn.execute(
            "DELETE FROM collector_access_stats WHERE datetime(minute_bucket) < datetime(?)",
            (cutoff_sql,),
        )
        cur_events = conn.execute(
            "DELETE FROM wake_audit_events WHERE datetime(COALESCE(start_time, created_at)) < datetime(?)",
            (cutoff_sql,),
        )
        conn.commit()
        return {
            "collector_access_stats_deleted": int(cur_stats.rowcount or 0),
            "wake_audit_events_deleted": int(cur_events.rowcount or 0),
        }


def ensure_users_migrated(
    conn: sqlite3.Connection,
    *,
    env_username: str,
    env_password: str,
    hash_password_fn: Any,
    db_path: str | Path | None = None,
) -> int:
    """Losslessly migrate single-account app_settings/.env credentials into users table as admin.

    Runs only when users table is empty. Returns number of rows in users table.
    """
    with DB_THREAD_LOCK:
        count = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        if count > 0:
            return count

        db_user = str(get_setting(conn, "auth_username", "", db_path=db_path) or "").strip()
        db_hash = str(get_setting(conn, "auth_password_hash", "", db_path=db_path) or "").strip()
        username = db_user if db_user else (env_username or "admin").strip()
        pw_hash = db_hash if db_hash else (hash_password_fn(env_password) if env_password else "")
        if not pw_hash:
            return 0

        now = _utc_now_iso()
        conn.execute(
            """
            INSERT OR IGNORE INTO users (username, password_hash, role, is_active, created_at)
            VALUES (?, ?, 'admin', 1, ?)
            """,
            (username, pw_hash, now),
        )
        conn.commit()
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
