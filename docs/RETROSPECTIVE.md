# AI DJ Studio — Engineering Retrospective (Module 15 — REQ-018, REQ-088)

## 1. What Was Built

AI DJ Studio was delivered incrementally across Modules 0–15 as a **Track A (Full-Stack)** **Option C** modular monolith (`FastAPI` + `SQLAlchemy 2 Async` + `PostgreSQL 16` + Native WebSockets + `React 18 / Vite` + `Pytest / Vitest`), implementing all 6 cooperating subsystems:

1. **Auth & 4-Role RBAC (`listener`, `co_dj`, `host`, `admin`):** Short-lived JWTs (`<= 3600s`), persistent single-use refresh token rotation with descendant family revocation, constant-time `bcrypt` (`rounds=12`) verification offloaded to worker threads, and XSS sanitization.
2. **Track Catalog & Acoustic Profiles:** 10 seeded royalty-free `.wav` tracks with BPM, 24-key Camelot codes, energy/valence vectors, RAG timelines, and Admin upload validation.
3. **Real-Time DJ Lounges & 3-Zone Queue Gateway:** Authoritative in-memory `RoomStateManager` with sparse integer positioning (`1000` step), per-lounge `asyncio.Lock` + DB row locking, WebSocket presence/chat/typing/reactions/voting, Host disconnect freeze/Co-DJ promotion, and batched event persistence (`BatchPersistenceWorker`).
4. **AI DJ Engine (Harmonic Matcher + Grounded RAG + Live Sentiment + Soundclash):** `100%` BPM & Camelot hard-constraint compliance, `50/30/20` weighted segue scoring, grounded banter & Q&A citing `sourceEvents` (with private refusals for unindexed questions), `>= 85%` sentiment classifier feeding a 60-second rolling energy curve, and timed Soundclash battles with deterministic tie-breaking and atomic slot-1 splicing.
5. **Hybrid Recommendation Engine (Module 13):** 5D acoustic cosine similarity blended with collaborative co-listening affinity (`α = 0.55`), user & track cold starts, live interaction updates, and a strict chronological 70/30 zero-leakage offline `Precision@5 >= 0.60` evaluator.
6. **User Dashboard & Event-Log Reconciled Session Analytics (Module 14):** Personal lounge history, acoustic taste profile, real `POST /api/v1/lounges/join/{code}` Quick-Rejoin, and 5-metric session analytics independently reconciled against raw `queue_events`, `chat_messages`, and `soundclash_battles` tables.

---

## 2. Key Architectural Decisions & Scope Boundaries (`REQ-012`, `REQ-018`)

- **Metadata & Scheduling Transitions Only (`REQ-012`):** No DSP crossfading, raw waveform synthesis, or external Spotify API integration; transitions emit acoustic match reasoning, grounded banter, and queue schedule updates.
- **Modular Monolith with Single-Worker In-Memory Hot Path (`REQ-050`, `REQ-055`):** Holding `RoomStateManager`, `SentimentEngine`, and active `SoundclashService` state in process memory achieves sub-35 ms P95 queue sync drift and ~105 ms P95 50-client WS fan-out without introducing Redis/broker operational overhead for single-node local/containerized deployments.
- **Deterministic Offline AI Fallback:** `LLM_PROVIDER=deterministic_fallback` guarantees reproducible, hallucination-free RAG banter and Q&A (`P95 = 115.94 ms` over live HTTP) with zero external API key requirement, while supporting optional external LLM calls with timeout/validation fallback.
- **Fail-Closed Event-Log Reconciliation (`REQ-048`):** Analytics never claim `verified: true` unless all 5 independent checks match with zero mismatches; any primary-vs-event-log drift surfaces explicitly in both API responses and `SessionAnalyticsModal`.

---

## 3. Defects Caught & Fixed During Hardening Audits & Benchmarks

Independent code audits, live browser smoke testing, and 50-client live Uvicorn benchmarks uncovered real defects that unit tests alone did not catch:

