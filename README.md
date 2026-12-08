# AI DJ Studio

**Collaborative Live Queue Curation & Sentiment-Aware Audio Engine**

- **Track Declaration (`REQ-013`):** **Track A (Full-Stack)**
- **Stack Declaration (`REQ-014`):** **Option C** — Python 3.13 + FastAPI + SQLAlchemy 2 (Async) + PostgreSQL 16 (with SQLite/aiosqlite local fallback) + Native WebSockets + React 18 / Vite + Pytest & Vitest

---

## 1. Key Features

- **Server-Enforced 4-Role JWT RBAC (`listener`, `co_dj`, `host`, `admin`):** Short-lived access tokens (`<= 3600s`), single-use rotating refresh tokens with SHA-256 DB revocation, constant-time `bcrypt` (`rounds=12`) verification offloaded to worker threads (`asyncio.to_thread`), and XSS input sanitization.
- **Royalty-Free Track Catalog & Admin Acoustic Upload:** 10 seeded tracks (`t_2001`–`t_2010`) with BPM, 24-key Camelot codes, energy/valence vectors, synthesized `.wav` previews, and timestamped RAG metadata timelines (`sample_credit`, `trivia`, `glossary`).
- **Real-Time DJ Lounges & 3-Zone Queue State Machine:** `Now Playing`, `Next Up` (sparse integer positions with deterministic vote re-ordering), and `Soundclash Stage`, synchronized across up to 50 concurrent WebSocket clients per room (`lounge.queue.update`, `lounge.presence.update`, `lounge.chat.message`, `lounge.sentiment.score`, `lounge.soundclash.*`, `lounge.ai.dj_announcement`, `lounge.sync.ping`/`pong`).
- **AI DJ Harmonic Matcher & Grounded RAG Q&A:** Hard-constraint BPM (`±8%` or `×0.5`/`×2.0`) and 24-key Camelot compatibility (`100%` validity), weighted ranking (`50%` harmonic closeness, `30%` energy-curve fit vs. live sentiment, `20%` recency), transition banter citing `sourceEvents`, and non-hallucinating Q&A refusals for unindexed facts.
- **Live Chat Sentiment Engine:** Lexicon + emoji + negation classifier (`>= 85%` accuracy on 50 held-out DJ lounge messages) with 60-second rolling window and batched persistence (`BatchPersistenceWorker`).
- **Soundclash Queue Battles:** Listener track submissions (`2–4` candidates), timed live voting with per-user deduplication, automatic timer expiry or Host/Co-DJ tie-breaking, and atomic slot-1 Next Up splicing.
- **Hybrid Recommendation Engine (Module 13):** Content-based 5D acoustic cosine similarity blended (`α = 0.55`) with collaborative co-listening affinity, user/track cold-start support, real-time updates on `POST /api/v1/interactions`, and chronological 70/30 zero-leakage offline `Precision@5 >= 0.60` evaluation.
- **Personal User Dashboard & Event-Log Reconciled Session Analytics (Module 14):** Hosted/attended/active lounges, real `POST /api/v1/lounges/join/{code}` Quick-Rejoin, weighted Acoustic Taste Profile, and 5-metric session analytics reconciled against raw `queue_events`, `chat_messages`, and `soundclash_battles` rows.

---

## 2. Prerequisites

- **Python** `3.11+` (verified on `3.13.12`)
- **Node.js** `20+` and `npm`
- **PostgreSQL 16** (or local SQLite via `aiosqlite` for zero-install local runs)
- **Docker & Docker Compose** *(optional, for containerized deployment via `docker-compose.yml`)*

---

## 3. Environment Configuration

Copy the template and replace every `replace_with_*` placeholder:

```bash
cp .env.example .env
```

> **Important Security Behavior:** [backend/app/core/config.py](backend/app/core/config.py) intentionally rejects placeholder values (`replace_with_*`), secrets shorter than 32 characters, or identical access/refresh secrets. Generate strong distinct secrets before starting:

```bash
python -c "import secrets; print('JWT_SECRET_KEY=' + secrets.token_urlsafe(40)); print('JWT_REFRESH_SECRET_KEY=' + secrets.token_urlsafe(40))"
```

Key variables in [`.env.example`](.env.example):
| Variable | Purpose |
|---|---|
| `APP_ENV` | `development` (Swagger `/docs` enabled) or `production` (`/docs`, `/redoc`, `/openapi.json` disabled; JWT secrets mandatory) |
| `DATABASE_URL` | `postgresql+asyncpg://...` or `sqlite+aiosqlite:///./aidj_local.db` |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | Used by `docker-compose.yml` PostgreSQL 16 service |
| `JWT_SECRET_KEY`, `JWT_REFRESH_SECRET_KEY` | Distinct `>= 32`-char secrets for access and refresh JWTs |
| `SEED_USER_PASSWORD` | Explicit non-placeholder password (8–72 UTF-8 bytes) used by `app.seeds.seed_data` |
| `CORS_ORIGINS` | Comma-separated allowed frontend origins (default includes `http://localhost:5173`) |
| `LLM_PROVIDER`, `LLM_API_KEY` | Defaults to `deterministic_fallback` (fully offline, zero API key required) |
| `VITE_API_BASE_URL` | Backend URL read by the Vite frontend (default `http://localhost:8000`) |

---

## 4. Local Setup, Database Seeding & Startup

### 4.1 Backend Setup (Python Virtual Environment)
```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r backend/requirements.txt
```

