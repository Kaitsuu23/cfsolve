# bypass-cf

Web UI + REST API untuk:

- **Bypass Cloudflare WAF** — ambil cookie `cf_clearance` + semua cookie + `User-Agent` asli.
- **Detect Turnstile sitekey** — scan halaman, kumpulkan semua kandidat sitekey, lalu pilih yang paling direkomendasikan (AI default, heuristic sebagai fallback).
- **Solve Cloudflare Turnstile** — mode `min` (sitekey eksplisit) atau `max` (auto-detect sitekey), return token siap pakai.
- **HTTP fetch dengan TLS fingerprint Chrome** — request lanjutan memakai cookie sesi hasil bypass, tanpa membuka browser.
- **Session cache** — sesi disimpan per origin, otomatis kedaluwarsa, dan countdown di UI berjalan realtime.

Browser dijalankan dengan **[patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python)** + Google Chrome asli (`channel="chrome"`, persistent context, `no_viewport=True`, tanpa spoof UA/header) supaya fingerprint browser tetap konsisten.

---

## Fitur utama

| Fitur | Keterangan |
|---|---|
| Web UI | `http://localhost:3003/` — tab Solve, Fetch, Turnstile, Sesi, Server |
| `POST /solve` | Bypass WAF Cloudflare, return `cf_clearance` + cookies + UA |
| `POST /sitekey` | Detect semua kandidat sitekey Turnstile + rekomendasi |
| `POST /turnstile` | Solve Turnstile (`mode=min` / `mode=max`), return token |
| `POST /fetch` | HTTP request dengan TLS/JA3/JA4 fingerprint Chrome via `rnet` |
| `GET /status` | Daftar sesi aktif di cache |
| `DELETE /session` | Hapus/invalidasi sesi untuk origin tertentu |
| `GET /health` | Health check |
| AI reasoner | Default aktif (chatai `gpt-4o-mini`), fallback otomatis ke heuristic |
| Realtime countdown | Sisa umur sesi di UI update tiap detik |

---

## Requirements

| Requirement | Versi / Catatan |
|---|---|
| Python | ≥ 3.11 |
| Google Chrome | Terpasang di sistem (patchright memakai `channel="chrome"`) |
| Internet | Dibutuhkan untuk akses Cloudflare, target, dan AI reasoner (bisa dimatikan per request dengan `use_ai=false`) |

Dependency Python ada di `requirements.txt`:

- `patchright` — browser automation
- `fastapi`, `uvicorn[standard]`, `pydantic` — API server
- `rnet` — HTTP client dengan TLS fingerprint Chrome
- `httpx` — memanggil AI reasoner (chatai)
- `aiofiles` — static file serving

---

## Instalasi

### 1. Clone & buat virtual environment

```bash
git clone <repo-url> bypass-cf
cd bypass-cf

python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate
```

### 2. Install dependency Python

```bash
pip install -r requirements.txt
```

### 3. Install browser driver untuk patchright

```bash
# Install Chromium bawaan patchright
python -m patchright install chromium

# Direkomendasikan: pakai Google Chrome asli (lebih sulit terdeteksi)
python -m patchright install chrome
```

> **Linux VPS (headless)**
>
> ```bash
> sudo apt-get install -y xvfb google-chrome-stable
> python -m patchright install chrome
> export HEADLESS=true
> ```
>
> Catatan: Turnstile interaktif sering gagal di mode headless. Untuk hasil terbaik
> gunakan desktop dengan `HEADLESS=false` (default).

---

## Konfigurasi (environment variable)

