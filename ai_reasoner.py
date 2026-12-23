"""
ai_reasoner.py — rekomendasi sitekey Turnstile berbasis AI.

Provider : chatai (port dari rest-api/src/services/chatai.js)
Endpoint : us-central1-ai-chat-bot-bf47e.cloudfunctions.net/chat_function_android
Model    : gpt-4o-mini (default, bisa diubah lewat env AI_MODEL -> gpt-4o / gpt-4o-mini)

Dipakai oleh:
  - POST /sitekey          (default use_ai=true)
  - POST /turnstile max    (default use_ai=true)

Kalau AI gagal / response tidak valid / memilih sitekey di luar kandidat,
turnstile_solver otomatis fallback ke heuristic deterministik dan mengisi
`reason_source: "heuristic_fallback"` + `ai_note`.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

import httpx

logger = logging.getLogger("bypass-cf.ai")

AI_CONFIGURED = True
AI_SERVICE = "chatai"
AI_ENDPOINT = "https://us-central1-ai-chat-bot-bf47e.cloudfunctions.net/chat_function_android"
AI_MODEL = os.getenv("AI_MODEL", "gpt-4o-mini")
AI_TIMEOUT = float(os.getenv("AI_TIMEOUT", "30"))
AI_NOT_CONFIGURED_NOTE = ""

_SYSTEM_PROMPT = """\
Kamu adalah asisten yang memilih sitekey Cloudflare Turnstile yang paling tepat \
untuk dipakai oleh solver.

Kamu akan menerima JSON berisi:
- url dan page_context (judul & URL akhir halaman)
- candidates: daftar kandidat sitekey Turnstile beserta metadata:
  sitekey, type (visible/invisible/unknown), is_test, sources, visible,
  in_form, action, cdata, label, score, recommended_by_heuristic, heuristic_reason

Tugas:
1. Pilih TEPAT SATU sitekey dari candidates.sitekey yang paling mungkin adalah \
widget Turnstile utama/aktif di halaman target.
2. Prioritaskan widget yang benar-benar ter-render dan terlihat, terutama yang \
berada di dalam <form> atau punya action yang relevan.
3. Hindari sitekey test/dummy (is_test=true) jika ada kandidat produksi.
4. Hindari tipe invisible jika ada kandidat visible yang valid, kecuali tidak ada pilihan lain.
5. reason: jelaskan singkat dalam Bahasa Indonesia (maksimal ~2 kalimat) kenapa sitekey itu dipilih.

Balas HANYA JSON valid tanpa markdown, dengan format persis:
{"sitekey":"<salah satu candidates.sitekey>","reason":"<alasan singkat>"}
"""


def _extract_json(text: str) -> dict[str, Any] | None:
    """Ambil objek JSON dari response model (toleran terhadap code fence)."""
    text = (text or "").strip()
    if not text:
        return None
    tries: list[str] = []
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        tries.append(fence.group(1).strip())
    tries.append(text)
    obj = re.search(r"\{.*\}", text, re.S)
    if obj:
        tries.append(obj.group(0))
    for cand in tries:
        try:
            data = json.loads(cand)
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


async def _chat_chatai(messages: list[dict[str, str]]) -> str:
    """Panggil chatai (port dari rest-api/src/services/chatai.js)."""
    model = AI_MODEL if AI_MODEL in ("gpt-4o", "gpt-4o-mini") else "gpt-4o-mini"
    payload = {
        "data": {
            "model": model,
            "messages": messages,
            "timeZone": "Asia/Jakarta",
            "countryCode": "ID",
        }
    }
    async with httpx.AsyncClient(timeout=AI_TIMEOUT) as client:
        res = await client.post(
            AI_ENDPOINT,
            json=payload,
            headers={"Content-Type": "application/json"},
        )
        if res.status_code >= 400:
            raise RuntimeError(f"chatai HTTP {res.status_code}: {res.text[:200]}")
        data = res.json()
    choices = (data.get("result") or {}).get("choices") or []
    if not choices:
        err = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("error")
        raise RuntimeError(str(err or "Invalid response from chatai"))
    message = choices[0].get("message") or {}
    text = message.get("content") or ""
    if not text.strip():
        raise RuntimeError("chatai mengembalikan jawaban kosong")
    return text


async def recommend_with_ai(
    url: str,
    candidates: list[dict[str, Any]],
    page_context: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Minta AI memilih satu sitekey dari `candidates` + membuat alasan singkat.

    Return {"sitekey": ..., "reason": ...} atau raise error (pemanggil fallback).
    """
    if not AI_CONFIGURED or not candidates:
        return None

    prompt_payload = {
        "url": url,
        "page_context": page_context or {},
        "candidates": [
            {
                "sitekey": c.get("sitekey"),
                "recommended_by_heuristic": c.get("recommended"),
                "score": c.get("score"),
                "type": c.get("type"),
                "is_test": c.get("is_test"),
                "sources": c.get("sources"),
                "visible": c.get("visible"),
                "in_form": c.get("in_form"),
                "action": c.get("action"),
                "cdata": c.get("cdata"),
                "label": c.get("label"),
                "heuristic_reason": c.get("reason"),
            }
            for c in candidates
        ],
    }
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)},
    ]

    logger.info("AI (%s/%s): memilih dari %d kandidat...", AI_SERVICE, AI_MODEL, len(candidates))
    text = await _chat_chatai(messages)
    data = _extract_json(text)
    if not data:
        raise RuntimeError(f"AI response bukan JSON valid: {text[:200]!r}")

    sitekey = str(data.get("sitekey") or "").strip()
    reason = str(data.get("reason") or "").strip()
    if not sitekey:
        raise RuntimeError("AI response tidak berisi field sitekey")
    match = next((c for c in candidates if c.get("sitekey") == sitekey), None)
    if match is None:
        raise RuntimeError(f"AI memilih sitekey yang tidak ada di kandidat: {sitekey}")
    if not reason:
        reason = match.get("reason") or "Dipilih oleh AI."
    return {"sitekey": sitekey, "reason": reason}
