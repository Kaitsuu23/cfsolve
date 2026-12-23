"""
session_cache.py — In-memory WAF session cache, keyed by origin (domain).

Session di-invalidate otomatis saat:
  1. TTL habis (default 25 menit, atau mengikuti expires cookie cf_clearance)
  2. Caller explicit memanggil invalidate() — misalnya setelah dapat 403

Thread/task-safe karena asyncio berjalan single-threaded per event-loop.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("bypass-cf.cache")

# Default TTL 25 menit (sama dengan referensi JS), override via env.
SESSION_TTL_S: int = int(os.getenv("SESSION_TTL_S", str(25 * 60)))


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Session:
    session_id: str
    origin: str
    cookies: dict[str, str]        # name -> value
    raw_cookies: list[dict[str, Any]]  # full playwright cookie objects
    headers: dict[str, str]
    user_agent: str
    cached_at: float               # time.time()
    expires_at: float              # time.time()
    solve_time_ms: int = 0

    @property
    def is_expired(self) -> bool:
        return time.time() > self.expires_at

    @property
    def remaining_s(self) -> float:
        return max(0.0, self.expires_at - time.time())

    def to_dict(self) -> dict[str, Any]:
        from datetime import datetime
        def _fmt(ts: float) -> str:
            return datetime.fromtimestamp(ts).strftime("%d %b %Y, %H:%M:%S")

        rem = round(self.remaining_s)
        hours, rem_s = divmod(rem, 3600)
        mins, secs   = divmod(rem_s, 60)
        if hours:
            remaining_fmt = f"{hours}j {mins}m {secs}s"
        elif mins:
            remaining_fmt = f"{mins}m {secs}s"
        else:
            remaining_fmt = f"{secs}s"

        return {
            "session_id":       self.session_id,
            "origin":           self.origin,
            "cached_at":        _fmt(self.cached_at),
            "expires_at":       _fmt(self.expires_at),
            "remaining_s":      round(self.remaining_s),   # tetap ada untuk frontend timer
            "remaining":        remaining_fmt,              # human-readable
            "cookie_count":     len(self.cookies),
            "has_cf_clearance": "cf_clearance" in self.cookies,
        }


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

_store: dict[str, Session] = {}  # origin -> Session


def _get_origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def set_session(url: str, data: dict[str, Any]) -> Session:
    """
    Simpan session ke cache.

    TTL diambil dari expires cookie cf_clearance jika ada,
    fallback ke SESSION_TTL_S.

    Parameters
    ----------
    url:
        URL target (hanya origin-nya yang dipakai sebagai cache key).
    data:
        Dict berisi: raw_cookies (list), cookies (dict), headers (dict),
        user_agent (str), solve_time_ms (int).
    """
    origin = _get_origin(url)
    now = time.time()

    # Cari expires dari cf_clearance cookie
    cf_cookie = next(
        (c for c in data.get("raw_cookies", []) if c.get("name") == "cf_clearance"),
        None,
    )

    expires_at = now + SESSION_TTL_S
    if cf_cookie and cf_cookie.get("expires", -1) > 0:
        # expires dari patchright dalam detik (Unix timestamp float)
        cookie_remaining = cf_cookie["expires"] - now - 60  # 60s buffer
        if cookie_remaining <= 0:
            logger.warning("cf_clearance already expired/expiring, not caching: %s", origin)
            # Kembalikan session sementara tanpa menyimpan ke store
            return Session(
                session_id=secrets.token_hex(4),
                origin=origin,
                cookies=data.get("cookies", {}),
                raw_cookies=data.get("raw_cookies", []),
                headers=data.get("headers", {}),
                user_agent=data.get("user_agent", ""),
                cached_at=now,
                expires_at=now,
                solve_time_ms=data.get("solve_time_ms", 0),
            )
        expires_at = now + min(cookie_remaining, SESSION_TTL_S)

    session = Session(
        session_id=secrets.token_hex(4),
        origin=origin,
        cookies=data.get("cookies", {}),
        raw_cookies=data.get("raw_cookies", []),
        headers=data.get("headers", {}),
        user_agent=data.get("user_agent", ""),
        cached_at=now,
        expires_at=expires_at,
        solve_time_ms=data.get("solve_time_ms", 0),
    )
    _store[origin] = session
    ttl_min = round(session.remaining_s / 60)
    logger.info(
        "Session cached: %s (id=%s, ttl=%dm, source=%s)",
        origin,
        session.session_id,
        ttl_min,
        "cookie.expires" if cf_cookie and cf_cookie.get("expires", -1) > 0 else "env",
    )
    return session


def get_session(url: str) -> Session | None:
    """Ambil session dari cache jika masih valid."""
    origin = _get_origin(url)
    session = _store.get(origin)
    if session is None:
        return None
    if session.is_expired:
        del _store[origin]
        logger.info("Session expired, removed: %s (id=%s)", origin, session.session_id)
        return None
    logger.info(
        "Cache hit: %s (id=%s, remaining=%ds)",
        origin, session.session_id, round(session.remaining_s),
    )
    return session


def invalidate(url: str) -> bool:
    """
    Hapus session untuk origin dari cache.
    Returns True jika ada entry yang dihapus.
    """
    origin = _get_origin(url)
    session = _store.pop(origin, None)
    if session:
        logger.info("Session invalidated: %s (id=%s)", origin, session.session_id)
        return True
    return False


def list_sessions() -> list[dict[str, Any]]:
    """Kembalikan semua session aktif (expired sudah dibersihkan)."""
    now = time.time()
    expired = [origin for origin, s in _store.items() if now > s.expires_at]
    for origin in expired:
        del _store[origin]
    return [s.to_dict() for s in _store.values()]


def clear_all() -> int:
    """Hapus semua session. Kembalikan jumlah yang dihapus."""
    count = len(_store)
    _store.clear()
    logger.info("All sessions cleared (%d)", count)
    return count
