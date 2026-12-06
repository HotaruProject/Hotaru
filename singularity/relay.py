from __future__ import annotations

import asyncio
import logging
import re
import socket
import ssl
import struct
import time
import urllib.parse
import zlib
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import hotaru as _hotaru_pkg
except Exception:
    _hotaru_pkg = None

try:
    from relay.firewall import trusted_scope
except Exception:
    trusted_scope = nullcontext

log = logging.getLogger("hotaru.singularity.relay")

HOTARU_RAW_DEVELOP_URL = (
    "https://raw.githubusercontent.com/HotaruProject/Hotaru/develop/singularity/assets/WebApp.jpg"
)
HOTARU_RAW_MAIN_URL = (
    "https://raw.githubusercontent.com/HotaruProject/Hotaru/main/singularity/assets/WebApp.jpg"
)
HOTARU_WEBAPP_PHOTO_URLS: tuple[str, ...] = (
    HOTARU_RAW_DEVELOP_URL,
    HOTARU_RAW_MAIN_URL,
)
LOCAL_WEBAPP_PHOTO_PATH = Path(__file__).resolve().parent / "assets" / "WebApp.jpg"

_CACHED_REMOTE_BANNER_URL: str | None = None
_LAST_REMOTE_CHECK_TS: float = 0.0


@dataclass(slots=True)
class SanctuaryAppState:
    registered: bool = False
    bot_id: int = 0
    bot_username: str = ""
    short_name: str = "dashboard"
    title: str = "Hotaru"
    app_link: str = ""
    last_tunnel_url: str = ""
    updated_at: int = 0


def _is_valid_image_bytes(data: bytes) -> bool:
    if len(data) < 512:
        return False
    return data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n")


