# Cozy Campus Quiz Night

A lightweight, mobile-first web quiz app built with **Python + FastAPI** and **vanilla HTML/CSS/JS** (no build step, no external font/JS CDNs), designed for ~140 simultaneous participants on phones over ngrok.

---

## Project Structure

```text
.
├── main.py                  # FastAPI app factory, security headers, lifespan
├── config.yaml              # Quiz mode, timers, bonuses, admin path, rate limits
├── requirements.txt
├── .env.example             # ADMIN_PASSWORD and SECRET_KEY template
├── data/
│   └── questions.json       # Question bank (kept outside static/, hot-reloadable)
├── media/                   # Optional per-question images served via opaque URLs
├── models/
│   ├── schemas.py           # Strict Pydantic validation
│   └── database.py          # Async SQLite (WAL mode) persistence
├── services/
│   ├── config_loader.py     # YAML + JSON validation with clear error messages
│   ├── security.py          # Signed HttpOnly cookies, IP rate limits, media tokens
│   └── quiz_engine.py       # In-memory cache, WebSocket broadcasts, scoring
├── routers/
│   ├── player.py            # Player UI, join/resume, answer, blur, /ws
│   ├── media.py             # Opaque active-question-only /media/{token}
│   ├── admin.py             # Host panel & API at non-obvious path
│   └── screen.py            # Projector-friendly /screen view & /ws/screen
├── templates/               # Jinja2 HTML templates (no inline scripts/styles)
├── static/
│   ├── css/                 # theme.css (CSS variables) & animations.css (GPU-only)
│   ├── js/                  # quiz.js, admin.js, screen.js, theme.js
│   └── icons/               # Cozy SVG icon
├── tests/
│   └── test_quiz.py         # Automated functional & security tests
└── load_test.py             # ~150-client concurrent HTTP + WebSocket load test
```

---

## Quick Setup

1. **Create and activate a virtual environment**
   - Windows PowerShell:
     ```powershell
     python -m venv .venv
     .\.venv\Scripts\Activate.ps1
     pip install -r requirements.txt
     ```
   - macOS / Linux:
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     pip install -r requirements.txt
     ```

2. **Configure secrets**
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` and set strong values for:
   - `ADMIN_PASSWORD`: Password for the host control room.
   - `SECRET_KEY`: Long random secret (32+ chars) used to sign `HttpOnly` session cookies and media tokens.

3. **Run locally**
   ```powershell
   uvicorn main:app --host 127.0.0.1 --port 8000
   ```
   - **Participant view (phones):** `http://127.0.0.1:8000/`
   - **Projector big screen:** `http://127.0.0.1:8000/screen`
   - **Host admin panel:** `http://127.0.0.1:8000/host-room-7f3a` (configured in `config.yaml` under `admin.path`, or via `ADMIN_PATH` env var)

---

## Editing `data/questions.json` & Adding Images

Questions live in `data/questions.json` (never inside `static/`). Each entry follows:

```json
{
  "id": "q1",
  "question": "Question text here",
  "image": "optional-file-in-media.svg",
  "options": ["Option A", "Option B", "Option C", "Option D"],
  "answer": 1,
  "animation": "morph",
  "time_limit": 20,
  "points": 100
}
```

- `image`: Optional filename inside `media/` (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.svg`) or `null`.
- `answer`: `0`-based index into `options` (validated on load, **never** sent to clients before reveal).
- `animation`: One of `morph`, `fade`, `slide`, `rise`, `flip`, `zoom`, `typewriter`, `none`.
- `time_limit` & `points`: Optional per-question overrides (fall back to `config.yaml`).

To add images:
1. Drop image files into `media/`.
2. Reference only the filename in `questions.json` (e.g., `"image": "campus-coffee.svg"`).
3. Click **Reload questions.json** in the Host Panel to validate and hot-reload without restarting the server. If there is a typo, the server keeps the previous valid questions and displays the exact validation error.

---

## Retheming & `config.yaml`

- **Colors:** All palette colors live at the top of `static/css/theme.css` under `:root` (light mode) and `[data-theme="dark"]` (dark mode).
- **Mode:** Set `mode: "live"` (host advances everyone simultaneously) or `mode: "self_paced"` (each player advances on their own) in `config.yaml`.
- **Bonuses & Shuffling:** Toggle `shuffle_options`, `reveal_answer`, `speed_bonus`, and `streak_bonus` in `config.yaml`.

---

## Running Behind ngrok for the Event

1. Set production mode in `.env` (or `config.yaml`):
   ```env
   PRODUCTION=true
   ADMIN_PASSWORD=your-strong-event-password
   SECRET_KEY=your-64-char-random-secret
   ```
   Setting `PRODUCTION=true` disables `/docs`, `/redoc`, and `/openapi.json`, enforces `Secure` cookies over HTTPS, and requires `ADMIN_PASSWORD` and `SECRET_KEY`.

2. Keep `security.trust_proxy_headers: true` and `security.trusted_proxy_hops: 1` in `config.yaml` so rate limiting extracts the real phone IP from the rightmost `X-Forwarded-For` hop added by ngrok (preventing header spoofing).

3. Start `uvicorn` with proxy headers enabled (listening locally so ngrok tunnels to it):
   ```powershell
   uvicorn main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips="127.0.0.1"
   ```

4. In another terminal, start ngrok:
   ```powershell
   ngrok http 8000
   ```
   - Share the `https://....ngrok-free.app` URL with participants (e.g., via a QR code on the `/screen` projector).
   - **WebSockets & SSE notes:** ngrok automatically terminates TLS and upgrades `wss://` WebSocket connections to `ws://127.0.0.1:8000/ws`. Clients also automatically fall back/resync via `/api/state` on reconnect if a phone drops Wi-Fi or switches networks.
   - **Capacity note:** Make sure your ngrok plan supports ~140+ concurrent connections without interstitial rate limits (or use a paid/club ngrok tier for the event night).

---

## Security & Anti-Cheat Design

- **Zero answer leakage:** `answer` is never sent to players or `/screen` before/during a question.
- **Per-player shuffled options:** Option order is shuffled per player and mapped back server-side.
- **Server-enforced timing:** Deadlines and speed bonuses are calculated strictly from server UTC timestamps (`grace_period_ms` accounts for network latency).
- **Signed `HttpOnly` cookies:** HMAC-SHA256 signed cookies (`SameSite=Lax`, `HttpOnly`, `Secure` on HTTPS), one active session per nickname, one answer per question per player.
- **Opaque media URLs:** `/media/{token}` only serves an image while that exact question is active for the requester (`Cache-Control: no-store`).
- **Light client-side deterrents:** Right-click/copy disabled on the question card and `visibilitychange` tab-blur events are counted and shown to the host. *(Note: client-side JS deterrents are only gentle friction and never relied upon for security.)*

---

## Testing & Load Test

Run the automated tests:
```powershell
.\.venv\Scripts\pytest.exe -v
```

Run the ~150-client concurrent load test against a running local server:
```powershell
.\.venv\Scripts\python.exe load_test.py --clients 150 --url http://127.0.0.1:8000 --password your-admin-password
```
Or let `load_test.py` spawn an isolated test server automatically:
```powershell
.\.venv\Scripts\python.exe load_test.py --clients 150 --spawn
```
