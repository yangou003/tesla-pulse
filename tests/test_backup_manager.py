from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.backup_manager import (
    BEIJING_TZ,
    BackupBusyError,
    BackupManager,
    InsufficientDiskSpaceError,
    compute_next_run_at,
    is_safe_backup_filename,
)


def _create_sample_db(db_path: Path, rows: int = 20) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
        conn.executemany("INSERT INTO items (val) VALUES (?)", [(f"row-{i}",) for i in range(rows)])
        conn.commit()
    finally:
        conn.close()


class _FakeNotifier:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def dispatch_event(self, **kwargs) -> str:
        self.events.append(kwargs)
        return "queued"


class TestBackupManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "tesla_pulse.db"
        _create_sample_db(self.db_path, rows=30)
        self.fixed_now = datetime(2026, 12, 29, 17, 30, 0, tzinfo=timezone.utc)  # 2026-12-30 01:30 BJT (Wed)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ok_disk(self, _path: Path):
        return SimpleNamespace(free=10 * 1024 * 1024 * 1024)

    def _low_disk(self, _path: Path):
        return SimpleNamespace(free=100 * 1024 * 1024)  # 100 MB < 500 MB threshold

    def test_default_config_created_with_0600_mode(self) -> None:
        mgr = BackupManager(self.db_path, now_fn=lambda: self.fixed_now, disk_usage_fn=self._ok_disk, backup_sleep_sec=0.0)
        cfg_file = self.root / "backup_config.json"
        self.assertTrue(cfg_file.exists())
        mode = stat.S_IMODE(cfg_file.stat().st_mode)
        self.assertEqual(mode, 0o600)
        cfg = mgr.get_config()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["frequency"], "daily")
        self.assertEqual(cfg["weekday"], 6)
        self.assertEqual(cfg["time"], "01:30")
        self.assertEqual(cfg["keep_count"], 2)
        self.assertEqual(cfg["next_run_at"], "2026-12-31 01:30")  # cand_dt == now_bj skips to tomorrow

    def test_atomic_backup_quick_check_and_no_tmp_residue(self) -> None:
        mgr = BackupManager(self.db_path, now_fn=lambda: self.fixed_now, disk_usage_fn=self._ok_disk, backup_sleep_sec=0.0)
        res = mgr.run_auto_backup(self.fixed_now)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["quick_check"], "ok")
        self.assertTrue(res["filename"].startswith("auto_tesla_pulse_20261230_013000"))
        self.assertTrue(res["filename"].endswith(".db"))
        dst = Path(res["dst"])
        self.assertTrue(dst.exists())
        # Verify no .tmp_* left behind
        tmps = [p.name for p in mgr.backup_dir.iterdir() if p.name.startswith(".tmp_")]
        self.assertEqual(tmps, [])
        # Verify contents readable
        conn = sqlite3.connect(str(dst))
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(cnt, 30)
        cfg = mgr.get_config()
        self.assertEqual(cfg["last_status"], "ok")
        self.assertEqual(cfg["last_file"], res["filename"])
        self.assertEqual(cfg["last_run_date"], "2026-12-30")

    def test_quick_check_failure_cleans_tmp_and_alerts(self) -> None:
        notifier = _FakeNotifier()
        mgr = BackupManager(
            self.db_path,
            notifier=notifier,
            now_fn=lambda: self.fixed_now,
            disk_usage_fn=self._ok_disk,
            backup_sleep_sec=0.0,
        )
        with patch("backend.backup_manager.verify_sqlite_quick_check", side_effect=RuntimeError("corrupt page")):
            with self.assertRaises(RuntimeError):
                mgr.run_auto_backup(self.fixed_now)
        self.assertEqual(list(mgr.backup_dir.iterdir()), [])
        cfg = mgr.get_config()
        self.assertEqual(cfg["last_status"], "failed")
        self.assertIn("corrupt page", cfg["last_error"])
        self.assertEqual(len(notifier.events), 1)
        self.assertEqual(notifier.events[0]["rule_key"], "collector_error")

    def test_prune_keeps_latest_auto_and_preserves_manual_snapshots(self) -> None:
        mgr = BackupManager(self.db_path, now_fn=lambda: self.fixed_now, disk_usage_fn=self._ok_disk, backup_sleep_sec=0.0)
        mgr.update_config({"keep_count": 2})
        mgr.backup_dir.mkdir(parents=True, exist_ok=True)
        # Create two manual snapshots that must NEVER be pruned
        manual1 = mgr.backup_dir / "pre_cutover_20261226_054040.db"
        manual2 = mgr.backup_dir / "tesla_pulse_20261227_120000.db"
        manual1.write_bytes(b"manual1")
        manual2.write_bytes(b"manual2")
        os.utime(manual1, (100, 100))
        os.utime(manual2, (200, 200))

        # Run 3 auto backups across different times
        t1 = self.fixed_now - timedelta(days=2)
        t2 = self.fixed_now - timedelta(days=1)
        t3 = self.fixed_now
        r1 = mgr.run_auto_backup(t1)
        os.utime(r1["dst"], (1000, 1000))
        r2 = mgr.run_auto_backup(t2)
        os.utime(r2["dst"], (2000, 2000))
        r3 = mgr.run_auto_backup(t3)

        names = sorted(p.name for p in mgr.backup_dir.iterdir() if p.is_file())
        self.assertIn(manual1.name, names)
        self.assertIn(manual2.name, names)
        self.assertNotIn(r1["filename"], names)
        self.assertIn(r2["filename"], names)
        self.assertIn(r3["filename"], names)
        self.assertEqual(r3["pruned"], [r1["filename"]])

    def test_disk_space_guard_aborts_and_alerts(self) -> None:
        notifier = _FakeNotifier()
        mgr = BackupManager(
            self.db_path,
            notifier=notifier,
            now_fn=lambda: self.fixed_now,
            disk_usage_fn=self._low_disk,
            backup_sleep_sec=0.0,
        )
        with self.assertRaises(InsufficientDiskSpaceError):
            mgr.run_auto_backup(self.fixed_now)
        self.assertEqual(mgr.list_snapshots(), [])
        cfg = mgr.get_config()
        self.assertEqual(cfg["last_status"], "failed")
        self.assertIn("磁盘剩余空间不足", cfg["last_error"])
        self.assertEqual(len(notifier.events), 1)
        self.assertIn("磁盘空间不足", notifier.events[0]["title"])

    def test_mutex_lock_prevents_concurrent_backup(self) -> None:
        lock = threading.Lock()
        mgr = BackupManager(
            self.db_path,
            now_fn=lambda: self.fixed_now,
            disk_usage_fn=self._ok_disk,
            backup_sleep_sec=0.0,
            lock=lock,
        )
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with self.assertRaises(BackupBusyError):
                mgr.run_manual_backup()
            with self.assertRaises(BackupBusyError):
                mgr.run_auto_backup(self.fixed_now)
        finally:
            lock.release()

    def test_same_day_dedup_and_weekly_mode(self) -> None:
        mgr = BackupManager(self.db_path, now_fn=lambda: self.fixed_now, disk_usage_fn=self._ok_disk, backup_sleep_sec=0.0)
        # 2026-12-30 01:30 BJT (Wednesday, weekday=2)
        self.assertTrue(mgr.should_run_auto(self.fixed_now))
        # Outside 60-min window (e.g., 19:40 BJT) must NOT trigger
        evening = self.fixed_now.replace(hour=11, minute=40)
        self.assertFalse(mgr.should_run_auto(evening))
        # Run once -> dedup prevents second run on same day even 10 min later
        mgr.run_auto_backup(self.fixed_now)
        self.assertFalse(mgr.should_run_auto(self.fixed_now + timedelta(minutes=10)))
        # Next day 01:30 BJT -> eligible again
        self.assertTrue(mgr.should_run_auto(self.fixed_now + timedelta(days=1)))

        # Weekly mode: Sunday (weekday=6) should NOT run on Wednesday (weekday=2)
        mgr.update_config({"frequency": "weekly", "weekday": 6, "time": "01:30"})
        self.assertFalse(mgr.should_run_auto(self.fixed_now + timedelta(days=1)))  # Thu
        # Sunday 2027-01-03 01:30 BJT = 2027-01-02 17:30 UTC
        sunday = datetime(2027, 1, 2, 17, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(sunday.astimezone(BEIJING_TZ).weekday(), 6)
        self.assertTrue(mgr.should_run_auto(sunday))

    def test_path_traversal_and_invalid_filenames_blocked(self) -> None:
        mgr = BackupManager(self.db_path, now_fn=lambda: self.fixed_now, disk_usage_fn=self._ok_disk, backup_sleep_sec=0.0)
        mgr.backup_dir.mkdir(parents=True, exist_ok=True)
        outside = self.root / "tesla_pulse.db"
        for bad in ("../tesla_pulse.db", "../../etc/passwd", "sub/a.db", "a\\b.db", ".tmp_auto_1.db", "note.txt", ""):
            self.assertFalse(is_safe_backup_filename(bad), f"Should reject {bad!r}")
            with self.assertRaises(ValueError):
                mgr.delete_snapshot(bad)
        self.assertTrue(outside.exists())

        # Valid manual snapshot can be deleted cleanly
        snap = mgr.backup_dir / "manual_test_20261229.db"
        snap.write_bytes(b"ok")
        del_res = mgr.delete_snapshot(snap.name)
        self.assertEqual(del_res["status"], "ok")
        self.assertFalse(snap.exists())

    def test_update_config_validation_and_next_run(self) -> None:
        mgr = BackupManager(self.db_path, now_fn=lambda: self.fixed_now, disk_usage_fn=self._ok_disk, backup_sleep_sec=0.0)
        for bad_patch in (
            {"time": "25:00"},
            {"time": "1:30"},
            {"frequency": "hourly"},
            {"weekday": 7},
            {"keep_count": 0},
            {"keep_count": 8},
        ):
            with self.assertRaises(ValueError):
                mgr.update_config(bad_patch)
        updated = mgr.update_config({"enabled": False})
        self.assertIsNone(updated["next_run_at"])
        mode = stat.S_IMODE((self.root / "backup_config.json").stat().st_mode)
        self.assertEqual(mode, 0o600)
        # Re-check helper directly
        nxt = compute_next_run_at(
            {"enabled": True, "frequency": "daily", "weekday": 6, "time": "01:30", "last_run_date": None},
            datetime(2026, 12, 29, 17, 15, 0, tzinfo=timezone.utc),  # 2026-12-30 01:15 BJT
        )
        self.assertEqual(nxt, "2026-12-30 01:30")


if __name__ == "__main__":
    unittest.main()
