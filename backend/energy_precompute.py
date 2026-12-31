"""Incremental per-drive energy & regen precomputation (`drive_energy_stats`).

Eliminates multi-second scans of multi-million-row ``positions`` tables on the
Battery Health & All-Season Energy page by persisting compact per-drive
aggregates (speed-band cruising stats + regenerative braking integration).

* Computes BOTH speed-band buckets and regen integration in a single pass.
* Uses clustered PK range scan (``id BETWEEN min_pos AND max_pos``) when
  backfilling contiguous drive batches for sequential disk I/O, falling back
  to ``idx_positions_drive_date`` for single/sparse drives.
* Updated incrementally on ``_finish_drive()``, drive merge, and imports.
* Historical drives are backfilled lazily in small, low-lock background batches
  (newest first) without blocking startup or collector writes.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from backend.database import DB_THREAD_LOCK, get_conn
from backend.geo import wgs84_to_gcj02

logger = logging.getLogger("tesla_pulse.energy_precompute")

ENERGY_STATS_SCHEMA_VERSION = 1
TRACK_SUMMARY_SCHEMA_VERSION = 1
_REGEN_DT_CAP_SECONDS = 15.0
_TRACK_PRE_MIN_DELTA_DEG = 0.00018  # ~18m streaming thinning before DP
_TRACK_MAX_RAW_KEEP = 180
_TRACK_DP_EPS_DEG = 0.00028
_TRACK_MAX_FINAL_PTS = 48


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def has_energy_stats_table(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='drive_energy_stats'"
        ).fetchone()
        return row is not None
    except sqlite3.OperationalError:
        return False


def has_track_summaries_table(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='drive_track_summaries'"
        ).fetchone()
        return row is not None
    except sqlite3.OperationalError:
        return False


def _dp_simplify_pts(
    pts: list[tuple[float, float]],
    epsilon_deg: float = _TRACK_DP_EPS_DEG,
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


def _speed_bucket_key(speed: float) -> str:
    if speed < 40:
        return "20-40"
    if speed < 60:
        return "40-60"
    if speed < 80:
        return "60-80"
    if speed < 100:
        return "80-100"
    if speed < 120:
        return "100-120"
    return "120+"


def _compute_drive_batch_all(
    conn: sqlite3.Connection,
    car_id: int,
    drive_ids: Sequence[int],
    *,
    chunk_size: int = 4000,
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Compute both ``drive_energy_stats`` and ``drive_track_summaries`` in ONE streaming pass.

    Streams rows via ``cursor.fetchmany(chunk_size)`` so peak Python memory stays
    bounded even across multi-million-row ``positions`` tables under tight
    container memory limits (e.g. 1 GB).
    """
    ids_clean = sorted({int(d) for d in drive_ids if d is not None})
    if not ids_clean:
        return [], []

    ph = ",".join("?" * len(ids_clean))
    drv_rows = conn.execute(
        f"""
        SELECT id, car_id, start_date, end_date, outside_temp_avg,
               start_position_id, end_position_id
        FROM drives
        WHERE id IN ({ph}) AND car_id = ? AND end_date IS NOT NULL
        """,
        [*ids_clean, car_id],
    ).fetchall()
    if not drv_rows:
        return [], []

    valid_ids = [int(r["id"]) for r in drv_rows]
    valid_set = set(valid_ids)
    drv_temp_avg: dict[int, float | None] = {
        int(r["id"]): (float(r["outside_temp_avg"]) if r["outside_temp_avg"] is not None else None)
        for r in drv_rows
    }

    # Decide between clustered PK range scan (sequential I/O) vs idx_positions_drive_date
    sp_ids = [int(r["start_position_id"]) for r in drv_rows if r["start_position_id"] is not None]
    ep_ids = [int(r["end_position_id"]) for r in drv_rows if r["end_position_id"] is not None]
    use_pk_range = (
        len(sp_ids) == len(drv_rows)
        and len(ep_ids) == len(drv_rows)
        and sp_ids
        and (max(ep_ids) - min(sp_ids)) <= 300_000
    )

    if use_pk_range:
        lo_id, hi_id = min(sp_ids), max(ep_ids)
        cur = conn.execute(
            """
            SELECT p.drive_id, julianday(p.date) * 86400.0 AS ts_s,
                   p.speed, p.power, p.outside_temp, p.latitude, p.longitude
            FROM positions p
            WHERE p.id BETWEEN ? AND ?
              AND p.drive_id IS NOT NULL
              AND +p.car_id = ?
            ORDER BY p.id ASC
            """,
            (lo_id, hi_id, car_id),
        )
    else:
        ph_valid = ",".join("?" * len(valid_ids))
        cur = conn.execute(
            f"""
            SELECT p.drive_id, julianday(p.date) * 86400.0 AS ts_s,
                   p.speed, p.power, p.outside_temp, p.latitude, p.longitude
            FROM positions p
            WHERE p.drive_id IN ({ph_valid})
              AND +p.car_id = ?
            ORDER BY p.drive_id ASC, p.date ASC, p.id ASC
            """,
            [*valid_ids, car_id],
        )

    # Accumulators per drive_id
    # speed_by_drive[did][bucket] = [cnt, neg_cnt, neg_sum, pos_sum, spd_sum, pwr_sum, min_wh, max_wh]
    speed_by_drive: dict[int, dict[str, list[Any]]] = {}
    # regen_by_drive[did] = 29 floats matching analytics._build_regen_per_drive_sql
    regen_by_drive: dict[int, list[float]] = {}
    # prev state for regen integration: prev_by_drive[did] = (ts_s, power, eff_temp)
    prev_by_drive: dict[int, tuple[float, float, float | None]] = {}
    # streaming thinned WGS-84 track points per drive_id + last valid point
    track_pts_by_drive: dict[int, list[tuple[float, float]]] = {}
    track_last_by_drive: dict[int, tuple[float, float]] = {}

    fetch_sz = max(256, int(chunk_size))
    try:
        while True:
            chunk = cur.fetchmany(fetch_sz)
            if not chunk:
                break
            for row in chunk:
                did = row[0]
                if did is None or did not in valid_set:
                    continue
                ts_s = row[1]
                spd = row[2]
                pwr = row[3]
                ot = row[4]
                lat = row[5]
                lng = row[6]

                # 0. Streaming track point thinning (WGS-84)
                if lat is not None and lng is not None:
                    f_lat = float(lat)
                    f_lng = float(lng)
                    if abs(f_lat) > 0.01 and abs(f_lng) > 0.01:
                        pt = (f_lat, f_lng)
                        track_last_by_drive[did] = pt
                        t_list = track_pts_by_drive.get(did)
                        if t_list is None:
                            track_pts_by_drive[did] = [pt]
                        else:
                            p_lat, p_lng = t_list[-1]
                            if (
                                abs(f_lat - p_lat) >= _TRACK_PRE_MIN_DELTA_DEG
                                or abs(f_lng - p_lng) >= _TRACK_PRE_MIN_DELTA_DEG
                            ):
                                t_list.append(pt)
                                if len(t_list) > _TRACK_MAX_RAW_KEEP:
                                    # Keep endpoints and downsample in place to bound memory
                                    t_list[:] = t_list[::2]
                                    if t_list[-1] != pt:
                                        t_list.append(pt)

                # 1. Speed-band bucket accumulation
                if (
                    spd is not None
                    and 20 <= spd <= 220
                    and pwr is not None
                    and -80 < pwr < 250
                ):
                    bk = _speed_bucket_key(spd)
                    bmap = speed_by_drive.get(did)
                    if bmap is None:
                        bmap = {}
                        speed_by_drive[did] = bmap
                    acc = bmap.get(bk)
                    if acc is None:
                        acc = [0, 0, 0.0, 0.0, 0.0, 0.0, None, None]
                        bmap[bk] = acc
                    acc[0] += 1
                    if pwr < 0:
                        acc[1] += 1
                        acc[2] += -pwr
                    elif pwr > 0:
                        acc[3] += pwr
                    acc[4] += spd
                    acc[5] += pwr
                    wh_km = (pwr * 1000.0) / spd
                    if 40.0 <= wh_km <= 600.0:
                        if acc[6] is None or wh_km < acc[6]:
                            acc[6] = wh_km
                        if acc[7] is None or wh_km > acc[7]:
                            acc[7] = wh_km

                # 2. Regen time-stepped integration
                if ts_s is not None and pwr is not None and -100 <= pwr <= 300:
                    eff_temp = ot if ot is not None else drv_temp_avg.get(did)
                    prev = prev_by_drive.get(did)
                    if prev is not None:
                        dt = ts_s - prev[0]
                        if 0.0 < dt <= _REGEN_DT_CAP_SECONDS:
                            pp = prev[1]
                            pt = prev[2]
                            rg = regen_by_drive.get(did)
                            if rg is None:
                                rg = [0.0] * 29
                                regen_by_drive[did] = rg
                            rg[0] += 1.0
                            rg[4] += dt
                            if pp < 0:
                                e_neg = (-pp) * dt / 3600.0
                                rg[1] += e_neg
                                rg[3] += dt
                            elif pp > 0:
                                e_pos = pp * dt / 3600.0
                                rg[2] += e_pos
                            else:
                                e_neg = 0.0
                                e_pos = 0.0

                            if pt is not None:
                                if pt >= 10.0:
                                    rg[8] += dt
                                    if pp < 0:
                                        rg[5] += e_neg
                                        rg[7] += dt
                                    elif pp > 0:
                                        rg[6] += e_pos
                                if pt < 0.0:
                                    rg[9] += 1.0
                                    rg[13] += dt
                                    if pp < 0:
                                        rg[10] += e_neg
                                        rg[12] += dt
                                    elif pp > 0:
                                        rg[11] += e_pos
                                elif pt < 10.0:
                                    rg[14] += 1.0
                                    rg[18] += dt
                                    if pp < 0:
                                        rg[15] += e_neg
                                        rg[17] += dt
                                    elif pp > 0:
                                        rg[16] += e_pos
                                elif pt <= 30.0:
                                    rg[19] += 1.0
                                    rg[23] += dt
                                    if pp < 0:
                                        rg[20] += e_neg
                                        rg[22] += dt
                                    elif pp > 0:
                                        rg[21] += e_pos
                                else:
                                    rg[24] += 1.0
                                    rg[28] += dt
                                    if pp < 0:
                                        rg[25] += e_neg
                                        rg[27] += dt
                                    elif pp > 0:
                                        rg[26] += e_pos
                    prev_by_drive[did] = (ts_s, float(pwr), eff_temp)
    finally:
        cur.close()

    now = _utc_now_str()
    energy_out: list[tuple[Any, ...]] = []
    track_out: list[tuple[Any, ...]] = []
    for r in drv_rows:
        did = int(r["id"])
        sp_raw = speed_by_drive.get(did)
        sp_clean: dict[str, list[Any]] | None = None
        if sp_raw:
            sp_clean = {
                bk: [
                    int(v[0]),
                    int(v[1]),
                    round(float(v[2]), 4),
                    round(float(v[3]), 4),
                    round(float(v[4]), 4),
                    round(float(v[5]), 4),
                    round(float(v[6]), 2) if v[6] is not None else None,
                    round(float(v[7]), 2) if v[7] is not None else None,
                ]
                for bk, v in sp_raw.items()
            }
        rg = regen_by_drive.get(did)
        rg_clean = [round(float(x), 6) for x in rg] if rg else None
        energy_out.append(
            (
                did,
                int(r["car_id"]),
                r["start_date"],
                r["end_date"],
                ENERGY_STATS_SCHEMA_VERSION,
                1,
                1 if sp_clean else 0,
                json.dumps(sp_clean, separators=(",", ":")) if sp_clean else "{}",
                json.dumps(rg_clean, separators=(",", ":")) if rg_clean else "[]",
                now,
            )
        )

        # Build simplified GCJ-02 track summary
        raw_t = track_pts_by_drive.get(did) or []
        last_pt = track_last_by_drive.get(did)
        if last_pt is not None and (not raw_t or raw_t[-1] != last_pt):
            raw_t.append(last_pt)
        gcj_path: list[list[float]] = []
        min_lat: float | None = None
        max_lat: float | None = None
        min_lng: float | None = None
        max_lng: float | None = None
        if len(raw_t) >= 2:
            simp = _dp_simplify_pts(raw_t, _TRACK_DP_EPS_DEG)
            if len(simp) > _TRACK_MAX_FINAL_PTS:
                step = max(1, len(simp) // _TRACK_MAX_FINAL_PTS)
                capped = simp[::step]
                if capped[-1] != simp[-1]:
                    capped.append(simp[-1])
                simp = capped[:_TRACK_MAX_FINAL_PTS]
            for w_lat, w_lng in simp:
                g_lat, g_lng = wgs84_to_gcj02(w_lat, w_lng)
                g_lat_r = round(g_lat, 5)
                g_lng_r = round(g_lng, 5)
                if min_lat is None or g_lat_r < min_lat:
                    min_lat = g_lat_r
                if max_lat is None or g_lat_r > max_lat:
                    max_lat = g_lat_r
                if min_lng is None or g_lng_r < min_lng:
                    min_lng = g_lng_r
                if max_lng is None or g_lng_r > max_lng:
                    max_lng = g_lng_r
                gcj_path.append([g_lat_r, g_lng_r])
        track_out.append(
            (
                did,
                int(r["car_id"]),
                r["start_date"],
                r["end_date"],
                TRACK_SUMMARY_SCHEMA_VERSION,
                len(gcj_path),
                min_lat,
                max_lat,
                min_lng,
                max_lng,
                json.dumps(gcj_path, separators=(",", ":")),
                now,
            )
        )
    return energy_out, track_out


def compute_drive_energy_batch(
    conn: sqlite3.Connection,
    car_id: int,
    drive_ids: Sequence[int],
    *,
    chunk_size: int = 4000,
) -> list[tuple[Any, ...]]:
    """Compute precomputed speed-band and regen metrics for a batch of completed drives in ONE pass."""
    energy_rows, _ = _compute_drive_batch_all(conn, car_id, drive_ids, chunk_size=chunk_size)
    return energy_rows


def _write_energy_and_track_rows(
    conn: sqlite3.Connection,
    energy_rows: list[tuple[Any, ...]],
    track_rows: list[tuple[Any, ...]],
) -> int:
    if not energy_rows and not track_rows:
        return 0
    has_energy = has_energy_stats_table(conn)
    has_track = has_track_summaries_table(conn)
    with DB_THREAD_LOCK:
        if has_energy and energy_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO drive_energy_stats (
                    drive_id, car_id, start_date, end_date, schema_version,
                    sampling_step, has_speed_sample, speed_buckets_json,
                    regen_metrics_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                energy_rows,
            )
        if has_track and track_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO drive_track_summaries (
                    drive_id, car_id, start_date, end_date, schema_version,
                    point_count, min_lat, max_lat, min_lng, max_lng,
                    track_gcj_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                track_rows,
            )
        conn.commit()
    return max(len(energy_rows), len(track_rows))


def upsert_drive_energy_stats(
    conn: sqlite3.Connection,
    car_id: int,
    drive_ids: Sequence[int],
) -> int:
    """Compute and upsert ``drive_energy_stats`` & ``drive_track_summaries`` for the given completed drives."""
    if not has_energy_stats_table(conn) and not has_track_summaries_table(conn):
        return 0
    energy_rows, track_rows = _compute_drive_batch_all(conn, car_id, drive_ids)
    return _write_energy_and_track_rows(conn, energy_rows, track_rows)


def delete_drive_energy_stats(conn: sqlite3.Connection, drive_id: int) -> None:
    """Delete precomputed energy & track rows (e.g. after merging/removing a drive)."""
    has_energy = has_energy_stats_table(conn)
    has_track = has_track_summaries_table(conn)
    if not has_energy and not has_track:
        return
    with DB_THREAD_LOCK:
        if has_energy:
            conn.execute("DELETE FROM drive_energy_stats WHERE drive_id = ?", (int(drive_id),))
        if has_track:
            conn.execute("DELETE FROM drive_track_summaries WHERE drive_id = ?", (int(drive_id),))
        conn.commit()


def backfill_car_batch(
    read_conn: sqlite3.Connection,
    write_conn: sqlite3.Connection,
    car_id: int,
    *,
    batch_size: int = 30,
    chunk_size: int = 4000,
) -> int:
    """Backfill up to ``batch_size`` missing completed drives (newest first)."""
    has_track = has_track_summaries_table(read_conn)
    if has_track:
        missing = read_conn.execute(
            """
            SELECT d.id
            FROM drives d
            LEFT JOIN drive_energy_stats s
              ON s.drive_id = d.id AND s.schema_version >= ?
            LEFT JOIN drive_track_summaries t
              ON t.drive_id = d.id AND t.schema_version >= ?
            WHERE d.car_id = ?
              AND d.end_date IS NOT NULL
              AND (s.drive_id IS NULL OR t.drive_id IS NULL)
            ORDER BY d.start_date DESC, d.id DESC
            LIMIT ?
            """,
            (ENERGY_STATS_SCHEMA_VERSION, TRACK_SUMMARY_SCHEMA_VERSION, car_id, int(batch_size)),
        ).fetchall()
    else:
        missing = read_conn.execute(
            """
            SELECT d.id
            FROM drives d
            LEFT JOIN drive_energy_stats s
              ON s.drive_id = d.id AND s.schema_version >= ?
            WHERE d.car_id = ?
              AND d.end_date IS NOT NULL
              AND s.drive_id IS NULL
            ORDER BY d.start_date DESC, d.id DESC
            LIMIT ?
            """,
            (ENERGY_STATS_SCHEMA_VERSION, car_id, int(batch_size)),
        ).fetchall()
    if not missing:
        return 0
    ids = [int(r["id"]) for r in missing]
    energy_rows, track_rows = _compute_drive_batch_all(read_conn, car_id, ids, chunk_size=chunk_size)
    return _write_energy_and_track_rows(write_conn, energy_rows, track_rows)


class EnergyStatsBackfillWorker:
    """Low-lock, bounded-memory background daemon thread that backfills missing ``drive_energy_stats``."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        batch_size: int = 30,
        chunk_size: int = 4000,
        pause_sec: float = 0.05,
        initial_delay_sec: float = 1.5,
    ) -> None:
        self._db_path = Path(db_path)
        self._batch_size = max(1, int(batch_size))
        self._chunk_size = max(256, int(chunk_size))
        self._pause_sec = max(0.0, float(pause_sec))
        self._initial_delay_sec = max(0.0, float(initial_delay_sec))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="energy-stats-backfill",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        if self._initial_delay_sec > 0 and self._stop_event.wait(self._initial_delay_sec):
            return
        read_conn: sqlite3.Connection | None = None
        write_conn: sqlite3.Connection | None = None
        total_done = 0
        t0 = time.perf_counter()
        try:
            read_conn = get_conn(self._db_path)
            write_conn = get_conn(self._db_path)
            for c in (read_conn, write_conn):
                try:
                    c.execute("PRAGMA cache_size = -8000")
                    c.execute("PRAGMA busy_timeout = 10000")
                except sqlite3.OperationalError:
                    pass
            if not has_energy_stats_table(read_conn):
                return
            car_rows = read_conn.execute(
                "SELECT DISTINCT car_id FROM drives WHERE car_id IS NOT NULL ORDER BY car_id ASC"
            ).fetchall()
            car_ids = [int(r["car_id"]) for r in car_rows] or [1]

            for cid in car_ids:
                consecutive_errors = 0
                while not self._stop_event.is_set():
                    try:
                        done = backfill_car_batch(
                            read_conn,
                            write_conn,
                            cid,
                            batch_size=self._batch_size,
                            chunk_size=self._chunk_size,
                        )
                        consecutive_errors = 0
                    except Exception as batch_exc:
                        consecutive_errors += 1
                        logger.warning(
                            "drive_energy_stats batch error (car=%s, attempt=%d): %s",
                            cid,
                            consecutive_errors,
                            batch_exc,
                        )
                        if consecutive_errors >= 3:
                            break
                        if self._stop_event.wait(min(2.0, 0.5 * consecutive_errors)):
                            break
                        continue
                    if done <= 0:
                        break
                    total_done += done
                    if self._pause_sec > 0 and self._stop_event.wait(self._pause_sec):
                        break

            if total_done > 0:
                from backend.analytics import _clear_analytics_caches

                _clear_analytics_caches()
                elapsed = time.perf_counter() - t0
                logger.info(
                    "drive_energy_stats backfill completed: %d drives in %.2fs",
                    total_done,
                    elapsed,
                )
        except Exception as exc:
            logger.warning("drive_energy_stats backfill stopped with error: %s", exc)
        finally:
            for c in (read_conn, write_conn):
                if c is not None:
                    try:
                        c.close()
                    except Exception:
                        pass
