"""
fetch_client.py — HTTP fetch dengan TLS/JA3/JA4/HTTP2 fingerprint Chrome asli
menggunakan rnet (Rust + BoringSSL, native async).

Kenapa rnet, bukan curl_cffi atau buka browser:
  - Native async, tidak perlu thread pool
  - TLS/JA3/JA4/HTTP2 fingerprint identik dengan Chrome (BoringSSL)
  - Cookie store bawaan — inject sekali, otomatis dikirim
  - Tidak membuka browser → tidak ada window Chrome yang muncul
  - Jauh lebih cepat (~100–300ms vs ~10 detik buka browser)

Catatan API rnet:
  - Client() tidak mendukung async context manager → instansiasi langsung
  - timeout harus timedelta, bukan int
  - cookie_jar.add(cookie, url) butuh 2 argumen
  - Method harus pakai rnet.Method enum, bukan string
  - Per-request headers dikirim lewat kwarg headers={}
"""

from __future__ import annotations

import json as _json
import logging
import re
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

import rnet
from rnet import Client, Emulation

logger = logging.getLogger("bypass-cf.fetch")

# Emulation Chrome terbaru yang tersedia di rnet
_EMULATION = Emulation.Chrome145

# Map method string -> rnet.Method enum
_METHOD_MAP: dict[str, rnet.Method] = {
    "GET":     rnet.Method.GET,
    "POST":    rnet.Method.POST,
    "PUT":     rnet.Method.PUT,
    "DELETE":  rnet.Method.DELETE,
    "PATCH":   rnet.Method.PATCH,
    "HEAD":    rnet.Method.HEAD,
    "OPTIONS": rnet.Method.OPTIONS,
}

# Header browser yang harus konsisten dengan UA saat cf_clearance diterbitkan.
_BROWSER_HEADER_KEYS: frozenset[str] = frozenset({
    "user-agent",
    "accept",
    "accept-language",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "sec-fetch-user",
    "upgrade-insecure-requests",
    "priority",
    "referer",
    "origin",
})

# Header transport yang tidak boleh di-copy mentah dari browser ke rnet
_SKIP_INPUT_HEADERS: frozenset[str] = frozenset({
    "cookie", "host", "connection", "content-length",
    "accept-encoding", "transfer-encoding",
})


