# AI DJ Studio — Performance, Load & Sync-Drift Benchmark Report (Module 15)

This report records **actual, live measurements** collected by [`backend/tests/load/benchmark_lounge.py`](../backend/tests/load/benchmark_lounge.py) against a real local Uvicorn server over TCP HTTP (`httpx.AsyncClient`) and native WebSockets (`websockets`), **not** `TestClient` or simulated mocks.

Both the **original failed run (Run 1)** that uncovered a concurrent queue-consistency defect and the **post-fix verification run (Run 2 — PASS)** are preserved below for full auditability.

---

## 1. Test Environment & Exact Command

- **Platform:** `Windows-11-10.0.26200-SP0`
- **CPU Cores:** `12` logical CPUs
- **Python:** `3.13.12` (`uvicorn 0.54.0`, `httpx 0.28.1`, `websockets 17.4`)
- **App Version:** `1.0.0` (single Uvicorn worker, `LOG_LEVEL=WARNING`)
- **Database Dialect:** `sqlite` (`sqlite+aiosqlite` isolated temporary file per run; **live PostgreSQL was not tested in these runs**)
- **LLM Provider:** `deterministic_fallback` (default offline RAG/banter mode)

### Exact Command Executed
```powershell
.\.venv\Scripts\python.exe backend/tests/load/benchmark_lounge.py --spawn-server --clients 50 --json-out bench_50_fixed.json
```

### Workload Parameters
- **Concurrent WebSocket clients in 1 room:** `50` (`1` Host + `49` newly registered Listeners)
- **Non-AI REST calls:** `100` (`20` rounds × `5` endpoints after 1 warm-up pass)
- **Sequential queue vote broadcasts (sync drift):** `20` across all `50` connected clients
- **Simultaneous concurrent vote burst:** `15` concurrent `lounge.queue.vote` frames via `asyncio.gather`
- **50-client chat fan-out broadcasts:** `20` `lounge.chat.message` frames across all `50` clients
- **AI DJ segue HTTP calls:** `20` `POST /api/v1/lounges/{id}/ai/segue` requests

---

## 2. Run 3 — Post-`bcrypt` Event-Loop Offload Verification (Latest — PASS)

- **Timestamp (UTC):** `2026-12-07T09:32:22Z` (`baseUrl=http://127.0.0.1:55852`)
- **Change Verified:** Offloaded all async `bcrypt` hashing/verification call sites (`hash_password_async`, `verify_password_async`, `verify_password_constant_time_async` via `asyncio.to_thread` in `backend/app/core/security.py`, `backend/app/api/v1/auth.py`, and `backend/app/seeds/seed_data.py`), preserving `rounds=12` and constant-time login verification.
- **Overall Benchmark Verdict:** **PASS** (exit code `0`, `0` failed checks, `0` runtime errors)

| Benchmark | Requirement | Samples | Min (ms) | P50 (ms) | P95 (ms) | Max (ms) | Mean (ms) | Target | Verdict |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| **Non-AI REST Latency** | `REQ-074` | 100 | 10.32 | 25.78 | **46.11** | 57.36 | 28.83 | `< 200 ms` P95 | **PASS** |
| **Queue Sync Drift (50 clients)** | `REQ-005` / `REQ-026` | 20 | 4.49 | 14.25 | **34.21** | **39.71** | 16.36 | `< 100 ms` P95 & Max | **PASS** |
| **WS Fan-Out (50 clients, combined)** | `REQ-007` / `REQ-075` | 40 | 31.90 | 71.85 | **104.94** | 180.39 | 70.54 | `< 500 ms` P95 | **PASS** |
| **Mid-Session Join Snapshot (50 clients)** | `REQ-028` | 50 | 227.59 | 585.63 | **697.99** | 717.11 | 589.64 | `< 2000 ms` P95 | **PASS** |
| **AI DJ Segue Generation** | `REQ-006` | 20 | 76.76 | 97.78 | **115.94** | 117.33 | 99.13 | `< 3000 ms` P95 | **PASS** |
| **Concurrent Queue Consistency** | `REQ-027` | 50 clients | — | — | — | **0 disagreements** | — | `0` disagreements | **PASS** |
| **Connection Stability** | `REQ-007` | 50 sockets | — | — | — | **0 dropped** | — | `0` dropped | **PASS** |