| Variable | Default | Deskripsi |
|---|---|---|
| `HEADLESS` | `false` | `true` / `1` untuk menjalankan Chrome headless. |
| `MAX_CONCURRENT` | `2` | Maksimal browser instance bersamaan untuk `/solve` dan `/turnstile`. |
| `SESSION_TTL_S` | `1500` | TTL default session cache (detik) = 25 menit. Jika cookie `cf_clearance` punya expiry lebih pendek, expiry cookie yang dipakai (dengan buffer 60 detik). |
| `AI_MODEL` | `gpt-4o-mini` | Model AI reasoner chatai (`gpt-4o-mini` atau `gpt-4o`). |
| `AI_TIMEOUT` | `30` | Timeout request ke AI reasoner (detik). |
| `PORT` | `3003` | Port server saat menjalankan `python main.py`. |

Contoh PowerShell:

```powershell
$env:HEADLESS = "false"
$env:AI_MODEL = "gpt-4o-mini"
$env:PORT = "3003"
python main.py
```

---

## Menjalankan server

```bash
# Cara utama
python main.py

# Atau via uvicorn
uvicorn main:app --host 0.0.0.0 --port 3003

# Linux VPS headless
HEADLESS=true xvfb-run --auto-servernum uvicorn main:app --host 0.0.0.0 --port 3003
```

Setelah jalan:

- Web UI: `http://localhost:3003/`
- Swagger / API docs: `http://localhost:3003/docs`
- Health check: `http://localhost:3003/health`

> Backend Python (`main.py`, `solver.py`, `turnstile_solver.py`, `ai_reasoner.py`, dll)
> di-load saat startup dengan `reload=False`. Setelah mengubah file Python, **restart server**.
> Setelah mengubah `static/index.html`, lakukan **Ctrl+F5** di browser.

### Deploy di VPS Linux (PM2)

Project menyediakan `start.sh` (wrapper Python + Xvfb) dan `ecosystem.config.cjs`
(konfigurasi PM2). Di VPS, `start.sh` menjalankan Chrome mode headed di virtual
display Xvfb (`HEADLESS=false`) — lebih andal untuk Turnstile interaktif.

```bash
sudo apt install -y xvfb

chmod +x start.sh

# Jalankan lewat PM2
pm2 start ecosystem.config.cjs
pm2 logs bypass-cf
pm2 save

# Auto-start saat boot
pm2 startup
# jalankan perintah sudo yang dicetak PM2

# Setelah edit kode / konfigurasi
pm2 restart bypass-cf --update-env
```

Setting ada di bagian `env` pada `ecosystem.config.cjs`: `HEADLESS`,
`MAX_CONCURRENT`, `PORT`, `AI_MODEL`, `AI_TIMEOUT`, `SESSION_TTL_S`.
Jika `HEADLESS=true`, `start.sh` langsung menjalankan `python main.py` tanpa Xvfb.

> **Penting:** jalankan hanya **1 instance** (`instances: 1`, `exec_mode: "fork"`).
> Session cache dan semaphore disimpan di memori proses, jadi mode cluster /
> multi-worker membuat sesi tidak konsisten.

Alternatif tanpa PM2: pakai `systemd` dengan `ExecStart` menjalankan
`xvfb-run -a -s "-screen 0 1920x1080x24" /path/ke/bypass-cf/.venv/bin/python main.py`.

---

## Web UI

Web UI ada di `static/index.html` dan di-serve di `/`. Tab-nya:

- **Solve** — input URL + proxy opsional + timeout, jalankan `/solve`, lihat `cf_clearance`, tabel cookies, dan response JSON.
- **Fetch** — kirim request GET/POST/PUT/DELETE/PATCH memakai sesi otomatis (atau cookies manual).
- **Turnstile** — isi URL target, klik **Deteksi** untuk scan sitekey, pilih **Mode alasan** (`AI` default / `Heuristik`), lalu jalankan **Min** atau **Max**. Token bisa disalin dari kotak Token.
- **Sesi** — daftar sesi aktif per origin, progress bar dan sisa waktu yang **update realtime tiap detik**, tombol Invalidasi.
- **Server** — lihat response `GET /status` dan `GET /health`.

Tab memakai hash routing: `#solve`, `#fetch`, `#turnstile`, `#sessions`, `#server`.

---

## API Reference

Semua response JSON di-pretty-print dengan `indent=2`.

