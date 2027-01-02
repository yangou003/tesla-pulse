from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from backend.config import decrypt_secret
from backend.database import DB_THREAD_LOCK

TESSIE_ZH_URL_TEMPLATE = "https://zh.stats.tessie.com/versions/{version}"
TESLA_OFFICIAL_US_URL = (
    "https://www.tesla.com/ownersmanual/modely/en_us/GUID-2263C1A1-4D87-4243-9F70-7D28E5B32AE2.html"
)
TESLA_OFFICIAL_CN_URL = "https://www.tesla.cn/support/software-updates"
TESLA_AUTH_ENDPOINTS = {
    "cn": ("https://auth.tesla.cn/oauth2/v3/token", "https://owner-api.vn.cloud.tesla.cn"),
    "global": ("https://auth.tesla.com/oauth2/v3/token", "https://owner-api.teslamotors.com"),
}
FETCH_TIMEOUT_SEC = 8
IMG_TIMEOUT_SEC = 12
LOCAL_IMG_PREFIX = "/api/ota/local-image/"
PROXY_IMG_PREFIX = "/api/ota/image?url="
TESSIE_TOTAL_BUDGET_SEC = 10.0

_ALLOWED_IMG_HOSTS = (
    "assets.tessie.com",
    "stats.tessie.com",
    "tessie.com",
    "vehicle-files.prd.cnn1.vn.cloud.tesla.cn",
    "tesla.cn",
    "tesla.com",
    "teslamotors.com",
    "storage.googleapis.com",
    "cloudfront.net",
    "imagedelivery.net",
)
_SAFE_IMG_FILENAME_RE = re.compile(r"^[a-f0-9]{64}\.(?:png|jpg|jpeg|webp|gif)$")