### Run 3 Per-Endpoint Non-AI REST Breakdown (`20` calls each, `100` total)
| Endpoint | Min (ms) | P50 (ms) | P95 (ms) | Max (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `GET /api/v1/health` | 10.32 | 13.45 | 22.23 | 27.48 | 14.53 |
| `GET /api/v1/tracks` | 19.19 | 21.36 | 36.90 | 46.58 | 24.16 |
| `GET /api/v1/lounges/{id}` | 32.31 | 38.53 | 44.05 | 44.89 | 38.40 |
| `GET /api/v1/users/me/dashboard?includeRecommendations=false` | 33.75 | 42.39 | 52.51 | 57.36 | 41.97 |
| `GET /api/v1/lounges/{id}/analytics` | 22.12 | 23.49 | 32.29 | 35.04 | 25.12 |

---

## 3. Run 2 — Post-Queue-Consistency-Fix Verification (PASS)

- **Timestamp (UTC):** `2026-12-07T04:50:46Z` (`baseUrl=http://127.0.0.1:50687`)
- **Overall Benchmark Verdict:** **PASS** (exit code `0`, `0` failed checks, `0` runtime errors)

| Benchmark | Requirement | Samples | Min (ms) | P50 (ms) | P95 (ms) | Max (ms) | Mean (ms) | Target | Verdict |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| **Non-AI REST Latency** | `REQ-074` | 100 | 10.89 | 30.89 | **49.60** | 59.97 | 31.69 | `< 200 ms` P95 | **PASS** |
| **Queue Sync Drift (50 clients)** | `REQ-005` / `REQ-026` | 20 | 10.50 | 16.94 | **23.17** | **28.41** | 17.42 | `< 100 ms` P95 & Max | **PASS** |
| **WS Fan-Out (50 clients, combined)** | `REQ-007` / `REQ-075` | 40 | 44.31 | 76.68 | **104.01** | 155.47 | 76.34 | `< 500 ms` P95 | **PASS** |
| **Mid-Session Join Snapshot (50 clients)** | `REQ-028` | 50 | 211.79 | 669.46 | **878.79** | 901.05 | 672.93 | `< 2000 ms` P95 | **PASS** |
| **AI DJ Segue Generation** | `REQ-006` | 20 | 72.43 | 86.95 | **100.36** | 110.05 | 87.60 | `< 3000 ms` P95 | **PASS** |
| **Concurrent Queue Consistency** | `REQ-027` | 50 clients | — | — | — | **0 disagreements** | — | `0` disagreements | **PASS** |
| **Connection Stability** | `REQ-007` | 50 sockets | — | — | — | **0 dropped** | — | `0` dropped | **PASS** |

### Run 2 Per-Endpoint Non-AI REST Breakdown (`20` calls each, `100` total)
| Endpoint | Min (ms) | P50 (ms) | P95 (ms) | Max (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `GET /api/v1/health` | 10.89 | 15.53 | 20.47 | 22.06 | 15.48 |
| `GET /api/v1/tracks` | 19.01 | 25.30 | 34.67 | 35.78 | 26.00 |
| `GET /api/v1/lounges/{id}` | 32.60 | 39.67 | 50.07 | 53.72 | 40.96 |
| `GET /api/v1/users/me/dashboard?includeRecommendations=false` | 36.69 | 43.89 | 55.56 | 59.97 | 45.14 |
| `GET /api/v1/lounges/{id}/analytics` | 22.10 | 28.37 | 41.01 | 43.96 | 30.84 |

### Run 2 WebSocket Broadcast & Consistency Breakdown (`50` concurrent sockets)
| Metric | Samples | Min (ms) | P50 (ms) | P95 (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|
| Queue Vote Fan-Out (`send` -> 50th client `recv`) | 20 | 76.68 | 93.97 | 110.13 | 155.47 |
| Chat Broadcast Fan-Out (`send` -> 50th client `recv`) | 20 | 44.31 | 51.67 | 74.67 | 84.72 |
| Chat Sync Drift (`max(recv) - min(recv)`) | 20 | 5.60 | 10.82 | 15.09 | 15.90 |
| Out-of-order `lounge.queue.update` frames on wire | 50 clients | — | — | — | **0** |
| Converged WS Order (`uniqueOrders = 1`) | 50 clients | — | — | — | `["t_2003", "t_2005", "t_2007", "t_2002", "t_2009"]` |
| REST `GET /api/v1/lounges/{id}` `nextUp` Order | 1 snapshot | — | — | — | `["t_2003", "t_2005", "t_2007", "t_2002", "t_2009"]` |

---

## 3. Run 1 — Preserved Original Failed Run & Root-Cause Correction

- **Timestamp (UTC):** `2026-12-07T04:24:48Z` (`baseUrl=http://127.0.0.1:50645`)
- **Overall Benchmark Verdict:** **FAIL** (exit code `1`; failed check: `queueOrderConsistency`)

| Benchmark (Run 1 — Pre-Fix) | Samples | P50 (ms) | P95 (ms) | Max (ms) | Verdict |
|---|---:|---:|---:|---:|---|
| Non-AI REST Latency | 100 | 32.86 | 62.91 | 81.48 | PASS |
| Queue Sync Drift (50 clients) | 20 | 18.00 | 24.61 | 28.21 | PASS |
| WS Fan-Out (50 clients) | 40 | 78.31 | 136.85 | 169.62 | PASS |
| Mid-Session Join Snapshot | 50 | 654.78 | 789.32 | 812.28 | PASS |
| AI DJ Segue Generation | 20 | 98.89 | 111.69 | 127.50 | PASS |
| **Concurrent Queue Consistency** | 50 clients | — | — | **50 disagreements** | **FAIL** |
| Connection Stability | 50 sockets | — | — | 0 dropped | PASS |

### Root Cause Diagnosed from Run 1
1. Before acquiring `RoomStateManager.get_room_lock(lounge_id)`, `vote_track_in_lounge_queue` (`lounge_service.py`) executed read-only membership/lounge queries on `db`, opening a SQLAlchemy transaction and populating its ORM identity map with the pre-lock `DJLounge.queue_version` and `QueueEntry` rows.
2. Under the 15-vote concurrent burst, subsequent coroutines entering `room_state_manager.vote_track()` re-used that stale pre-lock read transaction; `_get_or_hydrate_room_unlocked` observed `existing.queue_version != stale_db.queue_version`, mistakenly treated the fresh in-memory cache as stale, and overwrote `RoomState.next_up` with pre-lock DB state — causing lost votes in memory (`v=4` vs `v=5`), duplicate `position = 500` writes in DB, and WS (`["t_2002", "t_2003", "t_2005", "t_2007", "t_2009"]`) vs. REST (`["t_2005", "t_2007", "t_2002", "t_2009", "t_2003"]`) divergence.

### Fix Applied & Verified in Run 2
- In [`backend/app/services/room_state_manager.py`](../backend/app/services/room_state_manager.py):
  1. Added `_reset_stale_read_transaction(db)` (rolling back read-only pre-lock transactions when `db.in_transaction() and not db.new and not db.dirty and not db.deleted`) plus `.execution_options(populate_existing=True)` on the locked `SELECT ... FOR UPDATE` inside `add_track`, `vote_track`, `promote_track`, `remove_track`, and `force_segue`.
  2. Added a strict positional-monotonicity check in `vote_track` that calls `re_space_positions(room.next_up)` if any adjacent entries ever have `position[i] >= position[i+1]`.
  3. Returned `room.clone()` from `vote_track` so `broadcast_queue_update` always broadcasts the exact committed snapshot.
- Verified by `test_case_9_concurrent_tied_votes_match_rest_snapshot_and_ws_order` and `test_case_10_duplicate_sparse_positions_respaced_on_vote_for_rest_ws_equality` in [`backend/tests/test_module7_room_state_manager.py`](../backend/tests/test_module7_room_state_manager.py) and Run 2 above (`0` disagreements across `50` clients).

---

## 4. Remaining Limitations & Resolved Bottlenecks

1. **Resolved — Synchronous `bcrypt` Hashing on Event Loop:** During Run 1 setup, concurrent `POST /api/v1/auth/register` calls blocked the single-worker Uvicorn event loop. All async auth and seed hashing/verification call sites now offload `bcrypt` (`rounds=12`) via `asyncio.to_thread(...)` (`test_async_bcrypt_helpers_offload_to_worker_thread_and_preserve_rounds` and `test_concurrent_register_and_login_do_not_block_health_endpoint` in `backend/tests/test_module3_auth_and_rbac.py`).
2. **SQLite vs. PostgreSQL:** All runs executed against local `sqlite+aiosqlite` because PostgreSQL was not running on this workstation; PostgreSQL (`asyncpg`) latencies should be re-measured once deployed via `docker-compose.yml`.
3. **Loopback Network:** All `50` clients ran on `127.0.0.1` (zero WAN jitter); real-world client sync drift will include client network RTT variance.
4. **Deterministic Fallback AI Mode:** `POST /api/v1/lounges/{id}/ai/segue` was measured with `LLM_PROVIDER=deterministic_fallback` (`P95 = 115.94 ms` in Run 3). External LLM API latency depends on the upstream provider.
5. **Single Uvicorn Worker:** Consistent with the documented single-process MVP architecture (`RoomStateManager`, `SentimentEngine`, and `SoundclashService` in-memory state).
