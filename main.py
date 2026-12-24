"""
main.py — FastAPI server dengan lima endpoint utama:

  POST /solve       — bypass Cloudflare WAF, return cf_clearance + cookies
  POST /sitekey     — detect semua sitekey Turnstile + rekomendasi
  POST /turnstile   — solve Turnstile widget, return token
  POST /fetch       — HTTP fetch dengan TLS fingerprint Chrome (rnet)
  GET  /status      — daftar session aktif di cache
  GET  /health      — health check
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse as _JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl, field_validator

from solver import solve, solve_and_fetch
from turnstile_solver import find_sitekeys, solve_turnstile_min, solve_turnstile_max
from fetch_client import fetch_with_session
from browser_fetch import fetch_with_browser
import session_cache

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger("bypass-cf")

# Origin yang WAF-nya menolak rnet (403) tapi lolos via browser asli.
# Disimpan di memori proses (cukup 1 worker).
_BROWSER_FETCH_ORIGINS: set[str] = set()


# ---------------------------------------------------------------------------
# Pretty JSON response — indent=2 untuk semua endpoint
# ---------------------------------------------------------------------------
class JSONResponse(_JSONResponse):
    """JSONResponse dengan indent=2 agar mudah dibaca di browser/console."""
    def render(self, content: Any) -> bytes:
        return json.dumps(
            content, ensure_ascii=False, allow_nan=False, indent=2
        ).encode("utf-8")

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Cloudflare Bypass API",
    description=(
        "Extracts cf_clearance cookies, solves Turnstile widgets, "
        "and performs TLS-fingerprint-matched HTTP fetches."
    ),
    version="2.0.0",
)

# Serve the web UI from /static, with index.html at root /
_static_dir = Path(__file__).parent / "static"
if _static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

    from fastapi.responses import FileResponse

    @app.get("/", include_in_schema=False)
    async def serve_ui():
        return FileResponse(str(_static_dir / "index.html"))


# ---------------------------------------------------------------------------
# Shared validators
# ---------------------------------------------------------------------------

def _validate_timeout(v: int, low: int = 5, high: int = 120) -> int:
    if v < low or v > high:
        raise ValueError(f"timeout must be between {low} and {high} seconds")
    return v


def _validate_proxy(v: str | None) -> str | None:
    if v is not None:
        allowed = ("http://", "https://", "socks4://", "socks5://")
        if not any(v.startswith(p) for p in allowed):
            raise ValueError(
                "proxy must start with http://, https://, socks4://, or socks5://"
            )
    return v


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

# ── /solve ──────────────────────────────────────────────────────────────────

class SolveRequest(BaseModel):
    url: HttpUrl
    proxy: str | None = None
    timeout: int = 30

    @field_validator("timeout")
    @classmethod
    def _t(cls, v: int) -> int:
        return _validate_timeout(v)

    @field_validator("proxy")
    @classmethod
    def _p(cls, v: str | None) -> str | None:
        return _validate_proxy(v)


# ── /turnstile ───────────────────────────────────────────────────────────────

class TurnstileRequest(BaseModel):
    url: HttpUrl
    sitekey: str | None = None          # required for mode=min, optional for max
    mode: Literal["min", "max"] = "min"
    action: str = ""                    # optional Turnstile action
    cdata: str = ""                     # optional Turnstile cdata
    use_ai: bool = True                 # mode=max: pakai AI reasoner (default), false = heuristic
    proxy: str | None = None
    timeout: int = 60

    @field_validator("timeout")
    @classmethod
    def _t(cls, v: int) -> int:
        return _validate_timeout(v, low=10, high=180)

    @field_validator("proxy")
    @classmethod
    def _p(cls, v: str | None) -> str | None:
        return _validate_proxy(v)


# ── /sitekey ────────────────────────────────────────────────────────────────

class SitekeyRequest(BaseModel):
    url: HttpUrl
    proxy: str | None = None
    timeout: int = 20
    use_ai: bool = True                 # True = AI (default), False = heuristic saja

    @field_validator("timeout")
    @classmethod
    def _t(cls, v: int) -> int:
        return _validate_timeout(v, low=5, high=120)

    @field_validator("proxy")
    @classmethod
    def _p(cls, v: str | None) -> str | None:
        return _validate_proxy(v)


# ── /fetch ───────────────────────────────────────────────────────────────────

class FetchRequest(BaseModel):
    url: HttpUrl
    method: str = "GET"
    cookies: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    user_agent: str | None = None
    body: str | dict | None = None
    proxy: str | None = None
    timeout: int = 30
    # autoSession: True → ambil session dari cache (bypass dulu kalau belum ada)
    auto_session: bool = True

    @field_validator("method")
    @classmethod
    def _m(cls, v: str) -> str:
        allowed = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
        v = v.upper()
        if v not in allowed:
            raise ValueError(f"method must be one of {allowed}")
        return v

    @field_validator("timeout")
    @classmethod
    def _t(cls, v: int) -> int:
        return _validate_timeout(v)

    @field_validator("proxy")
    @classmethod
    def _p(cls, v: str | None) -> str | None:
        return _validate_proxy(v)


# ---------------------------------------------------------------------------
# Error helper
# ---------------------------------------------------------------------------

def _http_error(status: int, error_code: str, message: str, url: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"error": error_code, "message": message, "url": url},
    )


async def _run_solver(coro, url: str):
    """Run a solver coroutine and map exceptions to HTTP errors."""
    try:
        return await coro
    except TimeoutError as exc:
        raise _http_error(408, "timeout", str(exc), url)
    except asyncio.TimeoutError:
        raise _http_error(504, "gateway_timeout", "Browser operation timed out.", url)
    except Exception as exc:
        logger.exception("Unexpected error for %s", url)
        raise _http_error(500, "internal_error", str(exc), url)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

# ── POST /solve ──────────────────────────────────────────────────────────────

@app.post(
    "/solve",
    summary="Bypass Cloudflare WAF — returns cf_clearance cookie",
    responses={
        200: {"description": "Challenge solved"},
        408: {"description": "Timeout"},
        422: {"description": "Validation error"},
        500: {"description": "Browser error"},
    },
)
async def solve_endpoint(payload: SolveRequest) -> JSONResponse:
    """
    Navigate to `url` with a real Chrome browser and wait for Cloudflare to issue
    a `cf_clearance` cookie.

    - **url**: Cloudflare-protected target.
    - **proxy**: Optional proxy (`http://user:pass@host:port` or `socks5://...`).
    - **timeout**: Seconds to wait for the challenge (5–120, default 30).
    """
    target = str(payload.url)
    logger.info("POST /solve — %s (timeout=%ds)", target, payload.timeout)

    result: dict[str, Any] = await _run_solver(
        solve(url=target, proxy=payload.proxy, timeout=payload.timeout),
        target,
    )

    # Persist session to cache so /fetch can reuse it
    session_cache.set_session(target, {
        "cookies": result["cookies"],
        "raw_cookies": result.get("raw_cookies", []),
        "headers": result.get("headers", {}),
        "user_agent": result["user_agent"],
        "solve_time_ms": result.get("solve_time_ms", 0),
    })

    logger.info(
        "POST /solve OK — cf_clearance=%.20s…, ua=%.60s",
        result["cf_clearance"],
        result["user_agent"],
    )
    return JSONResponse({
        "success": True,
        "url": target,
        "cf_clearance": result["cf_clearance"],
        "cookies": result["cookies"],
        "user_agent": result["user_agent"],
    })


# ── POST /sitekey ────────────────────────────────────────────────────────────

@app.post(
    "/sitekey",
    summary="Detect Turnstile sitekey(s) from a page + recommendation",
    responses={
        200: {"description": "Scan complete (cek field found/recommended/sitekeys)"},
        408: {"description": "Timeout"},
        422: {"description": "Validation error"},
        500: {"description": "Browser error"},
    },
)
async def sitekey_endpoint(payload: SitekeyRequest) -> JSONResponse:
    """
    Buka `url` dan kumpulkan semua kandidat sitekey Turnstile dari:
    - widget `.cf-turnstile` / `[data-sitekey]` di DOM,
    - iframe Turnstile yang ter-render,
    - variabel global window,
    - isi `<script>` (config SPA / Next.js, termasuk yang invisible).

    Response berisi:
    - **recommended**: sitekey yang paling disarankan untuk dipakai di mode=min.
    - **reason**: alasan kenapa sitekey itu direkomendasikan.
    - **sitekeys**: semua kandidat (sudah diurutkan skor tertinggi), masing-masing
      punya `score`, `type` (visible/invisible/unknown), `sources`, `is_test`,
      `action`, `cdata`, dan `reason`.

    Kalau `recommended` bernilai null, tidak ada sitekey Turnstile yang ditemukan.
    """
    target = str(payload.url)
    logger.info("POST /sitekey — %s (timeout=%ds)", target, payload.timeout)

    result = await _run_solver(
        find_sitekeys(
            url=target,
            proxy=payload.proxy,
            timeout=payload.timeout,
            use_ai=payload.use_ai,
        ),
        target,
    )
    logger.info(
        "POST /sitekey OK — recommended=%s, reason_source=%s, found=%d, elapsed=%dms",
        result.get("recommended"),
        result.get("reason_source"),
        len(result.get("sitekeys", [])),
        result.get("elapsed_ms", 0),
    )
    return JSONResponse({"success": True, **result})


# ── POST /turnstile ──────────────────────────────────────────────────────────

@app.post(
    "/turnstile",
    summary="Solve Cloudflare Turnstile widget — returns token",
    responses={
        200: {"description": "Token solved"},
        400: {"description": "sitekey required for mode=min"},
        408: {"description": "Timeout"},
        422: {"description": "Validation error"},
        500: {"description": "Browser error"},
    },
)
async def turnstile_endpoint(payload: TurnstileRequest) -> JSONResponse:
    """
    Solve a Cloudflare Turnstile challenge and return the one-time token.

    **mode=min** (default):
    - Navigates to the origin, injects the widget with an explicit `sitekey`.
    - Faster (~5–20 s). Requires `sitekey`.

    **mode=max**:
    - Opens the full page, auto-detects `sitekey` from DOM.
    - Slower (~10–40 s) but works without knowing the sitekey in advance.

    Token TTL is ~300 seconds — use it immediately, do not cache.
    """
    target = str(payload.url)

    if payload.mode == "min" and not payload.sitekey:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "missing_sitekey",
                "message": (
                    "sitekey is required when mode=min — detect it first with "
                    "POST /sitekey or use mode=max"
                ),
                "url": target,
            },
        )

    logger.info(
        "POST /turnstile — %s (mode=%s, sitekey=%s, timeout=%ds)",
        target, payload.mode, payload.sitekey, payload.timeout,
    )

    if payload.mode == "min":
        result = await _run_solver(
            solve_turnstile_min(
                url=target,
                sitekey=payload.sitekey,  # type: ignore[arg-type]
                proxy=payload.proxy,
                timeout=payload.timeout,
                action=payload.action,
                cdata=payload.cdata,
            ),
            target,
        )
    else:
        result = await _run_solver(
            solve_turnstile_max(
                url=target,
                proxy=payload.proxy,
                timeout=payload.timeout,
                action=payload.action,
                cdata=payload.cdata,
                use_ai=payload.use_ai,
            ),
            target,
        )

    logger.info(
        "POST /turnstile OK — mode=%s, token=%.20s…, solve_time=%dms",
        result["mode"], result["token"], result["solve_time_ms"],
    )
    return JSONResponse({"success": True, **result})


# ── POST /fetch ──────────────────────────────────────────────────────────────

@app.post(
    "/fetch",
    summary="HTTP fetch with Chrome TLS fingerprint via rnet",
    responses={
        200: {"description": "Fetch successful"},
        408: {"description": "Timeout"},
        422: {"description": "Validation error"},
        500: {"description": "Fetch error"},
    },
)
async def fetch_endpoint(payload: FetchRequest) -> JSONResponse:
    """
    Send an HTTP request using a Chrome-matched TLS fingerprint (rnet).

    **auto_session=true** (default):
    - Looks up a cached bypass session for the target origin.
    - If none exists, runs a browser bypass first (like `/solve`).
    - If the response is 403, invalidates the cache, re-solves, and retries once.
    - `cookies`, `headers`, and `user_agent` from the request body are **ignored**
      in this mode — the session values are used instead.

    **auto_session=false**:
    - Uses `cookies`, `headers`, and `user_agent` from the request body directly.
    - No browser is launched.
    """
    target = str(payload.url)
    logger.info(
        "POST /fetch — %s %s (auto_session=%s)",
        payload.method, target, payload.auto_session,
    )

    if not payload.auto_session:
        # Manual mode — pakai cookies dari request body langsung
        result = await _run_solver(
            fetch_with_session(
                url=target,
                cookies=payload.cookies,
                headers=payload.headers,
                user_agent=payload.user_agent or "",
                method=payload.method,
                body=payload.body,
                proxy=payload.proxy,
                timeout=payload.timeout,
            ),
            target,
        )
        logger.info("POST /fetch OK (manual) — status=%d", result["status"])
        return JSONResponse({
            "success": True, "from_cache": False, "retried": False,
            "fetched_with": "rnet", **result,
        })

    # autoSession mode ────────────────────────────────────────────────────────

    target_origin = session_cache._get_origin(target)

    async def _get_or_bypass_session(force: bool = False) -> tuple[Any, bool]:
        """Return (session, was_from_cache)."""
        if not force:
            cached = session_cache.get_session(target)
            if cached:
                return cached, True

        # No cache or forced — run a full browser bypass
        raw = await _run_solver(
            solve(url=target, proxy=payload.proxy, timeout=payload.timeout),
            target,
        )
        sess = session_cache.set_session(target, {
            "cookies": raw["cookies"],
            "raw_cookies": raw.get("raw_cookies", []),
            "headers": raw.get("headers", {}),
            "user_agent": raw["user_agent"],
            "solve_time_ms": raw.get("solve_time_ms", 0),
        })
        logger.info(
            "POST /fetch — bypass done: %d cookies, cf_clearance=%s",
            len(raw["cookies"]),
            "cf_clearance" in raw["cookies"],
        )
        return sess, False

    async def _do_fetch(sess):
        return await fetch_with_session(
            url=target,
            cookies=sess.cookies,
            raw_cookies=sess.raw_cookies,
            headers=sess.headers,
            user_agent=sess.user_agent,
            method=payload.method,
            body=payload.body,
            proxy=payload.proxy,
            timeout=payload.timeout,
        )

    async def _do_browser_fetch(sess):
        return await fetch_with_browser(
            url=target,
            cookies=sess.cookies,
            raw_cookies=sess.raw_cookies,
            headers=sess.headers,
            user_agent=sess.user_agent,
            method=payload.method,
            body=payload.body,
            proxy=payload.proxy,
            timeout=payload.timeout,
        )

    async def _fetch_once(sess, prefer_browser: bool) -> tuple[dict[str, Any], str]:
        """
        Coba rnet dulu (cepat). Kalau 403/0, coba browser asli dengan session
        yang sama sebelum invalidasi. Kalau browser berhasil, origin ditandai
        supaya request berikutnya langsung lewat browser (tanpa solve ulang).
        """
        if prefer_browser:
            res = await _run_solver(_do_browser_fetch(sess), target)
            if res["status"] not in (403, 0):
                return res, "browser"
            logger.warning(
                "POST /fetch browser fetch got %d — coba rnet", res["status"]
            )
            res_rnet = await _run_solver(_do_fetch(sess), target)
            if res_rnet["status"] not in (403, 0):
                _BROWSER_FETCH_ORIGINS.discard(target_origin)
                return res_rnet, "rnet"
            return res_rnet, "rnet"

        res = await _run_solver(_do_fetch(sess), target)
        if res["status"] not in (403, 0):
            return res, "rnet"

        logger.warning(
            "POST /fetch got %d via rnet — coba fallback browser dulu", res["status"]
        )
        res_b = await _run_solver(_do_browser_fetch(sess), target)
        if res_b["status"] not in (403, 0):
            _BROWSER_FETCH_ORIGINS.add(target_origin)
            logger.info(
                "POST /fetch fallback browser OK — origin ditandai pakai browser: %s",
                target_origin,
            )
            return res_b, "browser"
        return res_b, "browser"

    session, from_cache = await _get_or_bypass_session()
    prefer_browser = target_origin in _BROWSER_FETCH_ORIGINS
    result, fetched_with = await _fetch_once(session, prefer_browser)
    retried = False

    # Masih 403/0 → session expired / tidak valid → invalidate & retry ONCE.
    # Do NOT retry on other 4xx/5xx; those are application-level errors.
    if result["status"] in (403, 0):
        logger.warning(
            "POST /fetch masih %d — invalidating session and retrying once",
            result["status"],
        )
        session_cache.invalidate(target)
        session, _ = await _get_or_bypass_session(force=True)
        result, fetched_with = await _fetch_once(
            session, target_origin in _BROWSER_FETCH_ORIGINS
        )
        retried = True

    # Masih 403 setelah retry → CF Managed Challenge (cookie terikat ke sesi browser)
    # Gunakan solve_and_fetch: bypass + fetch dalam SATU browser session
    if result["status"] in (403, 0):
        logger.warning(
            "POST /fetch masih %d setelah retry — fallback ke solve_and_fetch",
            result["status"],
        )
        sf = await _run_solver(
            solve_and_fetch(
                url=target,
                proxy=payload.proxy,
                timeout=payload.timeout,
                method=payload.method,
                body=payload.body,
            ),
            target,
        )
        # Update session cache dengan cookie segar
        session_cache.set_session(target, {
            "cookies": sf["cookies"],
            "raw_cookies": sf.get("raw_cookies", []),
            "headers": sf.get("headers", {}),
            "user_agent": sf["user_agent"],
        })
        result = {
            "status":  sf["fetch_status"],
            "body":    sf["fetch_body"],
            "headers": sf["fetch_headers"],
            "url":     sf["fetch_url"],
        }
        fetched_with = "solve_and_fetch"
        retried = True

    logger.info(
        "POST /fetch OK (auto) — status=%d, from_cache=%s, retried=%s, via=%s",
        result["status"], from_cache, retried, fetched_with,
    )
    return JSONResponse({
        "success": True,
        "from_cache": from_cache,
        "retried": retried,
        "fetched_with": fetched_with,
        "session_id": session.session_id if session else None,
        **result,
    })


# ── GET /status ───────────────────────────────────────────────────────────────

@app.get("/status", summary="Active session cache stats")
async def status_endpoint() -> JSONResponse:
    """List all currently cached bypass sessions."""
    sessions = session_cache.list_sessions()
    return JSONResponse({
        "success": True,
        "session_count": len(sessions),
        "sessions": sessions,
    })


# ── DELETE /session ───────────────────────────────────────────────────────────

@app.delete("/session", summary="Invalidate cached session for a URL")
async def delete_session(url: str) -> JSONResponse:
    """Explicitly remove the bypass session for the given URL's origin from cache."""
    removed = session_cache.invalidate(url)
    from urllib.parse import urlparse
    origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    return JSONResponse({"success": True, "invalidated": origin, "was_cached": removed})


# ── GET /health ───────────────────────────────────────────────────────────────

@app.get("/health", summary="Health check")
async def health() -> dict[str, Any]:
    from datetime import datetime
    return {
        "status": "ok",
        "timestamp": datetime.now().strftime("%d %b %Y, %H:%M:%S"),
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "3003")),
        reload=False,
        log_level="info",
    )
