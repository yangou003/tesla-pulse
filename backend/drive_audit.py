"""Drive Odometer Audit, Dismissal & Safe Atomic Merge.

Detects mileage that the dashboard did not attribute to any drive, using only the
compact ``drives`` table (start_km / end_km / distance) plus a single indexed
latest-odometer lookup (zero full-table scans on ``positions``):

* ``gap_before_km``   = this drive's start_km - previous drive's end_km
* ``odo_diff_km``     = (end_km - start_km) - distance
* ``tail_unrecorded`` = latest dashboard odometer - last drive's end_km

Also provides:
* Non-destructive ``drive_audit_dismissals`` (mark known / restore).
* Safe single-transaction adjacent-drive merge with strict safety locks and
  index-only ``positions`` updates (never full-table scans ``positions``).
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.database import DB_THREAD_LOCK

# Report threshold (km): ignore float noise / tiny re-parking.
AUDIT_THRESHOLD_KM = 0.2
# Real-time alert threshold (km) applied when a drive finishes.
AUDIT_ALERT_KM = 0.5
# A gap shorter than this (seconds) is most likely a tunnel / weak-signal split.
TUNNEL_GAP_MAX_SEC = 300
# Maximum allowed gap between two adjacent completed drives for safe one-click merge.
MERGE_MAX_GAP_SEC = 600
ALLOWED_DAYS = (30, 90, 365, 0)


def format_duration_human(seconds: float | int | None) -> str:
    """Format elapsed seconds into concise human-readable Chinese duration.

    Rules:
    - < 60s: ``XX 秒``
    - 1m .. 59m59s: ``X 分 Y 秒`` (omit 0s -> ``X 分钟``)
    - 1h .. 23h59m: ``X 小时 Y 分钟`` (omit 0m -> ``X 小时``)
    - >= 24h: ``X 天 Y 小时 Z 分钟`` (omit zero components)
    """
    if seconds is None:
        return "--"
    total = int(round(max(0.0, float(seconds))))
    if total < 60:
        return f"{total} 秒"
    if total < 3600:
        mins, secs = divmod(total, 60)
        return f"{mins} 分钟" if secs == 0 else f"{mins} 分 {secs} 秒"
    total_mins = total // 60
    if total_mins < 1440:
        hrs, mins = divmod(total_mins, 60)
        return f"{hrs} 小时" if mins == 0 else f"{hrs} 小时 {mins} 分钟"
    days, rem_mins = divmod(total_mins, 1440)
    hrs, mins = divmod(rem_mins, 60)
    parts = [f"{days} 天"]
    if hrs > 0:
        parts.append(f"{hrs} 小时")
    if mins > 0:
        parts.append(f"{mins} 分钟")
    return " ".join(parts)

CAUSE_TUNNEL = "疑似弱网/隧道切段盲区"
CAUSE_OFFLINE = "疑似采集暂停/离线漏录"
CAUSE_ODO_BIAS = "单程首尾表显口径偏差"
CAUSE_IMPORT = "历史导入期缺口"
CAUSE_TAIL = "最新行程之后存在未记录里程"


def make_issue_key(
    issue_type: str,
    drive_id: int,
    prev_drive_id: int | None = None,
) -> str:
    if issue_type == "tail":
        return f"tail:{int(drive_id)}"
    return f"drive:{int(drive_id)}:prev:{int(prev_drive_id or 0)}"


def compute_flags(
    prev_end_km: float | None,
    start_km: float | None,
    end_km: float | None,
    distance_km: float | None,
    threshold_km: float = AUDIT_THRESHOLD_KM,
) -> dict[str, Any]:
    """Pure helper shared by the analytics API and the collector's live self-check."""
    gap_before: float | None = None
    odo_diff: float | None = None
    odo_delta: float | None = None
    if prev_end_km is not None and start_km is not None:
        gap_before = round(float(start_km) - float(prev_end_km), 3)
    if start_km is not None and end_km is not None:
        odo_delta = round(float(end_km) - float(start_km), 3)
        if distance_km is not None:
            odo_diff = round(odo_delta - float(distance_km), 3)
    has_gap = gap_before is not None and gap_before >= threshold_km
    has_diff = odo_diff is not None and abs(odo_diff) >= threshold_km
    return {
        "gap_before_km": gap_before,
        "odo_diff_km": odo_diff,
        "odo_delta_km": odo_delta,
        "has_gap_before": bool(has_gap),
        "has_odo_diff": bool(has_diff),
        "flagged": bool(has_gap or has_diff),
    }


