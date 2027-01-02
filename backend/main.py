from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterator
from urllib.parse import unquote

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import analytics, drive_audit, ota_notes
from backend.energy_precompute import EnergyStatsBackfillWorker
from backend.backup_manager import (
    BackupBusyError,
    BackupManager,
    InsufficientDiskSpaceError,
)
from backend.collector import get_collector, init_collector, reset_collector
from backend.notifier import get_notifier, init_notifier, reset_notifier
from backend.config import (
    DEFAULT_RUNTIME_SETTINGS,
    AppConfig,
    get_or_create_encryption_key,
)
from backend.database import (
    DB_THREAD_LOCK,
    DB_WRITE_LOCK,
    get_conn,
    get_setting,
    init_db,
    online_backup,
    set_setting,
    ensure_users_migrated,
)
from backend.importer import import_teslamate_dump

try:
    import jwt as pyjwt  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - fallback when PyJWT is absent
    pyjwt = None

AUTH_COOKIE_NAME = "tesla_pulse_token"
JWT_EXPIRE_SECONDS = 30 * 24 * 3600


def _is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return request.url.scheme.lower() == "https"

SECRET_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "amap_key",
        "amap_security_code",
        "amap_web_key",
        "mapbox_token",
    }
)

PUBLIC_SETTING_KEYS: tuple[str, ...] = (
    "map_provider",
    "osm_nominatim_enabled",
    "collector_region",
    "collector_enabled",
    "default_electricity_rate",
    "gas_price_per_liter",
    "gas_consumption_l_per_100km",
    "currency",
    "currency_symbol",
    "timezone",
    "unit_of_length",
    "unit_of_temperature",
    "preferred_range",
    "unit_of_pressure",
    "new_car_usable_kwh",
)

# Strict allowlist for /api/data/export/{table} to prevent SQL injection & secret leakage
EXPORTABLE_TABLES: frozenset[str] = frozenset(
    {
        "cars",
        "car_settings",
        "addresses",
        "geofences",
        "drives",
        "charging_processes",
        "charges",
        "positions",
        "states",
        "updates",
        "daily_metrics",
        "heatmap_cells",
    }
)


# ---------------------------------------------------------------------------
# Password Hash Helpers (stdlib PBKDF2-HMAC-SHA256, salted, never plaintext)
# ---------------------------------------------------------------------------

PBKDF2_ITERATIONS = 260_000


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=32)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${_b64url_encode(salt)}${_b64url_encode(dk)}"


def verify_password_hash(password: str, stored_hash: str) -> bool:
    try:
        parts = stored_hash.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        salt = _b64url_decode(parts[2])
        expected = _b64url_decode(parts[3])
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# JWT Helpers (PyJWT primary + stdlib HS256 fallback)
# ---------------------------------------------------------------------------


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def _resolve_jwt_secret(config: AppConfig) -> str:
    if config.jwt_secret and config.jwt_secret.strip():
        return config.jwt_secret.strip()
    key_bytes = get_or_create_encryption_key(db_path=config.db_path, env_key=config.encryption_key or None)
    return hashlib.sha256(b"tesla-pulse-jwt:" + key_bytes).hexdigest()


def encode_jwt(payload: dict[str, Any], secret: str) -> str:
    if pyjwt is not None:
        token = pyjwt.encode(payload, secret, algorithm="HS256")
        return token.decode("utf-8") if isinstance(token, bytes) else str(token)

    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{body}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{body}.{_b64url_encode(sig)}"


def decode_jwt(token: str, secret: str) -> dict[str, Any]:
    if pyjwt is not None:
        return dict(pyjwt.decode(token, secret, algorithms=["HS256"]))

    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid token format")
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    actual = _b64url_decode(parts[2])
    if not hmac.compare_digest(expected, actual):
        raise ValueError("Invalid token signature")
    payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    exp = payload.get("exp")
    if exp is not None and time.time() > float(exp):
        raise ValueError("Token expired")
    return payload


# ---------------------------------------------------------------------------
# Request / Response Models
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangeCredentialsRequest(BaseModel):
    current_password: str = ""
    new_username: str = ""
    new_password: str = ""
    confirm_password: str = ""


class CreateAccountRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    role: str = Field(default="viewer")


class UpdateAccountRequest(BaseModel):
    password: str | None = Field(default=None, min_length=6, max_length=128)
    role: str | None = None


class BackupConfigPayload(BaseModel):
    enabled: bool | None = None
    frequency: str | None = None
    weekday: int | None = None
    time: str | None = None
    keep_count: int | None = None
    is_active: bool | None = None


class GeofencePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)
    radius: float = Field(default=50.0, gt=0.0, le=50000.0)
    cost_per_unit: float | None = Field(default=None, ge=0.0)
    session_fee: float = Field(default=0.0, ge=0.0)
    billing_type: str = Field(default="per_kwh")
    tariff_mode: str = Field(default="flat")
    tou_config_json: Any = None


class CollectorTogglePayload(BaseModel):
    enabled: bool


class CollectorTokenPayload(BaseModel):
    refresh_token: str = ""
    region: str = "cn"


class ChargeCostUpdatePayload(BaseModel):
    cost: float | None = Field(default=None, ge=0.0)
    cost_note: str | None = Field(default=None, max_length=255)
    unlock: bool = False


class OtaCustomNotePayload(BaseModel):
    custom_note: str | None = Field(default=None, max_length=2000)


class PushSubscribePayload(BaseModel):
    endpoint: str = Field(..., min_length=8, max_length=2048)
    keys: dict[str, str]
    device_label: str | None = Field(default=None, max_length=80)
    device_hint: str | None = Field(default=None, max_length=100)


class PushUnsubscribePayload(BaseModel):
    endpoint: str = Field(..., min_length=8, max_length=2048)


class PushAliasPayload(BaseModel):
    alias: str = Field(default="", max_length=40)


class PushRulesPayload(BaseModel):
    collector_error: bool | None = None
    abnormal_drain: bool | None = None
    abnormal_wake: bool | None = None
    wake_from_sleep: bool | None = None
    wake_delay_sec: int | None = None
    sleep_entered: bool | None = None
    charge_started: bool | None = None
    charge_finished: bool | None = None
    drive_finished: bool | None = None
    dnd_enabled: bool | None = None
    dnd_start: str | None = None
    dnd_end: str | None = None
    dnd_allow_alerts: bool | None = None


class SettingsUpdatePayload(BaseModel):
    map_provider: str | None = None
    amap_key: str | None = None
    amap_security_code: str | None = None
    amap_web_key: str | None = None
    mapbox_token: str | None = None
    osm_nominatim_enabled: bool | None = None
    collector_region: str | None = None
    default_electricity_rate: float | None = None
    gas_price_per_liter: float | None = None
    gas_consumption_l_per_100km: float | None = None
    currency: str | None = None
    currency_symbol: str | None = None
    timezone: str | None = None
    unit_of_length: str | None = None
    unit_of_temperature: str | None = None
    preferred_range: str | None = None
    unit_of_pressure: str | None = None
    new_car_usable_kwh: float | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_tou_json(val: Any) -> str | None:
    if val is None or val == "":
        return None
    if isinstance(val, str):
        # Validate JSON syntax
        json.loads(val)
        return val
    return json.dumps(val, ensure_ascii=False)


def _safe_get_secret(conn: Any, key: str, db_path: str) -> str:
    try:
        val = get_setting(conn, key, "", db_path=db_path)
        return str(val or "").strip()
    except Exception:
        return ""


