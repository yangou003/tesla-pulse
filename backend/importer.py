from __future__ import annotations

import argparse
import gzip
import io
import json
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TextIO

from backend.database import DB_THREAD_LOCK, init_db, rebuild_aggregates

COPY_HEADER_RE = re.compile(
    r'^COPY\s+(?:"?public"?\.)?"?([A-Za-z_][A-Za-z0-9_]*)"?\s*\(([^)]+)\)\s+FROM\s+stdin;\s*$',
    re.IGNORECASE,
)

# Tables explicitly skipped (sensitive credentials or PG internal metadata)
SENSITIVE_OR_SKIPPED_TABLES: frozenset[str] = frozenset(
    {
        "tokens",
        "schema_migrations",
        "spatial_ref_sys",
        "ar_internal_metadata",
    }
)

# Allowlisted target tables and their valid SQLite columns
TABLE_COLUMNS: dict[str, frozenset[str]] = {
    "cars": frozenset(
        {
            "id", "eid", "vid", "model", "efficiency", "inserted_at", "updated_at",
            "vin", "name", "trim_badging", "settings_id", "exterior_color",
            "spoiler_type", "wheel_type", "display_priority", "marketing_name",
        }
    ),
    "car_settings": frozenset(
        {
            "id", "suspend_min", "suspend_after_idle_min", "req_not_unlocked",
            "free_supercharging", "use_streaming_api", "enabled", "lfp_battery",
        }
    ),
    "settings": frozenset(
        {
            "id", "unit_of_length", "unit_of_temperature", "preferred_range",
            "base_url", "grafana_url", "language", "unit_of_pressure",
        }
    ),
    "addresses": frozenset(
        {
            "id", "display_name", "latitude", "longitude", "name", "house_number",
            "road", "neighbourhood", "city", "county", "postcode", "state",
            "state_district", "country", "raw", "inserted_at", "updated_at",
            "osm_id", "osm_type",
        }
    ),
    "geofences": frozenset(
        {
            "id", "name", "latitude", "longitude", "radius", "inserted_at",
            "updated_at", "cost_per_unit", "session_fee", "billing_type",
            "tariff_mode", "tou_config_json",
        }
    ),
    "drives": frozenset(
        {
            "id", "start_date", "end_date", "outside_temp_avg", "speed_max",
            "power_max", "power_min", "start_ideal_range_km", "end_ideal_range_km",
            "start_km", "end_km", "distance", "duration_min", "car_id",
            "inside_temp_avg", "start_address_id", "end_address_id",
            "start_rated_range_km", "end_rated_range_km", "start_position_id",
            "end_position_id", "start_geofence_id", "end_geofence_id",
        }
    ),
    "charging_processes": frozenset(
        {
            "id", "start_date", "end_date", "charge_energy_added",
            "start_ideal_range_km", "end_ideal_range_km", "start_battery_level",
            "end_battery_level", "duration_min", "outside_temp_avg", "car_id",
            "position_id", "address_id", "start_rated_range_km",
            "end_rated_range_km", "geofence_id", "charge_energy_used", "cost",
        }
    ),
    "charges": frozenset(
        {
            "id", "date", "battery_heater_on", "battery_level",
            "charge_energy_added", "charger_actual_current", "charger_phases",
            "charger_pilot_current", "charger_power", "charger_voltage",
            "fast_charger_present", "conn_charge_cable", "fast_charger_brand",
            "fast_charger_type", "ideal_battery_range_km",
            "not_enough_power_to_heat", "outside_temp", "charging_process_id",
            "battery_heater", "battery_heater_no_power", "rated_battery_range_km",
            "usable_battery_level",
        }
    ),
    "positions": frozenset(
        {
            "id", "date", "latitude", "longitude", "speed", "power", "odometer",
            "ideal_battery_range_km", "battery_level", "outside_temp", "elevation",
            "fan_status", "driver_temp_setting", "passenger_temp_setting",
            "is_climate_on", "is_rear_defroster_on", "is_front_defroster_on",
            "car_id", "drive_id", "inside_temp", "battery_heater",
            "battery_heater_on", "battery_heater_no_power", "est_battery_range_km",
            "rated_battery_range_km", "usable_battery_level",
            "tpms_pressure_fl", "tpms_pressure_fr", "tpms_pressure_rl",
            "tpms_pressure_rr",
        }
    ),
    "states": frozenset({"id", "state", "start_date", "end_date", "car_id"}),
    "updates": frozenset({"id", "start_date", "end_date", "version", "car_id"}),
}