def _parse_dt(v: str | None) -> datetime | None:
    if not v:
        return None
    s = str(v).replace("T", " ").rstrip("Z")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:26] if "." in s else s[:19], fmt)
        except ValueError:
            continue
    return None


def _parse_sec(a: str | None, b: str | None) -> float | None:
    da, db = _parse_dt(a), _parse_dt(b)
    if da is None or db is None:
        return None
    return (db - da).total_seconds()


def classify_cause(
    *,
    has_gap_before: bool,
    has_odo_diff: bool,
    gap_seconds: float | None,
    is_historical: bool,
) -> list[str]:
    """Read-only plain-language attribution (never mutates source rows)."""
    causes: list[str] = []
    if has_gap_before:
        if is_historical:
            causes.append(CAUSE_IMPORT)
        elif gap_seconds is not None and 0 <= gap_seconds < TUNNEL_GAP_MAX_SEC:
            causes.append(CAUSE_TUNNEL)
        else:
            causes.append(CAUSE_OFFLINE)
    if has_odo_diff:
        causes.append(CAUSE_ODO_BIAS)
    return causes


def _native_since(conn: sqlite3.Connection) -> str | None:
    """Earliest timestamp produced by the native collector (V2 raw archive), if any."""
    try:
        row = conn.execute("SELECT MIN(date) FROM telemetry_raw_archives").fetchone()
        if row is not None and row[0]:
            return str(row[0])
    except sqlite3.OperationalError:
        pass
    return None


def get_dismissed_map(conn: sqlite3.Connection, car_id: int = 1) -> dict[str, dict[str, Any]]:
    """Return ``{issue_key: row_dict}`` for ``car_id`` (safe if table does not exist yet)."""
    try:
        rows = conn.execute(
            """
            SELECT issue_key, issue_type, drive_id, prev_drive_id, note, created_at
            FROM drive_audit_dismissals
            WHERE car_id = ?
            """,
            (int(car_id),),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        str(r["issue_key"]): {
            "issue_key": str(r["issue_key"]),
            "issue_type": str(r["issue_type"]),
            "drive_id": int(r["drive_id"]) if r["drive_id"] is not None else None,
            "prev_drive_id": int(r["prev_drive_id"]) if r["prev_drive_id"] is not None else None,
            "note": r["note"],
            "created_at": r["created_at"],
        }
        for r in rows
    }


