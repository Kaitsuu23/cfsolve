"""
browser_fetch.py — fallback /fetch memakai Chrome asli (patchright) kalau rnet
tetap ditolak Cloudflare (403) di IP VPS yang WAF-nya ketat.

Request dikirim dari dalam Chrome yang sama (cookie cf_clearance sudah
di-inject ke context), jadi TLS fingerprint, HTTP/2, client hints, dan cookie
pasti konsisten dengan saat clearance diterbitkan.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote, urlparse

from patchright.async_api import async_playwright

logger = logging.getLogger("bypass-cf.browser_fetch")

HEADLESS: bool = os.getenv("HEADLESS", "false").lower() in ("1", "true", "yes")


def _proxy_config(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    p = urlparse(proxy)
    if not p.hostname:
        return {"server": proxy}
    server = f"{p.scheme or 'http'}://{p.hostname}"
    if p.port:
        server += f":{p.port}"
    cfg: dict[str, str] = {"server": server}
    if p.username:
        cfg["username"] = unquote(p.username)
    if p.password:
        cfg["password"] = unquote(p.password)
    return cfg


@asynccontextmanager
async def _browser_context(pw, proxy_config: dict | None):
    with tempfile.TemporaryDirectory(
        prefix="patchright_fetch_", ignore_cleanup_errors=True
    ) as tmp:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=tmp,
            channel="chrome",
            headless=HEADLESS,
            no_viewport=True,
            proxy=proxy_config,
            args=["--no-first-run", "--no-default-browser-check"],
        )
        try:
            yield context
        finally:
            await context.close()


async def _first_page(context):
    return context.pages[0] if context.pages else await context.new_page()

# Header yang diatur otomatis oleh Chrome — jangan di-copy mentah.
_SKIP_HEADERS = frozenset({
    "user-agent", "accept", "accept-language", "accept-encoding",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "sec-ch-ua-arch", "sec-ch-ua-bitness", "sec-ch-ua-full-version",
    "sec-ch-ua-full-version-list", "sec-ch-ua-model", "sec-ch-ua-platform-version",
    "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user",
    "upgrade-insecure-requests", "priority", "referer", "origin",
    "cookie", "host", "connection", "content-length", "transfer-encoding",
})


async def _is_challenge_page(page) -> bool:
    try:
        title = (await page.title()).lower()
    except Exception:
        title = ""
    url = page.url or ""
    return (
        "just a moment" in title
        or "attention required" in title
        or "checking your browser" in title
        or "__cf_chl" in url
        or "/cdn-cgi/challenge-platform/" in url
    )


async def _response_is_challenge(page, resp) -> bool:
    if resp is None:
        return True
    try:
        hdrs = await resp.all_headers()
        if str(hdrs.get("cf-mitigated", "")).lower() == "challenge":
            return True
    except Exception:
        pass
    return await _is_challenge_page(page)


async def _wait_challenge_clear(context, page, timeout_s: float) -> bool:
    """Tunggu challenge Cloudflare selesai (termasuk klik checkbox Turnstile)."""
    deadline = time.time() + max(5.0, timeout_s)
    last_click = 0.0
    while time.time() < deadline:
        if not await _is_challenge_page(page):
            try:
                cookies = await context.cookies()
                if any(c.get("name") == "cf_clearance" for c in cookies):
                    await asyncio.sleep(0.8)
                    return True
            except Exception:
                pass
        now = time.time()
        if now - last_click >= 2.0:
            last_click = now
            try:
                for frame in page.frames:
                    if "challenges.cloudflare.com" not in frame.url:
                        continue
                    cb = frame.locator("input[type='checkbox']")
                    if await cb.count() == 0:
                        break
                    try:
                        if await cb.is_checked(timeout=300):
                            break
                    except Exception:
                        pass
                    if await cb.is_visible(timeout=300):
                        await cb.click(timeout=1500)
                        break
            except Exception:
                pass
        await asyncio.sleep(0.4)
    return False


def _to_context_cookie(c: dict[str, Any]) -> dict[str, Any] | None:
    """Konversi raw cookie Playwright ke format context.add_cookies()."""
    try:
        name = c.get("name")
        value = c.get("value")
        if not name or value is None:
            return None
        out: dict[str, Any] = {
            "name": str(name),
            "value": str(value),
            "path": str(c.get("path") or "/"),
        }
        if c.get("domain"):
            out["domain"] = str(c["domain"])
        if c.get("expires") is not None:
            out["expires"] = float(c["expires"])
        if c.get("httpOnly") is not None:
            out["httpOnly"] = bool(c["httpOnly"])
        if c.get("secure") is not None:
            out["secure"] = bool(c["secure"])
        same_site = c.get("sameSite")
        if same_site in ("Strict", "Lax", "None"):
            out["sameSite"] = same_site
        return out
    except Exception:
        return None


async def fetch_with_browser(
    url: str,
    *,
    cookies: dict[str, str] | None = None,
    raw_cookies: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
    user_agent: str = "",
    method: str = "GET",
    body: str | dict | None = None,
    proxy: str | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Kirim request lewat Chrome asli (patchright) + cookie sesi."""
    cookies = cookies or {}
    raw_cookies = raw_cookies or []
    method_upper = method.upper()
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    # Siapkan body + custom headers (header browser diurus Chrome)
    request_body: str | None = None
    custom_headers: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if str(k).lower() in _SKIP_HEADERS or v is None:
            continue
        custom_headers[str(k)] = str(v)
    if body is not None:
        if isinstance(body, dict):
            request_body = json.dumps(body)
            custom_headers.setdefault("content-type", "application/json")
        else:
            request_body = str(body)

    proxy_config = _proxy_config(proxy)
    logger.info(
        "browser fetch: %s %s — cookies=[%s]",
        method_upper, url,
        ", ".join(cookies.keys()) if cookies else "none",
    )

    async with async_playwright() as pw:
        async with _browser_context(pw, proxy_config) as context:
            # Inject cookies dari session (raw cookies mempertahankan domain/path)
            ctx_cookies = [
                ck for ck in (_to_context_cookie(c) for c in raw_cookies) if ck
            ]
            if ctx_cookies:
                for ck in ctx_cookies:
                    try:
                        await context.add_cookies([ck])
                    except Exception as exc:
                        logger.debug("Gagal inject cookie %s: %s", ck.get("name"), exc)
            elif cookies:
                try:
                    await context.add_cookies([
                        {"name": n, "value": v, "url": origin}
                        for n, v in cookies.items()
                    ])
                except Exception as exc:
                    logger.debug("Gagal inject cookies dict: %s", exc)

            page = await _first_page(context)
            timeout_ms = max(5000, int(timeout * 1000))

            if method_upper == "GET" and request_body is None:
                # Navigasi langsung -> response + konten halaman asli.
                # Kalau kena challenge Cloudflare (403 / cf-mitigated: challenge),
                # jangan langsung return 403 — tunggu challenge selesai di browser
                # ini. Biasanya browser otomatis redirect ke halaman final; jangan
                # asal reload URL awal (bisa memicu challenge baru).
                started = time.time()
                doc_responses: list[Any] = []

                def _on_doc_response(r) -> None:
                    try:
                        if r.request.resource_type == "document":
                            doc_responses.append(r)
                    except Exception:
                        pass

                page.on("response", _on_doc_response)
                resp = await page.goto(
                    url, wait_until="domcontentloaded", timeout=timeout_ms
                )

                for attempt in range(2):
                    if resp is not None and not await _response_is_challenge(page, resp):
                        break
                    if resp is None and not await _is_challenge_page(page):
                        break
                    remaining = max(5.0, timeout - (time.time() - started))
                    logger.info(
                        "browser fetch: challenge terdeteksi (attempt %d) — menunggu selesai...",
                        attempt + 1,
                    )
                    cleared = await _wait_challenge_clear(context, page, remaining)
                    if not cleared:
                        logger.warning(
                            "browser fetch: challenge tidak selesai dalam %.0fs", remaining
                        )
                        break
                    logger.info("browser fetch: challenge selesai — menunggu halaman final...")
                    try:
                        await page.wait_for_load_state(
                            "domcontentloaded", timeout=min(8000, timeout_ms)
                        )
                    except Exception:
                        pass
                    await asyncio.sleep(0.8)

                    latest = doc_responses[-1] if doc_responses else None
                    if latest is not None and not await _response_is_challenge(page, latest):
                        resp = latest
                        break
                    if not await _is_challenge_page(page):
                        # Halaman sudah bukan challenge (mis. redirect via JS/SPA)
                        # walau response dokumen terakhir masih challenge.
                        resp = None
                        break
                    logger.info("browser fetch: masih challenge — buka ulang URL")
                    resp = await page.goto(
                        url, wait_until="domcontentloaded", timeout=timeout_ms
                    )

                if resp is not None:
                    status = int(resp.status)
                    try:
                        resp_headers = await resp.all_headers()
                    except Exception:
                        resp_headers = {}
                    try:
                        text = await resp.text()
                    except Exception:
                        text = await page.content()
                else:
                    # Halaman final sudah terbuka via redirect/JS tanpa document
                    # response baru yang bisa dipakai.
                    status = 200 if not await _is_challenge_page(page) else 403
                    resp_headers = {}
                    try:
                        text = await page.content()
                    except Exception:
                        text = ""

                if status in (403, 503):
                    logger.warning(
                        "browser fetch: %s → %d (cf-mitigated=%s, url=%s, title=%r, body=%.120r)",
                        url, status, resp_headers.get("cf-mitigated", "-"),
                        page.url, (await page.title())[:80], text[:120],
                    )
                logger.info("browser fetch: %s → %d", url, status)
                return {
                    "status": status,
                    "body": text,
                    "headers": resp_headers,
                    "url": page.url,
                }

            # Method selain GET (atau GET dengan body): pakai fetch() dari dalam
            # halaman same-origin supaya cookie + TLS + header tetap dari Chrome.
            base_url = origin + "/__bypass_cf_fetch_base__"

            async def _base_route(route):
                await route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<!doctype html><html><body></body></html>",
                )

            await page.route(base_url, _base_route)
            await page.goto(base_url, wait_until="domcontentloaded", timeout=timeout_ms)

            result = await page.evaluate(
                """async ({url, method, headers, body}) => {
                    const res = await fetch(url, {
                        method, headers, body,
                        credentials: 'include',
                        redirect: 'follow',
                    });
                    const text = await res.text();
                    const h = {};
                    res.headers.forEach((v, k) => { h[k] = v; });
                    return {status: res.status, body: text, headers: h, url: res.url};
                }""",
                {
                    "url": url,
                    "method": method_upper,
                    "headers": custom_headers,
                    "body": request_body,
                },
                isolated_context=False,
            )
            status = int(result.get("status", 0))
            logger.info("browser fetch: %s → %d", url, status)
            return {
                "status": status,
                "body": result.get("body", ""),
                "headers": result.get("headers", {}),
                "url": result.get("url", url),
            }
