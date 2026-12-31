"""Unit tests for v20261231c: drive_energy_stats precompute, audit dismiss/restore, safe merge & RBAC.

All fixtures use purely fictitious 2031 dates, synthetic IDs, and synthetic odometers.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    from backend.main import create_app, hash_password

    HAS_FASTAPI = True
except ImportError:  # pragma: no cover - optional in bare stdlib test env
    TestClient = None  # type: ignore[assignment]
    create_app = None  # type: ignore[assignment]
    hash_password = None  # type: ignore[assignment]
    HAS_FASTAPI = False

from backend import analytics, drive_audit
from backend.config import AppConfig
from backend.database import init_db
from backend.energy_precompute import backfill_car_batch, upsert_drive_energy_stats


def _seed_base(conn) -> None:
    conn.execute("INSERT INTO cars (id, name, efficiency) VALUES (1, 'Demo EV', 0.140)")
    conn.execute(
        "INSERT INTO states (id, state, start_date, end_date, car_id) "
        "VALUES (1, 'driving', '2031-04-01 08:00:00', '2031-04-01 08:30:00', 1)"
    )
    conn.commit()


def _insert_drive_with_positions(
    conn,
    *,
    drive_id: int,
    start_date: str,
    end_date: str | None,
    start_km: float,
    end_km: float | None,
    distance: float | None,
    pos_start_id: int,
    speed: int = 70,
    power_drive: int = 18,
    power_regen: int = -12,
    outside_temp: float = 20.0,
) -> None:
    conn.execute(
        """
        INSERT INTO drives (
            id, car_id, start_date, end_date, start_km, end_km, distance, duration_min,
            outside_temp_avg, inside_temp_avg, speed_max, power_max, power_min,
            start_rated_range_km, end_rated_range_km, start_position_id, end_position_id
        ) VALUES (?, 1, ?, ?, ?, ?, ?, 10, ?, 22.0, ?, ?, ?, 400.0, 388.0, ?, ?)
        """,
        (
            drive_id,
            start_date,
            end_date,
            start_km,
            end_km,
            distance,
            outside_temp,
            speed,
            power_drive,
            power_regen,
            pos_start_id,
            pos_start_id + 3,
        ),
    )
    base_prefix = start_date[:17]
    pts = [
        (pos_start_id, f"{base_prefix}00", speed, power_drive, start_km, outside_temp),
        (pos_start_id + 1, f"{base_prefix}05", speed, power_drive, start_km + 0.5, outside_temp),
        (pos_start_id + 2, f"{base_prefix}10", speed, power_regen, start_km + 1.0, outside_temp),
        (pos_start_id + 3, f"{base_prefix}15", speed, power_drive, end_km or (start_km + 1.5), outside_temp),
    ]
    for idx, (pid, dt, spd, pwr, odo, ot) in enumerate(pts):
        conn.execute(
            """
            INSERT INTO positions (
                id, car_id, drive_id, date, speed, power, odometer,
                outside_temp, battery_level, usable_battery_level,
                latitude, longitude
            ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, 80, 80, ?, ?)
            """,
            (pid, drive_id, dt, spd, pwr, odo, ot, 30.0 + idx * 0.002, 120.0 + idx * 0.002),
        )
    conn.commit()


class TestEnergyPrecomputeAndCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "demo.db"
        self.conn = init_db(self.db_path)
        analytics._clear_analytics_caches()
        _seed_base(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_backfill_and_precomputed_speed_and_regen(self) -> None:
        _insert_drive_with_positions(
            self.conn,
            drive_id=10,
            start_date="2031-04-01 08:00:00",
            end_date="2031-04-01 08:10:00",
            start_km=1000.0,
            end_km=1010.0,
            distance=10.0,
            pos_start_id=100,
            speed=70,
        )
        done = backfill_car_batch(self.conn, self.conn, 1, batch_size=25)
        self.assertEqual(done, 1)
        self.assertEqual(backfill_car_batch(self.conn, self.conn, 1, batch_size=25), 0)

        sp = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(sp["method"], "precomputed_per_drive")
        self.assertEqual(sp["unique_drive_count"], 1)
        b60 = next(b for b in sp["buckets"] if b["bucket"] == "60-80")
        self.assertEqual(b60["sample_count"], 4)

        rg = analytics.get_regen_savings(self.conn, car_id=1, days=0)
        self.assertGreater(rg["regen_kwh"], 0.0)

        # Incremental new drive invalidates watermark & updates precomputed stats
        _insert_drive_with_positions(
            self.conn,
            drive_id=11,
            start_date="2031-04-02 09:00:00",
            end_date="2031-04-02 09:10:00",
            start_km=1010.0,
            end_km=1022.0,
            distance=12.0,
            pos_start_id=200,
            speed=90,
        )
        self.assertEqual(upsert_drive_energy_stats(self.conn, 1, [11]), 1)
        sp2 = analytics.get_speed_efficiency(self.conn, car_id=1)
        self.assertEqual(sp2["method"], "precomputed_per_drive")
        self.assertEqual(sp2["unique_drive_count"], 2)
        b80 = next(b for b in sp2["buckets"] if b["bucket"] == "80-100")
        self.assertEqual(b80["sample_count"], 4)

        # Watermark caches on temperature/monthly efficiency invalidate on new drive
        t1 = analytics.get_temperature_efficiency(self.conn, car_id=1)
        m1 = analytics.get_monthly_efficiency(self.conn, car_id=1, months=12)
        self.assertEqual(sum(b["drive_count"] for b in t1["buckets"]), 2)
        self.assertEqual(sum(b["drive_count"] for b in m1["months"]), 2)


class TestDriveAuditDismissAndMerge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "demo.db"
        self.conn = init_db(self.db_path)
        analytics._clear_analytics_caches()
        _seed_base(self.conn)
        # Two adjacent drives separated by 90s with a 0.8 km blind-zone gap
        _insert_drive_with_positions(
            self.conn,
            drive_id=101,
            start_date="2031-04-01 08:00:00",
            end_date="2031-04-01 08:10:00",
            start_km=5000.0,
            end_km=5010.0,
            distance=10.0,
            pos_start_id=1000,
        )
        _insert_drive_with_positions(
            self.conn,
            drive_id=102,
            start_date="2031-04-01 08:11:30",
            end_date="2031-04-01 08:20:00",
            start_km=5010.8,
            end_km=5018.8,
            distance=8.0,
            pos_start_id=2000,
        )
        upsert_drive_energy_stats(self.conn, 1, [101, 102])

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_dismiss_and_restore_lifecycle(self) -> None:
        aud = drive_audit.build_audit(self.conn, car_id=1, days=0)
        self.assertEqual(aud["summary"]["status"], "warn")
        self.assertEqual(aud["summary"]["anomaly_count"], 1)
        self.assertEqual(aud["summary"]["dismissed_count"], 0)
        item = aud["active_issues"][0]
        self.assertTrue(item["can_merge"])
        self.assertAlmostEqual(item["gap_before_km"], 0.8, places=2)

        # Dismiss -> top bar becomes ok, drive list badge silenced
        drive_audit.dismiss_issue(
            self.conn,
            1,
            issue_key=item["issue_key"],
            issue_type=item["issue_type"],
            drive_id=item["drive_id"],
            prev_drive_id=item["prev_drive_id"],
            note="known test gap",
        )
        aud2 = drive_audit.build_audit(self.conn, car_id=1, days=0)
        self.assertEqual(aud2["summary"]["status"], "ok")
        self.assertEqual(aud2["summary"]["anomaly_count"], 0)
        self.assertEqual(aud2["summary"]["dismissed_count"], 1)
        self.assertEqual(len(aud2["dismissed_issues"]), 1)

        lst = analytics.list_drives(self.conn, car_id=1, hide_short=False)
        d102 = next(d for d in lst["items"] if d["id"] == 102)
        self.assertFalse(d102["audit_flagged"])
        self.assertTrue(d102["audit_dismissed"])

        # Restore -> active again
        self.assertTrue(drive_audit.restore_issue(self.conn, 1, item["issue_key"]))
        aud3 = drive_audit.build_audit(self.conn, car_id=1, days=0)
        self.assertEqual(aud3["summary"]["status"], "warn")
        self.assertEqual(aud3["summary"]["anomaly_count"], 1)

    def test_merge_recovers_blind_zone_and_uses_index(self) -> None:
        # Verify positions UPDATE uses index (no full-table scan)
        plan1 = self.conn.execute(
            "EXPLAIN QUERY PLAN UPDATE positions SET drive_id = 101 WHERE id BETWEEN 2000 AND 2003 AND drive_id = 102"
        ).fetchall()
        plan2 = self.conn.execute(
            "EXPLAIN QUERY PLAN UPDATE positions SET drive_id = 101 WHERE drive_id = 102"
        ).fetchall()
        for pl in (plan1, plan2):
            txt = " ".join(str(r[-1]) for r in pl)
            self.assertNotIn("SCAN positions", txt)

        res = drive_audit.merge_drives(self.conn, 1, 101, 102)
        self.assertEqual(res["merged_drive_id"], 101)
        self.assertEqual(res["removed_drive_id"], 102)
        self.assertAlmostEqual(res["merged_distance_km"], 18.8, places=2)
        self.assertAlmostEqual(res["recovered_gap_km"], 0.8, places=2)
        self.assertEqual(res["updated_positions_count"], 4)

        # Next drive deleted, positions reassigned, states intact, energy stats refreshed
        self.assertIsNone(self.conn.execute("SELECT id FROM drives WHERE id = 102").fetchone())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM positions WHERE drive_id = 101").fetchone()[0],
            8,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM positions WHERE drive_id = 102").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM states").fetchone()[0],
            1,
        )
        self.assertIsNone(
            self.conn.execute("SELECT drive_id FROM drive_energy_stats WHERE drive_id = 102").fetchone()
        )
        self.assertIsNotNone(
            self.conn.execute("SELECT drive_id FROM drive_energy_stats WHERE drive_id = 101").fetchone()
        )
        # Audit is now clean
        aud = drive_audit.build_audit(self.conn, car_id=1, days=0)
        self.assertEqual(aud["summary"]["status"], "ok")
        self.assertEqual(aud["summary"]["anomaly_count"], 0)

    def test_merge_safety_locks(self) -> None:
        # 1. Gap > 10 minutes
        _insert_drive_with_positions(
            self.conn,
            drive_id=103,
            start_date="2031-04-01 08:45:00",
            end_date="2031-04-01 08:55:00",
            start_km=5020.0,
            end_km=5028.0,
            distance=8.0,
            pos_start_id=3000,
        )
        with self.assertRaisesRegex(ValueError, "安全阈值"):
            drive_audit.merge_drives(self.conn, 1, 102, 103)

        # 2. Non-adjacent drives (101 and 103 have 102 in between)
        with self.assertRaisesRegex(ValueError, "相邻"):
            drive_audit.merge_drives(self.conn, 1, 101, 103)

        # 3. Open drive (end_date IS NULL)
        _insert_drive_with_positions(
            self.conn,
            drive_id=104,
            start_date="2031-04-01 08:56:00",
            end_date=None,
            start_km=5028.5,
            end_km=None,
            distance=None,
            pos_start_id=4000,
        )
        with self.assertRaisesRegex(ValueError, "尚未结束"):
            drive_audit.merge_drives(self.conn, 1, 103, 104)

        # 4. Charging process between 101 and 102
        self.conn.execute(
            """
            INSERT INTO charging_processes (id, car_id, start_date, end_date, charge_energy_added)
            VALUES (50, 1, '2031-04-01 08:10:20', '2031-04-01 08:11:10', 2.5)
            """
        )
        self.conn.commit()
        with self.assertRaisesRegex(ValueError, "充电记录"):
            drive_audit.merge_drives(self.conn, 1, 101, 102)


@unittest.skipUnless(HAS_FASTAPI, "fastapi not installed in host python")
class TestDriveAuditRBAC(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "rbac.db"
        conn = init_db(self.db_path)
        _seed_base(conn)
        _insert_drive_with_positions(
            conn,
            drive_id=201,
            start_date="2031-04-01 08:00:00",
            end_date="2031-04-01 08:10:00",
            start_km=6000.0,
            end_km=6010.0,
            distance=10.0,
            pos_start_id=5000,
        )
        _insert_drive_with_positions(
            conn,
            drive_id=202,
            start_date="2031-04-01 08:11:00",
            end_date="2031-04-01 08:20:00",
            start_km=6010.6,
            end_km=6020.6,
            distance=10.0,
            pos_start_id=6000,
        )
        conn.execute(
            "INSERT INTO users (username, password_hash, role, is_active) VALUES (?, ?, 'admin', 1)",
            ("admin_demo", hash_password("AdminPass123!")),
        )
        conn.execute(
            "INSERT INTO users (username, password_hash, role, is_active) VALUES (?, ?, 'viewer', 1)",
            ("viewer_demo", hash_password("ViewerPass123!")),
        )
        conn.commit()
        conn.close()

        cfg = AppConfig(
            db_path=self.db_path,
            auth_username="admin_demo",
            auth_password="AdminPass123!",
            jwt_secret="test-secret-key-for-rbac-unit-test",
            collector_enabled=False,
        )
        self.app = create_app(cfg)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.client.close()
        self._tmp.cleanup()

    def _login(self, username: str, password: str) -> None:
        r = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200)

    def test_viewer_forbidden_and_admin_allowed(self) -> None:
        self._login("viewer_demo", "ViewerPass123!")
        key = drive_audit.make_issue_key("gap_before", 202, 201)
        self.assertEqual(
            self.client.post(
                "/api/drives/audit/dismiss",
                json={"issue_key": key, "issue_type": "gap_before", "drive_id": 202, "prev_drive_id": 201},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f"/api/drives/audit/dismiss?issue_key={key}").status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/api/drives/merge", json={"prev_drive_id": 201, "next_drive_id": 202}).status_code,
            403,
        )

        # Admin succeeds
        self._login("admin_demo", "AdminPass123!")
        r_dis = self.client.post(
            "/api/drives/audit/dismiss",
            json={"issue_key": key, "issue_type": "gap_before", "drive_id": 202, "prev_drive_id": 201},
        )
        self.assertEqual(r_dis.status_code, 200)
        r_res = self.client.delete(f"/api/drives/audit/dismiss?issue_key={key}")
        self.assertEqual(r_res.status_code, 200)
        r_mrg = self.client.post("/api/drives/merge", json={"prev_drive_id": 201, "next_drive_id": 202})
        self.assertEqual(r_mrg.status_code, 200)
        self.assertAlmostEqual(r_mrg.json()["result"]["recovered_gap_km"], 0.6, places=2)


class TestStreamingBackfillAndMainImportGuards(unittest.TestCase):
    def test_streaming_chunked_backfill_matches_full_and_isolates_errors(self) -> None:
        from backend import energy_precompute
        from backend.database import get_conn

        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / "stream_test.db"
            conn = init_db(db_path)
            _seed_base(conn)
            _insert_drive_with_positions(
                conn,
                drive_id=301,
                start_date="2031-08-01 08:00:00",
                end_date="2031-08-01 08:15:00",
                start_km=5000.0,
                end_km=5012.0,
                distance=12.0,
                pos_start_id=9000,
                speed=82,
                power_drive=15,
                power_regen=-10,
            )
            full_rows = energy_precompute.compute_drive_energy_batch(conn, 1, [301], chunk_size=1000)
            chunked_rows = energy_precompute.compute_drive_energy_batch(conn, 1, [301], chunk_size=2)
            self.assertEqual(len(full_rows), 1)
            self.assertEqual(len(chunked_rows), 1)
            # Compare all computed fields except updated_at timestamp
            self.assertEqual(full_rows[0][:-1], chunked_rows[0][:-1])
            conn.close()

            # Worker should complete cleanly and never raise out of its thread
            worker = energy_precompute.EnergyStatsBackfillWorker(
                db_path,
                batch_size=10,
                chunk_size=2,
                pause_sec=0.0,
                initial_delay_sec=0.0,
            )
            worker.start()
            assert worker._thread is not None
            worker._thread.join(timeout=5.0)
            worker.stop(timeout=1.0)
            verify_conn = get_conn(db_path)
            cnt = verify_conn.execute("SELECT COUNT(*) FROM drive_energy_stats WHERE drive_id = 301").fetchone()[0]
            verify_conn.close()
            self.assertEqual(cnt, 1)
        finally:
            tmp.cleanup()

    def test_backend_main_static_imports_and_route_contracts(self) -> None:
        import ast
        import importlib

        root = Path(__file__).resolve().parent.parent
        main_src = (root / "backend" / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(main_src)

        imported_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    imported_names.add(alias.asname or alias.name)
                if node.module.startswith("backend."):
                    mod = importlib.import_module(node.module)
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        self.assertTrue(
                            hasattr(mod, alias.name),
                            f"backend/main.py imports missing symbol '{alias.name}' from '{node.module}'",
                        )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    imported_names.add(alias.asname or alias.name.split(".")[0])

        for required_fastapi_sym in ("Body", "Depends", "HTTPException", "Query", "status"):
            self.assertIn(
                required_fastapi_sym,
                imported_names,
                f"backend/main.py must import '{required_fastapi_sym}'",
            )

        # Verify route paths & payload keys match frontend contract
        for token in (
            '@app.post("/api/drives/audit/dismiss")',
            '@app.delete("/api/drives/audit/dismiss")',
            '@app.post("/api/drives/merge")',
            '"prev_drive_id"',
            '"next_drive_id"',
            '"issue_key"',
        ):
            self.assertIn(token, main_src)

    def test_format_duration_human_boundaries(self) -> None:
        fn = drive_audit.format_duration_human
        self.assertEqual(fn(None), "--")
        self.assertEqual(fn(0), "0 秒")
        self.assertEqual(fn(45), "45 秒")
        self.assertEqual(fn(59), "59 秒")
        self.assertEqual(fn(60), "1 分钟")
        self.assertEqual(fn(76), "1 分 16 秒")
        self.assertEqual(fn(600), "10 分钟")
        self.assertEqual(fn(3599), "59 分 59 秒")
        self.assertEqual(fn(3600), "1 小时")
        self.assertEqual(fn(7200), "2 小时")
        self.assertEqual(fn(44489), "12 小时 21 分钟")
        self.assertEqual(fn(86400), "1 天")
        self.assertEqual(fn(172800), "2 天")
        self.assertEqual(fn(86400 + 300), "1 天 5 分钟")
        self.assertEqual(fn(86400 + 3 * 3600), "1 天 3 小时")
        self.assertEqual(fn(162180), "1 天 21 小时 3 分钟")

    def test_footprint_track_summaries_precompute_and_cache_invalidation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / "fp_tracks.db"
            conn = init_db(db_path)
            _seed_base(conn)
            _insert_drive_with_positions(
                conn,
                drive_id=401,
                start_date="2031-09-01 08:00:00",
                end_date="2031-09-01 08:20:00",
                start_km=6000.0,
                end_km=6015.0,
                distance=15.0,
                pos_start_id=12000,
                speed=75,
            )
            done = backfill_car_batch(conn, conn, 1, batch_size=10, chunk_size=3)
            self.assertEqual(done, 1)
            t_row = conn.execute(
                "SELECT point_count, track_gcj_json FROM drive_track_summaries WHERE drive_id = 401"
            ).fetchone()
            self.assertIsNotNone(t_row)
            self.assertGreaterEqual(int(t_row["point_count"]), 2)

            analytics._clear_analytics_caches()
            res1 = analytics.get_footprint_tracks(conn, car_id=1, days=90, cache_dir=None)
            self.assertEqual(res1["rendered_tracks"], 1)
            self.assertEqual(res1["tracks"][0]["id"], 401)
            self.assertIsNotNone(res1["bounds"])

            # Adding a second drive invalidates watermark cache automatically
            _insert_drive_with_positions(
                conn,
                drive_id=402,
                start_date="2031-09-02 09:00:00",
                end_date="2031-09-02 09:15:00",
                start_km=6015.0,
                end_km=6025.0,
                distance=10.0,
                pos_start_id=12100,
                speed=68,
            )
            upsert_drive_energy_stats(conn, 1, [402])
            res2 = analytics.get_footprint_tracks(conn, car_id=1, days=90, cache_dir=None)
            self.assertEqual(res2["rendered_tracks"], 2)
            conn.close()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
