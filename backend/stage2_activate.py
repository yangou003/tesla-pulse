from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from backend.database import get_setting, init_db, log_collector_event, set_setting

VALID_REGIONS: frozenset[str] = frozenset({"cn", "global"})
FORBIDDEN_TOKEN_KEYWORDS: tuple[str, ...] = (
    "error",
    "nil",
    "traceback",
    "exception",
    "undef",
    "undefined",
    "failed",
    "not found",
    "enoent",
)


def validate_refresh_token(raw_token: str) -> str:
    """Validate a Tesla Refresh Token read from stdin without ever echoing its value."""
    token = (raw_token or "").strip()
    if not token:
        raise ValueError("Refresh token is empty")
    if len(token) <= 20:
        raise ValueError("Refresh token length must be greater than 20 characters")
    if any(ch.isspace() for ch in token):
        raise ValueError("Refresh token must not contain whitespace or newlines")
    lower = token.lower()
    for kw in FORBIDDEN_TOKEN_KEYWORDS:
        if kw in lower:
            raise ValueError(f"Refresh token appears to contain an error keyword ('{kw}')")
    return token


def activate_stage2(
    *,
    db_path: str | Path,
    region: str = "cn",
    enable: bool = False,
    disable: bool = False,
    refresh_token: str | None = None,
) -> dict[str, Any]:
    """Silently persist encrypted Refresh Token, region, and collector_enabled flag.

    Never logs or returns plaintext token content.
    """
    reg = (region or "cn").strip().lower()
    if reg not in VALID_REGIONS:
        raise ValueError(f"Unsupported region '{region}'. Expected 'cn' or 'global'.")
    if enable and disable:
        raise ValueError("Cannot specify both --enable and --disable.")

    cleaned_token: str | None = None
    if refresh_token is not None:
        cleaned_token = validate_refresh_token(refresh_token)
    elif not disable:
        raise ValueError("Refresh token must be provided via stdin.")

    dst_path = Path(db_path).expanduser().resolve()
    conn = init_db(dst_path)
    try:
        set_setting(conn, "collector_region", reg, is_secret=False, db_path=dst_path)

        if cleaned_token is not None:
            set_setting(conn, "tesla_refresh_token", cleaned_token, is_secret=True, db_path=dst_path)
            set_setting(conn, "tesla_access_token", "", is_secret=True, db_path=dst_path)
            set_setting(conn, "tesla_token_expires_at", 0, is_secret=False, db_path=dst_path)

        if enable:
            set_setting(conn, "collector_enabled", True, is_secret=False, db_path=dst_path)
        elif disable:
            set_setting(conn, "collector_enabled", False, is_secret=False, db_path=dst_path)

        has_token = bool(get_setting(conn, "tesla_refresh_token", "", db_path=dst_path))
        collector_enabled = bool(get_setting(conn, "collector_enabled", False, db_path=dst_path))

        log_collector_event(
            conn,
            level="INFO",
            event_type="stage2_activate",
            state="online" if (collector_enabled and has_token) else "paused",
            message=(
                f"Stage 2 activation updated settings (region={reg}, "
                f"has_token={has_token}, collector_enabled={collector_enabled})"
            ),
            meta={
                "region": reg,
                "has_token": has_token,
                "collector_enabled": collector_enabled,
            },
        )

        return {
            "ok": True,
            "region": reg,
            "has_token": has_token,
            "collector_enabled": collector_enabled,
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Silently inject Tesla Refresh Token from stdin and persist Stage 2 collector activation. "
            "Token is strictly read from stdin and never accepted as a CLI argument."
        )
    )
    parser.add_argument(
        "--region",
        default="cn",
        choices=sorted(VALID_REGIONS),
        help="Tesla account region: cn or global (default: cn).",
    )
    state_grp = parser.add_mutually_exclusive_group()
    state_grp.add_argument(
        "--enable",
        action="store_true",
        help="Persist collector_enabled=true in app_settings.",
    )
    state_grp.add_argument(
        "--disable",
        action="store_true",
        help="Persist collector_enabled=false in app_settings.",
    )
    parser.add_argument(
        "--db",
        default="/data/tesla_pulse.db",
        help="SQLite database path (default: /data/tesla_pulse.db).",
    )
    args = parser.parse_args(argv)

    raw_stdin: str | None = None
    if not args.disable:
        raw_stdin = sys.stdin.read()
    elif not sys.stdin.isatty():
        peek = sys.stdin.read()
        if peek.strip():
            raw_stdin = peek

    try:
        result = activate_stage2(
            db_path=args.db,
            region=args.region,
            enable=bool(args.enable),
            disable=bool(args.disable),
            refresh_token=raw_stdin,
        )
    except Exception as exc:
        err_payload = {"ok": False, "error": str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
