"""
turnstile_solver.py — Cloudflare Turnstile solver menggunakan patchright.

Teknik yang terbukti bekerja (dari referensi Theyka/Turnstile-Solver):
  - Inject HTML buatan sendiri via page.route() ke URL target
  - HTML berisi <div class="cf-turnstile" data-sitekey="...">
  - CF percaya widget dirender di domain yang benar (karena URL sama)
  - Poll input[name=cf-turnstile-response] untuk token
  - Klik div .cf-turnstile jika token belum muncul

Fitur:
  find_sitekeys — scan halaman, kumpulkan semua kandidat sitekey + rekomendasi
  min           — butuh sitekey eksplisit, cepat ~3–15 detik
  max           — buka halaman asli dulu, extract sitekey (pilih rekomendasi), lalu solve
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from patchright.async_api import async_playwright, Page, BrowserContext

logger = logging.getLogger("bypass-cf.turnstile")

HEADLESS: bool      = os.getenv("HEADLESS", "false").lower() in ("1", "true", "yes")
MAX_CONCURRENT: int = int(os.getenv("MAX_CONCURRENT", "2"))
_semaphore          = asyncio.Semaphore(MAX_CONCURRENT)

# HTML yang di-serve via page.route() — widget dirender di domain target
_HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Turnstile</title>
  <script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>
</head>
<body>
  {turnstile_div}
</body>
</html>
"""

