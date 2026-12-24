"""
solver.py — Browser logic using patchright.async_api to extract
cf_clearance cookies and the real User-Agent from a Cloudflare-protected URL.

Key design decisions based on official patchright documentation:
- Uses launch_persistent_context (best-practice config) instead of
  browser.new_context(), with no_viewport=True and channel="chrome".
- Does NOT add --disable-blink-features=AutomationControlled manually;
  patchright injects it automatically and double-adding it can cause issues.
- page.evaluate() uses isolated_context=False to read from the main JS world
  (where navigator.userAgent lives), avoiding "Execution context destroyed".
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from patchright.async_api import (
    async_playwright,
    BrowserContext,
    Page,
    Route,
    Request,
)

# ---------------------------------------------------------------------------
# Configuration via environment variables
# ---------------------------------------------------------------------------
HEADLESS: bool = os.getenv("HEADLESS", "false").lower() in ("1", "true", "yes")
MAX_CONCURRENT: int = int(os.getenv("MAX_CONCURRENT", "2"))

# Global semaphore — shared across all requests within the same process.
_semaphore = asyncio.Semaphore(MAX_CONCURRENT)

# Resource types to block for faster page load.
# Scripts and documents are always allowed so the CF challenge can execute.
_BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset(
    {"image", "media", "font", "stylesheet"}
)

# Never block Cloudflare's own challenge infrastructure.
_CF_HOST_PATTERNS: tuple[str, ...] = (
    "cloudflare.com",
    "challenges.cloudflare.com",
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _is_cf_resource(url: str) -> bool:
    """Return True if the URL belongs to Cloudflare's challenge infrastructure."""
    return any(pattern in url for pattern in _CF_HOST_PATTERNS)


async def _route_handler(route: Route, request: Request) -> None:
    """Block heavy assets while keeping CF challenge resources intact."""
    if request.resource_type in _BLOCKED_RESOURCE_TYPES and not _is_cf_resource(
        request.url
    ):
        await route.abort()
    else:
        await route.continue_()


async def _get_user_agent(page: Page) -> str:
    """
    Read navigator.userAgent from the page's MAIN JavaScript world.

    isolated_context=False is required — patchright executes page.evaluate()
    in an isolated context by default, but navigator.userAgent only reflects
    the real browser UA in the main world.

    Retries up to 5 times (300 ms apart) in case a navigation is in progress.
    """
    for attempt in range(5):
        try:
            return await page.evaluate(
                "navigator.userAgent",
                isolated_context=False,  # main world — not isolated context
            )
        except Exception:
            if attempt < 4:
                await asyncio.sleep(0.3)
    return ""


