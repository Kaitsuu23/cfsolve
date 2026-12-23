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


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def fetch_with_session(
    url: str,
    *,
    cookies: dict[str, str] | None = None,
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
    headers     : Extra request headers (di-merge dengan headers rnet default).
    user_agent  : UA string dari bypass session. Harus match dengan UA saat bypass.
    method      : HTTP method string (GET, POST, PUT, DELETE, PATCH).
    body        : Request body — dict di-JSON encode otomatis.
    proxy       : Proxy string, e.g. "http://user:pass@host:port".
    timeout     : Seconds timeout.
    use_browser : Deprecated, diabaikan.
    """
    cookies = cookies or {}
    method_upper = method.upper()
    rnet_method = _METHOD_MAP.get(method_upper, rnet.Method.GET)

    # Siapkan body
    request_body: str | None = None
    extra_headers = dict(headers or {})
    if body is not None:
        if isinstance(body, dict):
            request_body = _json.dumps(body)
            extra_headers.setdefault("content-type", "application/json")
        else:
            request_body = str(body)

    logger.info(
        "rnet fetch: %s %s — cookies=[%s] ua=%.70s",
        method_upper, url,
        ", ".join(cookies.keys()) if cookies else "none",
        user_agent or "(rnet default)",
    )

    # Bangun Client — ringan, tidak spawn proses/browser apapun
    client_kwargs: dict[str, Any] = {
        "emulation":   _EMULATION,
        "cookie_store": True,
        "timeout":     timedelta(seconds=timeout),
    }
    # Kirim UA yang sama persis dengan yang dipakai saat bypass agar konsisten
    # dengan sec-ch-ua hints dan TLS fingerprint
    if user_agent:
        client_kwargs["user_agent"] = user_agent
    if proxy:
        client_kwargs["proxies"] = rnet.Proxy.all(proxy)

    client = Client(**client_kwargs)

    # Inject cookies ke jar sebelum request
    if cookies:
        origin = _get_origin(url)
        for name, value in cookies.items():
            cookie = rnet.Cookie(name=name, value=value, domain=_get_domain(url))
            client.cookie_jar.add(cookie, origin)

    # Kirim request
    request_kwargs: dict[str, Any] = {}
    if extra_headers:
        request_kwargs["headers"] = extra_headers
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