# JS untuk mengumpulkan SEMUA kandidat sitekey Turnstile dari halaman:
# DOM widget, iframe Turnstile yang ter-render, variabel global, dan isi <script>.
_COLLECT_SITEKEYS_JS = r"""
(function() {
  const out = [];
  const SK_RE = /^[0-9]x[0-9A-Za-z_\-]{15,}$/;
  const isSk = (s) => typeof s === 'string' && SK_RE.test(s.trim());
  const add = (sk, source, meta) => {
    if (!isSk(sk)) return;
    const base = { sitekey: sk.trim(), source: source };
    out.push(Object.assign(base, meta || {}));
  };
  const cleanAttr = (el, name) => {
    try { return (el.getAttribute(name) || '').trim(); } catch(e) { return ''; }
  };
  const isVisible = (el) => {
    try {
      if (!el || !el.isConnected) return false;
      const cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    } catch(e) { return false; }
  };
  const widgetType = (size, appearance) => {
    const s = (size || '').toLowerCase();
    const a = (appearance || '').toLowerCase();
    return (s === 'invisible' || a === 'interaction-only') ? 'invisible' : 'visible';
  };

  // 1) Widget Turnstile yang dirender di DOM (punya atribut sitekey)
  for (const el of document.querySelectorAll(
      '.cf-turnstile, [data-sitekey], [sitekey], [data-turnstile-sitekey], [data-site-key]')) {
    const sk = cleanAttr(el, 'data-sitekey') || cleanAttr(el, 'sitekey') ||
               cleanAttr(el, 'data-turnstile-sitekey') || cleanAttr(el, 'data-site-key');
    if (!isSk(sk)) continue;
    const size = cleanAttr(el, 'data-size') || cleanAttr(el, 'size');
    const appearance = cleanAttr(el, 'data-appearance') || cleanAttr(el, 'appearance');
    const execution = cleanAttr(el, 'data-execution') || cleanAttr(el, 'execution');
    const form = el.closest ? el.closest('form') : null;
    let label = cleanAttr(el, 'data-label') || cleanAttr(el, 'aria-label') || cleanAttr(el, 'id');
    if (!label && form) label = cleanAttr(form, 'id') || cleanAttr(form, 'name') || cleanAttr(form, 'action');
    add(sk, 'dom_widget', {
      visible: isVisible(el),
      widget_type: widgetType(size, appearance),
      action: cleanAttr(el, 'data-action') || cleanAttr(el, 'action'),
      cdata: cleanAttr(el, 'data-cdata') || cleanAttr(el, 'cdata'),
      size: size, appearance: appearance, execution: execution,
      in_form: !!form, label: label,
    });
  }

  // 2) Iframe Turnstile yang sudah ter-render (sitekey ada di URL)
  for (const ifr of document.querySelectorAll('iframe')) {
    const src = ifr.src || '';
    if (!src.includes('challenges.cloudflare.com') && !src.includes('turnstile')) continue;
    let sk = null;
    let u = null;
    try {
      u = new URL(src);
      const fromQuery = u.searchParams.get('sitekey') || u.searchParams.get('k');
      if (isSk(fromQuery)) sk = fromQuery;
      if (!sk) {
        for (const part of u.pathname.split('/')) {
          let dec = part;
          try { dec = decodeURIComponent(part); } catch(e) {}
          if (isSk(dec)) { sk = dec; break; }
        }
      }
    } catch(e) {}
    if (!sk) continue;
    let hostWidget = null;
    try { hostWidget = ifr.closest('.cf-turnstile, [data-sitekey]'); } catch(e) {}
    const size = hostWidget ? (cleanAttr(hostWidget, 'data-size') || cleanAttr(hostWidget, 'size')) : '';
    const appearance = hostWidget ? (cleanAttr(hostWidget, 'data-appearance') || cleanAttr(hostWidget, 'appearance')) : '';
    add(sk, 'iframe', {
      visible: isVisible(ifr),
      widget_type: widgetType(size, appearance),
      action: hostWidget ? (cleanAttr(hostWidget, 'data-action') || cleanAttr(hostWidget, 'action')) : '',
      cdata: hostWidget ? (cleanAttr(hostWidget, 'data-cdata') || cleanAttr(hostWidget, 'cdata')) : '',
      size: size, appearance: appearance, execution: '',
      in_form: !!(hostWidget && hostWidget.closest && hostWidget.closest('form')),
      label: hostWidget ? cleanAttr(hostWidget, 'id') : '',
      frame_url: src,
    });
  }

  // 3) Variabel global window
  try {
    const candidates = ['__tsParams', '__TURNSTILE_SITEKEY__', 'TURNSTILE_SITEKEY',
                        'turnstileSiteKey', 'turnstileSitekey', 'sitekey'];
    for (const key of candidates) {
      const v = window[key];
      if (typeof v === 'string' && isSk(v)) {
        add(v, 'window', { visible: null, widget_type: 'unknown', action: '', cdata: '',
                           in_form: false, label: key });
      } else if (v && typeof v === 'object' && isSk(v.sitekey)) {
        add(v.sitekey, 'window', { visible: null, widget_type: 'unknown',
                                   action: v.action || '', cdata: v.cdata || '',
                                   in_form: false, label: key });
      }
    }
  } catch(e) {}

  // 4) Isi <script> inline: config SPA/Next.js/JSON, termasuk yang menyebut invisible
  //    dan payload yang di-escape (mis. Next.js RSC: \"siteKey\":\"0x...\")
  const namedRe = /([A-Za-z0-9_$."'\-]{0,80}(?:turnstile|site)[A-Za-z0-9_$."'\-]{0,40})\s*[:=]\s*["']([0-9]x[0-9A-Za-z_\-]{15,})["']/gi;
  const dataAttrRe = /data-sitekey\s*=\s*["']([0-9]x[0-9A-Za-z_\-]{15,})["']/gi;
  const genericRe = /["']([0-9]x[0-9A-Za-z_\-]{15,})["']/g;
  for (const s of document.querySelectorAll('script')) {
    if (s.src) continue;
    const txt = s.textContent || '';
    if (!txt || !/[0-9]x[0-9A-Za-z_\-]{15,}/.test(txt)) continue;
    const variants = [txt];
    const unescaped = txt.replace(/\\"/g, '"').replace(/\\'/g, "'").replace(/\\\\/g, '\\');
    if (unescaped !== txt) variants.push(unescaped);
    const seen = new Set();
    for (const text of variants) {
      let m;
      namedRe.lastIndex = 0;
      while ((m = namedRe.exec(text))) {
        const val = m[2];
        if (!isSk(val)) continue;
        const rawName = (m[1] || '').replace(/^["'.\-]+|["'.\-]+$/g, '');
        const low = rawName.toLowerCase();
        if (!low.includes('sitekey') && !low.includes('site_key') && !low.includes('siteid')) continue;
        seen.add(val);
        add(val, 'script', {
          visible: null,
          widget_type: low.includes('invisible') ? 'invisible' : 'visible',
          action: '', cdata: '', in_form: false, label: rawName.slice(0, 100),
        });
      }
      dataAttrRe.lastIndex = 0;
      while ((m = dataAttrRe.exec(text))) {
        const val = m[1];
        if (!isSk(val) || seen.has(val)) continue;
        seen.add(val);
        add(val, 'script', { visible: null, widget_type: 'visible', action: '', cdata: '',
                             in_form: false, label: 'data-sitekey' });
      }
      genericRe.lastIndex = 0;
      while ((m = genericRe.exec(text))) {
        const val = m[1];
        if (!isSk(val) || seen.has(val)) continue;
        seen.add(val);
        add(val, 'script', { visible: null, widget_type: 'unknown', action: '', cdata: '',
                             in_form: false, label: '' });
      }
    }
  }
  return out;
})()
"""