### Ringkasan endpoint

| Method | Path | Fungsi |
|---|---|---|
| `POST` | `/solve` | Bypass WAF Cloudflare → `cf_clearance` + cookies + UA |
| `POST` | `/sitekey` | Detect semua kandidat sitekey Turnstile + rekomendasi |
| `POST` | `/turnstile` | Solve Turnstile → token |
| `POST` | `/fetch` | HTTP fetch dengan TLS fingerprint Chrome (`rnet`) |
| `GET` | `/status` | Daftar session aktif |
| `DELETE` | `/session?url=<url>` | Invalidate session untuk origin URL |
| `GET` | `/health` | Health check |

---

### `POST /solve`

Membuka `url` di Chrome asli lewat patchright, menunggu Cloudflare mengeluarkan cookie `cf_clearance`, lalu menyimpan sesi ke cache supaya bisa dipakai `/fetch`.

#### Request body

| Field | Type | Wajib | Default | Deskripsi |
|---|---|---|---|---|
| `url` | string (URL) | ✅ | — | URL target yang dilindungi Cloudflare. |
| `proxy` | string \| null | ❌ | `null` | `http://user:pass@host:port`, `https://...`, `socks4://...`, atau `socks5://...`. |
| `timeout` | integer | ❌ | `30` | Detik menunggu challenge (5–120). |

#### Response `200 OK`

```json
{
  "success": true,
  "url": "https://example.com/",
  "cf_clearance": "abc123...",
  "cookies": {
    "cf_clearance": "abc123...",
    "__cf_bm": "xyz..."
  },
  "user_agent": "Mozilla/5.0 ..."
}
```

---

### `POST /sitekey`

Membuka halaman target dan mengumpulkan **semua kandidat sitekey Turnstile**, lalu memberi rekomendasi sitekey mana yang paling cocok dipakai untuk `mode=min`.

#### Request body

| Field | Type | Wajib | Default | Deskripsi |
|---|---|---|---|---|
| `url` | string (URL) | ✅ | — | Halaman yang memuat widget Turnstile. |
| `proxy` | string \| null | ❌ | `null` | Format sama seperti `/solve`. |
| `timeout` | integer | ❌ | `20` | Batas waktu scan (5–120 detik). |
| `use_ai` | boolean | ❌ | `true` | `true` = minta rekomendasi + alasan dari AI reasoner (chatai). `false` = heuristic saja. Jika AI gagal, otomatis fallback ke heuristic. |

#### Sumber deteksi sitekey

1. **Widget di DOM** — `.cf-turnstile`, `[data-sitekey]`, `[sitekey]`, `[data-turnstile-sitekey]`, `[data-site-key]` (termasuk `data-action`, `data-cdata`, `data-size`, posisi di dalam `<form>`).
2. **Iframe Turnstile** — URL `challenges.cloudflare.com` / `turnstile` (sitekey dari query `?sitekey=` / `?k=` atau path). Scanner juga membaca `page.frames`, jadi iframe di dalam **shadow DOM / closed shadow root** tetap terdeteksi.
3. **Variabel global window** — `__tsParams`, `__TURNSTILE_SITEKEY__`, `TURNSTILE_SITEKEY`, `turnstileSiteKey`, `turnstileSitekey`, `sitekey`.
4. **Isi `<script>` inline** — config SPA / Next.js / JSON, termasuk payload yang di-escape (`\"siteKey\":\"0x...\"`) dan config widget `Invisible`.
5. **Halaman ber-WAF** — challenge Cloudflare ditunggu dulu sampai halaman asli terbuka sebelum scan.

#### Rekomendasi heuristic (juga fallback AI)

Semua kandidat selalu diberi skor deterministik lebih dulu. Jika AI aktif (default) dan berhasil, pilihan + alasan AI yang dipakai. Jika AI gagal atau `use_ai=false`, kandidat dengan skor tertinggi ditandai `recommended: true` berdasarkan aturan:

