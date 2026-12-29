from __future__ import annotations

import hashlib
import hmac
import secrets
import shutil
import tempfile
import unittest
from pathlib import Path

from backend.database import ensure_users_migrated, init_db, set_setting

try:
    from fastapi.testclient import TestClient  # type: ignore

    from backend.config import AppConfig
    from backend.main import create_app

    _HAS_FASTAPI = True
except Exception:
    _HAS_FASTAPI = False


def _test_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 10000)
    return f"pbkdf2_sha256$10000${salt}${dk.hex()}"


def _test_verify(password: str, stored: str) -> bool:
    parts = stored.split("$")
    if len(parts) != 4:
        return False
    _, iters, salt, hex_dk = parts
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iters))
    return hmac.compare_digest(dk.hex(), hex_dk)


class TestUsersMigration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tp_users_"))
        self.db_path = self.tmpdir / "test.db"
        self.conn = init_db(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_seamless_migration_from_app_settings(self) -> None:
        legacy_hash = _test_hash("Secret123!")
        set_setting(self.conn, "auth_username", "owner", is_secret=False, db_path=self.db_path)
        set_setting(self.conn, "auth_password_hash", legacy_hash, is_secret=False, db_path=self.db_path)

        total = ensure_users_migrated(
            self.conn,
            env_username="admin",
            env_password="fallback-password",
            hash_password_fn=_test_hash,
            db_path=self.db_path,
        )
        self.assertEqual(total, 1)

        row = self.conn.execute(
            "SELECT username, password_hash, role, is_active FROM users LIMIT 1"
        ).fetchone()
        self.assertEqual(row["username"], "owner")
        self.assertEqual(row["password_hash"], legacy_hash)
        self.assertEqual(row["role"], "admin")
        self.assertEqual(int(row["is_active"]), 1)
        self.assertTrue(_test_verify("Secret123!", row["password_hash"]))

        # Re-running migration must be idempotent and not duplicate rows
        total2 = ensure_users_migrated(
            self.conn,
            env_username="other",
            env_password="other-password",
            hash_password_fn=_test_hash,
            db_path=self.db_path,
        )
        self.assertEqual(total2, 1)

    def test_main_static_rbac_checks(self) -> None:
        src = Path("backend/main.py").read_text(encoding="utf-8")
        self.assertIn("def _require_admin", src)
        self.assertIn('@app.get("/api/auth/accounts")', src)
        self.assertIn('@app.post("/api/auth/accounts")', src)
        self.assertIn('@app.put("/api/auth/password")', src)
        self.assertIn('@app.patch("/api/auth/accounts/{account_id}")', src)
        self.assertIn('@app.delete("/api/auth/accounts/{account_id}")', src)
        self.assertIn("禁止禁用或降级系统中最后一个启用的管理员", src)
        self.assertIn("禁止删除系统中最后一个启用的管理员", src)
        self.assertIn("禁止删除当前登录的自己", src)


@unittest.skipUnless(_HAS_FASTAPI, "FastAPI/httpx not installed in current Python environment")
class TestUsersRBACRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tp_rbac_"))
        self.db_path = self.tmpdir / "test.db"
        self.cfg = AppConfig(
            db_path=str(self.db_path),
            auth_username="owner",
            auth_password="AdminPassword123",
            collector_default_enabled=False,
        )
        self.app = create_app(self.cfg)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_admin_create_disable_last_admin_guard_and_viewer_readonly(self) -> None:
        # 1) Login as migrated admin
        r = self.client.post("/api/auth/login", json={"username": "owner", "password": "AdminPassword123"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["role"], "admin")

        # 2) Accounts list hides password_hash
        lst = self.client.get("/api/auth/accounts").json()
        self.assertEqual(lst["total_count"], 1)
        admin_id = lst["accounts"][0]["id"]
        self.assertNotIn("password_hash", lst["accounts"][0])

        # 3) Cannot disable or delete self / last admin
        self.assertEqual(
            self.client.patch(f"/api/auth/accounts/{admin_id}", json={"is_active": False}).status_code,
            400,
        )
        self.assertEqual(self.client.delete(f"/api/auth/accounts/{admin_id}").status_code, 400)

        # 4) Create viewer account
        rc = self.client.post(
            "/api/auth/accounts",
            json={"username": "family", "password": "ViewerPassword123", "role": "viewer"},
        )
        self.assertEqual(rc.status_code, 200)
        viewer_id = rc.json()["id"]

        # 5) Login as viewer and verify read allowed, write blocked (403)
        self.client.post("/api/auth/logout")
        rl = self.client.post("/api/auth/login", json={"username": "family", "password": "ViewerPassword123"})
        self.assertEqual(rl.status_code, 200)
        self.assertEqual(rl.json()["role"], "viewer")
        self.assertEqual(self.client.get("/api/overview").status_code, 200)
        self.assertEqual(self.client.put("/api/settings", json={"default_electricity_rate": 0.6}).status_code, 403)
        self.assertEqual(self.client.post("/api/collector/toggle", json={"enabled": True}).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/auth/accounts/{admin_id}").status_code, 403)

        # 6) Switch back to admin and disable viewer
        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/login", json={"username": "owner", "password": "AdminPassword123"})
        self.assertEqual(
            self.client.patch(f"/api/auth/accounts/{viewer_id}", json={"is_active": False}).status_code,
            200,
        )
        self.client.post("/api/auth/logout")
        self.assertEqual(
            self.client.post("/api/auth/login", json={"username": "family", "password": "ViewerPassword123"}).status_code,
            401,
        )


if __name__ == "__main__":
    unittest.main()