# Sitekey valid: produksi 0x4AAAA... atau test key 1x/2x/3x000...
_SITEKEY_VALUE_RE = re.compile(r"^[0-9]x[0-9A-Za-z_\-]{15,}$")

# Regex sitekey test resmi Cloudflare: 1x/2x/3x00000000000000000000XX
_TEST_KEY_RE = re.compile(r"^[123]x0{10,}", re.I)
_SOURCE_PRIORITY = ("dom_widget", "iframe", "window", "script")
# Field yang digabung saat kandidat dengan sitekey sama muncul dari beberapa sumber
_MERGE_LIST_FIELDS = (
    ("widget_types", "widget_type"),
    ("actions", "action"),
    ("cdatas", "cdata"),
    ("labels", "label"),
    ("frame_urls", "frame_url"),
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _proxy_config(proxy: str | None) -> dict | None:
    """Ubah proxy URL (boleh berisi user:pass) ke format proxy Playwright."""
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
    """
    launch_persistent_context sesuai best practice patchright:
    channel="chrome", no_viewport=True, tanpa custom UA/headers.
    User-data-dir sementara dan dibersihkan setelah selesai.
    """
    with tempfile.TemporaryDirectory(
        prefix="patchright_ts_", ignore_cleanup_errors=True
    ) as tmp:
        context: BrowserContext = await pw.chromium.launch_persistent_context(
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


async def _first_page(context: BrowserContext) -> Page:
    """Pakai tab awal dari persistent context (hindari tab about:blank ekstra)."""
    return context.pages[0] if context.pages else await context.new_page()


def _make_html(sitekey: str, action: str = "", cdata: str = "") -> str:
    div = f'<div class="cf-turnstile" data-sitekey="{sitekey}" data-theme="light"'
    if action:
        div += f' data-action="{action}"'
    if cdata:
        div += f' data-cdata="{cdata}"'
    div += "></div>"
    return _HTML_TEMPLATE.format(turnstile_div=div)


def _normalize_url(url: str) -> str:
    """Pastikan URL diakhiri / agar page.route() match dengan goto()."""
    return url if url.endswith("/") else url + "/"


async def _maybe_ai_recommend(
    url: str,
    candidates: list[dict[str, Any]],
    page_context: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str, str, bool, str]:
    """
    Coba minta rekomendasi AI lewat `ai_reasoner.recommend_with_ai()`.

    Return: (candidates, reason_override, reason_source, ai_used, ai_note)
    Kalau AI tidak tersedia / error / jawaban tidak valid -> fallback heuristic.
    """
    if not candidates:
        return candidates, "", "heuristic", False, ""
    try:
        import ai_reasoner
    except Exception as exc:
        return (
            candidates, "", "heuristic_fallback", False,
            f"Modul AI tidak tersedia: {exc}; memakai heuristic.",
        )
    if not getattr(ai_reasoner, "AI_CONFIGURED", False):
        return (
            candidates, "", "heuristic_fallback", False,
            getattr(ai_reasoner, "AI_NOT_CONFIGURED_NOTE", "AI belum dikonfigurasi; memakai heuristic."),
        )
    try:
        res = await ai_reasoner.recommend_with_ai(url, candidates, page_context or {})
    except Exception as exc:
        logger.warning("AI reasoner error: %s — fallback ke heuristic", exc)
        return (
            candidates, "", "heuristic_fallback", False,
            f"AI error: {exc}; memakai heuristic.",
        )
    if not isinstance(res, dict) or not res.get("sitekey"):
        return (
            candidates, "", "heuristic_fallback", False,
            "AI tidak mengembalikan rekomendasi valid; memakai heuristic.",
        )
    chosen = str(res["sitekey"]).strip()
    match = next((c for c in candidates if c.get("sitekey") == chosen), None)
    if match is None:
        return (
            candidates, "", "heuristic_fallback", False,
            f"AI memilih sitekey yang tidak ada di kandidat ({chosen}); memakai heuristic.",
        )
    ordered = [match] + [c for c in candidates if c is not match]
    for idx, c in enumerate(ordered):
        c["recommended"] = idx == 0
    reason = str(res.get("reason") or match.get("reason") or "").strip()
    return ordered, reason, "ai", True, ""


def _sitekey_from_frame_url(url: str) -> str | None:
    """Ambil sitekey dari URL iframe Turnstile (query ?sitekey= atau path)."""
    if not url:
        return None
    if "challenges.cloudflare.com" not in url and "turnstile" not in url:
        return None
    try:
        p = urlparse(url)
    except Exception:
        return None
    qs = parse_qs(p.query)
    for key in ("sitekey", "k"):
        for val in qs.get(key, []):
            if _SITEKEY_VALUE_RE.match(val):
                return val
    for part in p.path.split("/"):
        if not part:
            continue
        try:
            dec = unquote(part)
        except Exception:
            dec = part
        if _SITEKEY_VALUE_RE.match(dec):
            return dec
    return None


async def _collect_sitekeys_raw(page: Page) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        data = await page.evaluate(_COLLECT_SITEKEYS_JS, isolated_context=False)
        if isinstance(data, list):
            out.extend(data)
    except Exception:
        pass

    # Scan page.frames juga — Turnstile sering menaruh iframe di dalam shadow DOM
    # (closed shadow root) sehingga tidak terlihat oleh document.querySelectorAll('iframe').
    try:
        frames = list(page.frames)
    except Exception:
        frames = []
    for frame in frames:
        try:
            furl = frame.url or ""
        except Exception:
            continue
        sk = _sitekey_from_frame_url(furl)
        if not sk:
            continue
        visible: bool | None = None
        try:
            fe = await frame.frame_element()
            box = await fe.bounding_box()
            if box is not None:
                visible = box.get("width", 0) > 0 and box.get("height", 0) > 0
        except Exception:
            pass
        out.append({
            "sitekey": sk,
            "source": "iframe",
            "visible": visible,
            "widget_type": "visible" if visible else "unknown",
            "action": "",
            "cdata": "",
            "in_form": False,
            "label": "",
            "frame_url": furl,
        })
    return out


def _rank_candidates(
    raw: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
    """
    Gabungkan kandidat sitekey dari berbagai sumber, beri skor, urutkan, dan
    pilih satu rekomendasi.

    Heuristik rekomendasi (skor tertinggi):
      - Widget yang benar-benar ter-render & terlihat di DOM (paling cocok)
      - Iframe Turnstile yang terlihat
      - Konfigurasi script / window untuk widget normal
      - Bonus jika widget berada di dalam <form> / punya action
      - Penalti untuk widget invisible dan sitekey test/dummy jika ada kandidat lain
      - Seri skor: urutan kemunculan di halaman (document order) menang
    """
    merged: dict[str, dict[str, Any]] = {}
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        sk = str(item.get("sitekey") or "").strip()
        if not sk:
            continue
        entry = merged.get(sk)
        if entry is None:
            entry = {
                "sitekey": sk,
                "sources": [],
                "widget_types": [],
                "actions": [],
                "cdatas": [],
                "labels": [],
                "frame_urls": [],
                "visible": None,
                "in_form": False,
                "is_test": bool(_TEST_KEY_RE.match(sk)),
            }
            merged[sk] = entry
        src = str(item.get("source") or "").strip()
        if src and src not in entry["sources"]:
            entry["sources"].append(src)
        for target, src_key in _MERGE_LIST_FIELDS:
            val = str(item.get(src_key) or "").strip()
            if val and val not in entry[target]:
                entry[target].append(val)
        vis = item.get("visible")
        if vis is True:
            entry["visible"] = True
        elif vis is False and entry["visible"] is None:
            entry["visible"] = False
        if item.get("in_form"):
            entry["in_form"] = True

    if not merged:
        return [], None, ""

    total = len(merged)
    scored: list[dict[str, Any]] = []
    for entry in merged.values():
        wtypes = entry["widget_types"]
        if "visible" in wtypes:
            ctype = "visible"
        elif "invisible" in wtypes:
            ctype = "invisible"
        else:
            ctype = "unknown"
        entry["type"] = ctype

        score = 0
        reasons: list[str] = []
        sources = entry["sources"]
        if "dom_widget" in sources:
            score += 100
            if entry["visible"] is True:
                score += 40
                reasons.append("widget Turnstile ter-render dan terlihat di DOM")
            elif ctype == "invisible":
                score += 5
                reasons.append("widget Turnstile ter-render di DOM tapi bertipe invisible")
            else:
                score += 10
                reasons.append("widget Turnstile ada di DOM tapi tidak terlihat")
        elif "iframe" in sources:
            score += 80
            if entry["visible"] is True:
                score += 40
                reasons.append("iframe Turnstile terlihat ter-render di halaman")
            else:
                score += 5
                reasons.append("iframe Turnstile ada tapi tidak terlihat")
        elif "window" in sources:
            score += 70
            if ctype == "invisible":
                score += 5
                reasons.append("variabel global window (invisible)")
            else:
                score += 25
                reasons.append("variabel global window halaman")
        elif "script" in sources:
            if ctype == "invisible":
                score += 35
                reasons.append("konfigurasi script halaman, bertipe invisible")
            elif ctype == "visible":
                score += 65
                reasons.append("konfigurasi script halaman (widget normal)")
            else:
                score += 50
                reasons.append("terdapat di dalam script halaman")
        else:
            score += 10
            reasons.append("sumber tidak diketahui")

        if ctype == "invisible":
            score -= 15
            if total > 1:
                reasons.append("invisible lebih berisiko gagal/lambat di mode=min")
        if entry["in_form"]:
            score += 12
            reasons.append("berada di dalam <form>")
        if entry["actions"]:
            score += 6
            reasons.append(f"punya data-action={entry['actions'][0]!r}")
        if entry["cdatas"]:
            score += 3
            reasons.append("punya data-cdata")
        if entry["is_test"]:
            if total > 1:
                score -= 120
                reasons.append("sitekey test/dummy Cloudflare (hindari jika ada sitekey produksi)")
            else:
                reasons.append("sitekey test/dummy Cloudflare")
        if len(sources) > 1:
            score += 4
            reasons.append(f"terdeteksi dari {len(sources)} sumber ({', '.join(sources)})")

        entry["score"] = score
        entry["reason"] = "; ".join(reasons)
        scored.append(entry)

    # Stable sort: skor sama → urutan kemunculan di halaman dipertahankan
    scored.sort(key=lambda c: -c["score"])
    for idx, c in enumerate(scored):
        c["recommended"] = idx == 0

    best = scored[0]
    if total == 1:
        reason = (
            f"Hanya ada satu sitekey Turnstile yang ditemukan. Dipilih {best['sitekey']} "
            f"karena {best['reason']}."
        )
    else:
        reason = (
            f"Dari {total} sitekey yang ditemukan, direkomendasikan {best['sitekey']} "
            f"(skor {best['score']}) karena {best['reason']}. Kandidat lain tetap tersedia "
            f"sebagai alternatif di field sitekeys (sudah diurutkan dari skor tertinggi)."
        )

    public: list[dict[str, Any]] = []
    for c in scored:
        public.append({
            "sitekey": c["sitekey"],
            "recommended": c["recommended"],
            "score": c["score"],
            "type": c["type"],
            "is_test": c["is_test"],
            "sources": c["sources"],
            "visible": c["visible"],
            "in_form": c["in_form"],
            "action": c["actions"][0] if c["actions"] else "",
            "cdata": c["cdatas"][0] if c["cdatas"] else "",
            "label": c["labels"][0] if c["labels"] else "",
            "reason": c["reason"],
        })
    return public, public[0], reason


async def _click_turnstile(page: Page, allow_fallback: bool = False) -> bool:
    """
    Klik checkbox Turnstile.

    PENTING: jangan klik tengah div .cf-turnstile — div itu block element
    selebar halaman, jadi titik tengahnya jauh di kanan iframe dan meleset
    dari checkbox. Klik langsung checkbox di dalam iframe Turnstile.

    Kalau checkbox belum ada (widget masih loading / sedang verifikasi /
    invisible widget), jangan klik apa-apa — cukup tunggu token.
    """
    # 1) Checkbox asli di dalam iframe challenges.cloudflare.com
    for frame in page.frames:
        if "challenges.cloudflare.com" not in frame.url:
            continue
        try:
            cb = frame.locator("input[type='checkbox']")
            if await cb.count() == 0:
                return False  # belum siap / spinner / invisible widget
            try:
                if await cb.is_checked(timeout=300):
                    return False  # sudah dicentang, tinggal tunggu token
            except Exception:
                pass
            if not await cb.is_visible(timeout=300):
                return False
            await cb.click(timeout=1500)
            return True
        except Exception:
            return False

    if not allow_fallback:
        return False

    # 2) Fallback: klik area checkbox (kiri) di dalam bounding box iframe
    try:
        iframe = page.locator("iframe[src*='challenges.cloudflare.com']").first
        if await iframe.count() > 0:
            box = await iframe.bounding_box(timeout=500)
            if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                await page.mouse.click(
                    box["x"] + min(30, box["width"] / 2),
                    box["y"] + box["height"] / 2,
                )
                return True
    except Exception:
        pass

    # 3) Fallback terakhir: perkecil div agar titik tengahnya jatuh di checkbox
    try:
        widget = page.locator(".cf-turnstile").first
        if await widget.count() > 0:
            await widget.evaluate(
                "el => { el.style.width = '70px'; }", isolated_context=False
            )
            await widget.click(timeout=1000)
            return True
    except Exception:
        pass

    return False


async def _poll_token(page: Page, budget_s: float) -> str | None:
    """
    Poll input[name=cf-turnstile-response] tiap 400ms.
    Coba klik checkbox Turnstile secara berkala selama token masih kosong.
    """
    started     = time.time()
    deadline    = started + budget_s
    last_click  = 0.0

    while time.time() < deadline:
        try:
            value = await page.input_value("[name=cf-turnstile-response]", timeout=500)
            if value and len(value) > 20:
                return value
        except Exception:
            pass

        now = time.time()
        if now - last_click >= 2.0 and now + 0.5 < deadline:
            last_click = now
            try:
                # Beri waktu widget Turnstile selesai render sebelum fallback
                clicked = await _click_turnstile(
                    page, allow_fallback=(now - started) >= 5.0
                )
                if clicked:
                    logger.info("Turnstile: checkbox clicked")
            except Exception:
                pass

        await asyncio.sleep(0.4)

    return None


async def _is_waf_challenge(page: Page) -> bool:
    try:
        title = (await page.title()).lower()
        return any(k in title for k in ("just a moment", "attention required", "checking your browser"))
    except Exception:
        return False


async def _detect_waf(page: Page, window_s: float = 3.0) -> bool:
    """
    Deteksi halaman WAF Cloudflare.
    Kalau judul halaman sudah ada dan bukan judul WAF, langsung return False
    (tidak perlu menunggu window habis). Kalau judul masih kosong, tunggu
    sampai window habis untuk memberi kesempatan challenge termuat.
    """
    deadline = time.time() + window_s
    while time.time() < deadline:
        if await _is_waf_challenge(page):
            return True
        try:
            title = (await page.title()).strip()
        except Exception:
            title = ""
        if title:
            return False  # judul sudah ada dan bukan halaman WAF
        await asyncio.sleep(0.25)
    return False


async def _wait_waf_clear(page: Page, budget_s: float) -> bool:
    deadline = time.time() + budget_s
    while time.time() < deadline:
        if not await _is_waf_challenge(page):
            await asyncio.sleep(0.8)
            return True
        await asyncio.sleep(0.5)
    return False


# ---------------------------------------------------------------------------
# Public: find-sitekey
# ---------------------------------------------------------------------------

async def find_sitekeys(
    url: str,
    proxy: str | None = None,
    timeout: int = 20,
    use_ai: bool = True,
) -> dict[str, Any]:
    """
    Buka halaman target lalu kumpulkan semua kandidat sitekey Turnstile dari:
    widget DOM, iframe yang ter-render, variabel global, dan isi <script>.

    Kalau ada lebih dari satu sitekey, setiap kandidat diberi skor dan
    rekomendasi ('recommended') berisi sitekey yang paling cocok dipakai
    untuk mode=min. Kandidat lain tetap dikembalikan sebagai alternatif.

    use_ai=True (default): minta rekomendasi/penjelasan dari ai_reasoner
    (chatai); kalau AI error, otomatis fallback ke heuristic.
    use_ai=False: reason & rekomendasi murni heuristic deterministik.
    """
    proxy_config = _proxy_config(proxy)
    target_url = url
    started_at = time.time()

    async with _semaphore:
        async with async_playwright() as pw:
            async with _browser_context(pw, proxy_config) as context:
                page = await _first_page(context)

                logger.info("Find-sitekey: navigating to %s", target_url)
                try:
                    # commit = kembali begitu byte pertama masuk, tidak menunggu
                    # halaman/redirect WAF selesai (lebih aman dari ERR_ABORTED).
                    await page.goto(target_url, wait_until="commit", timeout=30_000)
                except Exception as exc:
                    logger.warning("Find-sitekey: goto commit warning: %s", exc)

                # Kalau ada WAF Cloudflare, tunggu sampai halaman asli terbuka
                if await _detect_waf(page, 3.0):
                    logger.info("Find-sitekey: WAF detected, waiting...")
                    budget = max(5.0, timeout - (time.time() - started_at) - 2.0)
                    if not await _wait_waf_clear(page, budget):
                        raise TimeoutError(f"WAF did not clear within {timeout}s")
                    logger.info("Find-sitekey: WAF cleared")

                # Poll sampai kandidat ditemukan dan stabil (2 pass berturut-turut)
                deadline = started_at + timeout
                raw: list[dict[str, Any]] = []
                last_keys: tuple[str, ...] = ()
                stable = 0
                while time.time() < deadline:
                    raw = await _collect_sitekeys_raw(page)
                    keys = tuple(sorted({
                        str(x.get("sitekey"))
                        for x in raw
                        if isinstance(x, dict) and x.get("sitekey")
                    }))
                    if keys:
                        if keys == last_keys:
                            stable += 1
                            if stable >= 1:
                                break
                        else:
                            stable = 0
                            last_keys = keys
                    await asyncio.sleep(0.8)

                candidates, best, reason = _rank_candidates(raw)
                reason_source = "heuristic"
                ai_used = False
                ai_note = ""
                if use_ai and best:
                    page_ctx: dict[str, Any] = {"title": "", "final_url": page.url}
                    try:
                        page_ctx["title"] = await page.title()
                    except Exception:
                        pass
                    (
                        candidates, ai_reason, reason_source, ai_used, ai_note
                    ) = await _maybe_ai_recommend(url, candidates, page_ctx)
                    best = candidates[0] if candidates else None
                    if ai_used and ai_reason:
                        reason = ai_reason
                    elif ai_note:
                        logger.info("Find-sitekey: %s", ai_note)

                elapsed_ms = round((time.time() - started_at) * 1000)
                if best:
                    logger.info(
                        "Find-sitekey: %d kandidat ditemukan, rekomendasi=%s [%s] (%s)",
                        len(candidates), best["sitekey"], reason_source, best["reason"],
                    )
                else:
                    logger.info("Find-sitekey: tidak ada sitekey ditemukan (%dms)", elapsed_ms)

                return {
                    "url": url,
                    "found": bool(candidates),
                    "recommended": best["sitekey"] if best else None,
                    "reason": reason or "Tidak ada sitekey Turnstile yang ditemukan di halaman.",
                    "reason_source": reason_source,
                    "ai_used": ai_used,
                    "ai_note": ai_note,
                    "sitekeys": candidates,
                    "elapsed_ms": elapsed_ms,
                }


# ---------------------------------------------------------------------------
# Public: turnstile-min
# ---------------------------------------------------------------------------

async def solve_turnstile_min(
    url: str,
    sitekey: str,
    proxy: str | None = None,
    timeout: int = 60,
    action: str = "",
    cdata: str = "",
) -> dict[str, Any]:
    """
    Solve Turnstile dengan inject HTML widget ke URL target via page.route().

    CF menerima token karena widget dirender di domain yang benar.
    Butuh sitekey eksplisit. ~3–15 detik.
    """
    proxy_config = _proxy_config(proxy)
    target_url   = _normalize_url(url)
    started_at   = time.time()

    async with _semaphore:
        async with async_playwright() as pw:
            async with _browser_context(pw, proxy_config) as context:
                page = await _first_page(context)

                # Serve HTML buatan kita di URL target
                html = _make_html(sitekey, action=action, cdata=cdata)

                async def _handle_route_min(route):
                    await route.fulfill(
                        status=200,
                        content_type="text/html",
                        body=html,
                    )

                await page.route(target_url, _handle_route_min)

                logger.info("Turnstile-min: goto %s (sitekey=%s)", target_url, sitekey)
                await page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)

                remaining = max(5.0, timeout - (time.time() - started_at))
                token = await _poll_token(page, remaining)

                if not token:
                    raise TimeoutError(
                        f"Turnstile token not received within {timeout}s (min mode)"
                    )

                solve_time_ms = round((time.time() - started_at) * 1000)
                logger.info("Turnstile-min solved in %dms", solve_time_ms)

                return {
                    "token":        token,
                    "sitekey":      sitekey,
                    "url":          url,
                    "mode":         "turnstile-min",
                    "solve_time_ms": solve_time_ms,
                }


# ---------------------------------------------------------------------------
# Public: turnstile-max
# ---------------------------------------------------------------------------

async def solve_turnstile_max(
    url: str,
    proxy: str | None = None,
    timeout: int = 60,
    action: str = "",
    cdata: str = "",
    use_ai: bool = True,
) -> dict[str, Any]:
    """
    Solve Turnstile dengan auto-detect sitekey dari halaman asli,
    lalu inject HTML widget ke URL yang sama via page.route().

    Tidak butuh sitekey dari caller. ~5–25 detik.

    Alur:
      1. Buka halaman asli tanpa route → extract sitekey dari DOM
      2. Bypass WAF jika ada
      3. Pasang route dengan HTML widget + sitekey yang sudah diketahui
      4. Reload halaman → CF serve widget di domain yang benar
      5. Poll token
    """
    proxy_config = _proxy_config(proxy)
    target_url   = _normalize_url(url)
    started_at   = time.time()

    async with _semaphore:
        async with async_playwright() as pw:
            async with _browser_context(pw, proxy_config) as context:
                page = await _first_page(context)

                # ── STEP 1: buka halaman asli, extract sitekey ──────────────
                logger.info("Turnstile-max: navigating to %s", target_url)
                try:
                    # commit = kembali begitu byte pertama masuk, tidak menunggu
                    # halaman/redirect WAF selesai (lebih aman dari ERR_ABORTED).
                    await page.goto(target_url, wait_until="commit", timeout=30_000)
                except Exception as exc:
                    logger.warning("Turnstile-max: goto commit warning: %s", exc)

                # ── STEP 2: bypass WAF jika terdeteksi ──────────────────────
                if await _detect_waf(page, 3.0):
                    logger.info("Turnstile-max: WAF detected, waiting...")
                    budget = max(5.0, timeout - (time.time() - started_at) - 20.0)
                    if not await _wait_waf_clear(page, budget):
                        raise TimeoutError(f"WAF did not clear within {timeout}s")
                    logger.info("Turnstile-max: WAF cleared")

                # ── STEP 3: extract semua sitekey & pilih rekomendasi ───────
                # Tunggu JS hydration selesai — SPA butuh lebih lama
                params: dict[str, Any] | None = None
                candidates: list[dict[str, Any]] = []
                rec_reason = ""
                reason_source = "heuristic"
                ai_used = False
                ai_note = ""
                for wait_s in (1.0, 1.5, 2.5, 3.5, 4.0):
                    await asyncio.sleep(wait_s)
                    raw = await _collect_sitekeys_raw(page)
                    candidates, params, rec_reason = _rank_candidates(raw)
                    if params:
                        if use_ai:
                            page_ctx: dict[str, Any] = {
                                "title": "", "final_url": page.url,
                            }
                            try:
                                page_ctx["title"] = await page.title()
                            except Exception:
                                pass
                            (
                                candidates, ai_reason, reason_source, ai_used, ai_note
                            ) = await _maybe_ai_recommend(url, candidates, page_ctx)
                            params = candidates[0] if candidates else params
                            if ai_used and ai_reason:
                                rec_reason = ai_reason
                            elif ai_note:
                                logger.info("Turnstile-max: %s", ai_note)
                        if len(candidates) > 1:
                            logger.info(
                                "Turnstile-max: %d sitekey ditemukan: %s",
                                len(candidates),
                                ", ".join(c["sitekey"] for c in candidates),
                            )
                            logger.info(
                                "Turnstile-max: rekomendasi -> %s [%s] (%s)",
                                params["sitekey"], reason_source, rec_reason,
                            )
                        break
                    if time.time() - started_at >= timeout - 12.0:
                        break
                    logger.debug("Turnstile-max: sitekey not found yet, waiting more...")

                if not params:
                    raise ValueError(
                        "Sitekey tidak ditemukan di halaman. "
                        "Coba cek dengan POST /sitekey atau gunakan mode=min dengan sitekey eksplisit."
                    )

                sitekey = params["sitekey"]
                action  = action or params.get("action", "")
                cdata   = cdata or params.get("cdata", "")
                logger.info(
                    "Turnstile-max: sitekey=%s action=%r cdata=%r",
                    sitekey, action, cdata,
                )

                # ── STEP 4: pasang route + reload ───────────────────────────
                html = _make_html(sitekey, action=action, cdata=cdata)

                async def _handle_route_max(route):
                    await route.fulfill(
                        status=200,
                        content_type="text/html",
                        body=html,
                    )

                await page.route(target_url, _handle_route_max)

                logger.info("Turnstile-max: reloading with injected widget...")
                await page.goto(target_url, wait_until="domcontentloaded", timeout=20_000)

                # ── STEP 5: poll token ──────────────────────────────────────
                remaining = max(5.0, timeout - (time.time() - started_at))
                token = await _poll_token(page, remaining)

                if not token:
                    raise TimeoutError(
                        f"Turnstile token not received within {timeout}s (max mode)"
                    )

                # Ambil cookies dan UA
                raw_cookies = await context.cookies()
                try:
                    user_agent = await page.evaluate(
                        "navigator.userAgent", isolated_context=False
                    )
                except Exception:
                    user_agent = ""

                solve_time_ms = round((time.time() - started_at) * 1000)
                logger.info("Turnstile-max solved in %dms, token_len=%d", solve_time_ms, len(token))

                return {
                    "token":         token,
                    "sitekey":       sitekey,
                    "sitekey_reason": rec_reason or params.get("reason", ""),
                    "reason_source": reason_source,
                    "ai_used":       ai_used,
                    "ai_note":       ai_note,
                    "sitekey_candidates": [
                        {
                            "sitekey": c["sitekey"],
                            "recommended": c["recommended"],
                            "score": c["score"],
                            "reason": c["reason"],
                        }
                        for c in candidates
                    ],
                    "url":           url,
                    "mode":          "turnstile-max",
                    "solve_time_ms": solve_time_ms,
                    "cookies":       {c["name"]: c["value"] for c in raw_cookies},
                    "user_agent":    user_agent,
                }