- **Paling tinggi:** widget Turnstile yang benar-benar ter-render dan terlihat di DOM
- Berikutnya: iframe Turnstile terlihat → config script/window widget normal → script generic
- Bonus jika widget berada di dalam `<form>`, punya `data-action`, atau `data-cdata`
- Penalti untuk widget **invisible** (`data-size="invisible"`, `data-appearance="interaction-only"`, atau config `Invisible`)
- Penalti untuk sitekey **test/dummy** Cloudflare (`1x…`, `2x…`, `3x…`) jika ada sitekey produksi
- Bonus kecil jika sitekey terdeteksi dari beberapa sumber sekaligus
- Skor sama → urutan kemunculan di halaman (document order) menang

#### AI reasoner (default aktif)

Implementasi ada di `ai_reasoner.py`, di-port dari `rest-api/src/services/chatai.js`:

- Service: **chatai** — `POST https://us-central1-ai-chat-bot-bf47e.cloudfunctions.net/chat_function_android`
- Model default: `gpt-4o-mini` (bisa diubah via env `AI_MODEL=gpt-4o`)
- AI menerima URL, judul/URL akhir halaman, dan daftar kandidat (sitekey, type, is_test, sources, visible, in_form, action, cdata, label, skor & alasan heuristic), lalu membalas JSON:
  `{"sitekey": "...", "reason": "..."}`
- Sitekey yang dipilih AI harus salah satu kandidat; jika tidak valid / error jaringan / response bukan JSON, sistem fallback ke heuristic.

Field status di response:

- `reason_source`: `"ai"` (AI berhasil), `"heuristic"` (AI dimatikan), atau `"heuristic_fallback"` (AI gagal → pakai heuristic)
- `ai_used`: `true` / `false`
- `ai_note`: penjelasan singkat saat fallback (kosong jika AI berhasil atau dimatikan)

#### Response `200 OK`

```json
{
  "success": true,
  "url": "https://www.crunchbase.com/login",
  "found": true,
  "recommended": "0x4AAAAAAAjyhDnWtKj1bEEN",
  "reason": "Sitekey ini dipilih karena merupakan widget Turnstile normal yang terdeteksi di konfigurasi halaman dan bukan tipe invisible.",
  "reason_source": "ai",
  "ai_used": true,
  "ai_note": "",
  "sitekeys": [
    {
      "sitekey": "0x4AAAAAAAjyhDnWtKj1bEEN",
      "recommended": true,
      "score": 65,
      "type": "visible",
      "is_test": false,
      "sources": ["script"],
      "visible": null,
      "in_form": false,
      "action": "",
      "cdata": "",
      "label": "cloudflareTurnstileSiteId",
      "reason": "konfigurasi script halaman (widget normal)"
    },
    {
      "sitekey": "0x4AAAAAAAyJK2FfyvayqHnv",
      "recommended": false,
      "score": 20,
      "type": "invisible",
      "is_test": false,
      "sources": ["script"],
      "visible": null,
      "in_form": false,
      "action": "",
      "cdata": "",
      "label": "cloudflareInvisibleTurnstileSiteId",
      "reason": "konfigurasi script halaman, bertipe invisible; invisible lebih berisiko gagal/lambat di mode=min"
    }
  ],
  "elapsed_ms": 6841
}
```

> Jika `recommended` bernilai `null` dan `found: false`, tidak ada sitekey Turnstile yang ditemukan di halaman. Coba naikkan `timeout` atau cek apakah halaman memuat widget setelah hidrasi JS.

---

### `POST /turnstile`

Solve widget Cloudflare Turnstile dan return token sekali pakai.

> Token TTL sekitar **300 detik** — pakai segera, jangan di-cache.

#### Request body