_CN_DATE_RE = re.compile(r"发布于\s*(\d{4}年\d{1,2}月\d{1,2}日)")
_CN_DATE_FALLBACK_RE = re.compile(r"(\d{4}年\d{1,2}月\d{1,2}日)")
_ISO_DATE_RE = re.compile(r"(\d{4}[-/]\d{1,2}[-/]\d{1,2})")
_VERSION_IN_URL_RE = re.compile(r"/versions/([0-9]+(?:\.[0-9]+)+)")
_UNPUBLISHED_RE = re.compile(r"版本说明尚未发布|尚未发布说明|No release notes", re.IGNORECASE)
_INCLUDED_PREFIX_RE = re.compile(r"^(?:包括|包含|引入于|Included\s+in)\s*", re.IGNORECASE)
_GENERIC_MINOR_TITLE_RE = re.compile(
    r"(?:小修小补|改善安保|安全改进|安全修复|安全性改进|错误修复|轻微修复|minor\s*fixes?|bug\s*fixes?|security\s*(?:fixes?|improvements?))",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _clean_version(raw: str | None) -> str:
    if not raw:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    return s.split()[0].strip().lstrip("vV").strip()


def parse_tesla_version(ver: str | None) -> tuple[int, ...]:
    """Parse a Tesla firmware version string (including hash suffixes) into an int tuple."""
    cleaned = _clean_version(ver)
    if not cleaned:
        return ()
    nums: list[int] = []
    for part in cleaned.split("."):
        m = re.match(r"(\d+)", part)
        if not m:
            break
        nums.append(int(m.group(1)))
    return tuple(nums)


def _version_tuple(ver: str) -> tuple[int, ...]:
    return parse_tesla_version(ver)


def compare_tesla_versions(
    a: str | tuple[int, ...] | None,
    b: str | tuple[int, ...] | None,
) -> int:
    """Compare two Tesla multi-segment versions by zero-padded integer tuples.

    Returns -1 if a < b, 0 if a == b, +1 if a > b.
    """
    ta = a if isinstance(a, tuple) else parse_tesla_version(a)
    tb = b if isinstance(b, tuple) else parse_tesla_version(b)
    max_len = max(len(ta), len(tb))
    if max_len == 0:
        return 0
    pa = ta + (0,) * (max_len - len(ta))
    pb = tb + (0,) * (max_len - len(tb))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def resolve_prev_installed_version(
    conn: sqlite3.Connection,
    version: str,
    car_id: int | None = None,
) -> str | None:
    """Look up the immediately preceding installed firmware version for the same vehicle."""
    clean_target = _clean_version(version)
    if not clean_target:
        return None
    try:
        if car_id is not None:
            rows = conn.execute(
                """
                SELECT car_id, version, start_date
                FROM updates
                WHERE car_id = ? AND version IS NOT NULL
                ORDER BY start_date DESC, id DESC
                """,
                (int(car_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT car_id, version, start_date
                FROM updates
                WHERE version IS NOT NULL
                ORDER BY start_date DESC, id DESC
                """
            ).fetchall()
    except sqlite3.OperationalError:
        return None

    matched_idx: int | None = None
    matched_car_id: int | None = None
    for idx, r in enumerate(rows):
        if _clean_version(str(r["version"] or "")) == clean_target:
            matched_idx = idx
            matched_car_id = int(r["car_id"]) if r["car_id"] is not None else None
            break

    if matched_idx is None:
        return None

    for r in rows[matched_idx + 1 :]:
        if matched_car_id is not None and r["car_id"] is not None and int(r["car_id"]) != matched_car_id:
            continue
        prev_clean = _clean_version(str(r["version"] or ""))
        if prev_clean and prev_clean != clean_target:
            return prev_clean
    return None


def classify_ota_highlights(
    highlights: list[dict[str, Any]],
    current_version: str,
    prev_version: str | None = None,
) -> list[dict[str, Any]]:
    """Tag each OTA highlight with `is_earlier_bundle` using cross-version interval rules.

    - When `prev_version` is known and `prev_version < current_version`:
      - Expand all sections with `prev_version < section_version <= current_version`.
      - Collapse all sections with `section_version <= prev_version`.
      - Same-branch minor upgrade fallback: if strict interval is empty, expand the closest
        1 section in `current_version`'s main branch (or closest <= current_version) so the
        modal body is never blank.
    - When `prev_version` is absent (first record):
      - Expand sections matching `current_version`'s major.minor branch, collapse older ones
        (with non-empty fallback).
    - Non-standard / unparseable section headings are kept expanded gracefully.
    """
    if not highlights:
        return []

    cur_t = parse_tesla_version(current_version)
    prev_t = parse_tesla_version(prev_version) if prev_version else ()

    tagged: list[tuple[dict[str, Any], tuple[int, ...], bool]] = []
    use_interval = bool(cur_t and prev_t and compare_tesla_versions(prev_t, cur_t) < 0)

    for item in highlights:
        copied = dict(item)
        sec_raw = str(copied.get("included_in") or "").strip()
        sec_t = parse_tesla_version(sec_raw) if sec_raw else ()
        if not cur_t or not sec_t:
            is_earlier = False
        elif use_interval:
            cmp_prev = compare_tesla_versions(sec_t, prev_t)
            cmp_cur = compare_tesla_versions(sec_t, cur_t)
            if cmp_prev > 0 and cmp_cur <= 0:
                is_earlier = False
            elif cmp_prev <= 0:
                is_earlier = True
            else:
                # Out-of-order / newer than current_version: keep visible rather than hiding
                is_earlier = False
        else:
            if len(cur_t) >= 2 and len(sec_t) >= 2 and sec_t[:2] == cur_t[:2]:
                is_earlier = False
            else:
                is_earlier = True
        copied["is_earlier_bundle"] = is_earlier
        tagged.append((copied, sec_t, is_earlier))

    # Non-empty fallback (e.g. same-branch minor patch upgrade 2026.26.200.11 -> 2026.26.300.12)
    if cur_t and all(is_ear for _, _, is_ear in tagged):
        best_sec_t: tuple[int, ...] | None = None
        if len(cur_t) >= 2:
            same_branch = [st for _, st, _ in tagged if len(st) >= 2 and st[:2] == cur_t[:2]]
            for st in same_branch:
                if best_sec_t is None or compare_tesla_versions(st, best_sec_t) > 0:
                    best_sec_t = st
        if best_sec_t is None:
            le_cur = [st for _, st, _ in tagged if st and compare_tesla_versions(st, cur_t) <= 0]
            pool = le_cur if le_cur else [st for _, st, _ in tagged if st]
            for st in pool:
                if best_sec_t is None or compare_tesla_versions(st, best_sec_t) > 0:
                    best_sec_t = st
        if best_sec_t is not None:
            new_tagged: list[tuple[dict[str, Any], tuple[int, ...], bool]] = []
            for copied, sec_t, is_ear in tagged:
                if sec_t and compare_tesla_versions(sec_t, best_sec_t) == 0:
                    copied["is_earlier_bundle"] = False
                    new_tagged.append((copied, sec_t, False))
                else:
                    new_tagged.append((copied, sec_t, is_ear))
            tagged = new_tagged
        else:
            for copied, _, _ in tagged:
                copied["is_earlier_bundle"] = False
            return [c for c, _, _ in tagged]

    primary = [c for c, _, is_ear in tagged if not is_ear]
    earlier = [c for c, _, is_ear in tagged if is_ear]
    return primary + earlier


def _fallback_version_chain(clean_ver: str) -> list[str]:
    parts = [p for p in clean_ver.split(".") if p]
    chain: list[str] = []
    while len(parts) > 2:
        parts.pop()
        candidate = ".".join(parts)
        if candidate and candidate != clean_ver and candidate not in chain:
            chain.append(candidate)
    return chain


def _major_minor_version(clean_ver: str) -> str | None:
    parts = [p for p in clean_ver.split(".") if p]
    if len(parts) >= 2:
        return f"{parts[0]}.{parts[1]}"
    return None


def _extract_version_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = _VERSION_IN_URL_RE.search(str(url))
    return m.group(1) if m else None


def _is_generic_minor_only(highlights: list[dict[str, Any]]) -> bool:
    if len(highlights) != 1:
        return False
    title = str(highlights[0].get("title") or "").strip()
    return bool(title and _GENERIC_MINOR_TITLE_RE.search(title))


def _normalize_inline(text: str) -> str:
    cleaned = html.unescape(text or "").replace("\xa0", " ")
    return re.sub(r"[ \t\r\f\v]+", " ", cleaned).strip()


def _extract_release_date(raw_html: str) -> str | None:
    for rx, limit in ((_CN_DATE_RE, len(raw_html)), (_CN_DATE_FALLBACK_RE, 40000), (_ISO_DATE_RE, 20000)):
        m = rx.search(raw_html[:limit])
        if m:
            return _normalize_inline(m.group(1))
    return None


def ensure_ota_schema(conn: sqlite3.Connection) -> None:
    """Idempotently ensure extra metadata columns exist on ota_release_notes."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ota_release_notes)").fetchall()}
    with DB_THREAD_LOCK:
        if "source" not in cols:
            conn.execute("ALTER TABLE ota_release_notes ADD COLUMN source TEXT")
        if "fallback_version" not in cols:
            conn.execute("ALTER TABLE ota_release_notes ADD COLUMN fallback_version TEXT")
        conn.commit()


# ---------------------------------------------------------------------------
# Permanent Local Image Archival (/data/ota_images/{sha256}.{ext})
# ---------------------------------------------------------------------------

def get_ota_images_dir(db_path: str | Path | None = None) -> Path | None:
    if not db_path:
        return None
    raw = str(db_path)
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    return Path(raw).expanduser().resolve().parent / "ota_images"


def _is_forbidden_ip(host: str) -> bool:
    """Return True if host is a literal private, loopback, link-local, or reserved IP."""
    if not host or host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def is_allowed_image_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if _is_forbidden_ip(host):
        return False
    return any(host == h or host.endswith("." + h) for h in _ALLOWED_IMG_HOSTS)


def _image_url_hash(url: str) -> str:
    """Hash URL without expiring query signature so re-fetches reuse the exact archived file."""
    parsed = urllib.parse.urlparse(url)
    canonical = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _detect_image_ext(content_type: str, data: bytes, url_path: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct or data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if "webp" in ct or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return ".webp"
    if "jpeg" in ct or "jpg" in ct or data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if "gif" in ct or data[:4] == b"GIF8":
        return ".gif"
    low_path = (url_path or "").lower()
    for ext in (".png", ".webp", ".jpg", ".jpeg", ".gif"):
        if low_path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".png"


def _download_binary(url: str, timeout: int = IMG_TIMEOUT_SEC) -> tuple[bytes, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
    }
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host.endswith("tessie.com"):
        headers["Referer"] = "https://zh.stats.tessie.com/"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if final_url and not is_allowed_image_url(final_url):
            raise ValueError("Redirected to disallowed image host")
        ct = str(resp.headers.get("Content-Type") or "")
        data = resp.read(10 * 1024 * 1024)  # 10 MB cap per image
        return data, ct


def archive_image_locally(
    url: str | None,
    images_dir: Path | None,
    timeout: int = IMG_TIMEOUT_SEC,
) -> str | None:
    """Download an OTA image into local persistent storage and return its API path."""
    if not url or not is_allowed_image_url(url) or images_dir is None:
        return None
    if str(url).startswith(LOCAL_IMG_PREFIX):
        return str(url)

    digest = _image_url_hash(url)
    try:
        images_dir.mkdir(parents=True, exist_ok=True)
        for ext in (".png", ".jpg", ".webp", ".gif"):
            existing = images_dir / f"{digest}{ext}"
            if existing.is_file() and existing.stat().st_size > 100:
                return f"{LOCAL_IMG_PREFIX}{existing.name}"

        data, content_type = _download_binary(url, timeout=timeout)
        if not data or len(data) < 100:
            return None
        parsed = urllib.parse.urlparse(url)
        ext = _detect_image_ext(content_type, data, parsed.path)
        target = images_dir / f"{digest}{ext}"
        tmp_path = images_dir / f".{digest}.{os.getpid()}.tmp"
        tmp_path.write_bytes(data)
        os.replace(str(tmp_path), str(target))
        return f"{LOCAL_IMG_PREFIX}{target.name}"
    except Exception:
        return None


def resolve_safe_local_image(filename: str, images_dir: Path | None) -> Path | None:
    if images_dir is None or not _SAFE_IMG_FILENAME_RE.match(filename or ""):
        return None
    candidate = (images_dir / filename).resolve()
    try:
        if candidate.parent != images_dir.resolve():
            return None
    except Exception:
        return None
    return candidate if candidate.is_file() else None


def media_type_for_filename(filename: str) -> str:
    low = (filename or "").lower()
    if low.endswith(".png"):
        return "image/png"
    if low.endswith(".webp"):
        return "image/webp"
    if low.endswith(".gif"):
        return "image/gif"
    return "image/jpeg"


# ---------------------------------------------------------------------------
# Tesla China Official /release_notes API
# ---------------------------------------------------------------------------

def _exchange_refresh_token(refresh_token: str, region: str = "cn", timeout: int = FETCH_TIMEOUT_SEC) -> str:
    token_url, _ = TESLA_AUTH_ENDPOINTS.get(region, TESLA_AUTH_ENDPOINTS["cn"])
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "client_id": "ownerapi",
            "refresh_token": refresh_token,
            "scope": "openid email offline_access",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
        return str(payload.get("access_token") or "")


def _fetch_official_release_notes_json(
    access_token: str,
    eid: int | str,
    region: str = "cn",
    timeout: int = 12,
) -> tuple[int, dict[str, Any]]:
    _, api_base = TESLA_AUTH_ENDPOINTS.get(region, TESLA_AUTH_ENDPOINTS["cn"])
    url = f"{api_base}/api/1/vehicles/{eid}/release_notes?language=zh-CN"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return int(getattr(resp, "status", 200) or 200), data
    except urllib.error.HTTPError as exc:
        return int(exc.code), {}


def _normalize_official_items(
    raw_items: list[dict[str, Any]],
    images_dir: Path | None,
) -> tuple[list[dict[str, Any]], int]:
    """Normalize Tesla official release_notes entries and archive images locally."""
    normalized: list[dict[str, Any]] = []
    archived_count = 0
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = _normalize_inline(str(item.get("title") or ""))
        if not title:
            continue
        subtitle = _normalize_inline(str(item.get("subtitle") or ""))
        raw_desc = str(item.get("description") or "").replace("\r\n", "\n").strip()
        cust_ver = _clean_version(str(item.get("customer_version") or ""))

        dark_url = str(item.get("image_url") or "").strip() or None
        light_url = str(item.get("light_image_url") or "").strip() or None

        local_dark = archive_image_locally(dark_url, images_dir) if dark_url else None
        local_light = archive_image_locally(light_url, images_dir) if light_url else None
        if local_dark:
            archived_count += 1
        if local_light and local_light != local_dark:
            archived_count += 1

        normalized.append(
            {
                "title": title,
                "subtitle": subtitle,
                "included_in": cust_ver,
                "description": raw_desc,
                "image_url": local_dark or local_light or "",
                "light_image_url": local_light or local_dark or "",
                "dark_image_url": local_dark or local_light or "",
            }
        )
    return normalized, archived_count


def _upsert_ota_cache_row(
    conn: sqlite3.Connection,
    *,
    version: str,
    title: str,
    release_date: str | None,
    highlights: list[dict[str, Any]],
    source_url: str,
    source: str,
    is_fallback: bool,
    fallback_version: str | None,
) -> None:
    if not highlights:
        return
    ensure_ota_schema(conn)
    now = _utc_now_iso()
    highlights_json = json.dumps(highlights, ensure_ascii=False)
    with DB_THREAD_LOCK:
        conn.execute(
            """
            INSERT INTO ota_release_notes (
                version, title, release_date, highlights_json,
                source_url, fetched_at, is_fallback, source, fallback_version, custom_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(version) DO UPDATE SET
                title = excluded.title,
                release_date = COALESCE(excluded.release_date, ota_release_notes.release_date),
                highlights_json = excluded.highlights_json,
                source_url = excluded.source_url,
                fetched_at = excluded.fetched_at,
                is_fallback = excluded.is_fallback,
                source = excluded.source,
                fallback_version = excluded.fallback_version,
                custom_note = ota_release_notes.custom_note
            """,
            (
                version,
                title,
                release_date,
                highlights_json,
                source_url,
                now,
                1 if is_fallback else 0,
                source,
                fallback_version,
            ),
        )
        conn.commit()


def _proxy_tessie_images(highlights: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map external Tessie image URLs to local lazy-caching proxy endpoint without blocking JSON response."""
    out: list[dict[str, Any]] = []
    for item in highlights:
        it = dict(item)
        raw_img = str(it.get("image_url") or "").strip()
        if raw_img.startswith(LOCAL_IMG_PREFIX) or raw_img.startswith(PROXY_IMG_PREFIX):
            pass
        elif raw_img.startswith("http") and is_allowed_image_url(raw_img):
            proxied = f"{PROXY_IMG_PREFIX}{urllib.parse.quote(raw_img, safe='')}"
            it["image_url"] = proxied
            it["light_image_url"] = proxied
            it["dark_image_url"] = proxied
        else:
            it["image_url"] = ""
            it["light_image_url"] = ""
            it["dark_image_url"] = ""
        out.append(it)
    return out


def _is_official_candidate_version(clean_ver: str) -> bool:
    """Return True if version is recent enough to plausibly belong to the official Tesla CN bundle."""
    vt = _version_tuple(clean_ver)
    if len(vt) < 2:
        return True
    return vt[:2] >= (2026, 14)


def sync_official_release_notes(
    conn: sqlite3.Connection,
    db_path: str | Path | None = None,
    car_id: int = 1,
    overwrite_existing_official: bool = False,
) -> dict[str, Any]:
    """Fetch official Tesla release notes, archive all dark/light images locally,
    split bundled items by customer_version to matching installed versions in `updates`,
    and never overwrite already-archived older official versions unless explicitly forced."""
    ensure_ota_schema(conn)
    car = conn.execute("SELECT id, eid FROM cars WHERE id = ? LIMIT 1", (car_id,)).fetchone()
    if car is None:
        car = conn.execute("SELECT id, eid FROM cars ORDER BY id LIMIT 1").fetchone()
    if car is None or not car["eid"]:
        return {"ok": False, "status_code": 0, "error": "未找到车辆 eid", "versions": [], "archived_images": 0}

    eid = car["eid"]
    rt_row = conn.execute("SELECT value FROM app_settings WHERE key = 'tesla_refresh_token'").fetchone()
    reg_row = conn.execute("SELECT value FROM app_settings WHERE key = 'collector_region'").fetchone()
    region = str(reg_row["value"]).strip().lower() if reg_row and reg_row["value"] else "cn"
    if region not in TESLA_AUTH_ENDPOINTS:
        region = "cn"

    if rt_row is None or not rt_row["value"]:
        return {"ok": False, "status_code": 0, "error": "未配置 Tesla Refresh Token", "versions": [], "archived_images": 0}

    try:
        rt = decrypt_secret(str(rt_row["value"]), db_path=db_path)
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": f"Token 解密失败: {type(exc).__name__}", "versions": [], "archived_images": 0}

    try:
        access_token = _exchange_refresh_token(rt, region=region)
        if not access_token:
            return {"ok": False, "status_code": 401, "error": "获取 access_token 失败", "versions": [], "archived_images": 0}
        status_code, payload = _fetch_official_release_notes_json(access_token, eid, region=region)
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": f"官方接口请求失败: {exc}", "versions": [], "archived_images": 0}

    if status_code != 200:
        return {"ok": False, "status_code": status_code, "error": f"官方接口返回 HTTP {status_code}", "versions": [], "archived_images": 0}

    resp_obj = payload.get("response") if isinstance(payload, dict) else {}
    raw_items = resp_obj.get("release_notes") if isinstance(resp_obj, dict) else []
    if not isinstance(raw_items, list) or not raw_items:
        return {"ok": False, "status_code": 200, "error": "官方接口未返回发行说明条目", "versions": [], "archived_images": 0}

    deployed_ver = _clean_version(str(resp_obj.get("deployed_version") or ""))
    images_dir = get_ota_images_dir(db_path)
    all_items, archived_images = _normalize_official_items(raw_items, images_dir)
    if not all_items:
        return {"ok": False, "status_code": 200, "error": "发行说明条目解析为空", "versions": [], "archived_images": 0}

    # Helper to protect already-archived older official versions (permanent add-only)
    def _should_skip_existing_official(ver: str) -> bool:
        if overwrite_existing_official:
            return False
        row = conn.execute(
            "SELECT source, highlights_json FROM ota_release_notes WHERE version = ?",
            (ver,),
        ).fetchone()
        if row is None:
            return False
        return str(row["source"] or "") == "tesla_official" and bool(_parse_highlights_json(row["highlights_json"]))

    # Group by exact customer_version
    grouped: dict[str, list[dict[str, Any]]] = {}
    for it in all_items:
        ver_key = it.get("included_in") or deployed_ver
        if ver_key:
            grouped.setdefault(ver_key, []).append(it)

    saved_versions: list[str] = []
    skipped_versions: list[str] = []

    # 1. Save deployed_ver with same-branch items as primary and earlier branches tagged is_earlier_bundle=True
    if deployed_ver:
        if _should_skip_existing_official(deployed_ver):
            skipped_versions.append(deployed_ver)
        else:
            dep_mm = _version_tuple(deployed_ver)[:2]
            primary_items: list[dict[str, Any]] = []
            earlier_items: list[dict[str, Any]] = []
            for it in all_items:
                iv = _version_tuple(str(it.get("included_in") or deployed_ver))
                copied = dict(it)
                if len(dep_mm) == 2 and len(iv) >= 2 and iv[:2] == dep_mm:
                    copied["is_earlier_bundle"] = False
                    primary_items.append(copied)
                else:
                    copied["is_earlier_bundle"] = True
                    earlier_items.append(copied)
            combined = primary_items + earlier_items if primary_items else all_items
            _upsert_ota_cache_row(
                conn,
                version=deployed_ver,
                title=f"{deployed_ver} 官方发行说明",
                release_date=None,
                highlights=combined,
                source_url=TESLA_OFFICIAL_CN_URL,
                source="tesla_official",
                is_fallback=False,
                fallback_version=None,
            )
            saved_versions.append(deployed_ver)

    # 2. Save each exact official customer_version row (never overwrite existing older official row)
    for ver_key, items in grouped.items():
        if ver_key == deployed_ver:
            continue
        if _should_skip_existing_official(ver_key):
            skipped_versions.append(ver_key)
            continue
        _upsert_ota_cache_row(
            conn,
            version=ver_key,
            title=f"{ver_key} 官方发行说明",
            release_date=None,
            highlights=items,
            source_url=TESLA_OFFICIAL_CN_URL,
            source="tesla_official",
            is_fallback=False,
            fallback_version=None,
        )
        saved_versions.append(ver_key)

    # 3. Distribute official branch items to matching installed versions in `updates`
    #    e.g. 2026.14.12 + 2026.14.3 -> 2026.14.13; 2026.26.6 -> 2026.26.200.11
    installed_rows = conn.execute("SELECT DISTINCT version FROM updates WHERE version IS NOT NULL").fetchall()
    installed_vers = sorted(
        {_clean_version(str(r["version"])) for r in installed_rows if _clean_version(str(r["version"]))},
        key=_version_tuple,
        reverse=True,
    )
    for inst_ver in installed_vers:
        if inst_ver == deployed_ver or inst_ver in grouped:
            continue
        inst_vt = _version_tuple(inst_ver)
        if len(inst_vt) < 2:
            continue
        inst_mm = inst_vt[:2]
        matched_items: list[dict[str, Any]] = []
        for it in all_items:
            inc_ver = str(it.get("included_in") or "").strip()
            inc_vt = _version_tuple(inc_ver)
            if len(inc_vt) >= 2 and inc_vt[:2] == inst_mm and inc_vt <= inst_vt:
                copied = dict(it)
                copied["is_earlier_bundle"] = False
                matched_items.append(copied)
        if not matched_items:
            continue
        if _should_skip_existing_official(inst_ver):
            skipped_versions.append(inst_ver)
            continue
        _upsert_ota_cache_row(
            conn,
            version=inst_ver,
            title=f"{inst_ver} 官方发行说明",
            release_date=None,
            highlights=matched_items,
            source_url=TESLA_OFFICIAL_CN_URL,
            source="tesla_official",
            is_fallback=False,
            fallback_version=None,
        )
        saved_versions.append(inst_ver)

    return {
        "ok": True,
        "status_code": 200,
        "deployed_version": deployed_ver,
        "total_items": len(all_items),
        "archived_images": archived_images,
        "versions": saved_versions,
        "skipped_versions": skipped_versions,
    }


# ---------------------------------------------------------------------------
# Tessie Chinese Fallback Parser (with image extraction + local archival)
# ---------------------------------------------------------------------------

class _TessieReleaseNotesParser(HTMLParser):
    """Parse exact zh.stats.tessie.com `<div class="release-note ...">` blocks including images."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._title_parts: list[str] = []

        self._note_depth = 0
        self._in_h3 = False
        self._in_p = False
        self._in_li = False
        self._p_is_muted = False
        self._buf: list[str] = []

        self._cur_title: str = ""
        self._cur_included_in: str = ""
        self._cur_image_url: str = ""
        self._cur_paragraphs: list[str] = []
        self._cur_bullets: list[str] = []

        self.highlights: list[dict[str, str]] = []
        self._seen_keys: set[tuple[str, str]] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").lower().split())

        if t == "title":
            self._in_title = True

        if t == "div":
            if self._note_depth == 0 and "release-note" in classes:
                self._note_depth = 1
                self._cur_title = ""
                self._cur_included_in = ""
                self._cur_image_url = ""
                self._cur_paragraphs = []
                self._cur_bullets = []
                self._buf = []
                return
            if self._note_depth > 0:
                self._note_depth += 1
                return

        if self._note_depth == 0:
            return

        if t == "img" and not self._cur_image_url:
            src = attr_map.get("src", "").strip()
            if src.startswith("http"):
                self._cur_image_url = src
        elif t == "h3":
            self._in_h3 = True
            self._buf = []
        elif t == "p":
            self._in_p = True
            self._p_is_muted = "text-muted" in classes
            self._buf = []
        elif t == "li":
            self._in_li = True
            self._buf = []
        elif t == "br" and (self._in_p or self._in_li):
            self._buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        if self._note_depth == 0:
            return

        if t == "h3" and self._in_h3:
            self._in_h3 = False
            self._cur_title = _normalize_inline("".join(self._buf))
            self._buf = []
        elif t == "p" and self._in_p:
            self._in_p = False
            raw_text = "".join(self._buf)
            self._buf = []
            lines = [_normalize_inline(line) for line in raw_text.split("\n")]
            text = "\n".join(line for line in lines if line).strip()
            if not text:
                self._p_is_muted = False
                return
            if self._p_is_muted and not self._cur_included_in:
                cleaned_inc = _INCLUDED_PREFIX_RE.sub("", text).strip()
                if cleaned_inc:
                    self._cur_included_in = cleaned_inc
            else:
                self._cur_paragraphs.append(text)
            self._p_is_muted = False
        elif t == "li" and self._in_li:
            self._in_li = False
            raw_text = "".join(self._buf)
            self._buf = []
            lines = [_normalize_inline(line) for line in raw_text.split("\n")]
            text = "\n".join(line for line in lines if line).strip()
            if text:
                self._cur_bullets.append(text)
        elif t == "div":
            self._note_depth -= 1
            if self._note_depth == 0:
                self._flush_note()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._note_depth > 0 and (self._in_h3 or self._in_p or self._in_li):
            self._buf.append(data)

    def _flush_note(self) -> None:
        title = self._cur_title.strip()
        if not title:
            return
        included_in = self._cur_included_in.strip()
        desc_parts = list(self._cur_paragraphs)
        if self._cur_bullets:
            desc_parts.extend(f"- {b}" for b in self._cur_bullets)
        description = "\n".join(p for p in desc_parts if p).strip()
        key = (title.lower(), included_in.lower())
        if key in self._seen_keys:
            return
        self._seen_keys.add(key)
        self.highlights.append(
            {
                "title": title,
                "included_in": included_in,
                "description": description,
                "image_url": self._cur_image_url,
                "light_image_url": self._cur_image_url,
                "dark_image_url": self._cur_image_url,
            }
        )

    @property
    def page_title(self) -> str:
        return _normalize_inline("".join(self._title_parts))


def _parse_release_notes_html(raw_html: str, version: str) -> dict[str, Any]:
    parser = _TessieReleaseNotesParser()
    parser.feed(raw_html)
    parser.close()
    title = parser.page_title or f"{version} 版本更新说明"
    title = re.sub(r"\s*[-|–—]\s*Tessie.*$", "", title, flags=re.IGNORECASE).strip()
    return {
        "title": title or f"{version} 版本更新说明",
        "release_date": _extract_release_date(raw_html),
        "highlights": list(parser.highlights),
        "unpublished": bool(_UNPUBLISHED_RE.search(raw_html)),
    }


def _http_get_text(url: str, timeout: int = FETCH_TIMEOUT_SEC) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            raw = resp.read(2 * 1024 * 1024)
            charset = resp.headers.get_content_charset() or "utf-8"
            return status_code, raw.decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""


def _parse_highlights_json(highlights_raw: Any) -> list[dict[str, Any]]:
    if not isinstance(highlights_raw, str) or not highlights_raw.strip():
        return []
    try:
        parsed = json.loads(highlights_raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for item in parsed:
        if isinstance(item, dict) and str(item.get("title") or "").strip():
            out.append(
                {
                    "title": str(item.get("title") or "").strip(),
                    "subtitle": str(item.get("subtitle") or "").strip(),
                    "included_in": str(item.get("included_in") or "").strip(),
                    "description": str(item.get("description") or "").strip(),
                    "image_url": str(item.get("image_url") or "").strip(),
                    "light_image_url": str(item.get("light_image_url") or "").strip(),
                    "dark_image_url": str(item.get("dark_image_url") or "").strip(),
                    "is_earlier_bundle": bool(item.get("is_earlier_bundle")),
                }
            )
    return out


def _has_image_schema(highlights_raw: Any) -> bool:
    if not isinstance(highlights_raw, str) or not highlights_raw.strip():
        return False
    try:
        parsed = json.loads(highlights_raw)
    except Exception:
        return False
    if not isinstance(parsed, list) or not parsed:
        return False
    return isinstance(parsed[0], dict) and "image_url" in parsed[0]


def _build_response_from_row(
    row: sqlite3.Row | dict[str, Any],
    *,
    raw_version: str,
    cached: bool,
    prev_version: str | None = None,
    fallback_version: str | None = None,
    fallback_note: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    highlights = _parse_highlights_json(row["highlights_json"] if row else None)
    keys = row.keys() if hasattr(row, "keys") else []
    source = str(row["source"] or "") if "source" in keys and row["source"] else ""
    is_fb = bool(row["is_fallback"]) if row else False
    src_url = str(row["source_url"] or "") if row else ""
    if not source:
        source = "tessie_zh" if "zh.stats.tessie.com" in src_url else "tesla_official"

    if source == "tessie_zh" and highlights:
        highlights = _proxy_tessie_images(highlights)

    clean_row_ver = str(row["version"])
    clean_prev = _clean_version(prev_version) or None
    if highlights:
        highlights = classify_ota_highlights(highlights, clean_row_ver, clean_prev)

    resolved_fb_ver = fallback_version
    if not resolved_fb_ver and "fallback_version" in keys and row["fallback_version"]:
        resolved_fb_ver = str(row["fallback_version"])
    if is_fb and not resolved_fb_ver:
        url_ver = _extract_version_from_url(src_url)
        resolved_fb_ver = url_ver if url_ver and url_ver != clean_row_ver else _major_minor_version(clean_row_ver)

    if is_fb and not fallback_note:
        fallback_note = f"该维护小版本暂无完整独立说明，以下展示 {resolved_fb_ver or '主分支'} 主分支更新内容。"

    return {
        "version": clean_row_ver,
        "raw_version": raw_version,
        "prev_version": clean_prev,
        "title": row["title"],
        "release_date": row["release_date"],
        "highlights": highlights,
        "source": source,
        "source_url": src_url or TESSIE_ZH_URL_TEMPLATE.format(version=str(row["version"])),
        "fetched_at": row["fetched_at"],
        "is_fallback": is_fb,
        "fallback_version": resolved_fb_ver if is_fb else None,
        "fallback_note": fallback_note,
        "custom_note": row["custom_note"],
        "cached": cached,
        "fetched": bool(highlights),
        "official_url": TESLA_OFFICIAL_CN_URL,
        "official_urls": {
            "cn": TESLA_OFFICIAL_CN_URL,
            "us": TESLA_OFFICIAL_US_URL,
        },
        "error": error,
    }


def _archive_tessie_images(highlights: list[dict[str, Any]], images_dir: Path | None) -> list[dict[str, Any]]:
    if images_dir is None:
        return highlights
    out: list[dict[str, Any]] = []
    for item in highlights:
        it = dict(item)
        raw_img = str(it.get("image_url") or "").strip()
        if raw_img and raw_img.startswith("http"):
            local = archive_image_locally(raw_img, images_dir)
            if local:
                it["image_url"] = local
                it["light_image_url"] = local
                it["dark_image_url"] = local
        out.append(it)
    return out


def fetch_or_get_ota_notes(
    conn: sqlite3.Connection,
    version: str,
    refresh: bool = False,
    db_path: str | Path | None = None,
    car_id: int | None = None,
    prev_version: str | None = None,
) -> dict[str, Any]:
    """Retrieve OTA release notes:
    1. Valid cached row (official first; auto-upgrade legacy rows lacking image schema).
    2. Tesla China official `/release_notes` API (archives dark/light images locally).
    3. Tessie Chinese fallback (`zh.stats.tessie.com`) with minor-fix skip & local image archival.
    Never caches empty highlights; preserves custom_note across refreshes.
    """
    ensure_ota_schema(conn)
    raw_version = str(version or "").strip()
    clean_ver = _clean_version(raw_version)
    if not clean_ver:
        return {
            "version": "",
            "raw_version": raw_version,
            "prev_version": None,
            "title": None,
            "release_date": None,
            "highlights": [],
            "source": "none",
            "source_url": TESLA_OFFICIAL_CN_URL,
            "fetched_at": None,
            "is_fallback": False,
            "fallback_version": None,
            "fallback_note": None,
            "custom_note": None,
            "cached": False,
            "fetched": False,
            "official_url": TESLA_OFFICIAL_CN_URL,
            "official_urls": {"cn": TESLA_OFFICIAL_CN_URL, "us": TESLA_OFFICIAL_US_URL},
            "error": "版本号为空",
        }

    resolved_prev = _clean_version(prev_version) or resolve_prev_installed_version(conn, clean_ver, car_id=car_id)

    existing = conn.execute(
        """
        SELECT version, title, release_date, highlights_json, source_url,
               fetched_at, is_fallback, source, fallback_version, custom_note
        FROM ota_release_notes
        WHERE version = ?
        """,
        (clean_ver,),
    ).fetchone()

    existing_highlights = _parse_highlights_json(existing["highlights_json"]) if existing is not None else []
    existing_has_imgs = _has_image_schema(existing["highlights_json"]) if existing is not None else False
    existing_source = str(existing["source"] or "") if existing is not None else ""

    if existing is not None and not refresh and existing_highlights and existing_has_imgs:
        return _build_response_from_row(existing, raw_version=raw_version, cached=True, prev_version=resolved_prev)

    # Step 1: Try official Tesla /release_notes sync ONLY when explicitly refreshing
    #         or when requesting a recent version that plausibly belongs to the official bundle.
    if db_path and (refresh or (existing_source != "tesla_official" and _is_official_candidate_version(clean_ver))):
        sync_res = sync_official_release_notes(
            conn,
            db_path=db_path,
            overwrite_existing_official=bool(refresh),
        )
        if sync_res.get("ok"):
            updated = conn.execute(
                """
                SELECT version, title, release_date, highlights_json, source_url,
                       fetched_at, is_fallback, source, fallback_version, custom_note
                FROM ota_release_notes
                WHERE version = ?
                """,
                (clean_ver,),
            ).fetchone()
            if updated is not None and _parse_highlights_json(updated["highlights_json"]):
                return _build_response_from_row(updated, raw_version=raw_version, cached=False, prev_version=resolved_prev)

    # Step 2: Tessie Chinese fallback for older versions (text-only + lazy proxy images, hard 10s total budget)
    primary_url = TESSIE_ZH_URL_TEMPLATE.format(version=clean_ver)
    attempts: list[tuple[str, str, bool]] = [(clean_ver, primary_url, False)]
    for parent_ver in _fallback_version_chain(clean_ver):
        attempts.append((parent_ver, TESSIE_ZH_URL_TEMPLATE.format(version=parent_ver), True))

    deadline = time.monotonic() + TESSIE_TOTAL_BUDGET_SEC
    last_error: str | None = None
    exact_release_date: str | None = None
    exact_title: str | None = None
    parsed_result: dict[str, Any] | None = None
    used_url = primary_url
    used_fallback = False
    fallback_version: str | None = None
    fallback_note: str | None = None
    saved_minor_note: dict[str, Any] | None = None
    saved_minor_version: str | None = None
    saved_minor_parsed: dict[str, Any] | None = None
    saved_minor_url: str | None = None

    for idx, (target_ver, target_url, is_fb) in enumerate(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0.2:
            last_error = f"抓取超时（超过 {int(TESSIE_TOTAL_BUDGET_SEC)} 秒）"
            break
        req_timeout = max(1, min(FETCH_TIMEOUT_SEC, int(remaining) if remaining >= 1 else 1))
        has_more_parents = idx < len(attempts) - 1
        try:
            status_code, html_text = _http_get_text(target_url, timeout=req_timeout)
            if status_code == 200 and html_text:
                parsed = _parse_release_notes_html(html_text, target_ver)
                if not is_fb:
                    if parsed.get("release_date"):
                        exact_release_date = parsed["release_date"]
                    if parsed.get("title"):
                        exact_title = parsed["title"]
                if parsed["highlights"]:
                    if is_fb and has_more_parents and _is_generic_minor_only(parsed["highlights"]):
                        if saved_minor_note is None:
                            item = dict(parsed["highlights"][0])
                            if not item.get("included_in"):
                                item["included_in"] = target_ver
                            saved_minor_note = item
                            saved_minor_version = target_ver
                            saved_minor_parsed = dict(parsed)
                            saved_minor_url = target_url
                        continue

                    parsed_result = dict(parsed)
                    if is_fb and saved_minor_note is not None:
                        hl_list = list(parsed["highlights"])
                        minor_key = (
                            str(saved_minor_note.get("title") or "").strip().lower(),
                            str(saved_minor_note.get("included_in") or "").strip().lower(),
                        )
                        existing_keys = {
                            (
                                str(h.get("title") or "").strip().lower(),
                                str(h.get("included_in") or "").strip().lower(),
                            )
                            for h in hl_list
                        }
                        if minor_key not in existing_keys:
                            hl_list.insert(0, saved_minor_note)
                        parsed_result["highlights"] = hl_list

                    if is_fb and exact_release_date:
                        parsed_result["release_date"] = exact_release_date
                    if is_fb and exact_title:
                        parsed_result["title"] = exact_title
                    used_url = target_url
                    used_fallback = is_fb
                    if is_fb:
                        fallback_version = target_ver
                        if saved_minor_version and saved_minor_version != target_ver:
                            fallback_note = (
                                f"该维护小版本暂无完整独立说明，已置顶 {saved_minor_version} 维护说明，"
                                f"并回退展示 {target_ver} 主分支更新内容。"
                            )
                        else:
                            fallback_note = f"该维护小版本暂无单独说明，以下展示 {target_ver} 主分支更新内容。"
                    break
                last_error = f"{target_ver} 版本说明尚未发布" if parsed.get("unpublished") else f"页面未解析到更新项 ({target_ver})"
            else:
                last_error = f"HTTP {status_code} ({target_ver})"
        except Exception as exc:
            last_error = f"抓取失败: {exc}"

    if parsed_result is None and saved_minor_parsed is not None and saved_minor_url:
        parsed_result = saved_minor_parsed
        if exact_release_date:
            parsed_result["release_date"] = exact_release_date
        if exact_title:
            parsed_result["title"] = exact_title
        used_url = saved_minor_url
        used_fallback = True
        fallback_version = saved_minor_version
        fallback_note = f"该维护小版本暂无单独说明，以下展示 {saved_minor_version} 主分支更新内容。"

    if parsed_result is not None and parsed_result.get("highlights"):
        # Decouple text and image loading: return proxied URLs immediately so browser loads in parallel
        proxied_hl = _proxy_tessie_images(parsed_result["highlights"])
        _upsert_ota_cache_row(
            conn,
            version=clean_ver,
            title=parsed_result["title"],
            release_date=parsed_result["release_date"],
            highlights=proxied_hl,
            source_url=used_url,
            source="tessie_zh",
            is_fallback=used_fallback,
            fallback_version=fallback_version,
        )
        saved = conn.execute(
            """
            SELECT version, title, release_date, highlights_json, source_url,
                   fetched_at, is_fallback, source, fallback_version, custom_note
            FROM ota_release_notes
            WHERE version = ?
            """,
            (clean_ver,),
        ).fetchone()
        return _build_response_from_row(
            saved,
            raw_version=raw_version,
            cached=False,
            prev_version=resolved_prev,
            fallback_version=fallback_version,
            fallback_note=fallback_note,
        )

    if existing is not None and existing_highlights:
        return _build_response_from_row(
            existing,
            raw_version=raw_version,
            cached=True,
            prev_version=resolved_prev,
            error=last_error or "在线刷新失败，已保留历史缓存",
        )

    return {
        "version": clean_ver,
        "raw_version": raw_version,
        "prev_version": resolved_prev,
        "title": exact_title or f"{clean_ver} 版本更新说明",
        "release_date": exact_release_date,
        "highlights": [],
        "source": "none",
        "source_url": primary_url,
        "fetched_at": None,
        "is_fallback": False,
        "fallback_version": None,
        "fallback_note": "暂未在线获取到该版本的中文更新说明，可前往 Tessie 或特斯拉官方页面查看，也可添加个人备注。",
        "custom_note": existing["custom_note"] if existing is not None else None,
        "cached": False,
        "fetched": False,
        "official_url": TESLA_OFFICIAL_CN_URL,
        "official_urls": {"cn": TESLA_OFFICIAL_CN_URL, "us": TESLA_OFFICIAL_US_URL},
        "error": last_error or "在线抓取失败",
    }


def save_ota_custom_note(
    conn: sqlite3.Connection,
    version: str,
    custom_note: str | None,
) -> dict[str, Any]:
    ensure_ota_schema(conn)
    raw_version = str(version or "").strip()
    clean_ver = _clean_version(raw_version)
    if not clean_ver:
        raise ValueError("Invalid OTA version")

    cleaned_note = custom_note.strip() if isinstance(custom_note, str) and custom_note.strip() else None
    primary_url = TESSIE_ZH_URL_TEMPLATE.format(version=clean_ver)

    with DB_THREAD_LOCK:
        conn.execute(
            """
            INSERT INTO ota_release_notes (
                version, title, release_date, highlights_json,
                source_url, fetched_at, is_fallback, source, fallback_version, custom_note
            ) VALUES (?, ?, NULL, NULL, ?, NULL, 0, NULL, NULL, ?)
            ON CONFLICT(version) DO UPDATE SET
                custom_note = excluded.custom_note
            """,
            (clean_ver, f"{clean_ver} 版本更新说明", primary_url, cleaned_note),
        )
        conn.commit()

    saved = conn.execute(
        """
        SELECT version, title, release_date, highlights_json, source_url,
               fetched_at, is_fallback, source, fallback_version, custom_note
        FROM ota_release_notes
        WHERE version = ?
        """,
        (clean_ver,),
    ).fetchone()
    return _build_response_from_row(saved, raw_version=raw_version, cached=bool(_parse_highlights_json(saved["highlights_json"])))


def prearchive_all_versions(
    conn: sqlite3.Connection,
    db_path: str | Path | None = None,
    car_id: int = 1,
    force: bool = False,
) -> dict[str, Any]:
    """Pre-archive all installed OTA versions in `updates`:
    1) Sync & split official Tesla release notes (permanent images archived locally).
    2) For any remaining version without valid cached notes, fetch from Tessie (text + lazy proxy images).
    """
    ensure_ota_schema(conn)
    official_res = sync_official_release_notes(
        conn,
        db_path=db_path,
        car_id=car_id,
        overwrite_existing_official=bool(force),
    )

    rows = conn.execute(
        "SELECT version, MAX(start_date) AS latest_date FROM updates WHERE version IS NOT NULL GROUP BY version ORDER BY latest_date DESC"
    ).fetchall()
    seen: set[str] = set()
    versions: list[str] = []
    for r in rows:
        cv = _clean_version(str(r["version"]))
        if cv and cv not in seen:
            seen.add(cv)
            versions.append(cv)

    report: list[dict[str, Any]] = []
    for cv in versions:
        existing = conn.execute(
            "SELECT source, highlights_json FROM ota_release_notes WHERE version = ?",
            (cv,),
        ).fetchone()
        ex_hl = _parse_highlights_json(existing["highlights_json"]) if existing is not None else []
        ex_src = str(existing["source"] or "") if existing is not None else ""
        ex_ok = bool(ex_hl) and _has_image_schema(existing["highlights_json"]) if existing is not None else False

        if ex_ok and ex_src == "tesla_official":
            report.append({"version": cv, "source": "tesla_official", "count": len(ex_hl), "status": "official_ready", "error": None})
            continue
        if ex_ok and ex_src == "tessie_zh" and not force:
            report.append({"version": cv, "source": "tessie_zh", "count": len(ex_hl), "status": "cached", "error": None})
            continue

        # Fetch from Tessie (non-blocking image proxy)
        res = fetch_or_get_ota_notes(conn, version=cv, refresh=False, db_path=None)
        hl_count = len(res.get("highlights") or [])
        status_label = "fetched" if hl_count > 0 else "empty"
        if res.get("is_fallback") and hl_count > 0:
            status_label = f"fetched_fallback:{res.get('fallback_version')}"
        report.append(
            {
                "version": cv,
                "source": res.get("source") or "none",
                "count": hl_count,
                "status": status_label,
                "error": res.get("error"),
            }
        )

    return {
        "ok": True,
        "official": official_res,
        "total": len(report),
        "items": report,
    }