### 4.2 Initialize Schema & Seed Demo Accounts + 10 Tracks
Set `DATABASE_URL` (e.g. PostgreSQL or a local SQLite file like `sqlite+aiosqlite:///./aidj_local.db`) and `SEED_USER_PASSWORD` in `.env` (or your shell), then run:

```powershell
# Windows PowerShell (from repo root)
$env:PYTHONPATH = "backend"
python -m app.seeds.seed_data
```
```bash
# macOS / Linux (from repo root)
PYTHONPATH=backend python -m app.seeds.seed_data
```

The seed script is **idempotent**: it initializes all SQLAlchemy tables (`init_db()`), creates the 4 role accounts, inserts 10 profiled tracks (`t_2001`–`t_2010`) with RAG timeline events, and synthesizes royalty-free `.wav` files in `backend/assets/audio/`.

### 4.3 Seeded Demo Accounts
All 4 accounts use the password you configured in `SEED_USER_PASSWORD`:

| Role | Display Name | Email | Capabilities |
|---|---|---|---|
| `host` | DJ Nova | `host@spotify-intern.local` | Create/start/end lounges, lock/mute/remove/promote, AI segue, open/resolve Soundclash |
| `co_dj` | Co-DJ Pulse | `codj@spotify-intern.local` | Queue overrides, approve AI segues, open/resolve Soundclash (when assigned `co_dj` in lounge) |
| `listener` | Alex Rivera | `listener@spotify-intern.local` | Join lounges, vote, chat, submit/vote Soundclash, RAG Q&A, dashboard & recommendations |
| `admin` | Studio Admin | `admin@spotify-intern.local` | All Host privileges + `POST /api/v1/admin/tracks` Admin Acoustic Upload |

### 4.4 Start Backend & Frontend Locally
**Terminal 1 — FastAPI Backend (`http://localhost:8000`):**
```powershell
$env:PYTHONPATH = "backend"
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**Terminal 2 — React / Vite Frontend (`http://localhost:5173`):**
```bash
cd frontend
npm ci
npm run dev
```
*(On Windows PowerShell if execution policy blocks `npm`, use `npm.cmd --prefix frontend run dev`.)*

Verify health: `GET http://localhost:8000/api/v1/health` returns `{"status": "ok", "db": "connected", "wsGateway": "ready", ...}`.

---

## 5. Docker Compose Deployment (`docker-compose.yml`)

```bash
# 1. Configure .env with non-placeholder POSTGRES_PASSWORD, JWT_SECRET_KEY, JWT_REFRESH_SECRET_KEY, SEED_USER_PASSWORD
cp .env.example .env

# 2. Build & start PostgreSQL 16, FastAPI backend, and Nginx/Vite frontend
docker compose up --build -d

# 3. Initialize schema & seed demo accounts/tracks on first startup
docker compose exec backend python -m app.seeds.seed_data
```

- Frontend: `http://localhost:5173`
- Backend API: `http://localhost:8000` (`GET /api/v1/health`, `/docs` in `development`)
- PostgreSQL 16: `localhost:5432` (persisted in named volume `postgres_data`)

---

## 6. Architecture & Documentation

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Five-layer modular monolith architecture, real-time data flows, and component boundaries |
| [docs/DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) | 9-table + `queue_events` relational schema, indexes, and ER diagram |
| [docs/API_DESIGN.md](docs/API_DESIGN.md) | REST API v1 and WebSocket `{event, loungeId, payload, ts}` envelope reference |
| [docs/postman_collection.json](docs/postman_collection.json) | Importable Postman v2.1 collection covering all 7 REST routers with `{{baseUrl}}` & `{{accessToken}}` |
| [docs/PERFORMANCE_REPORT.md](docs/PERFORMANCE_REPORT.md) | Real 50-client live Uvicorn HTTP/WS benchmark metrics vs. PRD Section 10.2 targets |
| [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) | Architectural decisions, audit-driven fixes, known MVP limitations, and next steps |
| [docs/REQUIREMENT_TRACEABILITY.md](docs/REQUIREMENT_TRACEABILITY.md) | Complete `REQ-001`–`REQ-095` traceability matrix |

---

## 7. Running Tests & Benchmarks

```bash
# Full backend regression suite (256 Pytest tests across Modules 1–15)
python -m pytest backend/tests -v

# Full frontend test suite (154 Vitest tests across 13 suites) & production build
npm --prefix frontend test
npm --prefix frontend run build

# Live 50-client multi-socket load & sync-drift benchmark (spawns isolated Uvicorn)
python backend/tests/load/benchmark_lounge.py --spawn-server --clients 50
```

---

## 8. Troubleshooting

- **`ValueError: JWT_SECRET_KEY uses a forbidden placeholder/example value`:** Replace `replace_with_*` in `.env` with two distinct `>= 32`-character random strings.
- **Seed script fails with `SEED_USER_PASSWORD` error:** Set a non-placeholder password (8–72 UTF-8 bytes) in `.env` or your shell before running `python -m app.seeds.seed_data`.
- **In-memory SQLite resets between commands:** If `DATABASE_URL` is unset, `session.py` falls back to `sqlite+aiosqlite:///:memory:`, which disappears when `seed_data` exits. Always set a file-backed SQLite URL (`sqlite+aiosqlite:///./aidj_local.db`) or PostgreSQL URL for local manual runs.
- **Windows PowerShell blocks `npm`:** Use `npm.cmd` (e.g., `npm.cmd --prefix frontend run dev`).
- **Existing PostgreSQL DB missing `queue_version`:** Apply [backend/migrations/0002_add_queue_version.sql](backend/migrations/0002_add_queue_version.sql).