| Field | Type | Wajib | Default | Deskripsi |
|---|---|---|---|---|
| `url` | string (URL) | ✅ | — | URL halaman yang memuat widget Turnstile. |
| `sitekey` | string | ✅ untuk `mode=min` | — | Sitekey widget (bisa didapat dari `POST /sitekey`). |
| `mode` | `"min"` \| `"max"` | ❌ | `"min"` | Lihat penjelasan di bawah. |
| `action` | string | ❌ | `""` | Nilai `data-action` jika widget memakainya. |
| `cdata` | string | ❌ | `""` | Nilai `data-cdata` jika widget memakainya. |
| `use_ai` | boolean | ❌ | `true` | Khusus `mode=max`: pakai AI reasoner untuk memilih/menjelaskan sitekey. `false` = heuristic saja. Fallback otomatis jika AI error. |
| `proxy` | string \| null | ❌ | `null` | Format sama seperti `/solve`. |
| `timeout` | integer | ❌ | `60` | Batas waktu (10–180 detik). |

**mode=min**
- Membuka origin target, inject HTML widget `.cf-turnstile` dengan `sitekey` eksplisit lewat `page.route()`.
- Lebih cepat (±5–20 detik). Wajib menyertakan `sitekey`.

**mode=max**
- Membuka halaman asli dulu (termasuk melewati WAF jika ada), menunggu hidrasi JS, lalu mengumpulkan semua sitekey.
- Jika ada beberapa sitekey, dipilih rekomendasi (AI default; heuristic jika `use_ai=false`/AI error) — log juga menampilkan semua kandidat.
- Reload halaman dengan widget yang di-inject, lalu klik checkbox Turnstile di dalam iframe dan poll token.
- Lebih lambat (±10–40 detik), tapi tidak butuh `sitekey` dari caller.

**Cara solve token:**
- Widget Turnstile di-inject di domain target sehingga Cloudflare menerima token untuk domain tersebut.
- Checkbox diklik langsung di dalam iframe `challenges.cloudflare.com` (bukan klik tengah `div.cf-turnstile` yang bisa meleset), lalu `input[name=cf-turnstile-response]` di-poll sampai berisi token.

#### Response `200 OK` — `mode=min`

```json
{
  "success": true,
  "token": "0.xxxxxxxxx...",
  "sitekey": "0x4AAAAAAAxxxxxxx",
  "url": "https://example.com/",
  "mode": "turnstile-min",
  "solve_time_ms": 8432
}
```

#### Response `200 OK` — `mode=max`

Field tambahan dibanding `mode=min`:

```json
{
  "success": true,
  "token": "0.xxxxxxxxx...",
  "sitekey": "0x4AAAAAAAxxxxxxx",
  "sitekey_reason": "Sitekey ini dipilih karena ...",
  "reason_source": "ai",
  "ai_used": true,
  "ai_note": "",
  "sitekey_candidates": [
    {
      "sitekey": "0x4AAAAAAAxxxxxxx",
      "recommended": true,
      "score": 158,
      "reason": "widget Turnstile ter-render dan terlihat di DOM; berada di dalam <form>"
    }
  ],
  "url": "https://example.com/",
  "mode": "turnstile-max",
  "solve_time_ms": 9748,
  "cookies": { "__cf_bm": "..." },
  "user_agent": "Mozilla/5.0 ..."
}
```

---

### `POST /fetch`

Kirim HTTP request dengan **TLS/JA3/JA4/HTTP2 fingerprint Chrome** memakai `rnet` (Rust + BoringSSL), tanpa membuka browser. Cloudflare memvalidasi cookie **dan** fingerprint TLS, jadi endpoint ini menangani keduanya.

#### Request body

| Field | Type | Wajib | Default | Deskripsi |
|---|---|---|---|---|
| `url` | string (URL) | ✅ | — | URL target. |
| `method` | string | ❌ | `"GET"` | `GET`, `POST`, `PUT`, `DELETE`, `PATCH`, `HEAD`, `OPTIONS`. |
| `auto_session` | boolean | ❌ | `true` | Lihat penjelasan di bawah. |
| `cookies` | dict \| null | ❌ | `null` | Cookies manual (hanya dipakai saat `auto_session=false`). |
| `headers` | dict \| null | ❌ | `null` | Header tambahan. |
| `user_agent` | string \| null | ❌ | `null` | UA manual (hanya dipakai saat `auto_session=false`). |
| `body` | string \| dict \| null | ❌ | `null` | Body request. Dict otomatis di-JSON encode. |
| `proxy` | string \| null | ❌ | `null` | Format sama seperti `/solve`. |
| `timeout` | integer | ❌ | `30` | Detik (5–120). |

