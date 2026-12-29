from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from backend.database import online_backup

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

logger = logging.getLogger("tesla_pulse.backup")

BEIJING_TZ = ZoneInfo("Asia/Shanghai") if ZoneInfo is not None else timezone(timedelta(hours=8))

DEFAULT_BACKUP_CONFIG: dict[str, Any] = {
    "enabled": True,
    "frequency": "daily",
    "weekday": 6,  # 0=Mon ... 6=Sun (effective only when frequency == "weekly")
    "time": "01:30",  # Asia/Shanghai (before 02:00 NAS cold sync & 04:00 Hyper Backup)
    "keep_count": 2,  # retain latest N auto snapshots; manual snapshots never pruned
    "last_run_at": None,
    "last_run_date": None,
    "last_status": None,
    "last_file": None,
    "last_size_mb": None,
    "last_error": None,
    "last_pruned": [],
    "next_run_at": None,
}

WEEKDAY_LABELS: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
ALLOWED_FREQUENCIES: frozenset[str] = frozenset({"daily", "weekly"})
TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

# Auto snapshots created by scheduler: strictly matched for rotation pruning
AUTO_SNAPSHOT_RE = re.compile(r"^auto_tesla_pulse_\d{8}_\d{6}(?:_\d+)?\.db$")

# Strict allowlist for DELETE /api/backup/files/{filename} (no slashes, no leading dot, no traversal)
SAFE_BACKUP_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.db$")

DISK_SAFETY_MULTIPLIER = 1.5
DISK_SAFETY_BUFFER_BYTES = 500 * 1024 * 1024  # 500 MB
TRIGGER_WINDOW_MINUTES = 60  # Catch-up grace window after scheduled HH:MM (prevents mid-day surprise runs)
SCHEDULER_POLL_SECONDS = 60.0
AUTO_BACKUP_PAGES = 500
AUTO_BACKUP_SLEEP_SEC = 0.01  # brief yield between 500-page batches to keep collector unblocked

# Process-wide mutex shared by manual & scheduled backups
BACKUP_LOCK = threading.Lock()


def _to_bjt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING_TZ)


def _format_bjt(dt: datetime) -> str:
    return _to_bjt(dt).strftime("%Y-%m-%d %H:%M:%S")


def _parse_hhmm(time_str: str) -> tuple[int, int]:
    raw = str(time_str or "").strip()
    if not TIME_RE.match(raw):
        raise ValueError("执行时间格式无效，请使用 24 小时制 HH:MM（例如 01:30）")
    hh, mm = raw.split(":")
    return int(hh), int(mm)