def _read_public_settings(conn: Any, db_path: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in PUBLIC_SETTING_KEYS:
        default_v = DEFAULT_RUNTIME_SETTINGS.get(k)
        out[k] = get_setting(conn, k, default_v, db_path=db_path)

    # Secret presence flags only (never return raw secrets on GET /api/settings)
    for sk in SECRET_SETTING_KEYS:
        out[f"has_{sk}"] = bool(_safe_get_secret(conn, sk, db_path))
    out["has_tesla_token"] = bool(_safe_get_secret(conn, "tesla_refresh_token", db_path))
    amap_web_err = str(get_setting(conn, "amap_web_key_last_error", "", db_path=db_path) or "").strip()
    if not out["has_amap_web_key"]:
        out["amap_web_key_status"] = "missing"
    elif amap_web_err:
        out["amap_web_key_status"] = "error"
    else:
        out["amap_web_key_status"] = "ok"
    out["amap_web_key_last_error"] = amap_web_err
    return out


def _serialize_geofence(row: Any) -> dict[str, Any]:
    d = dict(row)
    raw_tou = d.get("tou_config_json")
    if isinstance(raw_tou, str) and raw_tou.strip():
        try:
            d["tou_config"] = json.loads(raw_tou)
        except Exception:
            d["tou_config"] = None
    else:
        d["tou_config"] = None
    return d


# ---------------------------------------------------------------------------
# App Factory
# ---------------------------------------------------------------------------


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config if config is not None else AppConfig.from_env()
    jwt_secret = _resolve_jwt_secret(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        conn = init_db(cfg.db_path)
        conn.close()
        notifier = init_notifier(cfg.db_path, timezone_name=cfg.timezone)
        backup_mgr = BackupManager(cfg.db_path, notifier=notifier)
        energy_worker = EnergyStatsBackfillWorker(cfg.db_path)
        collector = init_collector(cfg)
        await collector.start()
        await backup_mgr.start()
        energy_worker.start()
        app.state.config = cfg
        app.state.jwt_secret = jwt_secret
        app.state.notifier = notifier
        app.state.backup_manager = backup_mgr
        app.state.energy_worker = energy_worker
        try:
            yield
        finally:
            energy_worker.stop()
            await backup_mgr.stop()
            await collector.stop()
            collector.close()
            reset_collector()
            reset_notifier()

    app = FastAPI(title="Tesla Pulse", version="1.0.0", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.config = cfg
    app.state.jwt_secret = jwt_secret

    def _get_db_conn() -> Iterator[Any]:
        conn = get_conn(cfg.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def _get_token_version(conn: Any) -> int:
        raw_ver = get_setting(conn, "auth_token_version", 1, db_path=cfg.db_path)
        try:
            return int(raw_ver)
        except Exception:
            return 1

    def _ensure_migrated(conn: Any) -> None:
        ensure_users_migrated(
            conn,
            env_username=cfg.auth_username,
            env_password=cfg.auth_password,
            hash_password_fn=hash_password,
            db_path=cfg.db_path,
        )

    def _get_user_by_username(conn: Any, username: str) -> dict[str, Any] | None:
        _ensure_migrated(conn)
        row = conn.execute(
            "SELECT id, username, password_hash, role, is_active, created_at, last_login_at FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        return dict(row) if row is not None else None

    def _count_active_admins(conn: Any) -> int:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
            ).fetchone()[0]
        )

    def _verify_credentials(conn: Any, username: str, password: str) -> tuple[bool, dict[str, Any] | None, int]:
        ver = _get_token_version(conn)
        user_row = _get_user_by_username(conn, username)
        if user_row is None or not bool(user_row.get("is_active")):
            return False, None, ver
        pass_ok = verify_password_hash(password, str(user_row["password_hash"] or ""))
        return pass_ok, user_row if pass_ok else None, ver

    def _require_user_record(request: Request) -> dict[str, Any]:
        token = request.cookies.get(AUTH_COOKIE_NAME)
        if not token:
            auth_hdr = request.headers.get("Authorization", "")
            if auth_hdr.lower().startswith("bearer "):
                token = auth_hdr[7:].strip()
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        try:
            payload = decode_jwt(token, jwt_secret)
            sub = str(payload.get("sub") or "")
            if not sub:
                raise ValueError("Missing subject")
            token_ver = int(payload.get("ver", 1))
            conn = get_conn(cfg.db_path)
            try:
                current_ver = _get_token_version(conn)
                user_row = _get_user_by_username(conn, sub)
            finally:
                conn.close()
            if token_ver != current_ver or user_row is None or not bool(user_row.get("is_active")):
                raise ValueError("Session invalidated")
            return {
                "id": int(user_row["id"]),
                "username": str(user_row["username"]),
                "role": str(user_row["role"]),
                "is_active": bool(user_row["is_active"]),
            }
        except Exception:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session")

    def _require_user(request: Request) -> str:
        return _require_user_record(request)["username"]

    def _require_admin(request: Request) -> dict[str, Any]:
        rec = _require_user_record(request)
        if rec["role"] != "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="只读成员无权执行此操作，需要管理员权限",
            )
        return rec

    def _get_tz(conn: Any) -> str:
        return str(get_setting(conn, "timezone", cfg.timezone, db_path=cfg.db_path) or cfg.timezone)

    def _get_or_init_notifier() -> Any:
        n = getattr(app.state, "notifier", None) or get_notifier()
        if n is None:
            n = init_notifier(cfg.db_path, timezone_name=cfg.timezone)
            app.state.notifier = n
        return n

    # ------------------------------------------------------------------
    # Health & Auth
    # ------------------------------------------------------------------

    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        collector = get_collector()
        return {
            "status": "ok",
            "version": "1.0.0",
            "collector_enabled": bool(collector.get_status()["enabled"]) if collector else False,
            "collector_state": collector.get_status()["state"] if collector else "paused",
            "timestamp": _utc_now_iso(),
        }

    @app.post("/api/auth/login")
    def api_login(
        body: LoginRequest,
        request: Request,
        response: Response,
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        _ensure_migrated(conn)
        total_users = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        if total_users == 0:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="AUTH_PASSWORD is not configured on the server",
            )
        ok, user_row, ver = _verify_credentials(conn, body.username.strip(), body.password)
        if not ok or user_row is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误，或账号已被禁用")

        with DB_THREAD_LOCK:
            conn.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?",
                (_utc_now_iso(), int(user_row["id"])),
            )
            conn.commit()

        now = int(time.time())
        uname = str(user_row["username"])
        token = encode_jwt(
            {"sub": uname, "ver": ver, "role": str(user_row["role"]), "iat": now, "exp": now + JWT_EXPIRE_SECONDS},
            jwt_secret,
        )
        response.set_cookie(
            key=AUTH_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            max_age=JWT_EXPIRE_SECONDS,
            path="/",
        )
        return {
            "authenticated": True,
            "id": int(user_row["id"]),
            "username": uname,
            "role": str(user_row["role"]),
        }

    async def _do_change_own_credentials(
        body: ChangeCredentialsRequest,
        response: Response,
        current: dict[str, Any],
    ) -> dict[str, Any]:
        new_username = (body.new_username or current["username"]).strip()
        if not new_username or len(new_username) < 2 or len(new_username) > 64:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="新用户名长度需在 2~64 个字符之间")
        if not body.current_password:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="请输入当前密码")
        if len(body.new_password) < 6:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="新密码长度至少为 6 位")
        if body.new_password != body.confirm_password:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="两次输入的新密码不一致")

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                conn = get_conn(cfg.db_path)
                try:
                    ok, user_row, current_ver = _verify_credentials(conn, current["username"], body.current_password)
                    if not ok or user_row is None:
                        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前密码不正确")
                    if new_username != current["username"]:
                        dup = conn.execute(
                            "SELECT id FROM users WHERE username = ? AND id != ?",
                            (new_username, int(user_row["id"])),
                        ).fetchone()
                        if dup is not None:
                            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该用户名已被其他账号占用")
                    new_hash = hash_password(body.new_password)
                    new_ver = current_ver + 1
                    conn.execute(
                        "UPDATE users SET username = ?, password_hash = ? WHERE id = ?",
                        (new_username, new_hash, int(user_row["id"])),
                    )
                    if current["role"] == "admin":
                        set_setting(conn, "auth_username", new_username, is_secret=False, db_path=cfg.db_path)
                        set_setting(conn, "auth_password_hash", new_hash, is_secret=False, db_path=cfg.db_path)
                    set_setting(conn, "auth_token_version", new_ver, is_secret=False, db_path=cfg.db_path)
                    conn.commit()
                finally:
                    conn.close()

        response.delete_cookie(key=AUTH_COOKIE_NAME, path="/", httponly=True, samesite="lax")
        return {
            "ok": True,
            "username": new_username,
            "relogin_required": True,
            "message": "账号与密码已更新，所有旧会话已失效，请使用新凭据重新登录。",
        }

    @app.post("/api/auth/change-credentials")
    async def api_change_credentials(
        body: ChangeCredentialsRequest,
        response: Response,
        current: dict[str, Any] = Depends(_require_user_record),
    ) -> dict[str, Any]:
        return await _do_change_own_credentials(body, response, current)

    @app.put("/api/auth/password")
    async def api_update_own_password(
        body: ChangeCredentialsRequest,
        response: Response,
        current: dict[str, Any] = Depends(_require_user_record),
    ) -> dict[str, Any]:
        return await _do_change_own_credentials(body, response, current)

    @app.get("/api/auth/accounts")
    def api_list_accounts(
        current: dict[str, Any] = Depends(_require_user_record),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        _ensure_migrated(conn)
        rows = conn.execute(
            "SELECT id, username, role, is_active, created_at, last_login_at FROM users ORDER BY id ASC"
        ).fetchall()
        accounts = [
            {
                "id": int(r["id"]),
                "username": str(r["username"]),
                "role": str(r["role"]),
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
                "last_login_at": r["last_login_at"],
            }
            for r in rows
        ]
        return {
            "total_count": len(accounts),
            "active_count": sum(1 for a in accounts if a["is_active"]),
            "hash_algorithm": "PBKDF2-HMAC-SHA256",
            "current_user": current,
            "accounts": accounts,
        }

    @app.post("/api/auth/accounts")
    async def api_create_account(
        body: CreateAccountRequest,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        uname = body.username.strip()
        if len(uname) < 2 or len(uname) > 64:
            raise HTTPException(status_code=400, detail="用户名长度需在 2~64 个字符之间")
        role = body.role.strip().lower()
        if role not in ("admin", "viewer"):
            raise HTTPException(status_code=400, detail="角色仅支持 admin 或 viewer")
        if len(body.password) < 6:
            raise HTTPException(status_code=400, detail="初始密码长度至少为 6 位")

        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                conn = get_conn(cfg.db_path)
                try:
                    _ensure_migrated(conn)
                    exists = conn.execute("SELECT id FROM users WHERE username = ?", (uname,)).fetchone()
                    if exists is not None:
                        raise HTTPException(status_code=400, detail="用户名已存在")
                    pw_hash = hash_password(body.password)
                    cur = conn.execute(
                        "INSERT INTO users (username, password_hash, role, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
                        (uname, pw_hash, role, _utc_now_iso()),
                    )
                    conn.commit()
                    return {
                        "id": int(cur.lastrowid or 0),
                        "username": uname,
                        "role": role,
                        "is_active": True,
                    }
                finally:
                    conn.close()

    @app.patch("/api/auth/accounts/{account_id}")
    async def api_update_account(
        account_id: int,
        body: UpdateAccountRequest,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                conn = get_conn(cfg.db_path)
                try:
                    _ensure_migrated(conn)
                    row = conn.execute(
                        "SELECT id, username, role, is_active FROM users WHERE id = ?",
                        (int(account_id),),
                    ).fetchone()
                    if row is None:
                        raise HTTPException(status_code=404, detail="账号不存在")
                    target_id = int(row["id"])
                    target_role = str(row["role"])
                    target_active = bool(row["is_active"])

                    new_role = target_role if body.role is None else body.role.strip().lower()
                    if new_role not in ("admin", "viewer"):
                        raise HTTPException(status_code=400, detail="角色仅支持 admin 或 viewer")
                    new_active = target_active if body.is_active is None else bool(body.is_active)

                    if target_id == admin["id"] and not new_active:
                        raise HTTPException(status_code=400, detail="禁止禁用当前登录的自己")
                    if target_role == "admin" and target_active and (new_role != "admin" or not new_active):
                        if _count_active_admins(conn) <= 1:
                            raise HTTPException(status_code=400, detail="禁止禁用或降级系统中最后一个启用的管理员")

                    if body.password is not None:
                        if len(body.password) < 6:
                            raise HTTPException(status_code=400, detail="新密码长度至少为 6 位")
                        pw_hash = hash_password(body.password)
                        conn.execute(
                            "UPDATE users SET password_hash = ?, role = ?, is_active = ? WHERE id = ?",
                            (pw_hash, new_role, 1 if new_active else 0, target_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE users SET role = ?, is_active = ? WHERE id = ?",
                            (new_role, 1 if new_active else 0, target_id),
                        )
                    conn.commit()
                    return {
                        "id": target_id,
                        "username": str(row["username"]),
                        "role": new_role,
                        "is_active": new_active,
                    }
                finally:
                    conn.close()

    @app.delete("/api/auth/accounts/{account_id}")
    async def api_delete_account(
        account_id: int,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                conn = get_conn(cfg.db_path)
                try:
                    _ensure_migrated(conn)
                    row = conn.execute(
                        "SELECT id, username, role, is_active FROM users WHERE id = ?",
                        (int(account_id),),
                    ).fetchone()
                    if row is None:
                        raise HTTPException(status_code=404, detail="账号不存在")
                    target_id = int(row["id"])
                    if target_id == admin["id"]:
                        raise HTTPException(status_code=400, detail="禁止删除当前登录的自己")
                    if str(row["role"]) == "admin" and bool(row["is_active"]) and _count_active_admins(conn) <= 1:
                        raise HTTPException(status_code=400, detail="禁止删除系统中最后一个启用的管理员")
                    conn.execute("DELETE FROM users WHERE id = ?", (target_id,))
                    conn.commit()
                    return {"deleted": True, "id": target_id, "username": str(row["username"])}
                finally:
                    conn.close()

    @app.post("/api/auth/logout")
    def api_logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(key=AUTH_COOKIE_NAME, path="/", httponly=True, samesite="lax")
        return {"authenticated": False}

    @app.get("/api/auth/me")
    def api_me(current: dict[str, Any] = Depends(_require_user_record)) -> dict[str, Any]:
        return {
            "authenticated": True,
            "id": current["id"],
            "username": current["username"],
            "role": current["role"],
        }

    # ------------------------------------------------------------------
    # Overview
    # ------------------------------------------------------------------

    @app.get("/api/overview")
    def api_overview(
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_overview(conn, car_id=car_id, timezone=_get_tz(conn))

    @app.get("/api/overview/tpms-history")
    def api_overview_tpms_history(
        days: int = Query(default=30, ge=1, le=365),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_tpms_history(conn, days=days, car_id=car_id, timezone=_get_tz(conn))

    @app.get("/api/tpms/history")
    def api_tpms_history(
        days: int = Query(default=90, ge=1, le=365),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_tpms_drive_history(
            conn, days=days, car_id=car_id, timezone=_get_tz(conn)
        )

    # ------------------------------------------------------------------
    # Unified Timeline & Drives (register /cycles before /{drive_id})
    # ------------------------------------------------------------------

    @app.get("/api/timeline")
    def api_unified_timeline(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        hide_short: bool = Query(default=True),
        hide_invalid: bool = Query(default=True),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_unified_timeline(
            conn,
            limit=limit,
            offset=offset,
            hide_short=hide_short,
            hide_invalid=hide_invalid,
            car_id=car_id,
            timezone=_get_tz(conn),
        )

    @app.get("/api/drives/cycles")
    def api_drive_cycles(
        limit: int = Query(default=60, ge=1, le=300),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_charge_cycles(conn, limit=limit, car_id=car_id, timezone=_get_tz(conn))

    @app.get("/api/drives")
    def api_list_drives(
        car_id: int = Query(default=1, ge=1),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=30, ge=1, le=200),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        keyword: str | None = Query(default=None),
        min_distance: float | None = Query(default=None, ge=0.0),
        hide_short: bool = Query(default=True),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.list_drives(
            conn,
            car_id=car_id,
            page=page,
            page_size=page_size,
            start_date=start_date,
            end_date=end_date,
            keyword=keyword,
            min_distance=min_distance,
            hide_short=hide_short,
            timezone=_get_tz(conn),
        )

    @app.get("/api/drives/audit")
    def api_drive_audit(
        days: int = Query(default=30, description="30 / 90 / 365 / 0(all)"),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        if days not in (30, 90, 365, 0):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="days must be 30/90/365/0")
        return analytics.get_drive_odometer_audit(conn, car_id=car_id, days=days, timezone=_get_tz(conn))

    @app.post("/api/drives/audit/dismiss")
    def api_drive_audit_dismiss(
        payload: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        try:
            car_id = int(payload.get("car_id", 1))
            issue_key = str(payload.get("issue_key") or "").strip()
            issue_type = str(payload.get("issue_type") or "gap_before").strip()
            drive_id = int(payload["drive_id"]) if payload.get("drive_id") is not None else None
            prev_drive_id = int(payload["prev_drive_id"]) if payload.get("prev_drive_id") is not None else None
            note = payload.get("note")
            res = drive_audit.dismiss_issue(
                conn,
                car_id,
                issue_key=issue_key,
                issue_type=issue_type,
                drive_id=drive_id,
                prev_drive_id=prev_drive_id,
                note=note,
            )
            return {"status": "ok", "dismissal": res}
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    @app.delete("/api/drives/audit/dismiss")
    def api_drive_audit_restore(
        issue_key: str = Query(..., min_length=1),
        car_id: int = Query(default=1, ge=1),
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        try:
            removed = drive_audit.restore_issue(conn, car_id=car_id, issue_key=issue_key)
            return {"status": "ok", "restored": removed, "issue_key": issue_key}
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    @app.post("/api/drives/merge")
    def api_drive_merge(
        payload: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        try:
            car_id = int(payload.get("car_id", 1))
            prev_drive_id = int(payload["prev_drive_id"])
            next_drive_id = int(payload["next_drive_id"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="必须提供有效的 prev_drive_id 与 next_drive_id",
            )
        try:
            res = drive_audit.merge_drives(
                conn,
                car_id=car_id,
                prev_drive_id=prev_drive_id,
                next_drive_id=next_drive_id,
            )
            return {"status": "ok", "result": res}
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    @app.get("/api/drives/{drive_id}")
    def api_drive_detail(
        drive_id: int,
        max_points: int = Query(default=600, ge=10, le=5000),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        detail = analytics.get_drive_detail(conn, drive_id=drive_id, max_points=max_points, timezone=_get_tz(conn))
        if detail is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drive not found")
        return detail

    # ------------------------------------------------------------------
    # Charges (register /stats and /stations before /{charge_id})
    # ------------------------------------------------------------------

    @app.get("/api/charges/stats")
    def api_charge_stats(
        car_id: int = Query(default=1, ge=1),
        months: int = Query(default=12, ge=1, le=60),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_charge_stats(conn, car_id=car_id, months=months, timezone=_get_tz(conn))

    @app.get("/api/charges/stations")
    def api_charge_stations(
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_fast_charge_stations(conn, car_id=car_id)

    @app.get("/api/charges")
    def api_list_charges(
        car_id: int = Query(default=1, ge=1),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=30, ge=1, le=200),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        fast_only: bool | None = Query(default=None),
        geofence_id: int | None = Query(default=None),
        hide_invalid: bool = Query(default=True),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.list_charges(
            conn,
            car_id=car_id,
            page=page,
            page_size=page_size,
            start_date=start_date,
            end_date=end_date,
            fast_only=fast_only,
            geofence_id=geofence_id,
            hide_invalid=hide_invalid,
            timezone=_get_tz(conn),
        )

    @app.get("/api/charges/{charge_id}")
    def api_charge_detail(
        charge_id: int,
        max_points: int = Query(default=500, ge=10, le=5000),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        detail = analytics.get_charge_detail(conn, charge_id=charge_id, max_points=max_points, timezone=_get_tz(conn))
        if detail is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Charging process not found")
        return detail

    @app.put("/api/charges/{charge_id}/cost")
    async def api_update_charge_cost(
        charge_id: int,
        body: ChargeCostUpdatePayload,
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT id, car_id, start_date, end_date, charge_energy_added, cost, COALESCE(cost_locked, 0) AS cost_locked, cost_note "
            "FROM charging_processes WHERE id = ?",
            (charge_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Charging process not found")

        if not body.unlock and body.cost is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cost is required unless unlock is true")

        new_cost = round(float(body.cost), 2) if body.cost is not None else (
            round(float(row["cost"]), 2) if row["cost"] is not None else None
        )
        new_locked = 0 if body.unlock else 1
        if "cost_note" in body.model_fields_set:
            new_note = body.cost_note.strip() if isinstance(body.cost_note, str) and body.cost_note.strip() else None
        else:
            new_note = row["cost_note"]

        tz_mod = analytics._tz_modifier(_get_tz(conn))
        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                conn.execute(
                    "UPDATE charging_processes SET cost = ?, cost_locked = ?, cost_note = ? WHERE id = ?",
                    (new_cost, new_locked, new_note, charge_id),
                )
                if row["start_date"]:
                    day_row = conn.execute(
                        "SELECT date(datetime(?, ?)) AS day", (row["start_date"], tz_mod)
                    ).fetchone()
                    if day_row and day_row["day"]:
                        tot_row = conn.execute(
                            """
                            SELECT ROUND(COALESCE(SUM(COALESCE(cost, 0.0)), 0.0), 4) AS total_cost
                            FROM charging_processes
                            WHERE car_id = ? AND date(datetime(start_date, ?)) = ?
                            """,
                            (row["car_id"], tz_mod, day_row["day"]),
                        ).fetchone()
                        if tot_row is not None:
                            conn.execute(
                                "UPDATE daily_metrics SET charge_cost = ? WHERE day = ? AND car_id = ?",
                                (float(tot_row["total_cost"]), day_row["day"], row["car_id"]),
                            )
                conn.commit()

        energy = float(row["charge_energy_added"] or 0.0)
        unit_cost = round(new_cost / energy, 3) if (new_cost is not None and energy > 0.01) else None
        return {
            "id": int(row["id"]),
            "car_id": int(row["car_id"] or 1),
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "charge_energy_added": round(energy, 2),
            "cost": new_cost,
            "cost_locked": bool(new_locked),
            "cost_note": new_note,
            "unit_cost": unit_cost,
        }

    # ------------------------------------------------------------------
    # Geofences CRUD & Batched Recalculation
    # ------------------------------------------------------------------

    @app.get("/api/geofences")
    def api_list_geofences(
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        rows = conn.execute("SELECT * FROM geofences ORDER BY id ASC").fetchall()
        cnt_rows = conn.execute(
            f"""
            SELECT cp.geofence_id, COUNT(*) AS cnt
            FROM charging_processes cp
            WHERE cp.car_id = ?
              AND cp.geofence_id IS NOT NULL
              AND NOT {analytics._INVALID_CHARGE_SQL}
            GROUP BY cp.geofence_id
            """,
            (car_id,),
        ).fetchall()
        counts = {int(r["geofence_id"]): int(r["cnt"]) for r in cnt_rows if r["geofence_id"] is not None}
        items = []
        for r in rows:
            item = _serialize_geofence(r)
            item["matched_charge_count"] = counts.get(int(item["id"]), 0)
            items.append(item)
        return {"items": items}

    @app.post("/api/geofences", status_code=status.HTTP_201_CREATED)
    async def api_create_geofence(
        body: GeofencePayload,
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        tariff_mode = body.tariff_mode.strip().lower()
        if tariff_mode not in {"flat", "tou"}:
            raise HTTPException(status_code=400, detail="tariff_mode must be 'flat' or 'tou'")
        try:
            tou_json = _normalize_tou_json(body.tou_config_json)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid tou_config_json: {exc}")

        now = _utc_now_iso()
        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                cur = conn.execute(
                    """
                    INSERT INTO geofences (
                        name, latitude, longitude, radius, inserted_at, updated_at,
                        cost_per_unit, session_fee, billing_type, tariff_mode, tou_config_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        body.name.strip(),
                        body.latitude,
                        body.longitude,
                        body.radius,
                        now,
                        now,
                        body.cost_per_unit,
                        body.session_fee,
                        body.billing_type,
                        tariff_mode,
                        tou_json,
                    ),
                )
                gid = int(cur.lastrowid or 0)
                conn.commit()
        row = conn.execute("SELECT * FROM geofences WHERE id = ?", (gid,)).fetchone()
        return _serialize_geofence(row)

    @app.post("/api/geofences/recalculate")
    async def api_recalculate_geofences(
        car_id: int = Query(default=1, ge=1),
        batch_size: int = Query(default=50, ge=1, le=50),
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            analytics.recalculate_geofence_costs,
            cfg.db_path,
            car_id,
            batch_size,
            cfg.timezone,
        )

    @app.put("/api/geofences/{gid}")
    async def api_update_geofence(
        gid: int,
        body: GeofencePayload,
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        existing = conn.execute("SELECT id FROM geofences WHERE id = ?", (gid,)).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Geofence not found")
        tariff_mode = body.tariff_mode.strip().lower()
        if tariff_mode not in {"flat", "tou"}:
            raise HTTPException(status_code=400, detail="tariff_mode must be 'flat' or 'tou'")
        try:
            tou_json = _normalize_tou_json(body.tou_config_json)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid tou_config_json: {exc}")

        now = _utc_now_iso()
        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                conn.execute(
                    """
                    UPDATE geofences SET
                        name = ?, latitude = ?, longitude = ?, radius = ?, updated_at = ?,
                        cost_per_unit = ?, session_fee = ?, billing_type = ?,
                        tariff_mode = ?, tou_config_json = ?
                    WHERE id = ?
                    """,
                    (
                        body.name.strip(),
                        body.latitude,
                        body.longitude,
                        body.radius,
                        now,
                        body.cost_per_unit,
                        body.session_fee,
                        body.billing_type,
                        tariff_mode,
                        tou_json,
                        gid,
                    ),
                )
                conn.commit()
        row = conn.execute("SELECT * FROM geofences WHERE id = ?", (gid,)).fetchone()
        return _serialize_geofence(row)

    @app.delete("/api/geofences/{gid}")
    async def api_delete_geofence(
        gid: int,
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        existing = conn.execute("SELECT id FROM geofences WHERE id = ?", (gid,)).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Geofence not found")
        async with DB_WRITE_LOCK:
            with DB_THREAD_LOCK:
                conn.execute("UPDATE charging_processes SET geofence_id = NULL WHERE geofence_id = ?", (gid,))
                conn.execute("UPDATE drives SET start_geofence_id = NULL WHERE start_geofence_id = ?", (gid,))
                conn.execute("UPDATE drives SET end_geofence_id = NULL WHERE end_geofence_id = ?", (gid,))
                conn.execute("DELETE FROM geofences WHERE id = ?", (gid,))
                conn.commit()
        return {"deleted": True, "id": gid}

    # ------------------------------------------------------------------
    # Battery & Temperature Efficiency
    # ------------------------------------------------------------------

    @app.get("/api/battery/health")
    def api_battery_health(
        car_id: int = Query(default=1, ge=1),
        ma_window: int = Query(default=5),
        include_cold: bool = Query(default=False),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        if ma_window not in {5, 10}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="ma_window must be 5 or 10")
        return analytics.get_battery_health(
            conn,
            car_id=car_id,
            timezone=_get_tz(conn),
            ma_window=ma_window,
            include_cold=include_cold,
        )

    @app.get("/api/battery/soc-comparison")
    def api_battery_soc_comparison(
        days: int = Query(default=7, ge=1, le=90),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_soc_comparison(conn, days=days, car_id=car_id, timezone=_get_tz(conn))

    @app.get("/api/efficiency/temperature")
    def api_temperature_efficiency(
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_temperature_efficiency(conn, car_id=car_id)

    @app.get("/api/battery/monthly-efficiency")
    def api_battery_monthly_efficiency(
        months: int = Query(default=12, ge=1, le=60),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_monthly_efficiency(
            conn, car_id=car_id, timezone=_get_tz(conn), months=months
        )

    @app.get("/api/battery/regen-savings")
    def api_battery_regen_savings(
        days: int = Query(default=365),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        if days not in {0, 30, 90, 365}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="days must be one of 30, 90, 365, or 0 (all)",
            )
        return analytics.get_regen_savings(conn, car_id=car_id, days=days)

    @app.get("/api/battery/regen-breakdowns")
    def api_battery_regen_breakdowns(
        months: int = Query(default=12, ge=1, le=60),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_regen_breakdowns(
            conn, car_id=car_id, timezone=_get_tz(conn), months=months
        )

    # ------------------------------------------------------------------
    # Footprint & Parked Drain
    # ------------------------------------------------------------------

    @app.get("/api/footprint/heatmap")
    def api_footprint_heatmap(
        max_cells: int = Query(default=5000, ge=1, le=20000),
        compact: bool = Query(default=False),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        cache_dir = Path(cfg.db_path).resolve().parent / "cache"
        return analytics.get_footprint_heatmap(
            conn,
            max_cells=max_cells,
            compact=compact,
            cache_dir=cache_dir,
            car_id=car_id,
        )

    @app.get("/api/footprint/tracks")
    def api_footprint_tracks(
        days: int = Query(default=90, ge=0, le=3650),
        max_points: int = Query(default=5000, ge=500, le=15000),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        cache_dir = Path(cfg.db_path).resolve().parent / "cache"
        return analytics.get_footprint_tracks(
            conn,
            car_id=car_id,
            days=days,
            max_points_total=max_points,
            timezone=_get_tz(conn),
            cache_dir=cache_dir,
        )

    @app.get("/api/footprint/places")
    def api_footprint_places(
        car_id: int = Query(default=1, ge=1),
        limit: int = Query(default=20, ge=1, le=100),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_footprint_places(conn, car_id=car_id, limit=limit, timezone=_get_tz(conn))

    @app.get("/api/drain/parked")
    def api_parked_drain(
        car_id: int = Query(default=1, ge=1),
        days: int = Query(default=30, ge=0, le=3650),
        limit: int = Query(default=0, ge=0, le=5000),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_parked_drain(
            conn, car_id=car_id, limit=limit, days=days, timezone=_get_tz(conn)
        )

    # ------------------------------------------------------------------
    # Reports & OTA
    # ------------------------------------------------------------------

    @app.get("/api/reports/summary")
    def api_reports_summary(
        car_id: int = Query(default=1, ge=1),
        year: int | None = Query(default=None, ge=2010, le=2100),
        month: int | None = Query(default=None, ge=1, le=12),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_summary_report(
            conn, car_id=car_id, year=year, month=month, timezone=_get_tz(conn)
        )

    @app.get("/api/updates")
    def api_updates(
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_updates_timeline(conn, car_id=car_id, timezone=_get_tz(conn))

    @app.get("/api/ota/local-image/{filename}")
    def api_get_ota_local_image(filename: str) -> Response:
        images_dir = ota_notes.get_ota_images_dir(cfg.db_path)
        target = ota_notes.resolve_safe_local_image(filename, images_dir)
        if target is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found")
        return Response(
            content=target.read_bytes(),
            media_type=ota_notes.media_type_for_filename(filename),
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @app.get("/api/ota/image")
    async def api_proxy_ota_image(url: str = Query(..., min_length=8)) -> Response:
        if not ota_notes.is_allowed_image_url(url):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Host not allowed")
        images_dir = ota_notes.get_ota_images_dir(cfg.db_path)

        def _fetch() -> tuple[bytes, str] | None:
            local_path = ota_notes.archive_image_locally(url, images_dir)
            if local_path and local_path.startswith(ota_notes.LOCAL_IMG_PREFIX):
                fname = local_path[len(ota_notes.LOCAL_IMG_PREFIX):]
                fp = ota_notes.resolve_safe_local_image(fname, images_dir)
                if fp is not None:
                    return fp.read_bytes(), ota_notes.media_type_for_filename(fname)
            return None

        result = await asyncio.to_thread(_fetch)
        if result is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image fetch failed")
        content, mt = result
        return Response(
            content=content,
            media_type=mt,
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @app.post("/api/ota/sync-official")
    async def api_sync_official_ota_notes(
        car_id: int = Query(default=1, ge=1),
        force: int = Query(default=0, ge=0, le=1),
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            c = get_conn(cfg.db_path)
            try:
                return ota_notes.sync_official_release_notes(
                    c,
                    db_path=cfg.db_path,
                    car_id=car_id,
                    overwrite_existing_official=bool(force),
                )
            finally:
                c.close()

        return await asyncio.to_thread(_run)

    @app.post("/api/ota/prearchive")
    async def api_prearchive_ota_notes(
        car_id: int = Query(default=1, ge=1),
        force: int = Query(default=0, ge=0, le=1),
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            c = get_conn(cfg.db_path)
            try:
                return ota_notes.prearchive_all_versions(
                    c,
                    db_path=cfg.db_path,
                    car_id=car_id,
                    force=bool(force),
                )
            finally:
                c.close()

        return await asyncio.to_thread(_run)

    @app.get("/api/ota/{version:path}/notes")
    async def api_get_ota_notes(
        version: str,
        refresh: int = Query(default=0, ge=0, le=1),
        car_id: int | None = Query(default=None, ge=1),
        prev_version: str | None = Query(default=None),
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            c = get_conn(cfg.db_path)
            try:
                return ota_notes.fetch_or_get_ota_notes(
                    c,
                    version=version,
                    refresh=bool(refresh),
                    db_path=cfg.db_path,
                    car_id=car_id,
                    prev_version=prev_version,
                )
            finally:
                c.close()

        return await asyncio.to_thread(_run)

    @app.put("/api/ota/{version:path}/notes")
    async def api_save_ota_custom_note(
        version: str,
        body: OtaCustomNotePayload,
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        async with DB_WRITE_LOCK:
            try:
                return ota_notes.save_ota_custom_note(conn, version=version, custom_note=body.custom_note)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    # ------------------------------------------------------------------
    # Settings (AMap Key + securityJsCode + web_key + Mapbox)
    # ------------------------------------------------------------------

    @app.get("/api/settings")
    def api_get_settings(
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return _read_public_settings(conn, cfg.db_path)

    @app.put("/api/settings")
    async def api_update_settings(
        body: SettingsUpdatePayload,
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        if "new_car_usable_kwh" in body.model_fields_set and body.new_car_usable_kwh is not None:
            if not (30.0 <= float(body.new_car_usable_kwh) <= 150.0):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="new_car_usable_kwh must be between 30 and 150 (or null to clear)",
                )
        updates = body.model_dump(exclude_none=True)
        async with DB_WRITE_LOCK:
            if "new_car_usable_kwh" in body.model_fields_set:
                cal_val = (
                    round(float(body.new_car_usable_kwh), 2)
                    if body.new_car_usable_kwh is not None
                    else None
                )
                set_setting(conn, "new_car_usable_kwh", cal_val, is_secret=False, db_path=cfg.db_path)
                updates.pop("new_car_usable_kwh", None)
            for key, val in updates.items():
                if key in SECRET_SETTING_KEYS:
                    str_val = str(val).strip()
                    if not str_val:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"密钥字段 {key} 不可为空；如需清除请使用专用清除按钮",
                        )
                    set_setting(conn, key, str_val, is_secret=True, db_path=cfg.db_path)
                    if key == "amap_web_key":
                        set_setting(conn, "amap_web_key_last_error", "", is_secret=False, db_path=cfg.db_path)
                elif key in PUBLIC_SETTING_KEYS:
                    set_setting(conn, key, val, is_secret=False, db_path=cfg.db_path)
        return _read_public_settings(conn, cfg.db_path)

    @app.delete("/api/settings/secret/{key}")
    async def api_clear_secret_setting(
        key: str,
        admin: dict[str, Any] = Depends(_require_admin),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        clean_key = str(key or "").strip()
        if clean_key not in SECRET_SETTING_KEYS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported secret setting key: {clean_key}",
            )
        async with DB_WRITE_LOCK:
            set_setting(conn, clean_key, "", is_secret=True, db_path=cfg.db_path)
            if clean_key == "amap_web_key":
                set_setting(conn, "amap_web_key_last_error", "", is_secret=False, db_path=cfg.db_path)
        return _read_public_settings(conn, cfg.db_path)

    @app.get("/api/settings/map")
    def api_get_map_settings(
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return {
            "map_provider": get_setting(conn, "map_provider", "amap", db_path=cfg.db_path),
            "amap_key": _safe_get_secret(conn, "amap_key", cfg.db_path),
            "amap_security_code": _safe_get_secret(conn, "amap_security_code", cfg.db_path),
            "mapbox_token": _safe_get_secret(conn, "mapbox_token", cfg.db_path),
            "osm_nominatim_enabled": bool(
                get_setting(conn, "osm_nominatim_enabled", False, db_path=cfg.db_path)
            ),
        }

    # ------------------------------------------------------------------
    # Collector Control
    # ------------------------------------------------------------------

    @app.get("/api/collector/status")
    def api_collector_status(user: str = Depends(_require_user)) -> dict[str, Any]:
        collector = get_collector()
        if collector is None:
            raise HTTPException(status_code=503, detail="Collector not initialized")
        return collector.get_status()

    @app.post("/api/collector/toggle")
    async def api_collector_toggle(
        body: CollectorTogglePayload,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        collector = get_collector()
        if collector is None:
            raise HTTPException(status_code=503, detail="Collector not initialized")
        return await collector.set_enabled(body.enabled)

    @app.post("/api/collector/token")
    async def api_collector_token(
        body: CollectorTokenPayload,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        collector = get_collector()
        if collector is None:
            raise HTTPException(status_code=503, detail="Collector not initialized")
        cleaned = (body.refresh_token or "").strip()
        if not cleaned:
            raise HTTPException(
                status_code=400,
                detail="Refresh Token 不能为空；如需清除请使用专用清除按钮",
            )
        try:
            return await collector.verify_and_set_refresh_token(cleaned, region=body.region)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/collector/token")
    async def api_collector_token_clear(
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        collector = get_collector()
        if collector is None:
            raise HTTPException(status_code=503, detail="Collector not initialized")
        return await collector.clear_refresh_token()

    @app.get("/api/collector/logs")
    def api_collector_logs(
        limit: int = Query(default=100, ge=1, le=1000),
        category: str = Query(default="all"),
        level: str | None = Query(default=None),
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        collector = get_collector()
        if collector is None:
            raise HTTPException(status_code=503, detail="Collector not initialized")
        return {
            "items": collector.get_logs(limit=limit, category=category, level=level),
            "counts": collector.get_log_counts(),
        }

    # ------------------------------------------------------------------
    # Web Push Notifications (RFC 8291 + VAPID, config in data/push_config.json)
    # ------------------------------------------------------------------

    @app.get("/api/push/config")
    def api_push_get_config(
        request: Request,
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        cur_ep = request.headers.get("X-Push-Endpoint")
        raw_hint = request.headers.get("X-Device-Hint")
        cur_hint = unquote(raw_hint).strip()[:100] if raw_hint else None
        return notifier.get_public_config(current_endpoint=cur_ep, current_device_hint=cur_hint)

    @app.post("/api/push/subscribe")
    def api_push_subscribe(
        body: PushSubscribePayload,
        request: Request,
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        ua = request.headers.get("User-Agent", "")
        try:
            return notifier.subscribe(
                {"endpoint": body.endpoint, "keys": body.keys},
                device_label=body.device_label,
                device_hint=body.device_hint,
                user_agent=ua,
                username=user,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/push/unsubscribe")
    def api_push_unsubscribe(
        body: PushUnsubscribePayload,
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        return notifier.unsubscribe(body.endpoint)

    @app.delete("/api/push/subscriptions/{sub_id}")
    def api_push_delete_subscription(
        sub_id: str,
        request: Request,
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        cur_ep = request.headers.get("X-Push-Endpoint")
        res = notifier.delete_subscription(sub_id, current_endpoint=cur_ep)
        if not res.get("removed"):
            raise HTTPException(status_code=404, detail="未找到对应推送订阅设备")
        return res

    @app.patch("/api/push/subscriptions/{sub_id}")
    def api_push_update_subscription_alias(
        sub_id: str,
        body: PushAliasPayload,
        request: Request,
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        cur_ep = request.headers.get("X-Push-Endpoint")
        res = notifier.update_subscription_alias(sub_id, body.alias, current_endpoint=cur_ep)
        if res is None:
            raise HTTPException(status_code=404, detail="未找到对应推送订阅设备")
        return res

    @app.post("/api/push/subscriptions/{sub_id}/test")
    async def api_push_test_subscription(
        sub_id: str,
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        collector = get_collector()
        v_state = None
        bat_lvl = None
        if collector is not None:
            st = collector.get_status()
            v_state = st.get("state")
            bat_lvl = getattr(collector, "_last_battery_level", None)
        res = await asyncio.to_thread(
            notifier.send_test_to_subscription,
            sub_id,
            vehicle_state=v_state,
            battery_level=bat_lvl,
        )
        if res is None:
            raise HTTPException(status_code=404, detail="未找到对应推送订阅设备")
        return res

    @app.put("/api/push/rules")
    def api_push_update_rules(
        body: PushRulesPayload,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        try:
            return notifier.update_rules(body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/push/test")
    async def api_push_test(
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        notifier = _get_or_init_notifier()
        collector = get_collector()
        v_state = None
        bat_lvl = None
        if collector is not None:
            st = collector.get_status()
            v_state = st.get("state")
            bat_lvl = getattr(collector, "_last_battery_level", None)
        return await asyncio.to_thread(
            notifier.send_test,
            vehicle_state=v_state,
            battery_level=bat_lvl,
        )

    # ------------------------------------------------------------------
    # Data Center: Import, Whitelisted Streaming Export, Safe Hot Backup
    # ------------------------------------------------------------------

    @app.post("/api/data/import")
    async def api_data_import(
        request: Request,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        content_type = request.headers.get("content-type", "").lower()
        temp_file: Path | None = None
        thin_stationary = True

        try:
            if "multipart/form-data" in content_type:
                form = await request.form()
                upload = form.get("file")
                if upload is None or not hasattr(upload, "read"):
                    raise HTTPException(status_code=400, detail="Missing uploaded dump file")
                thin_raw = str(form.get("thin_stationary", "true")).strip().lower()
                thin_stationary = thin_raw not in {"0", "false", "no", "off"}
                filename = str(getattr(upload, "filename", "dump.sql") or "dump.sql")
                suffix = ".sql.gz" if filename.lower().endswith(".gz") else ".sql"
                fd, tmp_path = tempfile.mkstemp(prefix="tp_import_", suffix=suffix)
                os.close(fd)
                temp_file = Path(tmp_path)
                with temp_file.open("wb") as out_fh:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        out_fh.write(chunk)
                dump_path = temp_file
            else:
                payload = await request.json()
                raw_path = str(payload.get("dump_path") or "").strip()
                if not raw_path:
                    raise HTTPException(status_code=400, detail="dump_path is required")
                thin_stationary = bool(payload.get("thin_stationary", True))
                dump_path = Path(raw_path).expanduser().resolve()
                if not dump_path.exists() or not dump_path.is_file():
                    raise HTTPException(status_code=404, detail=f"Dump file not found: {dump_path}")

            return await asyncio.to_thread(
                import_teslamate_dump,
                dump_path,
                cfg.db_path,
                thin_stationary,
            )
        finally:
            if temp_file is not None and temp_file.exists():
                try:
                    temp_file.unlink()
                except OSError:
                    pass

    @app.get("/api/data/export/{table}")
    def api_data_export(
        table: str,
        format: str = Query(default="csv", pattern="^(csv|json)$"),
        user: str = Depends(_require_user),
    ) -> StreamingResponse:
        table_clean = table.strip().lower()
        if table_clean not in EXPORTABLE_TABLES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Table '{table}' is not allowed for export",
            )

        if format == "json":
            def _json_stream() -> Iterator[bytes]:
                conn = get_conn(cfg.db_path)
                try:
                    cur = conn.execute(f"SELECT * FROM {table_clean}")
                    yield b"["
                    first = True
                    while True:
                        rows = cur.fetchmany(500)
                        if not rows:
                            break
                        for r in rows:
                            obj = dict(r)
                            if table_clean == "cars" and obj.get("vin"):
                                obj["vin"] = "[REDACTED]"
                            prefix = b"" if first else b","
                            first = False
                            yield prefix + json.dumps(obj, ensure_ascii=False).encode("utf-8")
                    yield b"]"
                finally:
                    conn.close()

            return StreamingResponse(
                _json_stream(),
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{table_clean}.json"'},
            )

        def _csv_stream() -> Iterator[bytes]:
            conn = get_conn(cfg.db_path)
            try:
                cur = conn.execute(f"SELECT * FROM {table_clean}")
                col_names = [desc[0] for desc in (cur.description or [])]
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(col_names)
                yield buf.getvalue().encode("utf-8")
                buf.seek(0)
                buf.truncate(0)

                vin_idx = col_names.index("vin") if (table_clean == "cars" and "vin" in col_names) else -1
                while True:
                    rows = cur.fetchmany(500)
                    if not rows:
                        break
                    for r in rows:
                        vals = list(r)
                        if vin_idx >= 0 and vals[vin_idx]:
                            vals[vin_idx] = "[REDACTED]"
                        writer.writerow(vals)
                    yield buf.getvalue().encode("utf-8")
                    buf.seek(0)
                    buf.truncate(0)
            finally:
                conn.close()

        return StreamingResponse(
            _csv_stream(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{table_clean}.csv"'},
        )

    def _get_or_init_backup_manager() -> BackupManager:
        mgr = getattr(app.state, "backup_manager", None)
        if mgr is None:
            notifier = getattr(app.state, "notifier", None)
            mgr = BackupManager(cfg.db_path, notifier=notifier)
            app.state.backup_manager = mgr
        return mgr

    @app.get("/api/backup/config")
    def api_backup_get_config(
        user: str = Depends(_require_user),
    ) -> dict[str, Any]:
        return _get_or_init_backup_manager().get_status_payload()

    @app.put("/api/backup/config")
    def api_backup_update_config(
        body: BackupConfigPayload,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        mgr = _get_or_init_backup_manager()
        try:
            mgr.update_config(body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return mgr.get_status_payload()

    @app.delete("/api/backup/files/{filename}")
    def api_backup_delete_file(
        filename: str,
        admin: dict[str, Any] = Depends(_require_admin),
    ) -> dict[str, Any]:
        mgr = _get_or_init_backup_manager()
        try:
            return mgr.delete_snapshot(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except BackupBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/data/backup")
    async def api_data_backup(admin: dict[str, Any] = Depends(_require_admin)) -> dict[str, Any]:
        mgr = _get_or_init_backup_manager()
        try:
            result = await asyncio.to_thread(mgr.run_manual_backup)
            return result
        except BackupBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except InsufficientDiskSpaceError as exc:
            raise HTTPException(status_code=507, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ------------------------------------------------------------------
    # Module 1: Sleep/Wake Audit, Access Self-Proof & Drain Diagnostics
    # ------------------------------------------------------------------

    @app.get("/api/audit/timeline")
    def api_audit_timeline(
        hours: int | None = Query(default=None, ge=1, le=720),
        days: int | None = Query(default=None, ge=1, le=30),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        resolved_hours = int(hours) if hours is not None else (int(days) * 24 if days is not None else 24)
        resolved_hours = max(1, min(resolved_hours, 720))
        return analytics.get_state_timeline(conn, hours=resolved_hours, car_id=car_id, timezone=_get_tz(conn))

    @app.get("/api/audit/access-stats")
    def api_audit_access_stats(
        hours: int = Query(default=24, ge=1, le=720),
        filter_mode: str = Query(default="all"),
        limit: int = Query(default=200, ge=10, le=1000),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_access_stats(
            conn,
            hours=hours,
            timezone=_get_tz(conn),
            filter_mode=filter_mode,
            limit=limit,
        )

    @app.get("/api/audit/diagnostics")
    def api_audit_diagnostics(
        days: int = Query(default=7, ge=1, le=90),
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_drain_diagnostics(conn, days=days, car_id=car_id, timezone=_get_tz(conn))

    # ------------------------------------------------------------------
    # Module 2: P1 Lightweight Analytics & System DB Stats
    # ------------------------------------------------------------------

    @app.get("/api/analytics/speed-efficiency")
    def api_speed_efficiency(
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_speed_efficiency(conn, car_id=car_id)

    @app.get("/api/analytics/charge-soc-distribution")
    def api_charge_soc_distribution(
        car_id: int = Query(default=1, ge=1),
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_charge_soc_distribution(conn, car_id=car_id)

    @app.get("/api/system/db-stats")
    def api_system_db_stats(
        user: str = Depends(_require_user),
        conn: Any = Depends(_get_db_conn),
    ) -> dict[str, Any]:
        return analytics.get_database_stats(conn, db_path=cfg.db_path)

    # ------------------------------------------------------------------
    # Frontend Static Assets & SPA Fallback
    # ------------------------------------------------------------------

    project_root = Path(__file__).resolve().parent.parent
    frontend_dir = project_root / "frontend"
    if frontend_dir.exists() and frontend_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="frontend-static")

        @app.get("/manifest.json", include_in_schema=False)
        def serve_manifest() -> Response:
            manifest_file = frontend_dir / "manifest.json"
            if manifest_file.exists():
                return FileResponse(
                    str(manifest_file),
                    media_type="application/manifest+json",
                    headers={"Cache-Control": "no-cache"},
                )
            raise HTTPException(status_code=404, detail="manifest.json not found")

        @app.get("/sw.js", include_in_schema=False)
        def serve_service_worker() -> Response:
            sw_file = frontend_dir / "sw.js"
            if sw_file.exists():
                return FileResponse(
                    str(sw_file),
                    media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
                )
            raise HTTPException(status_code=404, detail="sw.js not found")

        @app.get("/apple-touch-icon.png", include_in_schema=False)
        def serve_apple_touch_icon() -> Response:
            icon_file = frontend_dir / "icons" / "apple-touch-icon.png"
            if not icon_file.exists():
                icon_file = frontend_dir / "apple-touch-icon.png"
            if icon_file.exists():
                return FileResponse(str(icon_file), media_type="image/png")
            raise HTTPException(status_code=404, detail="apple-touch-icon.png not found")

        @app.get("/favicon.svg", include_in_schema=False)
        def serve_favicon_svg() -> Response:
            fav_file = frontend_dir / "favicon.svg"
            if fav_file.exists():
                return FileResponse(str(fav_file), media_type="image/svg+xml")
            raise HTTPException(status_code=404, detail="favicon.svg not found")

        @app.get("/", include_in_schema=False)
        def serve_index() -> Response:
            index_file = frontend_dir / "index.html"
            if index_file.exists():
                return FileResponse(
                    str(index_file),
                    headers={
                        "Cache-Control": "no-cache, no-store, must-revalidate",
                        "Pragma": "no-cache",
                        "Expires": "0",
                    },
                )
            return JSONResponse({"service": "Tesla Pulse API"})

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str) -> Response:
            if full_path.startswith("api/") or full_path == "api":
                raise HTTPException(status_code=404, detail="API endpoint not found")
            candidate = (frontend_dir / full_path).resolve()
            if (
                str(candidate).startswith(str(frontend_dir.resolve()))
                and candidate.exists()
                and candidate.is_file()
            ):
                return FileResponse(str(candidate))
            index_file = frontend_dir / "index.html"
            if index_file.exists():
                return FileResponse(
                    str(index_file),
                    headers={
                        "Cache-Control": "no-cache, no-store, must-revalidate",
                        "Pragma": "no-cache",
                        "Expires": "0",
                    },
                )
            raise HTTPException(status_code=404, detail="Not found")

    return app


app = create_app()