**auto_session=true** (default)
- Mencari session cache untuk origin target.
- Jika belum ada, otomatis menjalankan bypass browser (`/solve`) dulu.
- Jika response `403` (atau status `0`), cache di-invalidate, bypass ulang, lalu retry **sekali**.
- `cookies`, `headers`, `user_agent` dari body diabaikan; nilai sesi yang dipakai.
- `/solve` menyimpan header browser asli (`User-Agent`, `sec-ch-ua*`, `Accept`, `Sec-Fetch-*`) dan raw cookies (domain/path) ke session cache; `/fetch` memakainya ulang lewat `rnet` supaya client hints dan cookie tetap konsisten dengan saat `cf_clearance` diterbitkan (mencegah 403 karena mismatch `sec-ch-ua`/platform atau cookie duplikat).
- Jika `rnet` tetap mendapat `403`/`0` (mis. WAF VPS menolak TLS fingerprint `rnet`), `/fetch` otomatis fallback memakai Chrome asli via patchright (`browser_fetch.py`) dengan cookie sesi yang sama. Kalau browser fallback masih melihat halaman challenge Cloudflare, ia menunggu challenge selesai di browser itu lalu membuka ulang URL — jadi tetap bisa 200. Origin tersebut lalu ditandai agar request berikutnya langsung lewat browser. Field `fetched_with` di response bernilai `"rnet"` atau `"browser"`.

**auto_session=false**
- Langsung memakai `cookies`, `headers`, dan `user_agent` dari body.
- Tidak membuka browser.

#### Response `200 OK`

```json
{
  "success": true,
  "from_cache": true,
  "retried": false,
  "fetched_with": "rnet",
  "session_id": "a1b2c3d4",
  "status": 200,
  "body": "<!DOCTYPE html>...",
  "headers": {
    "content-type": "text/html"
  },
  "url": "https://example.com/final-url"
}
```

---

### `GET /status`

Daftar semua sesi bypass yang masih aktif di cache.

```json
{
  "success": true,
  "session_count": 1,
  "sessions": [
    {
      "session_id": "a1b2c3d4",
      "origin": "https://example.com",
      "cached_at": 1700000000.0,
      "expires_at": 1700001500.0,
      "remaining_s": 1234,
      "cookie_count": 3,
      "has_cf_clearance": true
    }
  ]
}
```

> Di Web UI, `remaining_s` dipakai untuk menghitung countdown realtime tiap detik tanpa menunggu polling `/status`.

---

### `DELETE /session?url=<url>`

Invalidasi / hapus session cache untuk origin dari URL tersebut.

```json
{
  "success": true,
  "invalidated": "https://example.com",
  "was_cached": true
}
```

---

### `GET /health`

```json
{
  "status": "ok",
  "timestamp": "23 Dec 2026, 23:33:02"
}
```

---

### Error responses

| Status | Arti |
|---|---|
| `400` | Bad request, misalnya `sitekey` tidak diisi untuk `mode=min`. |
| `408` | Timeout — challenge / token / WAF tidak selesai dalam batas waktu. |
| `422` | Validasi request body gagal (Pydantic). |
| `500` | Error internal browser / fetch / solver. |
| `504` | Gateway timeout (level asyncio). |

Format error:

```json
{
  "detail": {
    "error": "timeout",
    "message": "...",
    "url": "https://example.com"
  }
}
```

---

## Contoh penggunaan

### curl (Linux / macOS / Git Bash)