async def _wait_for_cf_clearance(
    context: BrowserContext,
    page: Page,
    timeout: int,
) -> dict[str, Any]:
    """
    Poll context cookies every 500 ms until `cf_clearance` appears.

    - UA is captured early (before any challenge redirect can fire).
    - Attempts a one-time click on the Turnstile checkbox if the iframe
      is visible (non-fatal if absent).

    Returns dict: cf_clearance (str), cookies (dict), user_agent (str).
    Raises TimeoutError if the cookie never appears within `timeout` seconds.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    clicked_turnstile = False

    # Grab UA before CF redirects can destroy the execution context.
    user_agent: str = await _get_user_agent(page)

    while asyncio.get_event_loop().time() < deadline:
        raw_cookies: list[dict[str, Any]] = await context.cookies()

        cf_clearance_value: str | None = next(
            (c["value"] for c in raw_cookies if c["name"] == "cf_clearance"),
            None,
        )

        if cf_clearance_value:
            # Best-effort UA refresh after the challenge settles.
            refreshed = await _get_user_agent(page)
            if refreshed:
                user_agent = refreshed

            cookie_names = [c["name"] for c in raw_cookies]
            import logging as _logging
            _logging.getLogger("bypass-cf.solver").info(
                "cf_clearance found — total cookies: %d %s",
                len(raw_cookies),
                cookie_names,
            )

            return {
                "cf_clearance": cf_clearance_value,
                "cookies": {c["name"]: c["value"] for c in raw_cookies},
                "raw_cookies": raw_cookies,   # full objects with expires, domain, etc.
                "user_agent": user_agent,
            }

        # One-time Turnstile click attempt.
        if not clicked_turnstile:
            try:
                cf_frame = next(
                    (
                        f
                        for f in page.frames
                        if "challenges.cloudflare.com" in f.url
                    ),
                    None,
                )
                if cf_frame:
                    checkbox = cf_frame.locator("input[type='checkbox']")
                    if await checkbox.is_visible(timeout=200):
                        await checkbox.click()
                        clicked_turnstile = True
            except Exception:
                pass  # Non-fatal — many challenges don't need a manual click.

        await asyncio.sleep(0.5)

    raise TimeoutError(
        f"cf_clearance cookie did not appear within {timeout} seconds."
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def solve(
    url: str,
    proxy: str | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """
    Launch a real Chrome browser, navigate to `url`, wait for Cloudflare to
    issue a `cf_clearance` cookie, then return it with all cookies and the UA.

    Uses ``launch_persistent_context`` (patchright's recommended setup) with
    an isolated temporary user-data directory per request so sessions never
    bleed into each other.

    Parameters
    ----------
    url:
        The Cloudflare-protected target URL.
    proxy:
        Optional proxy string, e.g. ``http://user:pass@host:port`` or
        ``socks5://host:port``.
    timeout:
        Maximum seconds to wait for ``cf_clearance``.

    Returns
    -------
    dict: cf_clearance (str), cookies (dict[str, str]), user_agent (str).

    Raises
    ------
    TimeoutError: cookie never appeared within ``timeout`` seconds.
    """
    async with _semaphore:
        proxy_config: dict[str, str] | None = None
        if proxy:
            proxy_config = {"server": proxy}

        # Each request gets its own throwaway profile directory so cookies,
        # cache, and local-storage are always clean and isolated.
        with tempfile.TemporaryDirectory(prefix="patchright_") as user_data_dir:
            async with async_playwright() as pw:
                # launch_persistent_context is the patchright-recommended way
                # to run Chrome undetected. no_viewport=True avoids the fixed-
                # size viewport fingerprint that headless mode normally sets.
                context: BrowserContext = (
                    await pw.chromium.launch_persistent_context(
                        user_data_dir=user_data_dir,
                        channel="chrome",
                        headless=HEADLESS,
                        no_viewport=True,
                        proxy=proxy_config,  # type: ignore[arg-type]
                        args=[
                            "--no-first-run",
                            "--no-default-browser-check",
                        ],
                        # Do NOT set user_agent here — let the browser report
                        # its own UA so TLS / client-hints stay consistent.
                    )
                )
                try:
                    page: Page = await context.new_page()
                    await page.route("**/*", _route_handler)

                    # Capture real browser request headers (User-Agent,
                    # sec-ch-ua*, Accept, Sec-Fetch-*, dll) dari document request
                    # pertama. Header ini dipakai lagi oleh /fetch (rnet) supaya
                    # client hints tidak mismatch dengan UA yang dipakai saat
                    # cf_clearance diterbitkan.
                    captured_headers: dict[str, str] = {}

                    def _on_request(req: Request) -> None:
                        try:
                            if req.resource_type != "document":
                                return
                            hdrs = {
                                str(k).lower(): str(v)
                                for k, v in (req.headers or {}).items()
                            }
                            if not hdrs:
                                return
                            # Simpan yang sudah punya client hints; kalau belum,
                            # tetap simpan header awal sebagai fallback.
                            if not captured_headers or "sec-ch-ua" in hdrs:
                                captured_headers.update(hdrs)
                        except Exception:
                            pass

                    page.on("request", _on_request)

                    # "commit" returns as soon as the first HTTP response byte
                    # arrives — before CF challenge redirects can fire and
                    # destroy the JS execution context.
                    await page.goto(
                        url,
                        wait_until="commit",
                        timeout=timeout * 1000,
                    )

                    result = await _wait_for_cf_clearance(context, page, timeout)
                    result["headers"] = captured_headers

                    # Beri kesempatan challenge benar-benar selesai dan cookie
                    # tambahan (mis. cf_chl_rc_ni) tersimpan sebelum context ditutup.
                    try:
                        settle_deadline = time.time() + 4.0
                        while time.time() < settle_deadline:
                            title = (await page.title()).lower()
                            if not any(
                                k in title
                                for k in (
                                    "just a moment",
                                    "attention required",
                                    "checking your browser",
                                )
                            ):
                                break
                            await asyncio.sleep(0.4)
                        await asyncio.sleep(0.6)
                        fresh = await context.cookies()
                        if fresh:
                            cf_val = next(
                                (c["value"] for c in fresh if c["name"] == "cf_clearance"),
                                None,
                            )
                            if cf_val:
                                result["cf_clearance"] = cf_val
                            result["cookies"] = {c["name"]: c["value"] for c in fresh}
                            result["raw_cookies"] = fresh
                    except Exception:
                        pass
                    return result
                finally:
                    await context.close()