def dismiss_issue(
    conn: sqlite3.Connection,
    car_id: int,
    *,
    issue_key: str,
    issue_type: str,
    drive_id: int | None = None,
    prev_drive_id: int | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Persist an audit dismissal (idempotent upsert)."""
    key = str(issue_key or "").strip()
    itype = str(issue_type or "").strip() or "gap_before"
    if not key:
        raise ValueError("issue_key 不能为空")
    clean_note = str(note).strip()[:200] if note is not None and str(note).strip() else None
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with DB_THREAD_LOCK:
        conn.execute(
            """
            INSERT INTO drive_audit_dismissals (
                car_id, issue_key, issue_type, drive_id, prev_drive_id, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(car_id, issue_key) DO UPDATE SET
                issue_type = excluded.issue_type,
                drive_id = excluded.drive_id,
                prev_drive_id = excluded.prev_drive_id,
                note = excluded.note,
                created_at = excluded.created_at
            """,
            (int(car_id), key, itype, drive_id, prev_drive_id, clean_note, now),
        )
        conn.commit()
    return {
        "car_id": int(car_id),
        "issue_key": key,
        "issue_type": itype,
        "drive_id": drive_id,
        "prev_drive_id": prev_drive_id,
        "note": clean_note,
        "created_at": now,
    }


def restore_issue(conn: sqlite3.Connection, car_id: int, issue_key: str) -> bool:
    """Remove an audit dismissal so the anomaly becomes active again."""
    key = str(issue_key or "").strip()
    if not key:
        raise ValueError("issue_key 不能为空")
    with DB_THREAD_LOCK:
        cur = conn.execute(
            "DELETE FROM drive_audit_dismissals WHERE car_id = ? AND issue_key = ?",
            (int(car_id), key),
        )
        conn.commit()
        return cur.rowcount > 0


def _has_charge_between(
    conn: sqlite3.Connection,
    car_id: int,
    prev_end_date: str | None,
    next_start_date: str | None,
    prev_start_date: str | None = None,
    next_end_date: str | None = None,
) -> bool:
    """Check if any charging process overlaps or lies between the two drives."""
    lo = prev_start_date or prev_end_date
    hi = next_end_date or next_start_date
    if not lo or not hi:
        return False
    row = conn.execute(
        """
        SELECT 1 FROM charging_processes
        WHERE car_id = ?
          AND start_date IS NOT NULL
          AND start_date <= ?
          AND COALESCE(end_date, '9999-12-31 23:59:59') >= ?
        LIMIT 1
        """,
        (int(car_id), hi, prev_end_date or lo),
    ).fetchone()
    return row is not None


def scan_drives(
    conn: sqlite3.Connection,
    car_id: int = 1,
    since_utc: str | None = None,
    only_flagged: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Window-function (LAG) scan over ``drives`` only; newest first.

    The window is narrowed to the requested range plus the single drive right before it (needed
    for its ``prev_end_km``), so a 30-day window never walks the whole history.
    Returns ``(items, total_drive_count_in_range)``.
    """
    sql = """
        WITH d AS (
            SELECT id, start_date, end_date, start_km, end_km, distance, duration_min,
                   LAG(id)         OVER w AS prev_id,
                   LAG(start_date) OVER w AS prev_start_date,
                   LAG(end_date)   OVER w AS prev_end_date,
                   LAG(start_km)   OVER w AS prev_start_km,
                   LAG(end_km)     OVER w AS prev_end_km,
                   LAG(distance)   OVER w AS prev_distance
            FROM drives
            WHERE car_id = :car AND end_date IS NOT NULL
              AND (:since IS NULL OR start_date >= COALESCE(
                    (SELECT MAX(start_date) FROM drives
                      WHERE car_id = :car AND end_date IS NOT NULL AND start_date < :since),
                    :since))
            WINDOW w AS (ORDER BY start_date, id)
        )
        SELECT * FROM d
        WHERE (:since IS NULL OR start_date >= :since)
        ORDER BY start_date DESC, id DESC
    """
    rows = conn.execute(sql, {"car": car_id, "since": since_utc}).fetchall()
    native = _native_since(conn)
    out: list[dict[str, Any]] = []
    for r in rows:
        f = compute_flags(r["prev_end_km"], r["start_km"], r["end_km"], r["distance"])
        if only_flagged and not f["flagged"]:
            continue
        gap_sec = _parse_sec(r["prev_end_date"], r["start_date"]) if f["flagged"] else None
        is_hist = bool(native is not None and r["prev_end_date"] and str(r["prev_end_date"]) < native)
        if f["has_gap_before"] and f["has_odo_diff"]:
            itype = "both"
        elif f["has_gap_before"]:
            itype = "gap_before"
        elif f["has_odo_diff"]:
            itype = "odo_diff"
        else:
            itype = "ok"
        prev_id = int(r["prev_id"]) if r["prev_id"] is not None else None
        drive_id = int(r["id"])
        rec_km = round(float(r["distance"]), 3) if r["distance"] is not None else None
        prev_rec_km = round(float(r["prev_distance"]), 3) if r["prev_distance"] is not None else None
        est_merged: float | None = None
        if r["prev_start_km"] is not None and r["end_km"] is not None and float(r["end_km"]) >= float(r["prev_start_km"]):
            est_merged = round(float(r["end_km"]) - float(r["prev_start_km"]), 3)
        elif prev_rec_km is not None and rec_km is not None:
            est_merged = round(prev_rec_km + rec_km + max(0.0, float(f["gap_before_km"] or 0.0)), 3)

        item = {
            "drive_id": drive_id,
            "prev_drive_id": prev_id,
            "issue_key": make_issue_key(itype, drive_id, prev_id),
            "issue_type": itype,
            "start_date": r["start_date"],
            "end_date": r["end_date"],
            "prev_start_date": r["prev_start_date"],
            "prev_end_date": r["prev_end_date"],
            "start_km": r["start_km"],
            "end_km": r["end_km"],
            "prev_start_km": r["prev_start_km"],
            "prev_end_km": r["prev_end_km"],
            "recorded_km": rec_km,
            "prev_recorded_km": prev_rec_km,
            "estimated_merged_km": est_merged,
            "gap_seconds": gap_sec,
            "is_historical": is_hist,
            **f,
        }
        item["causes"] = (
            classify_cause(
                has_gap_before=f["has_gap_before"],
                has_odo_diff=f["has_odo_diff"],
                gap_seconds=gap_sec,
                is_historical=is_hist,
            )
            if f["flagged"]
            else []
        )
        out.append(item)
    return out, len(rows)


def audit_rows(
    conn: sqlite3.Connection,
    car_id: int = 1,
    since_utc: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    return scan_drives(conn, car_id, since_utc)[0]


def latest_drive_tail(conn: sqlite3.Connection, car_id: int = 1) -> dict[str, Any] | None:
    """Tail difference: latest dashboard odometer - last completed drive's end_km."""
    open_row = conn.execute(
        "SELECT 1 FROM drives WHERE car_id = ? AND end_date IS NULL LIMIT 1", (car_id,)
    ).fetchone()
    if open_row is not None:
        return None
    last = conn.execute(
        "SELECT id, end_km, end_date FROM drives WHERE car_id = ? AND end_date IS NOT NULL "
        "AND end_km IS NOT NULL ORDER BY start_date DESC, id DESC LIMIT 1",
        (car_id,),
    ).fetchone()
    pos = conn.execute(
        "SELECT odometer, date FROM positions WHERE car_id = ? AND odometer > 0 "
        "ORDER BY date DESC LIMIT 1",
        (car_id,),
    ).fetchone()
    if last is None or pos is None or pos["odometer"] is None:
        return None
    tail = round(float(pos["odometer"]) - float(last["end_km"]), 3)
    last_id = int(last["id"])
    return {
        "last_drive_id": last_id,
        "issue_key": make_issue_key("tail", last_id),
        "issue_type": "tail",
        "last_end_km": last["end_km"],
        "last_end_date": last["end_date"],
        "latest_odometer_km": pos["odometer"],
        "latest_odometer_date": pos["date"],
        "tail_unrecorded_km": tail,
        "flagged": tail >= AUDIT_THRESHOLD_KM,
        "cause": CAUSE_TAIL if tail >= AUDIT_THRESHOLD_KM else None,
    }


def finish_check(
    conn: sqlite3.Connection,
    car_id: int,
    drive_id: int,
    start_km: float | None,
    end_km: float | None,
    distance_km: float | None,
) -> dict[str, Any]:
    """Point lookup used by ``_finish_drive``; touches at most one ``drives`` row."""
    prev = conn.execute(
        "SELECT end_km FROM drives WHERE car_id = ? AND id < ? AND end_date IS NOT NULL "
        "AND end_km IS NOT NULL ORDER BY id DESC LIMIT 1",
        (car_id, drive_id),
    ).fetchone()
    prev_end = float(prev[0]) if prev is not None and prev[0] is not None else None
    f = compute_flags(prev_end, start_km, end_km, distance_km)
    f["prev_end_km"] = prev_end
    f["alert"] = bool(
        (f["gap_before_km"] is not None and f["gap_before_km"] >= AUDIT_ALERT_KM)
        or (f["odo_diff_km"] is not None and abs(f["odo_diff_km"]) >= AUDIT_ALERT_KM)
    )
    return f


def build_audit(
    conn: sqlite3.Connection,
    car_id: int = 1,
    days: int = 30,
    timezone: str = "Asia/Shanghai",
    since_utc: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    from backend.analytics import _to_local_iso

    flagged, total_drives = scan_drives(conn, car_id, since_utc, only_flagged=True)
    dismissed_map = get_dismissed_map(conn, car_id)

    active_issues: list[dict[str, Any]] = []
    dismissed_issues: list[dict[str, Any]] = []

    for i in flagged:
        i["start_date_local"] = _to_local_iso(i["start_date"], timezone)
        i["end_date_local"] = _to_local_iso(i["end_date"], timezone)
        i["prev_start_date_local"] = _to_local_iso(i["prev_start_date"], timezone)
        i["prev_end_date_local"] = _to_local_iso(i["prev_end_date"], timezone)

        # Merge eligibility check (strictly adjacent short-gap non-historical or short-gap without charge)
        can_merge = False
        merge_block: str | None = None
        if i["has_gap_before"] and i["prev_drive_id"] is not None:
            gsec = i.get("gap_seconds")
            if gsec is None or gsec < -5:
                merge_block = "两段行程时间顺序异常"
            elif gsec > MERGE_MAX_GAP_SEC:
                merge_block = f"两段间隔超过 {MERGE_MAX_GAP_SEC // 60} 分钟安全阈值"
            elif _has_charge_between(
                conn,
                car_id,
                i["prev_end_date"],
                i["start_date"],
                i["prev_start_date"],
                i["end_date"],
            ):
                merge_block = "两段行程之间存在充电记录"
            else:
                can_merge = True
        i["can_merge"] = can_merge
        i["merge_block_reason"] = merge_block

        dm = dismissed_map.get(i["issue_key"])
        i["dismissed"] = dm is not None
        i["dismissed_at"] = dm["created_at"] if dm else None
        i["dismissed_note"] = dm["note"] if dm else None

        if dm is not None:
            dismissed_issues.append(i)
        else:
            active_issues.append(i)

    tail = latest_drive_tail(conn, car_id)
    tail_dismissed = False
    if tail is not None:
        tdm = dismissed_map.get(tail["issue_key"])
        tail["dismissed"] = tdm is not None
        tail["dismissed_at"] = tdm["created_at"] if tdm else None
        tail["dismissed_note"] = tdm["note"] if tdm else None
        tail_dismissed = bool(tail["flagged"] and tdm is not None)

    tail_active_flagged = bool(tail and tail["flagged"] and not tail_dismissed)
    tail_km = tail["tail_unrecorded_km"] if tail_active_flagged else 0.0

    gap_total = round(sum(i["gap_before_km"] for i in active_issues if i["has_gap_before"]), 2)
    diff_total = round(sum(abs(i["odo_diff_km"]) for i in active_issues if i["has_odo_diff"]), 2)
    missing = round(gap_total + diff_total + max(0.0, tail_km), 2)
    dismissed_count = len(dismissed_issues) + (1 if tail_dismissed else 0)
    lim = max(1, min(int(limit), 500))

    return {
        "days": days,
        "threshold_km": AUDIT_THRESHOLD_KM,
        "merge_max_gap_sec": MERGE_MAX_GAP_SEC,
        "summary": {
            "drive_count": total_drives,
            "anomaly_count": len(active_issues) + (1 if tail_active_flagged else 0),
            "dismissed_count": dismissed_count,
            "gap_before_count": sum(1 for i in active_issues if i["has_gap_before"]),
            "odo_diff_count": sum(1 for i in active_issues if i["has_odo_diff"]),
            "gap_before_total_km": gap_total,
            "odo_diff_total_km": diff_total,
            "tail_unrecorded_km": round(max(0.0, tail_km), 3),
            "tail_dismissed": tail_dismissed,
            "total_missing_km": missing,
            "status": "ok" if (not active_issues and not tail_active_flagged) else "warn",
        },
        "tail": tail,
        "active_issues": active_issues[:lim],
        "dismissed_issues": dismissed_issues[:lim],
        "items": active_issues[:lim],
    }


def merge_drives(
    conn: sqlite3.Connection,
    car_id: int,
    prev_drive_id: int,
    next_drive_id: int,
) -> dict[str, Any]:
    """Atomically merge two strictly adjacent completed drives after enforcing all safety locks.

    Safety locks (raise ``ValueError`` with Chinese reason when violated):
    1. Both drives exist, belong to ``car_id``, and are distinct.
    2. Both drives have ended (``end_date IS NOT NULL``).
    3. Chronologically strictly adjacent (no other drive between them).
    4. Gap duration within ``[-5, MERGE_MAX_GAP_SEC]`` (<= 10 minutes).
    5. No ``charging_processes`` record between or overlapping the two drives.

    ``positions`` updates always use indexed lookup (``id BETWEEN ...`` + ``idx_positions_drive_date``)
    and never perform a full-table scan.
    """
    pid = int(prev_drive_id)
    nid = int(next_drive_id)
    cid = int(car_id)
    if pid == nid:
        raise ValueError("不能合并同一段行程")

    with DB_THREAD_LOCK:
        prev_row = conn.execute(
            "SELECT * FROM drives WHERE id = ? AND car_id = ?", (pid, cid)
        ).fetchone()
        next_row = conn.execute(
            "SELECT * FROM drives WHERE id = ? AND car_id = ?", (nid, cid)
        ).fetchone()
        if prev_row is None or next_row is None:
            raise ValueError("行程不存在或不属于当前车辆，无法合并")

        if not prev_row["end_date"] or not next_row["end_date"]:
            raise ValueError("存在尚未结束的进行中行程，禁止合并")

        p_start = str(prev_row["start_date"] or "")
        p_end = str(prev_row["end_date"] or "")
        n_start = str(next_row["start_date"] or "")
        n_end = str(next_row["end_date"] or "")
        if (p_start, pid) >= (n_start, nid):
            raise ValueError("行程时间顺序错误：前段行程必须早于后段行程")

        # Strict adjacency check: no other drive between prev and next
        between = conn.execute(
            """
            SELECT id FROM drives
            WHERE car_id = ?
              AND id NOT IN (?, ?)
              AND (start_date > ? OR (start_date = ? AND id > ?))
              AND (start_date < ? OR (start_date = ? AND id < ?))
            LIMIT 1
            """,
            (cid, pid, nid, p_start, p_start, pid, n_start, n_start, nid),
        ).fetchone()
        if between is not None:
            raise ValueError("两段行程并非严格相邻（中间存在其他行程），禁止合并")

        gap_sec = _parse_sec(p_end, n_start)
        if gap_sec is None:
            raise ValueError("无法解析行程时间戳，禁止合并")
        if gap_sec < -5:
            raise ValueError("两段行程时间存在异常重叠，禁止合并")
        if gap_sec > MERGE_MAX_GAP_SEC:
            raise ValueError(
                f"两段行程间隔 {format_duration_human(gap_sec)}，超过 {MERGE_MAX_GAP_SEC // 60} 分钟安全阈值，禁止合并"
            )

        if _has_charge_between(conn, cid, p_end, n_start, p_start, n_end):
            raise ValueError("两段行程之间存在充电记录，禁止合并")

        # Compute merged fields
        prev_dist = float(prev_row["distance"] or 0.0)
        next_dist = float(next_row["distance"] or 0.0)
        p_skm = prev_row["start_km"]
        n_ekm = next_row["end_km"]
        if p_skm is not None and n_ekm is not None and float(n_ekm) >= float(p_skm):
            merged_dist = round(float(n_ekm) - float(p_skm), 3)
        else:
            merged_dist = round(prev_dist + next_dist, 3)

        recovered_gap = round(max(0.0, merged_dist - (prev_dist + next_dist)), 3)

        total_sec = _parse_sec(p_start, n_end)
        if total_sec is not None and total_sec >= 0:
            merged_dur = max(1, int(round(total_sec / 60.0)))
        else:
            merged_dur = max(1, int(prev_row["duration_min"] or 0) + int(next_row["duration_min"] or 0))

        def _max_opt(a: Any, b: Any) -> Any:
            vals = [v for v in (a, b) if v is not None]
            return max(vals) if vals else None

        def _min_opt(a: Any, b: Any) -> Any:
            vals = [v for v in (a, b) if v is not None]
            return min(vals) if vals else None

        def _wavg_opt(a: Any, wa: float, b: Any, wb: float) -> float | None:
            if a is not None and b is not None:
                tot = wa + wb
                return round((float(a) * wa + float(b) * wb) / tot, 2) if tot > 0 else round((float(a) + float(b)) / 2.0, 2)
            if a is not None:
                return float(a)
            if b is not None:
                return float(b)
            return None

        w1 = max(1.0, float(prev_row["duration_min"] or 1))
        w2 = max(1.0, float(next_row["duration_min"] or 1))
        merged_speed_max = _max_opt(prev_row["speed_max"], next_row["speed_max"])
        merged_power_max = _max_opt(prev_row["power_max"], next_row["power_max"])
        merged_power_min = _min_opt(prev_row["power_min"], next_row["power_min"])
        merged_out_temp = _wavg_opt(prev_row["outside_temp_avg"], w1, next_row["outside_temp_avg"], w2)
        merged_in_temp = _wavg_opt(prev_row["inside_temp_avg"], w1, next_row["inside_temp_avg"], w2)

        new_start_pos_id = prev_row["start_position_id"] or next_row["start_position_id"]
        new_end_pos_id = next_row["end_position_id"] or prev_row["end_position_id"]
        new_end_addr_id = next_row["end_address_id"] if next_row["end_address_id"] is not None else prev_row["end_address_id"]
        new_end_gf_id = next_row["end_geofence_id"] if next_row["end_geofence_id"] is not None else prev_row["end_geofence_id"]
        new_end_ideal = next_row["end_ideal_range_km"] if next_row["end_ideal_range_km"] is not None else prev_row["end_ideal_range_km"]
        new_end_rated = next_row["end_rated_range_km"] if next_row["end_rated_range_km"] is not None else prev_row["end_rated_range_km"]
        new_end_km = n_ekm if n_ekm is not None else prev_row["end_km"]

        # Atomic single transaction: indexed positions update + drives update/delete + dismissals cleanup
        updated_pos = 0
        try:
            n_spid = next_row["start_position_id"]
            n_epid = next_row["end_position_id"]
            if n_spid is not None and n_epid is not None and int(n_spid) <= int(n_epid):
                c1 = conn.execute(
                    "UPDATE positions SET drive_id = ? WHERE id BETWEEN ? AND ? AND drive_id = ?",
                    (pid, int(n_spid), int(n_epid), nid),
                )
                updated_pos += max(0, c1.rowcount)
            # Also catch any residual points for next_drive_id via idx_positions_drive_date
            c2 = conn.execute(
                "UPDATE positions SET drive_id = ? WHERE drive_id = ?",
                (pid, nid),
            )
            updated_pos += max(0, c2.rowcount)

            conn.execute(
                """
                UPDATE drives SET
                    end_date = ?,
                    outside_temp_avg = ?,
                    inside_temp_avg = ?,
                    speed_max = ?,
                    power_max = ?,
                    power_min = ?,
                    end_ideal_range_km = ?,
                    end_rated_range_km = ?,
                    end_km = ?,
                    distance = ?,
                    duration_min = ?,
                    start_position_id = ?,
                    end_position_id = ?,
                    end_address_id = ?,
                    end_geofence_id = ?
                WHERE id = ? AND car_id = ?
                """,
                (
                    n_end,
                    merged_out_temp,
                    merged_in_temp,
                    merged_speed_max,
                    merged_power_max,
                    merged_power_min,
                    new_end_ideal,
                    new_end_rated,
                    new_end_km,
                    merged_dist,
                    merged_dur,
                    new_start_pos_id,
                    new_end_pos_id,
                    new_end_addr_id,
                    new_end_gf_id,
                    pid,
                    cid,
                ),
            )
            conn.execute("DELETE FROM drives WHERE id = ? AND car_id = ?", (nid, cid))
            try:
                conn.execute(
                    """
                    DELETE FROM drive_audit_dismissals
                    WHERE car_id = ? AND (drive_id = ? OR prev_drive_id = ?)
                    """,
                    (cid, nid, nid),
                )
            except sqlite3.OperationalError:
                pass
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    # Refresh precomputed energy stats and invalidate analytics caches
    try:
        from backend.energy_precompute import delete_drive_energy_stats, upsert_drive_energy_stats

        delete_drive_energy_stats(conn, nid)
        upsert_drive_energy_stats(conn, cid, [pid])
    except Exception:
        pass
    try:
        from backend.analytics import _clear_analytics_caches

        _clear_analytics_caches()
    except Exception:
        pass

    return {
        "merged_drive_id": pid,
        "removed_drive_id": nid,
        "prev_distance_km": round(prev_dist, 3),
        "next_distance_km": round(next_dist, 3),
        "merged_distance_km": merged_dist,
        "recovered_gap_km": recovered_gap,
        "gap_seconds": round(gap_sec, 1),
        "updated_positions_count": updated_pos,
    }