```bash
# /solve — bypass WAF
curl -s -X POST http://localhost:3003/solve \
  -H "Content-Type: application/json" \
  -d '{"url": "https://nowsecure.nl"}' | python -m json.tool

# /sitekey — detect semua sitekey + rekomendasi (default AI, fallback heuristic)
curl -s -X POST http://localhost:3003/sitekey \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.crunchbase.com/login", "timeout": 30}' | python -m json.tool

# /sitekey — heuristic saja (tanpa AI)
curl -s -X POST http://localhost:3003/sitekey \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.crunchbase.com/login", "timeout": 30, "use_ai": false}' | python -m json.tool

# /turnstile — mode min (sitekey diketahui)
curl -s -X POST http://localhost:3003/turnstile \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "sitekey": "0x4AAAAAAA...", "mode": "min"}' | python -m json.tool

# /turnstile — mode min dengan action/cdata
curl -s -X POST http://localhost:3003/turnstile \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "sitekey": "0x4AAAAAAA...", "mode": "min", "action": "login"}' | python -m json.tool

# /turnstile — mode max (auto-detect sitekey, AI default)
curl -s -X POST http://localhost:3003/turnstile \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "mode": "max", "timeout": 90}' | python -m json.tool

# /fetch — auto session (bypass otomatis jika belum ada cache)
curl -s -X POST http://localhost:3003/fetch \
  -H "Content-Type: application/json" \
  -d '{"url": "https://nowsecure.nl/api/endpoint"}' | python -m json.tool

# /fetch — manual cookies
curl -s -X POST http://localhost:3003/fetch \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://nowsecure.nl/api/endpoint",
    "auto_session": false,
    "cookies": {"cf_clearance": "abc123..."},
    "user_agent": "Mozilla/5.0 ...",
    "method": "POST",
    "body": {"key": "value"}
  }' | python -m json.tool
```

### PowerShell (Windows)

```powershell
# /solve
Invoke-RestMethod -Method POST http://localhost:3003/solve `
  -ContentType "application/json" `
  -Body '{"url": "https://nowsecure.nl"}'

# /sitekey (AI default)
Invoke-RestMethod -Method POST http://localhost:3003/sitekey `
  -ContentType "application/json" `
  -Body '{"url": "https://www.crunchbase.com/login", "timeout": 30}'

# /turnstile (mode min)
Invoke-RestMethod -Method POST http://localhost:3003/turnstile `
  -ContentType "application/json" `
  -Body '{"url": "https://example.com", "sitekey": "0x4AAAAAAA...", "mode": "min"}'

# /turnstile (mode max)
Invoke-RestMethod -Method POST http://localhost:3003/turnstile `
  -ContentType "application/json" `
  -Body '{"url": "https://example.com", "mode": "max", "timeout": 90}'

# /fetch (auto session)
Invoke-RestMethod -Method POST http://localhost:3003/fetch `
  -ContentType "application/json" `
  -Body '{"url": "https://nowsecure.nl/api/endpoint"}'

# /status
Invoke-RestMethod http://localhost:3003/status

# /session — invalidate cache untuk domain tertentu
Invoke-RestMethod -Method DELETE "http://localhost:3003/session?url=https://nowsecure.nl"
```

