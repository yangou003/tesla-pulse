from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from backend.database import DB_THREAD_LOCK, init_db, online_backup
from backend.importer import (
    BOOL_COLUMNS,
    FLOAT_COLUMNS,
    INT_COLUMNS,
    TABLE_COLUMNS,
    _STATIONARY_SIG_FIELDS,
    _load_protected_position_ids,
)

# Strictly allowlisted business tables for incremental sync.
# Never touches app_settings or geofences.
SYNC_WATERMARK_TABLES: tuple[str, ...] = (
    "addresses",
    "drives",
    "charging_processes",
    "charges",
    "positions",
    "states",
    "updates",
)

UPSERT_TABLES: frozenset[str] = frozenset(
    {
        "addresses",
        "drives",
        "charging_processes",
        "states",
        "updates",
    }
)

APPEND_TABLES: frozenset[str] = frozenset({"charges", "positions"})

# Deterministic order: addresses/drives/charging_processes first so protected position IDs exist
SYNC_IMPORT_ORDER: tuple[str, ...] = (
    "addresses",
    "drives",
    "charging_processes",
    "charges",
    "positions",
    "states",
    "updates",
)

TIMESTAMP_COLUMNS: frozenset[str] = frozenset(
    {"date", "start_date", "end_date", "inserted_at", "updated_at"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_timestamp(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s == r"\N":
        return None
    # PostgreSQL row_to_json outputs 'YYYY-MM-DDTHH:MM:SS(.ffffff)' (optionally with Z/+00:00).
    # Normalize to space-separated UTC naive ISO string matching TeslaMate COPY format.
    if len(s) >= 11 and s[10] == "T":
        s = s[:10] + " " + s[11:]
    if s.endswith("Z"):
        s = s[:-1]
    elif s.endswith("+00:00"):
        s = s[:-6]
    return s


def _coerce_value(table_name: str, col: str, val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, str):
        stripped = val.strip()
        if stripped == "" or stripped == r"\N":
            return None
        val = stripped if col in (BOOL_COLUMNS | INT_COLUMNS | FLOAT_COLUMNS | TIMESTAMP_COLUMNS) else val

    if col in TIMESTAMP_COLUMNS:
        return _normalize_timestamp(val)

    if col in BOOL_COLUMNS:
        if isinstance(val, bool):
            return 1 if val else 0
        if isinstance(val, (int, float)):
            return 1 if val else 0
        low = str(val).strip().lower()
        if low in {"t", "true", "1", "yes"}:
            return 1
        if low in {"f", "false", "0", "no"}:
            return 0
        return int(low)

    if col in INT_COLUMNS:
        if isinstance(val, bool):
            return 1 if val else 0
        if isinstance(val, int):
            return val
        try:
            return int(val)
        except ValueError:
            return int(float(val))

    if col in FLOAT_COLUMNS:
        return float(val)

    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)

    return val


def _iter_table_records(input_dir: Path, table_name: str) -> Iterator[dict[str, Any]]:
    """Yield raw row dicts from <table_name>.jsonl (preferred) or <table_name>.csv."""
    jsonl_path = input_dir / f"{table_name}.jsonl"
    csv_path = input_dir / f"{table_name}.csv"

    if jsonl_path.exists() and jsonl_path.is_file():
        with jsonl_path.open("rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if isinstance(obj, dict):
                    yield obj
        return

    if csv_path.exists() and csv_path.is_file():
        with csv_path.open("rt", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                if row:
                    yield dict(row)


def _fetch_existing_ids(
    conn: sqlite3.Connection,
    table_name: str,
    ids: Sequence[int],
) -> set[int]:
    existing: set[int] = set()
    if not ids:
        return existing
    unique_ids = list(dict.fromkeys(int(i) for i in ids))
    chunk = 900
    for i in range(0, len(unique_ids), chunk):
        part = unique_ids[i : i + chunk]
        placeholders = ",".join("?" for _ in part)
        rows = conn.execute(
            f"SELECT id FROM {table_name} WHERE id IN ({placeholders})",
            part,
        ).fetchall()
        for r in rows:
            existing.add(int(r[0]))
    return existing


def _fetch_locked_charge_ids(
    conn: sqlite3.Connection,
    ids: Sequence[int],
) -> set[int]:
    locked: set[int] = set()
    if not ids:
        return locked
    unique_ids = list(dict.fromkeys(int(i) for i in ids))
    chunk = 900
    for i in range(0, len(unique_ids), chunk):
        part = unique_ids[i : i + chunk]
        placeholders = ",".join("?" for _ in part)
        rows = conn.execute(
            f"SELECT id FROM charging_processes WHERE id IN ({placeholders}) AND COALESCE(cost_locked, 0) = 1",
            part,
        ).fetchall()
        for r in rows:
            locked.add(int(r[0]))
    return locked


def _local_day_from_utc_str(conn: sqlite3.Connection, utc_str: str | None, tz_modifier: str) -> str | None:
    if not utc_str:
        return None
    row = conn.execute("SELECT date(datetime(?, ?))", (utc_str, tz_modifier)).fetchone()
    return str(row[0]) if (row and row[0]) else None


def get_watermarks(db_path: str | Path) -> dict[str, Any]:
    """Return per-table max_id, unclosed (end_date IS NULL) record IDs, and latest position timestamp."""
    conn = init_db(db_path)
    try:
        max_id: dict[str, int] = {}
        for tbl in SYNC_WATERMARK_TABLES:
            row = conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {tbl}").fetchone()
            max_id[tbl] = int(row[0] or 0) if row else 0

        open_drive_ids = [
            int(r[0])
            for r in conn.execute("SELECT id FROM drives WHERE end_date IS NULL ORDER BY id ASC").fetchall()
        ]
        open_charge_ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM charging_processes WHERE end_date IS NULL ORDER BY id ASC"
            ).fetchall()
        ]
        open_state_ids = [
            int(r[0])
            for r in conn.execute("SELECT id FROM states WHERE end_date IS NULL ORDER BY id ASC").fetchall()
        ]
        open_update_ids = [
            int(r[0])
            for r in conn.execute("SELECT id FROM updates WHERE end_date IS NULL ORDER BY id ASC").fetchall()
        ]

        latest_row = conn.execute("SELECT MAX(date) FROM positions").fetchone()
        latest_position_date = str(latest_row[0]) if (latest_row and latest_row[0] is not None) else None

        return {
            "max_id": max_id,
            "open_drive_ids": open_drive_ids,
            "open_charge_ids": open_charge_ids,
            "open_state_ids": open_state_ids,
            "open_update_ids": open_update_ids,
            "latest_position_date": latest_position_date,
        }
    finally:
        conn.close()


def _upsert_batch(
    conn: sqlite3.Connection,
    table_name: str,
    cols: Sequence[str],
    rows: Sequence[tuple[Any, ...]],
) -> tuple[int, int, int]:
    """Execute an idempotent UPSERT batch. Returns (inserted, updated, skipped_cost_locked)."""
    if not rows:
        return 0, 0, 0

    id_idx = cols.index("id") if "id" in cols else -1
    batch_ids = [int(r[id_idx]) for r in rows if id_idx >= 0 and r[id_idx] is not None]
    existing_ids = _fetch_existing_ids(conn, table_name, batch_ids)
    locked_ids = _fetch_locked_charge_ids(conn, batch_ids) if table_name == "charging_processes" else set()

    col_sql = ",".join(cols)
    placeholders = ",".join("?" for _ in cols)

    update_clauses: list[str] = []
    for c in cols:
        if c == "id":
            continue
        if table_name == "charging_processes" and c == "cost":
            update_clauses.append(
                "cost = CASE WHEN COALESCE(charging_processes.cost_locked, 0) = 1 "
                "THEN charging_processes.cost ELSE COALESCE(excluded.cost, charging_processes.cost) END"
            )
        elif table_name == "charging_processes" and c == "cost_locked":
            update_clauses.append("cost_locked = COALESCE(charging_processes.cost_locked, 0)")
        elif table_name == "charging_processes" and c == "cost_note":
            update_clauses.append("cost_note = charging_processes.cost_note")
        else:
            update_clauses.append(f"{c} = excluded.{c}")

    if table_name == "charging_processes":
        # Always preserve local cost_locked and cost_note even when not in incoming columns
        if "cost_locked" not in cols:
            update_clauses.append("cost_locked = COALESCE(charging_processes.cost_locked, 0)")
        if "cost_note" not in cols:
            update_clauses.append("cost_note = charging_processes.cost_note")

    sql = (
        f"INSERT INTO {table_name} ({col_sql}) VALUES ({placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {', '.join(update_clauses)}"
    )

    with DB_THREAD_LOCK:
        conn.executemany(sql, rows)
        conn.commit()

    inserted = sum(1 for i in batch_ids if i not in existing_ids)
    updated = sum(1 for i in batch_ids if i in existing_ids)
    return inserted, updated, len(locked_ids)


def _append_charges_batch(
    conn: sqlite3.Connection,
    cols: Sequence[str],
    rows: Sequence[tuple[Any, ...]],
) -> int:
    if not rows:
        return 0
    col_sql = ",".join(cols)
    placeholders = ",".join("?" for _ in cols)
    sql = f"INSERT OR IGNORE INTO charges ({col_sql}) VALUES ({placeholders})"
    with DB_THREAD_LOCK:
        before = conn.total_changes
        conn.executemany(sql, rows)
        conn.commit()
        return conn.total_changes - before


def _append_positions_batch(
    conn: sqlite3.Connection,
    cols: Sequence[str],
    rows: Sequence[tuple[Any, ...]],
    heatmap_points: dict[tuple[float, float], int],
    heatmap_drives: dict[tuple[float, float], set[int]],
) -> int:
    """Insert positions idempotently and accumulate heatmap deltas ONLY for genuinely new rows."""
    if not rows:
        return 0

    col_idx = {c: i for i, c in enumerate(cols)}
    id_idx = col_idx.get("id")
    lat_idx = col_idx.get("latitude")
    lng_idx = col_idx.get("longitude")
    drive_idx = col_idx.get("drive_id")

    batch_ids = [int(r[id_idx]) for r in rows if id_idx is not None and r[id_idx] is not None]
    existing_ids = _fetch_existing_ids(conn, "positions", batch_ids)

    col_sql = ",".join(cols)
    placeholders = ",".join("?" for _ in cols)
    sql = f"INSERT OR IGNORE INTO positions ({col_sql}) VALUES ({placeholders})"

    seen_in_batch: set[int] = set()
    new_rows_for_heatmap: list[tuple[Any, ...]] = []
    for r in rows:
        rid = int(r[id_idx]) if (id_idx is not None and r[id_idx] is not None) else None
        if rid is not None:
            if rid in existing_ids or rid in seen_in_batch:
                continue
            seen_in_batch.add(rid)
        new_rows_for_heatmap.append(r)

    with DB_THREAD_LOCK:
        before = conn.total_changes
        conn.executemany(sql, rows)
        conn.commit()
        inserted = conn.total_changes - before

    if inserted > 0 and lat_idx is not None and lng_idx is not None:
        for r in new_rows_for_heatmap:
            lat = r[lat_idx]
            lng = r[lng_idx]
            if lat is not None and lng is not None:
                key = (round(float(lat), 3), round(float(lng), 3))
                heatmap_points[key] += 1
                if drive_idx is not None and r[drive_idx] is not None:
                    heatmap_drives[key].add(int(r[drive_idx]))

    return inserted


def _recompute_daily_metrics_for_days(
    conn: sqlite3.Connection,
    affected_pairs: set[tuple[str, int]],
    tz_offset_hours: int = 8,
) -> int:
    """Recompute daily_metrics ONLY for the affected (day, car_id) pairs."""
    if not affected_pairs:
        return 0

    tz_modifier = f"{tz_offset_hours:+d} hours"
    eff_cache: dict[int, float | None] = {}
    upserts: list[tuple[Any, ...]] = []

    for day, car_id in sorted(affected_pairs):
        if car_id not in eff_cache:
            car_row = conn.execute("SELECT efficiency FROM cars WHERE id = ?", (car_id,)).fetchone()
            eff_cache[car_id] = float(car_row[0]) if (car_row and car_row[0] is not None) else None
        car_efficiency = eff_cache[car_id]

        d_row = conn.execute(
            """
            SELECT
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
              AND date(datetime(start_date, ?)) = ?
            """,
            (car_id, tz_modifier, day),
        ).fetchone()

        c_row = conn.execute(
            """
            SELECT
                COUNT(*) AS charge_count,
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
              AND date(datetime(start_date, ?)) = ?
            """,
            (car_id, tz_modifier, day),
        ).fetchone()

        drive_count = int(d_row["drive_count"] or 0) if d_row else 0
        charge_count = int(c_row["charge_count"] or 0) if c_row else 0
        if drive_count == 0 and charge_count == 0:
            continue

        avg_wh_per_km = None
        if (
            d_row
            and car_efficiency is not None
            and d_row["range_dist_km"]
            and float(d_row["range_dist_km"]) > 0
        ):
            avg_wh_per_km = round(
                (float(d_row["range_used_km"]) * car_efficiency * 1000.0)
                / float(d_row["range_dist_km"]),
                2,
            )

        avg_out = (
            round(float(d_row["avg_outside_temp"]), 2)
            if (d_row and d_row["avg_outside_temp"] is not None)
            else (
                round(float(c_row["avg_outside_temp"]), 2)
                if (c_row and c_row["avg_outside_temp"] is not None)
                else None
            )
        )

        mins = [
            float(v)
            for v in (
                d_row["min_outside_temp"] if d_row else None,
                c_row["min_outside_temp"] if c_row else None,
            )
            if v is not None
        ]
        maxs = [
            float(v)
            for v in (
                d_row["max_outside_temp"] if d_row else None,
                c_row["max_outside_temp"] if c_row else None,
            )
            if v is not None
        ]
        ranges = [
            float(v)
            for v in (
                d_row["max_rated_range_km"] if d_row else None,
                c_row["max_rated_range_km"] if c_row else None,
            )
            if v is not None
        ]

        upserts.append(
            (
                day,
                car_id,
                drive_count,
                round(float(d_row["distance_km"] or 0.0), 3) if d_row else 0.0,
                round(float(c_row["energy_added_kwh"] or 0.0), 3) if c_row else 0.0,
                round(float(c_row["charge_cost"] or 0.0), 4) if c_row else 0.0,
                avg_out,
                min(mins) if mins else None,
                max(maxs) if maxs else None,
                int(d_row["drive_duration_min"] or 0) if d_row else 0,
                int(c_row["charge_duration_min"] or 0) if c_row else 0,
                int(d_row["max_speed"]) if (d_row and d_row["max_speed"] is not None) else None,
                avg_wh_per_km,
                max(ranges) if ranges else None,
                float(d_row["end_odometer_km"]) if (d_row and d_row["end_odometer_km"] is not None) else None,
            )
        )

    if upserts:
        with DB_THREAD_LOCK:
            conn.executemany(
                """
                INSERT INTO daily_metrics (
                    day, car_id, drive_count, distance_km, energy_added_kwh, charge_cost,
                    avg_outside_temp, min_outside_temp, max_outside_temp,
                    drive_duration_min, charge_duration_min, max_speed,
                    avg_wh_per_km, max_rated_range_km, end_odometer_km
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, car_id) DO UPDATE SET
                    drive_count = excluded.drive_count,
                    distance_km = excluded.distance_km,
                    energy_added_kwh = excluded.energy_added_kwh,
                    charge_cost = excluded.charge_cost,
                    avg_outside_temp = excluded.avg_outside_temp,
                    min_outside_temp = excluded.min_outside_temp,
                    max_outside_temp = excluded.max_outside_temp,
                    drive_duration_min = excluded.drive_duration_min,
                    charge_duration_min = excluded.charge_duration_min,
                    max_speed = excluded.max_speed,
                    avg_wh_per_km = excluded.avg_wh_per_km,
                    max_rated_range_km = excluded.max_rated_range_km,
                    end_odometer_km = excluded.end_odometer_km
                """,
                upserts,
            )
            conn.commit()
    return len(upserts)


def sync_incremental(
    input_dir: str | Path,
    db_path: str | Path,
    *,
    skip_backup: bool = False,
    thin_stationary: bool = True,
    batch_size: int = 5000,
    tz_offset_hours: int = 8,
) -> dict[str, Any]:
    """Idempotently merge incremental TeslaMate data packets into Tesla Pulse SQLite.

    Guardrails:
    - Creates a hot backup via SQLite Online Backup API before writing (unless skip_backup=True).
    - Never touches app_settings or geofences.
    - Preserves local cost, cost_locked, and cost_note when charging_processes.cost_locked = 1.
    - Recomputes daily_metrics only for affected days and incrementally updates heatmap_cells
      only for genuinely newly inserted positions (fully idempotent on replay).
    - Runs PRAGMA quick_check and PRAGMA wal_checkpoint(PASSIVE) at the end.
    """
    src_dir = Path(input_dir).expanduser().resolve()
    dst_path = Path(db_path).expanduser().resolve()
    if not src_dir.exists() or not src_dir.is_dir():
        raise FileNotFoundError(f"Incremental input directory not found: {src_dir}")

    started = time.monotonic()
    conn = init_db(dst_path)

    backup_path_str: str | None = None
    if not skip_backup:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_dst = dst_path.parent / "backups" / f"pre_cutover_{ts}.db"
        backup_info = online_backup(dst_path, backup_dst)
        backup_path_str = str(backup_info["dst"])

    table_stats: dict[str, dict[str, int]] = {}
    skipped_cost_locked = 0
    affected_day_cars: set[tuple[str, int]] = set()
    heatmap_points: dict[tuple[float, float], int] = defaultdict(int)
    heatmap_drives: dict[tuple[float, float], set[int]] = defaultdict(set)
    tz_modifier = f"{tz_offset_hours:+d} hours"

    try:
        for table_name in SYNC_IMPORT_ORDER:
            allowed_cols = TABLE_COLUMNS[table_name]
            records_iter = _iter_table_records(src_dir, table_name)

            read_count = 0
            inserted_count = 0
            updated_count = 0
            thinned_count = 0

            # Read first record to establish column order, or iterate cleanly
            first_rec = next(records_iter, None)
            if first_rec is None:
                table_stats[table_name] = {
                    "read": 0,
                    "inserted": 0,
                    "updated": 0,
                    "skipped": 0,
                    "thinned": 0,
                }
                continue

            cols = [c for c in first_rec.keys() if c in allowed_cols]
            if not cols:
                table_stats[table_name] = {
                    "read": 0,
                    "inserted": 0,
                    "updated": 0,
                    "skipped": 0,
                    "thinned": 0,
                }
                continue

            col_pos = {c: idx for idx, c in enumerate(cols)}
            is_positions_thin = table_name == "positions" and thin_stationary
            protected_pos_ids: set[int] = (
                _load_protected_position_ids(conn) if is_positions_thin else set()
            )
            id_pos = col_pos.get("id")
            drive_id_pos = col_pos.get("drive_id")
            sig_positions = [col_pos[f] for f in _STATIONARY_SIG_FIELDS if f in col_pos]

            prev_stationary_sig: tuple[Any, ...] | None = None
            pending_last_row: tuple[Any, ...] | None = None
            batch: list[tuple[Any, ...]] = []

            def _flush_current_batch() -> None:
                nonlocal inserted_count, updated_count, skipped_cost_locked
                if not batch:
                    return
                if table_name in UPSERT_TABLES:
                    ins, upd, locked = _upsert_batch(conn, table_name, cols, batch)
                    inserted_count += ins
                    updated_count += upd
                    skipped_cost_locked += locked
                elif table_name == "charges":
                    inserted_count += _append_charges_batch(conn, cols, batch)
                elif table_name == "positions":
                    inserted_count += _append_positions_batch(
                        conn, cols, batch, heatmap_points, heatmap_drives
                    )
                batch.clear()

            def _process_one(raw_obj: Mapping[str, Any]) -> None:
                nonlocal read_count, thinned_count, prev_stationary_sig, pending_last_row
                read_count += 1
                row_vals = tuple(_coerce_value(table_name, c, raw_obj.get(c)) for c in cols)

                if table_name in ("drives", "charging_processes"):
                    s_date = row_vals[col_pos["start_date"]] if "start_date" in col_pos else None
                    c_id = row_vals[col_pos["car_id"]] if "car_id" in col_pos else 1
                    day = _local_day_from_utc_str(conn, s_date, tz_modifier)
                    if day:
                        affected_day_cars.add((day, int(c_id or 1)))

                if is_positions_thin:
                    row_drive_id = row_vals[drive_id_pos] if drive_id_pos is not None else None
                    row_id = row_vals[id_pos] if id_pos is not None else None
                    if row_drive_id is not None:
                        if pending_last_row is not None:
                            batch.append(pending_last_row)
                            pending_last_row = None
                        prev_stationary_sig = None
                        batch.append(row_vals)
                    else:
                        sig = tuple(row_vals[p] for p in sig_positions)
                        if prev_stationary_sig is not None and sig == prev_stationary_sig:
                            if row_id is not None and int(row_id) in protected_pos_ids:
                                if pending_last_row is not None:
                                    thinned_count += 1
                                    pending_last_row = None
                                batch.append(row_vals)
                            else:
                                if pending_last_row is not None:
                                    thinned_count += 1
                                pending_last_row = row_vals
                        else:
                            if pending_last_row is not None:
                                batch.append(pending_last_row)
                                pending_last_row = None
                            prev_stationary_sig = sig
                            batch.append(row_vals)
                else:
                    batch.append(row_vals)

                if len(batch) >= batch_size:
                    _flush_current_batch()

            _process_one(first_rec)
            for rec in records_iter:
                _process_one(rec)

            if is_positions_thin and pending_last_row is not None:
                batch.append(pending_last_row)
                pending_last_row = None

            _flush_current_batch()

            skipped = max(0, read_count - inserted_count - updated_count)
            table_stats[table_name] = {
                "read": read_count,
                "inserted": inserted_count,
                "updated": updated_count,
                "skipped": skipped,
                "thinned": thinned_count,
            }

        # Incremental heatmap_cells accumulation (only genuinely new positions)
        heatmap_cells_updated = 0
        if heatmap_points:
            now = _utc_now_iso()
            hm_rows = [
                (lat_c, lng_c, pt_cnt, len(heatmap_drives.get((lat_c, lng_c), ())), now)
                for (lat_c, lng_c), pt_cnt in heatmap_points.items()
            ]
            with DB_THREAD_LOCK:
                conn.executemany(
                    """
                    INSERT INTO heatmap_cells (lat_cell, lng_cell, point_count, drive_count, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(lat_cell, lng_cell) DO UPDATE SET
                        point_count = heatmap_cells.point_count + excluded.point_count,
                        drive_count = heatmap_cells.drive_count + excluded.drive_count,
                        updated_at = excluded.updated_at
                    """,
                    hm_rows,
                )
                conn.commit()
            heatmap_cells_updated = len(hm_rows)

        # Incremental daily_metrics recomputation for affected days only
        daily_metrics_updated = _recompute_daily_metrics_for_days(
            conn, affected_day_cars, tz_offset_hours=tz_offset_hours
        )

        # Integrity check & WAL checkpoint
        qc_rows = conn.execute("PRAGMA quick_check;").fetchall()
        quick_check = [str(r[0]) for r in qc_rows]
        quick_check_ok = len(quick_check) == 1 and quick_check[0].lower() == "ok"

        ckpt_row = conn.execute("PRAGMA wal_checkpoint(PASSIVE);").fetchone()
        wal_checkpoint = (
            {
                "busy": int(ckpt_row[0]),
                "log": int(ckpt_row[1]),
                "checkpointed": int(ckpt_row[2]),
            }
            if ckpt_row is not None
            else None
        )
    finally:
        conn.close()

    return {
        "ok": quick_check_ok,
        "db_path": str(dst_path),
        "input_dir": str(src_dir),
        "backup_path": backup_path_str,
        "tables": table_stats,
        "skipped_cost_locked": skipped_cost_locked,
        "affected_days": sorted({day for day, _ in affected_day_cars}),
        "daily_metrics_updated": daily_metrics_updated,
        "heatmap_cells_updated": heatmap_cells_updated,
        "quick_check": quick_check[0] if quick_check else "unknown",
        "quick_check_ok": quick_check_ok,
        "wal_checkpoint": wal_checkpoint,
        "elapsed_sec": round(time.monotonic() - started, 3),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Tesla Pulse Stage 2 idempotent incremental sync tool."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--watermarks",
        action="store_true",
        help="Output JSON watermarks (max_id and unclosed record IDs) for target DB.",
    )
    mode.add_argument(
        "--input",
        help="Directory containing incremental JSONL/CSV files to merge into SQLite.",
    )
    parser.add_argument(
        "--db",
        default="/data/tesla_pulse.db",
        help="SQLite database path (default: /data/tesla_pulse.db).",
    )
    parser.add_argument(
        "--skip-backup",
        action="store_true",
        help="Skip pre-cutover online_backup (intended for unit tests only).",
    )
    parser.add_argument(
        "--no-thin",
        action="store_true",
        help="Disable stationary position deduplication during incremental sync.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=5000,
        help="Rows per SQLite commit batch (default: 5000).",
    )
    args = parser.parse_args(argv)

    if args.watermarks:
        res = get_watermarks(args.db)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    res = sync_incremental(
        args.input,
        args.db,
        skip_backup=bool(args.skip_backup),
        thin_stationary=not bool(args.no_thin),
        batch_size=int(args.batch_size),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