BOOL_COLUMNS: frozenset[str] = frozenset(
    {
        "req_not_unlocked",
        "free_supercharging",
        "use_streaming_api",
        "enabled",
        "lfp_battery",
        "battery_heater_on",
        "fast_charger_present",
        "not_enough_power_to_heat",
        "battery_heater",
        "battery_heater_no_power",
        "is_climate_on",
        "is_rear_defroster_on",
        "is_front_defroster_on",
    }
)

INT_COLUMNS: frozenset[str] = frozenset(
    {
        "id", "eid", "vid", "settings_id", "display_priority",
        "suspend_min", "suspend_after_idle_min", "osm_id",
        "speed_max", "power_max", "power_min", "duration_min", "car_id",
        "start_address_id", "end_address_id", "start_position_id",
        "end_position_id", "start_geofence_id", "end_geofence_id",
        "start_battery_level", "end_battery_level", "position_id", "address_id",
        "geofence_id", "battery_level", "charger_actual_current",
        "charger_phases", "charger_pilot_current", "charger_power",
        "charger_voltage", "charging_process_id", "usable_battery_level",
        "speed", "power", "elevation", "fan_status", "drive_id",
    }
)

FLOAT_COLUMNS: frozenset[str] = frozenset(
    {
        "efficiency", "latitude", "longitude", "radius", "cost_per_unit",
        "session_fee", "outside_temp_avg", "start_ideal_range_km",
        "end_ideal_range_km", "start_km", "end_km", "distance",
        "inside_temp_avg", "start_rated_range_km", "end_rated_range_km",
        "charge_energy_added", "charge_energy_used", "cost",
        "ideal_battery_range_km", "outside_temp", "rated_battery_range_km",
        "odometer", "driver_temp_setting", "passenger_temp_setting",
        "inside_temp", "est_battery_range_km", "tpms_pressure_fl",
        "tpms_pressure_fr", "tpms_pressure_rl", "tpms_pressure_rr",
    }
)

_PG_ESCAPES: dict[str, str] = {
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
}

_STATIONARY_SIG_FIELDS: tuple[str, ...] = (
    "car_id",
    "latitude",
    "longitude",
    "battery_level",
    "usable_battery_level",
    "outside_temp",
    "inside_temp",
    "is_climate_on",
    "is_rear_defroster_on",
    "is_front_defroster_on",
    "battery_heater",
    "battery_heater_on",
    "tpms_pressure_fl",
    "tpms_pressure_fr",
    "tpms_pressure_rl",
    "tpms_pressure_rr",
    "speed",
    "power",
)