> **Catatan:** PowerShell memakai backtick (`` ` ``) untuk line continuation, bukan backslash (`\`).

### Python (`requests`)

```python
import requests

# 1. Bypass WAF
resp = requests.post(
    "http://localhost:3003/solve",
    json={"url": "https://nowsecure.nl", "timeout": 45},
)
data = resp.json()

cf_clearance = data["cf_clearance"]
user_agent = data["user_agent"]
all_cookies = data["cookies"]

# 2. Fetch endpoint memakai sesi cache
page = requests.post(
    "http://localhost:3003/fetch",
    json={"url": "https://nowsecure.nl/api/endpoint"},
)
print(page.json()["status"], page.json()["body"][:200])
```

Atau pakai cookie langsung:

```python
import requests

session = requests.Session()
session.headers.update({"User-Agent": user_agent})
session.cookies.update(all_cookies)

page = session.get("https://nowsecure.nl/api/endpoint")
print(page.status_code, page.text[:200])
```

---

## Arsitektur

```
main.py (FastAPI + static UI di /)
 ├─ solver.py             patchright persistent context → cf_clearance + cookies + UA
 ├─ turnstile_solver.py   patchright:
 │    ├─ find_sitekeys()       scan DOM, iframe/frame (termasuk shadow DOM),
 │    │                         window globals, script inline (termasuk escaped Next.js)
 │    │                         → ranking heuristic → opsional AI
 │    ├─ solve_turnstile_min() inject widget + sitekey eksplisit → token
 │    └─ solve_turnstile_max() buka halaman asli, bypass WAF, pilih sitekey, solve
 │         └─ ai_reasoner.py   chatai gpt-4o-mini (default aktif, fallback heuristic)
 ├─ fetch_client.py       rnet → HTTP request dengan TLS fingerprint Chrome
 ├─ browser_fetch.py      fallback /fetch via Chrome asli (patchright) jika rnet 403
 ├─ session_cache.py      in-memory cache per origin, TTL dari cf_clearance / SESSION_TTL_S
 └─ static/index.html     Web UI (hash routing, realtime countdown sesi)
```

Alur `POST /solve`:

```
POST /solve
    │
    ▼
main.py ──validasi (Pydantic)──► solver.py
                                      │
                           asyncio.Semaphore (MAX_CONCURRENT)
                                      │
                           launch_persistent_context(channel="chrome",
                                                     no_viewport=True)
                                      │
                           page.route() → block image/media/font/stylesheet
                                      │
                           page.goto(url, wait_until="commit")
                                      │
                           poll context.cookies() tiap 500ms
                                      │
                           cf_clearance ditemukan → return JSON
                                      │
                           session_cache.set_session(...)
```

Alur `POST /turnstile`:

```
mode=min:
  goto origin via route() → HTML berisi .cf-turnstile[data-sitekey] → poll token
  (klik checkbox di iframe challenges.cloudflare.com jika perlu)

mode=max:
  goto halaman asli (commit) → deteksi WAF & tunggu clear → tunggu hidrasi
  → find all sitekeys → rank heuristic → (opsional) AI pilih sitekey
  → reload dengan HTML widget via route() → poll token
```

---

## Catatan & caveat

- **Satu browser context baru per request.** Setiap `/solve` dan `/turnstile` membuka persistent context dengan `user_data_dir` sementara, lalu dibersihkan setelah selesai; cookie antar request tidak bocor.
- **`cf_clearance` terikat domain.** Cookie hanya valid untuk domain yang menerbitkannya dan biasanya kedaluwarsa dalam 30–60 menit (cache dibatasi `SESSION_TTL_S`, default 25 menit, atau expiry cookie dikurangi buffer 60 detik).
- **Jangan spoof `User-Agent` manual.** patchright menjaga konsistensi TLS + client hints; mengganti UA bisa memicu deteksi.
- **Turnstile & headless.** Default `HEADLESS=false`. Turnstile interaktif sering gagal di headless; gunakan desktop/xvfb bila perlu.
- **AI reasoner butuh internet.** Jika ingin offline / tanpa AI, kirim `use_ai: false` atau pilih mode **Heuristik** di UI. Saat AI gagal, response tetap sukses dengan `reason_source: "heuristic_fallback"`.
- **Token Turnstile sekali pakai & berumur pendek (~300 detik).** Jangan di-cache.
- **Restart server setelah edit file Python.** Static UI cukup hard refresh (Ctrl+F5).
- **Port 3003.** Jika ada aplikasi lain yang memakai `localhost:3003` (misalnya client OpenAI-compatible yang memanggil `/v1/models`), request itu akan dapat 404 dari server ini; pindahkan salah satu aplikasi atau set `PORT` ke port lain.