def validate_backup_config_patch(patch: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    if "enabled" in patch and patch["enabled"] is not None:
        out["enabled"] = bool(patch["enabled"])
    if "frequency" in patch and patch["frequency"] is not None:
        freq = str(patch["frequency"]).strip().lower()
        if freq not in ALLOWED_FREQUENCIES:
            raise ValueError("备份频率仅支持 daily（每天）或 weekly（每周）")
        out["frequency"] = freq
    if "weekday" in patch and patch["weekday"] is not None:
        try:
            wd = int(patch["weekday"])
        except (TypeError, ValueError):
            raise ValueError("执行日必须为 0–6 的整数（0=周一，6=周日）")
        if wd < 0 or wd > 6:
            raise ValueError("执行日必须为 0–6 的整数（0=周一，6=周日）")
        out["weekday"] = wd
    if "time" in patch and patch["time"] is not None:
        hh, mm = _parse_hhmm(str(patch["time"]))
        out["time"] = f"{hh:02d}:{mm:02d}"
    if "keep_count" in patch and patch["keep_count"] is not None:
        try:
            kc = int(patch["keep_count"])
        except (TypeError, ValueError):
            raise ValueError("保留份数必须为 1–7 的整数")
        if kc < 1 or kc > 7:
            raise ValueError("保留份数必须为 1–7 的整数")
        out["keep_count"] = kc
    return out


def compute_next_run_at(cfg: dict[str, Any], now_utc: datetime | None = None) -> str | None:
    if not bool(cfg.get("enabled", True)):
        return None
    now_bj = _to_bjt(now_utc or datetime.now(timezone.utc))
    hh, mm = _parse_hhmm(str(cfg.get("time") or "01:30"))
    freq = str(cfg.get("frequency") or "daily").lower()
    weekday = int(cfg.get("weekday", 6))
    today_str = now_bj.strftime("%Y-%m-%d")
    already_ran_today = cfg.get("last_run_date") == today_str

    for offset in range(0, 8):
        cand_date = (now_bj + timedelta(days=offset)).date()
        if freq == "weekly" and cand_date.weekday() != weekday:
            continue
        cand_dt = datetime(cand_date.year, cand_date.month, cand_date.day, hh, mm, 0, tzinfo=BEIJING_TZ)
        if offset == 0:
            if already_ran_today:
                continue
            if cand_dt <= now_bj:
                continue
        return cand_dt.strftime("%Y-%m-%d %H:%M")
    return None


def verify_sqlite_quick_check(db_file: Path) -> str:
    """Run PRAGMA quick_check; on a candidate snapshot file (strictly must equal 'ok')."""
    uri = f"file:{quote(str(db_file.resolve()), safe='/')}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    try:
        rows = conn.execute("PRAGMA quick_check;").fetchall()
    finally:
        conn.close()
    if len(rows) == 1 and str(rows[0][0]).strip().lower() == "ok":
        return "ok"
    detail = "; ".join(str(r[0]) for r in rows[:5]) if rows else "empty result"
    raise RuntimeError(f"PRAGMA quick_check 未通过: {detail}")


def is_safe_backup_filename(filename: str) -> bool:
    if not isinstance(filename, str):
        return False
    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        return False
    return bool(SAFE_BACKUP_FILENAME_RE.match(filename))


class BackupBusyError(RuntimeError):
    """Raised when a backup is already running under BACKUP_LOCK."""


class InsufficientDiskSpaceError(RuntimeError):
    """Raised when free disk space is below the safety threshold."""


class BackupManager:
    """Manages scheduled/manual SQLite Online Backups, quick_check, pruning & snapshot listing."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        notifier: Any | None = None,
        now_fn: Callable[[], datetime] | None = None,
        disk_usage_fn: Callable[[Path], Any] | None = None,
        backup_sleep_sec: float = AUTO_BACKUP_SLEEP_SEC,
        backup_pages: int = AUTO_BACKUP_PAGES,
        lock: threading.Lock | None = None,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.data_dir = self.db_path.parent
        self.backup_dir = self.data_dir / "backups"
        self.config_path = self.data_dir / "backup_config.json"
        self._notifier = notifier
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._backup_sleep_sec = max(0.0, float(backup_sleep_sec))
        self._backup_pages = max(1, int(backup_pages))
        self._lock = lock if lock is not None else BACKUP_LOCK
        self._cfg_lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

        self._ensure_default_config_file()

    def set_notifier(self, notifier: Any | None) -> None:
        self._notifier = notifier

    def _ensure_default_config_file(self) -> None:
        with self._cfg_lock:
            if not self.config_path.exists():
                cfg = dict(DEFAULT_BACKUP_CONFIG)
                cfg["next_run_at"] = compute_next_run_at(cfg, self._now_fn())
                self._write_config_locked(cfg)
            else:
                try:
                    os.chmod(self.config_path, 0o600)
                except OSError:
                    pass

    def _read_config_locked(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_BACKUP_CONFIG)
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in DEFAULT_BACKUP_CONFIG:
                        if k in raw:
                            cfg[k] = raw[k]
            except Exception as exc:
                logger.warning("Failed to read backup_config.json, using defaults: %s", exc)
        # Sanitize corrupted values safely
        if cfg.get("frequency") not in ALLOWED_FREQUENCIES:
            cfg["frequency"] = "daily"
        try:
            wd = int(cfg.get("weekday", 6))
            cfg["weekday"] = wd if 0 <= wd <= 6 else 6
        except (TypeError, ValueError):
            cfg["weekday"] = 6
        if not TIME_RE.match(str(cfg.get("time") or "")):
            cfg["time"] = "01:30"
        try:
            kc = int(cfg.get("keep_count", 2))
            cfg["keep_count"] = max(1, min(7, kc))
        except (TypeError, ValueError):
            cfg["keep_count"] = 2
        cfg["enabled"] = bool(cfg.get("enabled", True))
        if not isinstance(cfg.get("last_pruned"), list):
            cfg["last_pruned"] = []
        cfg["next_run_at"] = compute_next_run_at(cfg, self._now_fn())
        return cfg

    def _write_config_locked(self, cfg: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.data_dir / f".tmp_backup_config_{os.getpid()}.json"
        payload = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.config_path)
        try:
            os.chmod(self.config_path, 0o600)
        except OSError:
            pass

    def get_config(self) -> dict[str, Any]:
        with self._cfg_lock:
            return self._read_config_locked()

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._cfg_lock:
            cur = self._read_config_locked()
            updated = validate_backup_config_patch(patch, cur)
            # If schedule time/frequency/weekday changed to a future slot today, allow it to run today
            schedule_changed = (
                updated["time"] != cur["time"]
                or updated["frequency"] != cur["frequency"]
                or updated["weekday"] != cur["weekday"]
            )
            if schedule_changed:
                now_bj = _to_bjt(self._now_fn())
                hh, mm = _parse_hhmm(updated["time"])
                cand = datetime(now_bj.year, now_bj.month, now_bj.day, hh, mm, 0, tzinfo=BEIJING_TZ)
                if cand > now_bj:
                    updated["last_run_date"] = None
            updated["next_run_at"] = compute_next_run_at(updated, self._now_fn())
            self._write_config_locked(updated)
            return updated

    def _compute_disk_status(self) -> dict[str, Any]:
        target_dir = self.backup_dir if self.backup_dir.exists() else self.data_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        required_bytes = int(db_bytes * DISK_SAFETY_MULTIPLIER + DISK_SAFETY_BUFFER_BYTES)
        usage = self._disk_usage_fn(target_dir)
        free_bytes = int(getattr(usage, "free", 0))
        return {
            "db_size_bytes": db_bytes,
            "required_bytes": required_bytes,
            "required_gb": round(required_bytes / (1024.0 ** 3), 2),
            "disk_free_bytes": free_bytes,
            "disk_free_gb": round(free_bytes / (1024.0 ** 3), 2),
            "space_ok": free_bytes >= required_bytes,
        }

    def list_snapshots(self) -> list[dict[str, Any]]:
        if not self.backup_dir.exists() or not self.backup_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for entry in self.backup_dir.iterdir():
            name = entry.name
            if name.startswith(".") or not name.endswith(".db"):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            kind = "auto" if AUTO_SNAPSHOT_RE.match(name) else "manual"
            mtime_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            items.append(
                {
                    "filename": name,
                    "kind": kind,
                    "size_bytes": int(st.st_size),
                    "size_mb": round(st.st_size / (1024.0 * 1024.0), 2),
                    "mtime": mtime_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "created_at": _format_bjt(mtime_dt),
                    "_sort_mtime": float(st.st_mtime),
                }
            )
        items.sort(key=lambda x: (x["_sort_mtime"], x["filename"]), reverse=True)
        for it in items:
            it.pop("_sort_mtime", None)
        return items

    def get_status_payload(self) -> dict[str, Any]:
        cfg = self.get_config()
        disk = self._compute_disk_status()
        return {
            "config": cfg,
            "snapshots": self.list_snapshots(),
            "backup_dir": "data/backups",
            "is_running": self._lock.locked(),
            **disk,
        }

    def delete_snapshot(self, filename: str) -> dict[str, Any]:
        if not is_safe_backup_filename(filename):
            raise ValueError("非法快照文件名，仅允许删除 data/backups/ 下的 .db 快照")
        base_dir = self.backup_dir.resolve()
        target = (base_dir / filename).resolve()
        if target.parent != base_dir or target.name != filename:
            raise ValueError("拒绝访问：检测到路径穿越风险")
        if not target.exists():
            raise FileNotFoundError(f"快照文件不存在：{filename}")
        raw_entry = base_dir / filename
        if raw_entry.is_symlink() or not raw_entry.is_file():
            raise ValueError("仅允许删除常规快照文件")
        if not self._lock.acquire(blocking=False):
            raise BackupBusyError("当前已有备份任务正在执行，请稍后再试")
        try:
            target.unlink()
        finally:
            self._lock.release()
        return {
            "status": "ok",
            "deleted": filename,
            "snapshots": self.list_snapshots(),
        }

    def _emit_alert(self, title: str, body: str, cooldown_key: str) -> None:
        notifier = self._notifier
        if notifier is None:
            return
        try:
            notifier.dispatch_event(
                rule_key="collector_error",
                title=title,
                body=body,
                url="/?view=settings",
                tag=cooldown_key,
                cooldown_key=cooldown_key,
            )
        except Exception as exc:
            logger.warning("Backup alert push failed (ignored): %s", exc)

    def _prune_old_auto_snapshots(self, keep_count: int) -> list[str]:
        if not self.backup_dir.exists() or not self.backup_dir.is_dir():
            return []
        keep = max(1, int(keep_count))
        candidates: list[tuple[float, str, Path]] = []
        for entry in self.backup_dir.iterdir():
            name = entry.name
            if name.startswith(".") or not AUTO_SNAPSHOT_RE.match(name):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            candidates.append((float(st.st_mtime), name, entry))
        candidates.sort(key=lambda t: (t[0], t[1]), reverse=True)
        pruned: list[str] = []
        for _, name, path in candidates[keep:]:
            try:
                path.unlink()
                pruned.append(name)
            except OSError as exc:
                logger.warning("Failed to prune old auto snapshot %s: %s", name, exc)
        return pruned

    def _next_unique_filename(self, prefix: str, ts: str) -> tuple[Path, Path]:
        base_name = f"{prefix}_{ts}.db"
        dst = self.backup_dir / base_name
        idx = 1
        while dst.exists():
            dst = self.backup_dir / f"{prefix}_{ts}_{idx}.db"
            idx += 1
        tmp = self.backup_dir / f".tmp_{dst.name}"
        return tmp, dst

    def _perform_backup(self, *, is_auto: bool, now_utc: datetime | None = None) -> dict[str, Any]:
        if not self.db_path.exists():
            raise FileNotFoundError(f"Source database not found: {self.db_path}")

        if not self._lock.acquire(blocking=False):
            raise BackupBusyError("当前已有备份任务正在执行，请稍后再试")

        now_dt = now_utc or self._now_fn()
        now_bj = _to_bjt(now_dt)
        today_str = now_bj.strftime("%Y-%m-%d")
        ts = now_bj.strftime("%Y%m%d_%H%M%S")
        tmp_file: Path | None = None

        try:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            disk = self._compute_disk_status()
            if not disk["space_ok"]:
                msg = (
                    f"磁盘剩余空间不足：可用 {disk['disk_free_gb']:.2f} GB，"
                    f"至少需要 {disk['required_gb']:.2f} GB（主库体积×1.5+500MB）"
                )
                if is_auto:
                    self._record_auto_result(
                        status="failed",
                        run_at=_format_bjt(now_dt),
                        run_date=today_str,
                        error=msg,
                    )
                    self._emit_alert("自动热备份已中止：磁盘空间不足", msg, "backup_disk_low")
                raise InsufficientDiskSpaceError(msg)

            prefix = "auto_tesla_pulse" if is_auto else "tesla_pulse"
            tmp_file, dst_file = self._next_unique_filename(prefix, ts)
            if tmp_file.exists():
                tmp_file.unlink(missing_ok=True)

            pages = self._backup_pages if is_auto else 250
            sleep_sec = self._backup_sleep_sec if is_auto else 0.0
            res = online_backup(self.db_path, tmp_file, pages=pages, sleep_sec=sleep_sec)

            # Integrity check strictly before atomic rename
            qc = verify_sqlite_quick_check(tmp_file)
            os.replace(tmp_file, dst_file)
            tmp_file = None  # atomically moved
            try:
                os.chmod(dst_file, 0o644)
            except OSError:
                pass

            size_bytes = dst_file.stat().st_size if dst_file.exists() else 0
            size_mb = round(size_bytes / (1024.0 * 1024.0), 2)
            pruned: list[str] = []
            if is_auto:
                keep_count = int(self.get_config().get("keep_count", 2))
                pruned = self._prune_old_auto_snapshots(keep_count)
                self._record_auto_result(
                    status="ok",
                    run_at=_format_bjt(now_dt),
                    run_date=today_str,
                    filename=dst_file.name,
                    size_mb=size_mb,
                    pruned=pruned,
                )

            logger.info(
                "%s hot backup finished: %s (%.2f MB, quick_check=%s, elapsed=%.2fs, pruned=%d)",
                "Auto" if is_auto else "Manual",
                dst_file.name,
                size_mb,
                qc,
                float(res.get("elapsed_sec", 0.0)),
                len(pruned),
            )
            return {
                "status": "ok",
                "filename": dst_file.name,
                "src": str(self.db_path),
                "dst": str(dst_file),
                "bytes": size_bytes,
                "size_mb": size_mb,
                "quick_check": qc,
                "elapsed_sec": res.get("elapsed_sec", 0.0),
                "pruned": pruned,
            }
        except (InsufficientDiskSpaceError, BackupBusyError):
            raise
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            if is_auto:
                self._record_auto_result(
                    status="failed",
                    run_at=_format_bjt(now_dt),
                    run_date=today_str,
                    error=err_msg,
                )
                self._emit_alert(
                    "自动热备份失败",
                    f"SQLite 自动安全热备异常中止：{err_msg[:180]}",
                    "backup_auto_failed",
                )
            logger.exception("%s hot backup failed: %s", "Auto" if is_auto else "Manual", exc)
            raise
        finally:
            if tmp_file is not None and tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass
            self._lock.release()

    def _record_auto_result(
        self,
        *,
        status: str,
        run_at: str,
        run_date: str,
        filename: str | None = None,
        size_mb: float | None = None,
        error: str | None = None,
        pruned: list[str] | None = None,
    ) -> None:
        with self._cfg_lock:
            cfg = self._read_config_locked()
            cfg["last_run_at"] = run_at
            cfg["last_run_date"] = run_date
            cfg["last_status"] = status
            if status == "ok":
                cfg["last_file"] = filename
                cfg["last_size_mb"] = size_mb
                cfg["last_error"] = None
                cfg["last_pruned"] = list(pruned or [])
            else:
                cfg["last_error"] = error
            cfg["next_run_at"] = compute_next_run_at(cfg, self._now_fn())
            self._write_config_locked(cfg)

    def run_manual_backup(self) -> dict[str, Any]:
        return self._perform_backup(is_auto=False)

    def run_auto_backup(self, now_utc: datetime | None = None) -> dict[str, Any]:
        return self._perform_backup(is_auto=True, now_utc=now_utc)

    def should_run_auto(self, now_utc: datetime | None = None) -> bool:
        cfg = self.get_config()
        if not bool(cfg.get("enabled", True)):
            return False
        now_bj = _to_bjt(now_utc or self._now_fn())
        today_str = now_bj.strftime("%Y-%m-%d")
        if cfg.get("last_run_date") == today_str:
            return False
        freq = str(cfg.get("frequency") or "daily").lower()
        if freq == "weekly" and now_bj.weekday() != int(cfg.get("weekday", 6)):
            return False
        hh, mm = _parse_hhmm(str(cfg.get("time") or "01:30"))
        sched_min = hh * 60 + mm
        cur_min = now_bj.hour * 60 + now_bj.minute
        return sched_min <= cur_min < sched_min + TRIGGER_WINDOW_MINUTES

    async def check_and_run_once(self) -> bool:
        now_dt = self._now_fn()
        if not self.should_run_auto(now_dt):
            return False
        try:
            await asyncio.to_thread(self.run_auto_backup, now_dt)
            return True
        except BackupBusyError:
            logger.info("Scheduled backup deferred: another backup is currently running")
            return False
        except Exception:
            # Already logged and persisted to backup_config.json
            return False

    async def _scheduler_loop(self) -> None:
        stop_evt = self._stop_event
        if stop_evt is None:
            return
        logger.info("Auto backup scheduler started (poll=%.0fs, tz=Asia/Shanghai)", SCHEDULER_POLL_SECONDS)
        while not stop_evt.is_set():
            try:
                await self.check_and_run_once()
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.warning("Auto backup scheduler tick error: %s", exc)
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=SCHEDULER_POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
        logger.info("Auto backup scheduler stopped")

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._scheduler_loop(), name="tesla-pulse-auto-backup")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass
            self._task = None
