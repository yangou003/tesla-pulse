from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient  # type: ignore

    from backend.config import AppConfig
    from backend.database import init_db
    from backend.main import JWT_EXPIRE_SECONDS, create_app

    _HAS_FASTAPI = True
except Exception:
    _HAS_FASTAPI = False


@unittest.skipUnless(_HAS_FASTAPI, "fastapi / testclient not installed")
class TestPwaAndCookiePersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tp_pwa_"))
        self.db_path = self.tmpdir / "test.db"
        conn = init_db(self.db_path)
        conn.close()
        cfg = AppConfig(
            db_path=self.db_path,
            auth_username="admin",
            auth_password="TestPassword123!",
            jwt_secret="test-jwt-secret-key-for-pwa-unit-tests-only",
            encryption_key="test-enc-key-for-pwa-unit-tests-only",
            collector_default_enabled=False,
        )
        self.app = create_app(cfg)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_pwa_assets_public_and_headers(self) -> None:
        r_manifest = self.client.get("/manifest.json")
        self.assertEqual(r_manifest.status_code, 200)
        self.assertIn("application/manifest+json", r_manifest.headers.get("content-type", ""))
        data = r_manifest.json()
        self.assertEqual(data.get("display"), "standalone")
        self.assertEqual(data.get("background_color"), "#111318")
        sizes = {i.get("sizes") for i in data.get("icons", [])}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)

        r_sw = self.client.get("/sw.js")
        self.assertEqual(r_sw.status_code, 200)
        self.assertIn("javascript", r_sw.headers.get("content-type", ""))
        self.assertEqual(r_sw.headers.get("service-worker-allowed"), "/")
        self.assertIn("no-cache", r_sw.headers.get("cache-control", ""))

        for path in ("/apple-touch-icon.png", "/static/icons/icon-192.png", "/static/icons/icon-512.png"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn("image/png", resp.headers.get("content-type", ""), path)

    def test_login_cookie_persistence_and_dynamic_secure(self) -> None:
        self.assertEqual(JWT_EXPIRE_SECONDS, 30 * 24 * 3600)

        # Plain HTTP (LAN) -> must NOT set Secure flag
        r_http = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "TestPassword123!"},
        )
        self.assertEqual(r_http.status_code, 200)
        cookie_http = r_http.headers.get("set-cookie", "")
        self.assertIn(f"Max-Age={30 * 24 * 3600}", cookie_http)
        self.assertIn("HttpOnly", cookie_http)
        self.assertNotIn("Secure", cookie_http)

        # HTTPS behind reverse proxy (Lucky) -> MUST set Secure flag
        r_https = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "TestPassword123!"},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(r_https.status_code, 200)
        cookie_https = r_https.headers.get("set-cookie", "")
        self.assertIn(f"Max-Age={30 * 24 * 3600}", cookie_https)
        self.assertIn("HttpOnly", cookie_https)
        self.assertIn("Secure", cookie_https)
