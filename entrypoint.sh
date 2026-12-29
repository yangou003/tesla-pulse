#!/usr/bin/env bash
set -euo pipefail

APP_PORT="${APP_PORT:-8090}"
PUID="${PUID:-}"
PGID="${PGID:-}"

mkdir -p /data

if [ "$(id -u)" -eq 0 ] && [ -n "${PUID}" ] && [ -n "${PGID}" ]; then
    chown -R "${PUID}:${PGID}" /data
    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid="${PUID}" --regid="${PGID}" --clear-groups \
            uvicorn backend.main:app \
            --host 0.0.0.0 \
            --port "${APP_PORT}" \
            --proxy-headers \
            --forwarded-allow-ips='*'
    fi
fi

exec uvicorn backend.main:app \
    --host 0.0.0.0 \
    --port "${APP_PORT}" \
    --proxy-headers \
    --forwarded-allow-ips='*'
