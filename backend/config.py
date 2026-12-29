from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover - optional in local minimal Python envs
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment,misc]


HAS_CRYPTOGRAPHY: bool = Fernet is not None

DEFAULT_RUNTIME_SETTINGS: dict[str, Any] = {
    # Map & Geocoding (AMap 2.0 + Mapbox + OSM fallback)
    "map_provider": "amap",
    "amap_key": "",
    "amap_security_code": "",
    "amap_web_key": "",
    "mapbox_token": "",
    "osm_nominatim_enabled": False,
    # Collector (Stage 1 strictly disabled by default)
    "collector_region": "cn",
    "collector_enabled": False,
    # Electricity tariff & ICE comparison defaults (CNY baseline)
    "default_electricity_rate": 0.52,
    "gas_price_per_liter": 7.8,
    "gas_consumption_l_per_100km": 8.5,
    "currency": "CNY",
    "currency_symbol": "¥",
    # Units & display
    "timezone": "Asia/Shanghai",
    "unit_of_length": "km",
    "unit_of_temperature": "C",
    "preferred_range": "rated",
    "unit_of_pressure": "bar",
}

_PROCESS_FALLBACK_KEY: bytes | None = None


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    return default


@dataclass(frozen=True)
class AppConfig:
    db_path: str = "/data/tesla_pulse.db"
    app_port: int = 8090
    auth_username: str = "admin"
    auth_password: str = ""
    jwt_secret: str = ""
    encryption_key: str = ""
    timezone: str = "Asia/Shanghai"
    collector_default_enabled: bool = False

    @classmethod
    def from_env(cls) -> AppConfig:
        port_raw = os.environ.get("APP_PORT", "8090").strip()
        try:
            app_port = int(port_raw)
        except ValueError:
            app_port = 8090

        return cls(
            db_path=os.environ.get("DB_PATH", "/data/tesla_pulse.db").strip() or "/data/tesla_pulse.db",
            app_port=app_port,
            auth_username=os.environ.get("AUTH_USERNAME", "admin").strip() or "admin",
            auth_password=os.environ.get("AUTH_PASSWORD", ""),
            jwt_secret=os.environ.get("JWT_SECRET", ""),
            encryption_key=os.environ.get("ENCRYPTION_KEY", "").strip(),
            timezone=os.environ.get("TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai",
            collector_default_enabled=_parse_bool(
                os.environ.get("COLLECTOR_DEFAULT_ENABLED"), default=False
            ),
        )


def get_default_runtime_settings() -> dict[str, Any]:
    """Return a fresh copy of the default runtime settings."""
    return dict(DEFAULT_RUNTIME_SETTINGS)


def _normalize_fernet_key(raw_key: bytes | str) -> bytes:
    """Normalize a user-provided key into a valid 32-byte URL-safe base64 Fernet key."""
    key_bytes = raw_key.encode("utf-8") if isinstance(raw_key, str) else raw_key
    key_bytes = key_bytes.strip()
    try:
        decoded = base64.urlsafe_b64decode(key_bytes)
        if len(decoded) == 32:
            return base64.urlsafe_b64encode(decoded)
    except Exception:
        pass
    digest = hashlib.sha256(key_bytes).digest()
    return base64.urlsafe_b64encode(digest)


def _generate_fernet_key() -> bytes:
    if Fernet is not None:
        return Fernet.generate_key()
    return base64.urlsafe_b64encode(os.urandom(32))


def get_or_create_encryption_key(
    db_path: str | Path | None = None,
    env_key: str | None = None,
) -> bytes:
    """Resolve Fernet key from explicit arg, ENCRYPTION_KEY env, or <db_dir>/.secret_key."""
    global _PROCESS_FALLBACK_KEY

    candidate = env_key if env_key is not None else os.environ.get("ENCRYPTION_KEY", "")
    if candidate and candidate.strip():
        return _normalize_fernet_key(candidate)

    resolved_db = str(db_path) if db_path is not None else AppConfig.from_env().db_path
    if resolved_db == ":memory:" or resolved_db.startswith("file::memory:"):
        if _PROCESS_FALLBACK_KEY is None:
            _PROCESS_FALLBACK_KEY = _generate_fernet_key()
        return _PROCESS_FALLBACK_KEY

    key_dir = Path(resolved_db).expanduser().resolve().parent
    key_file = key_dir / ".secret_key"

    if key_file.exists():
        stored = key_file.read_bytes().strip()
        if stored:
            return _normalize_fernet_key(stored)

    key_dir.mkdir(parents=True, exist_ok=True)
    new_key = _generate_fernet_key()
    fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_key + b"\n")
    finally:
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
    return new_key


def _require_fernet(
    key: bytes | str | None = None,
    db_path: str | Path | None = None,
) -> Any:
    if Fernet is None:
        raise RuntimeError(
            "cryptography package is required for Fernet encryption. "
            "Install dependencies via `pip install -r requirements.txt`."
        )
    resolved_key = (
        _normalize_fernet_key(key)
        if key is not None
        else get_or_create_encryption_key(db_path=db_path)
    )
    return Fernet(resolved_key)


def encrypt_secret(
    plaintext: str,
    key: bytes | str | None = None,
    db_path: str | Path | None = None,
) -> str:
    """Encrypt a secret string using Fernet and return a UTF-8 token."""
    fernet = _require_fernet(key=key, db_path=db_path)
    return fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(
    ciphertext: str,
    key: bytes | str | None = None,
    db_path: str | Path | None = None,
) -> str:
    """Decrypt a Fernet token back into plaintext."""
    fernet = _require_fernet(key=key, db_path=db_path)
    try:
        return fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt secret: invalid token or encryption key.") from exc