def unescape_pg_value(raw: str) -> str | None:
    """Decode a single PostgreSQL COPY text-format field."""
    if raw == r"\N":
        return None
    if "\\" not in raw:
        return raw
    out: list[str] = []
    i = 0
    length = len(raw)
    while i < length:
        ch = raw[i]
        if ch == "\\" and i + 1 < length:
            nxt = raw[i + 1]
            out.append(_PG_ESCAPES.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _convert_field(col: str, raw: str) -> Any:
    val = unescape_pg_value(raw)
    if val is None:
        return None
    if col in BOOL_COLUMNS:
        if val in ("t", "true", "1", "T", "TRUE"):
            return 1
        if val in ("f", "false", "0", "F", "FALSE"):
            return 0
        return int(val)
    if col in INT_COLUMNS:
        try:
            return int(val)
        except ValueError:
            return int(float(val))
    if col in FLOAT_COLUMNS:
        return float(val)
    return val


@contextmanager
def _open_dump_stream(dump_path: Path) -> Iterator[TextIO]:
    """Stream-open a .sql.gz (preferring subprocess gzip -dc) or plain .sql dump."""
    is_gz = dump_path.suffix.lower() == ".gz"
    if not is_gz:
        with dump_path.open("rt", encoding="utf-8", errors="replace") as fh:
            yield fh
        return

    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            ["gzip", "-dc", str(dump_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        proc = None

    if proc is not None and proc.stdout is not None:
        text_stream = io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace")
        try:
            yield text_stream
        finally:
            try:
                text_stream.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
            proc.wait()
            if proc.stderr is not None:
                proc.stderr.close()
        return

    with gzip.open(dump_path, "rt", encoding="utf-8", errors="replace") as gz_fh:
        yield gz_fh


def _load_protected_position_ids(conn: sqlite3.Connection) -> set[int]:
    """Collect position IDs referenced by drives or charging_processes so they are never thinned."""
    protected: set[int] = set()
    for sql in (
        "SELECT start_position_id FROM drives WHERE start_position_id IS NOT NULL",
        "SELECT end_position_id FROM drives WHERE end_position_id IS NOT NULL",
        "SELECT position_id FROM charging_processes WHERE position_id IS NOT NULL",
    ):
        for row in conn.execute(sql):
            protected.add(int(row[0]))
    return protected


def _flush_batch(
    conn: sqlite3.Connection,
    insert_sql: str,
    batch: list[tuple[Any, ...]],
) -> int:
    if not batch:
        return 0
    with DB_THREAD_LOCK:
        before = conn.total_changes
        conn.executemany(insert_sql, batch)
        conn.commit()
        inserted = conn.total_changes - before
    batch.clear()
    return inserted


def import_teslamate_dump(
    dump_path: str | Path,
    db_path: str | Path,
    thin_stationary: bool = True,
    progress_cb: Callable[[str, int, int], None] | None = None,
    batch_size: int = 10000,
) -> dict[str, Any]:
    """Stream-import a TeslaMate PostgreSQL dump (.sql or .sql.gz) into SQLite.

    - Reuses historical `addresses` directly (zero external reverse-geocoding calls).
    - Skips sensitive tables (`tokens`).
    - Forces `car_settings.enabled = 0` to keep Stage 1 collector disabled by default.
    - Supports idempotent incremental re-imports via INSERT OR IGNORE.
    - Commits in small batches (default 10,000 rows) to prevent SQLite write locks.
    - Rebuilds `heatmap_cells` and `daily_metrics` on completion.
    """
    src_path = Path(dump_path).expanduser().resolve()
    dst_path = Path(db_path).expanduser().resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"Dump file not found: {src_path}")

    started = time.monotonic()
    conn = init_db(dst_path)

    table_stats: dict[str, dict[str, int]] = {}
    skipped_tables: list[str] = []

    try:
        with _open_dump_stream(src_path) as stream:
            for line in stream:
                if not line.startswith("COPY ") and not line.startswith("copy "):
                    continue
                match = COPY_HEADER_RE.match(line)
                if not match:
                    continue

                table_name = match.group(1).lower()
                raw_cols = [c.strip().strip('"') for c in match.group(2).split(",")]

                if table_name in SENSITIVE_OR_SKIPPED_TABLES or table_name not in TABLE_COLUMNS:
                    if table_name not in skipped_tables:
                        skipped_tables.append(table_name)
                    for data_line in stream:
                        if data_line.rstrip("\r\n") == r"\.":
                            break
                    continue

                allowed_cols = TABLE_COLUMNS[table_name]
                selected_pairs = [
                    (idx, col) for idx, col in enumerate(raw_cols) if col in allowed_cols
                ]
                if not selected_pairs:
                    for data_line in stream:
                        if data_line.rstrip("\r\n") == r"\.":
                            break
                    continue

                target_cols = [col for _, col in selected_pairs]
                placeholders = ",".join("?" for _ in target_cols)
                col_list_sql = ",".join(target_cols)
                insert_sql = f"INSERT OR IGNORE INTO {table_name} ({col_list_sql}) VALUES ({placeholders})"

                col_pos_map = {col: pos for pos, col in enumerate(target_cols)}
                enabled_pos = col_pos_map.get("enabled") if table_name == "car_settings" else None

                is_positions_thin = table_name == "positions" and thin_stationary
                protected_pos_ids: set[int] = (
                    _load_protected_position_ids(conn) if is_positions_thin else set()
                )
                id_pos = col_pos_map.get("id")
                drive_id_pos = col_pos_map.get("drive_id")
                sig_positions = [col_pos_map[f] for f in _STATIONARY_SIG_FIELDS if f in col_pos_map]

                prev_stationary_sig: tuple[Any, ...] | None = None
                pending_last_row: tuple[Any, ...] | None = None

                read_count = 0
                inserted_count = 0
                thinned_count = 0
                batch: list[tuple[Any, ...]] = []

                for data_line in stream:
                    stripped = data_line.rstrip("\r\n")
                    if stripped == r"\.":
                        break
                    if not stripped:
                        continue

                    read_count += 1
                    parts = stripped.split("\t")
                    if len(parts) < len(raw_cols):
                        parts.extend([r"\N"] * (len(raw_cols) - len(parts)))

                    row_vals = [_convert_field(col, parts[idx]) for idx, col in selected_pairs]

                    # Stage 1 hard constraint: force car_settings.enabled = 0 on import
                    if enabled_pos is not None:
                        row_vals[enabled_pos] = 0

                    row_tuple = tuple(row_vals)

                    if is_positions_thin:
                        row_drive_id = row_tuple[drive_id_pos] if drive_id_pos is not None else None
                        row_id = row_tuple[id_pos] if id_pos is not None else None

                        if row_drive_id is not None:
                            # Driving point: flush pending end of previous stationary run first
                            if pending_last_row is not None:
                                batch.append(pending_last_row)
                                pending_last_row = None
                            prev_stationary_sig = None
                            batch.append(row_tuple)
                        else:
                            sig = tuple(row_tuple[p] for p in sig_positions)
                            if prev_stationary_sig is not None and sig == prev_stationary_sig:
                                if row_id is not None and int(row_id) in protected_pos_ids:
                                    if pending_last_row is not None:
                                        thinned_count += 1
                                        pending_last_row = None
                                    batch.append(row_tuple)
                                else:
                                    if pending_last_row is not None:
                                        thinned_count += 1
                                    pending_last_row = row_tuple
                            else:
                                if pending_last_row is not None:
                                    batch.append(pending_last_row)
                                    pending_last_row = None
                                prev_stationary_sig = sig
                                batch.append(row_tuple)
                    else:
                        batch.append(row_tuple)

                    if len(batch) >= batch_size:
                        inserted_count += _flush_batch(conn, insert_sql, batch)
                        if progress_cb is not None:
                            progress_cb(table_name, read_count, inserted_count)

                if is_positions_thin and pending_last_row is not None:
                    batch.append(pending_last_row)
                    pending_last_row = None

                if batch:
                    inserted_count += _flush_batch(conn, insert_sql, batch)

                if progress_cb is not None:
                    progress_cb(table_name, read_count, inserted_count)

                ignored_duplicates = max(0, read_count - thinned_count - inserted_count)
                stats_entry = table_stats.setdefault(
                    table_name, {"read": 0, "inserted": 0, "skipped": 0, "thinned": 0}
                )
                stats_entry["read"] += read_count
                stats_entry["inserted"] += inserted_count
                stats_entry["thinned"] += thinned_count
                stats_entry["skipped"] += thinned_count + ignored_duplicates

        # Rebuild aggregates for all cars present in DB (default car_id=1)
        car_ids = [int(r[0]) for r in conn.execute("SELECT id FROM cars ORDER BY id ASC").fetchall()]
        if not car_ids:
            car_ids = [1]
        agg_totals = {"heatmap_cells": 0, "daily_metrics": 0}
        for cid in car_ids:
            agg = rebuild_aggregates(conn, car_id=cid)
            agg_totals["heatmap_cells"] = agg["heatmap_cells"]
            agg_totals["daily_metrics"] += agg["daily_metrics"]
        try:
            from backend.analytics import _clear_analytics_caches
            from backend.energy_precompute import backfill_car_batch

            energy_done = 0
            for cid in car_ids:
                while True:
                    n = backfill_car_batch(conn, conn, cid, batch_size=50)
                    if n <= 0:
                        break
                    energy_done += n
            agg_totals["drive_energy_stats"] = energy_done
            _clear_analytics_caches()
        except Exception:
            pass
    finally:
        conn.close()

    elapsed_sec = round(time.monotonic() - started, 3)
    db_size_bytes = dst_path.stat().st_size if dst_path.exists() else 0

    return {
        "dump_path": str(src_path),
        "db_path": str(dst_path),
        "thin_stationary": thin_stationary,
        "tables": table_stats,
        "skipped_tables": skipped_tables,
        "aggregates": agg_totals,
        "elapsed_sec": elapsed_sec,
        "db_size_bytes": db_size_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import a TeslaMate PostgreSQL dump (.sql / .sql.gz) into Tesla Pulse SQLite."
    )
    parser.add_argument("--dump", required=True, help="Path to TeslaMate .sql or .sql.gz dump")
    parser.add_argument("--db", required=True, help="Destination SQLite database path")
    parser.add_argument(
        "--no-thin",
        action="store_true",
        help="Disable stationary position deduplication (import 100%% of raw positions)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=10000,
        help="Rows per SQLite commit transaction (default: 10000)",
    )
    args = parser.parse_args(argv)

    def _cli_progress(table: str, read_n: int, inserted_n: int) -> None:
        print(f"[importer] {table}: read={read_n} inserted={inserted_n}", flush=True)

    summary = import_teslamate_dump(
        dump_path=args.dump,
        db_path=args.db,
        thin_stationary=not args.no_thin,
        progress_cb=_cli_progress,
        batch_size=args.batch_size,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