1. **Concurrent Queue Order Divergence (Benchmark Run 1 -> Run 2):** Under a 15-vote concurrent burst, read-only auth/lounge queries executed before acquiring `RoomStateManager.get_room_lock(lounge_id)` left a stale SQLAlchemy read transaction open, causing `_get_or_hydrate_room_unlocked` to overwrite fresh in-memory `RoomState` with stale pre-lock DB state and write duplicate `position = 500` values. Fixed by resetting read-only pre-lock transactions (`_reset_stale_read_transaction`), adding `populate_existing=True`, enforcing positional monotonicity, and returning `room.clone()` from `vote_track` (`50/50` clients -> `0` disagreements in Run 2 & Run 3).
2. **Synchronous `bcrypt` Event-Loop Blocking:** Concurrent registration bursts (`8` parallel `bcrypt` calls) starved the single-worker Uvicorn event loop. Fixed by offloading all async `bcrypt` calls via `asyncio.to_thread(...)`, verified by concurrent auth + `/api/v1/health` regression tests.
3. **Account-Switch & First-Render Data Isolation (Module 14 Audit):** Added render-time `userId` gating in `App.jsx` and `DashboardPage.jsx` so switching demo accounts immediately unmounts the previous user's `LoungeWarRoomPage` (closing its WebSocket) and never paints stale dashboard or analytics state on first render.
4. **Scoped Dashboard Presence Query & `includeRecommendations=false`:** Eliminated a full-table scan over `queue_events(event_type='presence')` in `get_user_dashboard` and avoided duplicate recommender runs when `DashboardPage` mounts `RecommendationRail`.
5. **Mobile `375px` Track Catalog Overflow (Live Browser Smoke Test):** Fixed a `3.4px` horizontal overflow (`378.4px` -> `360px`) caused by `<audio>` / flex-column min-content width at `375x812` via CSS-only rules in `frontend/src/index.css`.

---

## 4. Known MVP Limitations (Documented Transparently)

1. **Single-Process In-Memory State:** `RoomStateManager`, `SentimentEngine`, and `SoundclashService.votes_by_user` live in single-worker process memory. Horizontal scaling across multiple Uvicorn workers is not supported in MVP without a shared state/pub-sub layer.
2. **Non-Restart-Durable Soundclash `votes_by_user`:** Per-user vote deduplication inside an open battle resets if the server restarts mid-battle (aggregate `SoundclashCandidate.vote_count` is preserved in PostgreSQL).
3. **WebSocket Disconnect Grace-Expiry Persistence Gap:** When a participant disconnects and their reconnect grace period expires without an explicit leave/removal, no persisted `left` presence event is written; participant and peak counts may therefore include grace-expired disconnects. This limitation is visibly disclosed in both `PastLoungesTable` and `SessionAnalyticsModal`.
4. **Verification Environment Boundaries:**
   - All `256` Pytest tests, `154` Vitest tests, and the 3 live 50-client Uvicorn benchmark runs executed on Windows against local `sqlite+aiosqlite`.
   - Docker CLI was not installed on the development workstation, so `docker-compose.yml`, `backend/Dockerfile`, `frontend/Dockerfile`, and live PostgreSQL 16 runtime have been structurally validated but **not executed in Docker**.

---

## 5. Recommended Next Steps

1. Run `docker compose up --build -d` and re-execute `benchmark_lounge.py` against live PostgreSQL 16 in CI or a Docker-enabled host.
2. Introduce Redis pub/sub + distributed room locks and a `soundclash_votes(battle_id, user_id, track_id)` table (`UNIQUE(battle_id, user_id)`) for multi-worker horizontal scaling and restart-durable vote deduplication.
3. Persist a `presence` (`action='left'`) event upon WebSocket reconnect grace-window expiry so live and historical participant counts exclude silently dropped sockets.
4. Adopt Alembic for versioned schema migrations alongside `backend/migrations/`.
5. Add Playwright E2E browser tests covering dual-session War Room sync, Soundclash, and responsive viewports in CI.