def _https_request_sync(url: str, method: str, timeout: float) -> tuple[int, bytes]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return 0, b""
    host = parsed.hostname
    port = parsed.port or 443
    path_part = parsed.path or "/"
    if parsed.query:
        path_part = f"{path_part}?{parsed.query}"
    req_bytes = (
        f"{method} {path_part} HTTP/1.0\r\n"
        f"Host: {host}\r\n"
        "User-Agent: Hotaru-Singularity/1.0\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    with trusted_scope():
        tls_ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as raw_sock:
            with tls_ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
                tls_sock.sendall(req_bytes)
                buf = bytearray()
                limit = 65536 if method == "HEAD" else (2 * 1024 * 1024 + 65536)
                while len(buf) < limit:
                    chunk = tls_sock.recv(16384)
                    if not chunk:
                        break
                    buf.extend(chunk)
    sep = buf.find(b"\r\n\r\n")
    if sep < 0:
        return 0, b""
    first_line = bytes(buf[:sep]).split(b"\r\n", 1)[0].decode("iso-8859-1", errors="replace")
    parts = first_line.split(" ", 2)
    status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    body = b"" if method == "HEAD" else bytes(buf[sep + 4 : sep + 4 + 2 * 1024 * 1024])
    return status, body


def _fetch_url_bytes_sync(url: str, timeout: float = 3.5) -> bytes | None:
    try:
        status, payload = _https_request_sync(url, "GET", timeout)
        if status != 200:
            return None
        return payload if _is_valid_image_bytes(payload) else None
    except Exception:
        return None


def _probe_url_head_sync(url: str, timeout: float = 2.5) -> bool:
    try:
        status, _ = _https_request_sync(url, "HEAD", timeout)
        return status == 200
    except Exception:
        return False


def generate_fallback_png_640x360() -> bytes:
    width = 640
    height = 360
    rows: list[bytes] = []
    cx = width * 0.5
    cy = height * 0.5

    for y in range(height):
        row = bytearray(1 + width * 3)
        row[0] = 0
        dy = (y - cy) / 110.0
        for x in range(width):
            dx = (x - cx) / 110.0
            r2 = dx * dx + dy * dy * 2.4
            if r2 < 0.36:
                c = 4
            else:
                ring = max(0.0, 1.0 - abs(r2 - 0.52) * 3.8)
                disk = max(0.0, 1.0 - abs(dy) * 7.5) * max(0.0, 1.0 - r2 * 0.32)
                lum = min(1.0, ring * 0.85 + disk * 0.55)
                c = int(6 + lum * 225)
            idx = 1 + x * 3
            row[idx] = min(255, c)
            row[idx + 1] = min(255, int(c * 1.03))
            row[idx + 2] = min(255, int(c * 1.08) + 4)
        rows.append(bytes(row))

    raw_data = b"".join(rows)
    compressed = zlib.compress(raw_data, level=6)

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


async def resolve_cover_photo_bytes(allow_remote: bool = True) -> tuple[bytes, str]:
    with trusted_scope():
        if allow_remote:
            loop = asyncio.get_running_loop()
            for url in HOTARU_WEBAPP_PHOTO_URLS:
                fetched = await loop.run_in_executor(None, _fetch_url_bytes_sync, url, 3.0)
                if fetched is not None:
                    ext = "jpg" if fetched.startswith(b"\xff\xd8\xff") else "png"
                    return fetched, f"WebApp.{ext}"

        if LOCAL_WEBAPP_PHOTO_PATH.is_file():
            try:
                local_bytes = LOCAL_WEBAPP_PHOTO_PATH.read_bytes()
                if _is_valid_image_bytes(local_bytes):
                    ext = "jpg" if local_bytes.startswith(b"\xff\xd8\xff") else "png"
                    return local_bytes, f"WebApp.{ext}"
            except OSError:
                pass

        return generate_fallback_png_640x360(), "WebApp.png"


async def resolve_inline_banner_url(tunnel_url: str | None = None) -> str | None:
    global _CACHED_REMOTE_BANNER_URL, _LAST_REMOTE_CHECK_TS
    with trusted_scope():
        if _CACHED_REMOTE_BANNER_URL:
            return _CACHED_REMOTE_BANNER_URL

        now = time.monotonic()
        if now - _LAST_REMOTE_CHECK_TS >= 60.0:
            _LAST_REMOTE_CHECK_TS = now
            loop = asyncio.get_running_loop()
            for candidate in HOTARU_WEBAPP_PHOTO_URLS:
                ok = await loop.run_in_executor(None, _probe_url_head_sync, candidate, 2.0)
                if ok:
                    _CACHED_REMOTE_BANNER_URL = candidate
                    return candidate

        if tunnel_url and tunnel_url.startswith("https://") and LOCAL_WEBAPP_PHOTO_PATH.is_file():
            return f"{tunnel_url.rstrip('/')}/public/WebApp.jpg"
        return None


def get_sanctuary_app_state(state: Any | None) -> SanctuaryAppState:
    if state is None:
        return SanctuaryAppState()
    try:
        ns = state.namespace("singularity") if hasattr(state, "namespace") else None
        registered = False
        bot_id = 0
        bot_username = ""
        short_name = "dashboard"
        title = "Hotaru"
        app_link = ""
        last_url = ""
        updated_at = 0

        if ns is not None:
            registered = bool(ns.get("webapp_registered", False))
            raw_bid = ns.get("webapp_bot_id", 0)
            bot_id = int(raw_bid) if isinstance(raw_bid, int) or str(raw_bid).isdigit() else 0
            bot_username = str(ns.get("webapp_bot_username", "") or "").lstrip("@").strip()
            short_name = str(ns.get("webapp_short_name", "dashboard") or "dashboard").strip()
            title = str(ns.get("webapp_title", "Hotaru") or "Hotaru").strip()
            app_link = str(ns.get("webapp_link", "") or "").strip()
            last_url = str(ns.get("webapp_last_url", "") or "").strip()
            raw_ts = ns.get("webapp_updated_at", 0)
            updated_at = int(raw_ts) if isinstance(raw_ts, (int, float)) else 0

        if not registered and hasattr(state, "get_setting"):
            setting_reg = state.get_setting("singularity-webapp-registered")
            if isinstance(setting_reg, bool) and setting_reg:
                registered = True
            if not app_link:
                app_link = str(state.get_setting("singularity-webapp-link") or "").strip()

        return SanctuaryAppState(
            registered=registered,
            bot_id=bot_id,
            bot_username=bot_username,
            short_name=short_name or "dashboard",
            title=title or "Hotaru",
            app_link=app_link,
            last_tunnel_url=last_url,
            updated_at=updated_at,
        )
    except Exception as exc:
        log.debug("Failed to read sanctuary app state: %s", exc)
        return SanctuaryAppState()


def save_sanctuary_app_state(
    state: Any | None,
    *,
    registered: bool,
    bot_id: int = 0,
    bot_username: str = "",
    short_name: str = "dashboard",
    title: str = "Hotaru",
    app_link: str = "",
    last_tunnel_url: str = "",
) -> SanctuaryAppState:
    clean_bot = bot_username.lstrip("@").strip()
    clean_short = (short_name or "dashboard").strip()
    clean_title = (title or "Hotaru").strip()
    resolved_link = app_link.strip() or (
        f"https://t.me/{clean_bot}/{clean_short}" if (registered and clean_bot) else ""
    )
    now_sec = int(time.time())
    record = SanctuaryAppState(
        registered=bool(registered),
        bot_id=int(bot_id or 0),
        bot_username=clean_bot,
        short_name=clean_short,
        title=clean_title,
        app_link=resolved_link,
        last_tunnel_url=last_tunnel_url.strip(),
        updated_at=now_sec,
    )
    if state is None:
        return record
    try:
        if hasattr(state, "namespace"):
            ns = state.namespace("singularity")
            ns.set("webapp_registered", record.registered)
            ns.set("webapp_bot_id", record.bot_id)
            ns.set("webapp_bot_username", record.bot_username)
            ns.set("webapp_short_name", record.short_name)
            ns.set("webapp_title", record.title)
            ns.set("webapp_link", record.app_link)
            ns.set("webapp_last_url", record.last_tunnel_url)
            ns.set("webapp_updated_at", record.updated_at)
        if hasattr(state, "set_setting"):
            state.set_setting("singularity-webapp-registered", record.registered)
            state.set_setting("singularity-webapp-link", record.app_link)
    except Exception as exc:
        log.warning("Failed to persist sanctuary app state: %s", exc)
    return record


async def sync_all_accounts_menu_button(runtime: Any, tunnel_url: str) -> int:
    if not tunnel_url.startswith("https://"):
        return 0
    synced = 0
    cfg = getattr(runtime, "config", None)
    owner_id = getattr(runtime, "owner_id", None) or getattr(cfg, "owner_id", None)
    target_ids: set[int] = set()
    if owner_id:
        target_ids.add(int(owner_id))
    mgr = getattr(runtime, "account_manager", None)
    if mgr is not None and hasattr(mgr, "items"):
        for profile in mgr.items():
            if profile.enabled and profile.user_id:
                target_ids.add(int(profile.user_id))
    for uid in target_ids:
        try:
            if await update_bot_menu_button(runtime, uid, tunnel_url):
                synced += 1
        except Exception:
            pass
    return synced


async def update_bot_menu_button(runtime: Any, owner_id: int | None, tunnel_url: str) -> bool:
    if not tunnel_url.startswith("https://"):
        return False
    inline_mgr = getattr(runtime, "inline", None)
    bot_app = getattr(inline_mgr, "bot_app", None) if inline_mgr is not None else None
    app_obj = getattr(runtime, "app", None)
    legacy_bot = getattr(app_obj, "bot", None) if app_obj is not None else None

    try:
        with trusted_scope():
            if bot_app is not None and hasattr(bot_app, "mt_bots_set_bot_menu_button"):
                user_input: dict[str, Any] = {"_": "inputUserEmpty"}
                bot_mt = getattr(bot_app, "mt", None)
                if owner_id and bot_mt is not None:
                    ent = getattr(bot_mt, "entities", {}).get(("user", owner_id))
                    if isinstance(ent, dict) and ent.get("access_hash"):
                        user_input = {
                            "_": "inputUser",
                            "user_id": owner_id,
                            "access_hash": int(ent["access_hash"]),
                        }
                await bot_app.mt_bots_set_bot_menu_button(
                    user_id=user_input,
                    button={
                        "_": "botMenuButton",
                        "text": "Singularity",
                        "url": tunnel_url,
                    },
                )
                return True

            if legacy_bot is not None and hasattr(legacy_bot, "call"):
                await legacy_bot.call(
                    "bots.setBotMenuButton",
                    {
                        "user_id": {"_": "inputUserEmpty"},
                        "button": {
                            "_": "botMenuButton",
                            "text": "Singularity",
                            "url": tunnel_url,
                        },
                    },
                )
                return True
    except Exception as exc:
        log.debug("setBotMenuButton skipped: %s", exc)
    return False


async def sync_owner_menu_button(runtime: Any, tunnel_url: str) -> bool:
    count = await sync_all_accounts_menu_button(runtime, tunnel_url)
    return count > 0


WebAppDbState = SanctuaryAppState
get_webapp_db_state = get_sanctuary_app_state
save_webapp_db_state = save_sanctuary_app_state