def _build_browser_headers(
    user_agent: str,
    headers: dict[str, str] | None,
) -> dict[str, str]:
    """
    Bangun header browser yang konsisten dengan UA.

    Masalah yang diperbaiki: default emulasi rnet (mis. Chrome145) mengirim
    `sec-ch-ua` versi 145 dan `sec-ch-ua-platform: "macOS"`, padahal UA hasil
    bypass di VPS Linux adalah Chrome 159 Linux. Cloudflare bisa menolak (403)
    karena client hints tidak cocok dengan UA/cf_clearance.
    """
    out: dict[str, str] = {}
    if headers:
        for k, v in headers.items():
            lk = str(k).lower()
            if lk in _BROWSER_HEADER_KEYS and v is not None and str(v).strip():
                out[lk] = str(v)

    ua = user_agent or out.get("user-agent", "")
    m = re.search(r"Chrome/(\d+)", ua)
    major = m.group(1) if m else "145"
    platform = "Linux"
    if "Windows" in ua:
        platform = "Windows"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        platform = "macOS"
    elif "Android" in ua:
        platform = "Android"
    mobile = "?1" if ("Mobile" in ua or "Android" in ua) else "?0"

    out.setdefault(
        "sec-ch-ua",
        f'"Chromium";v="{major}", "Not;A=Brand";v="24", "Google Chrome";v="{major}"',
    )
    out.setdefault("sec-ch-ua-mobile", mobile)
    out.setdefault("sec-ch-ua-platform", f'"{platform}"')
    if ua:
        out["user-agent"] = ua
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def fetch_with_session(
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
    # backward compat — diabaikan
    use_browser: bool = False,
) -> dict[str, Any]:
    """
    Kirim HTTP request dengan TLS fingerprint Chrome via rnet.

    Parameters
    ----------
    url         : Target URL.
    cookies     : Dict cookies dari bypass session (name -> value).
    raw_cookies : Raw cookie objects dari browser (punya domain/path), dipakai
                  agar cookie duplikat / beda path tidak saling menimpa.
    headers     : Header browser/custom dari bypass session (UA, sec-ch-ua*, dll).
    user_agent  : UA string dari bypass session. Harus match dengan UA saat bypass.
    method      : HTTP method string (GET, POST, PUT, DELETE, PATCH).
    body        : Request body — dict di-JSON encode otomatis.
    proxy       : Proxy string, e.g. "http://user:pass@host:port".
    timeout     : Seconds timeout.
    use_browser : Deprecated, diabaikan.
    """
    cookies = cookies or {}
    raw_cookies = raw_cookies or []
    method_upper = method.upper()
    rnet_method = _METHOD_MAP.get(method_upper, rnet.Method.GET)

    # Header konsisten dengan browser + custom headers
    input_headers = dict(headers or {})
    request_headers = _build_browser_headers(user_agent, input_headers)
    for k, v in input_headers.items():
        lk = str(k).lower()
        if lk in _SKIP_INPUT_HEADERS or lk in _BROWSER_HEADER_KEYS or v is None:
            continue
        request_headers[lk] = str(v)

    # Siapkan body
    request_body: str | None = None
    if body is not None:
        if isinstance(body, dict):
            request_body = _json.dumps(body)
            request_headers.setdefault("content-type", "application/json")
        else:
            request_body = str(body)

    cookie_names = (
        [str(c.get("name")) for c in raw_cookies if isinstance(c, dict) and c.get("name")]
        if raw_cookies else list(cookies.keys())
    )
    logger.info(
        "rnet fetch: %s %s — cookies=[%s] ua=%.70s",
        method_upper, url,
        ", ".join(cookie_names) if cookie_names else "none",
        request_headers.get("user-agent", "(rnet default)"),
    )
    logger.info(
        "rnet fetch hints: sec-ch-ua=%s | platform=%s | raw_cookies=%d | captured_headers=%d",
        request_headers.get("sec-ch-ua", "-"),
        request_headers.get("sec-ch-ua-platform", "-"),
        len(raw_cookies), len(input_headers),
    )

    # Bangun Client — ringan, tidak spawn proses/browser apapun
    client_kwargs: dict[str, Any] = {
        "emulation":   _EMULATION,
        "cookie_store": True,
        "timeout":     timedelta(seconds=timeout),
    }
    if user_agent:
        client_kwargs["user_agent"] = user_agent
    if proxy:
        client_kwargs["proxies"] = rnet.Proxy.all(proxy)

    client = Client(**client_kwargs)

    # Inject cookies ke jar sebelum request.
    # Prioritaskan raw_cookies (domain/path asli dari browser).
    origin = _get_origin(url)
    target_host = (urlparse(url).hostname or "").lower()
    injected = 0
    if raw_cookies:
        for c in raw_cookies:
            if not isinstance(c, dict):
                continue
            name = c.get("name")
            value = c.get("value")
            if not name or value is None:
                continue
            cdom = str(c.get("domain") or "").strip()
            dom_clean = cdom.lstrip(".").lower()
            if dom_clean and not (
                target_host == dom_clean or target_host.endswith("." + dom_clean)
            ):
                continue
            try:
                cookie = rnet.Cookie(
                    name=str(name),
                    value=str(value),
                    domain=cdom or target_host,
                    path=str(c.get("path") or "/"),
                )
                client.cookie_jar.add(cookie, origin)
                injected += 1
            except Exception as exc:
                logger.debug("Gagal inject raw cookie %s: %s", name, exc)
    if not injected and cookies:
        for name, value in cookies.items():
            cookie = rnet.Cookie(name=name, value=value, domain=_get_domain(url))
            client.cookie_jar.add(cookie, origin)

    # Kirim request
    request_kwargs: dict[str, Any] = {"headers": request_headers}
    if request_body is not None:
        request_kwargs["body"] = request_body

    resp = await client.request(rnet_method, url, **request_kwargs)

    status       = int(str(resp.status).split()[0])  # "200 OK" -> 200
    resp_text    = await resp.text()
    # HeaderMap.keys() returns bytes, .get() needs str key
    hmap = resp.headers
    resp_headers = {
        k.decode() if isinstance(k, bytes) else str(k):
        str(hmap.get(k.decode() if isinstance(k, bytes) else str(k)) or "")
        for k in hmap.keys()
    }

    logger.info("rnet fetch: %s → %d", url, status)
    return {
        "status":  status,
        "body":    resp_text,
        "headers": resp_headers,
        "url":     str(resp.url),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"

def _get_domain(url: str) -> str:
    return urlparse(url).hostname or ""
