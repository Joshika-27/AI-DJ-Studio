"""Scripted Multi-Client Load, Sync-Drift, and Latency Benchmark for AI DJ Studio (Module 15 Phase 2).

Measures real local Uvicorn HTTP and WebSocket connections (never TestClient) against
PRD Section 10.2 & Module 15 acceptance thresholds:
  - Non-AI REST latency P95 < 200 ms across 100 calls (REQ-074)
  - Queue state sync drift P95 < 100 ms & Max < 100 ms across 10–50 clients (REQ-005, REQ-026)
  - WebSocket message fan-out P95 < 500 ms across 50 concurrent clients (REQ-007, REQ-075)
  - Mid-session join snapshot P95 < 2000 ms (REQ-028)
  - AI DJ segue generation P95 < 3000 ms across >= 20 calls (REQ-006)
  - Zero queue order disagreements under concurrent mutations (REQ-027)
  - Zero unexpected WebSocket drops across 50 concurrent sockets (REQ-007)

Usage (against an already-running local Uvicorn server):
    python backend/tests/load/benchmark_lounge.py --base-url http://127.0.0.1:8000 --seed-password <pw>

Usage (spawning an isolated temporary Uvicorn + SQLite instance automatically):
    python backend/tests/load/benchmark_lounge.py --spawn-server --clients 50 --json-out bench.json
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
import uuid

import httpx
import websockets

# PRD Section 10.2 / Module 15 strict thresholds (never weaken to manufacture a pass)
THRESHOLDS: Dict[str, float] = {
    "nonAiRestP95Ms": 200.0,
    "queueSyncDriftP95Ms": 100.0,
    "queueSyncDriftMaxMs": 100.0,
    "wsFanoutP95Ms": 500.0,
    "midSessionJoinP95Ms": 2000.0,
    "aiSegueP95Ms": 3000.0,
    "queueOrderDisagreements": 0.0,
    "droppedConnections": 0.0,
}


# ==============================================================================
# Pure, Deterministic Statistics & Evaluation Helpers
# ==============================================================================


def percentile(values: Sequence[float], p: float) -> float:
    """Compute exact nearest-rank percentile (0 < p <= 100) over a non-empty numeric sequence."""
    if not values:
        raise ValueError("Cannot compute percentile of an empty sequence.")
    if p <= 0.0 or p > 100.0:
        raise ValueError(f"Percentile p must be in (0, 100], got {p}.")
    ordered = sorted(float(v) for v in values)
    rank = max(1, math.ceil((p / 100.0) * len(ordered)))
    return ordered[rank - 1]


def summarize_latencies(values: Sequence[float]) -> Dict[str, Any]:
    """Return count, min, p50, p95, max, and mean (in ms, rounded to 2 decimals)."""
    if not values:
        raise ValueError("Cannot summarize an empty latency sequence.")
    floats = [float(v) for v in values]
    return {
        "count": len(floats),
        "minMs": round(min(floats), 2),
        "p50Ms": round(percentile(floats, 50.0), 2),
        "p95Ms": round(percentile(floats, 95.0), 2),
        "maxMs": round(max(floats), 2),
        "meanMs": round(sum(floats) / len(floats), 2),
    }


def compute_sync_drift_ms(receive_timestamps_ms: Sequence[float]) -> float:
    """Compute queue broadcast sync drift: max(recv_ts) - min(recv_ts) across all receiving clients."""
    if len(receive_timestamps_ms) < 2:
        return 0.0
    floats = [float(t) for t in receive_timestamps_ms]
    return round(max(floats) - min(floats), 2)


def check_queue_order_consistency(
    client_final_orders: Mapping[str, Sequence[str]],
    expected_order: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Verify every connected client converged to the exact same final Next Up track-ID order."""
    if not client_final_orders:
        return {
            "consistent": False,
            "clientCount": 0,
            "uniqueOrders": 0,
            "disagreements": 1,
            "referenceOrder": list(expected_order) if expected_order is not None else [],
        }

    normalized: Dict[str, Tuple[str, ...]] = {
        cid: tuple(order) for cid, order in client_final_orders.items()
    }
    unique_orders = set(normalized.values())
    reference = (
        tuple(expected_order)
        if expected_order is not None
        else next(iter(normalized.values()))
    )
    disagreements = sum(1 for order in normalized.values() if order != reference)
    return {
        "consistent": disagreements == 0 and len(unique_orders) == 1,
        "clientCount": len(normalized),
        "uniqueOrders": len(unique_orders),
        "disagreements": disagreements,
        "referenceOrder": list(reference),
    }


def evaluate_thresholds(metrics: Mapping[str, Any]) -> Dict[str, Any]:
    """Evaluate all measured benchmark metrics strictly against PRD Section 10.2 thresholds."""
    non_ai_p95 = float(metrics["nonAiRest"]["p95Ms"])
    drift_p95 = float(metrics["queueSyncDrift"]["p95Ms"])
    drift_max = float(metrics["queueSyncDrift"]["maxMs"])
    fanout_p95 = float(metrics["wsFanout"]["p95Ms"])
    join_p95 = float(metrics["midSessionJoin"]["p95Ms"])
    segue_p95 = float(metrics["aiSegue"]["p95Ms"])
    disagreements = int(metrics["queueConsistency"]["disagreements"])
    dropped = int(metrics["droppedConnections"])

    checks = {
        "nonAiRestP95": {
            "requirement": "REQ-074",
            "measured": non_ai_p95,
            "threshold": f"< {THRESHOLDS['nonAiRestP95Ms']:.0f} ms",
            "passed": non_ai_p95 < THRESHOLDS["nonAiRestP95Ms"],
        },
        "queueSyncDriftP95": {
            "requirement": "REQ-005 / REQ-026",
            "measured": drift_p95,
            "threshold": f"< {THRESHOLDS['queueSyncDriftP95Ms']:.0f} ms",
            "passed": drift_p95 < THRESHOLDS["queueSyncDriftP95Ms"],
        },
        "queueSyncDriftMax": {
            "requirement": "REQ-005 / REQ-026",
            "measured": drift_max,
            "threshold": f"< {THRESHOLDS['queueSyncDriftMaxMs']:.0f} ms",
            "passed": drift_max < THRESHOLDS["queueSyncDriftMaxMs"],
        },
        "wsFanoutP95": {
            "requirement": "REQ-007 / REQ-075",
            "measured": fanout_p95,
            "threshold": f"< {THRESHOLDS['wsFanoutP95Ms']:.0f} ms",
            "passed": fanout_p95 < THRESHOLDS["wsFanoutP95Ms"],
        },
        "midSessionJoinP95": {
            "requirement": "REQ-028",
            "measured": join_p95,
            "threshold": f"< {THRESHOLDS['midSessionJoinP95Ms']:.0f} ms",
            "passed": join_p95 < THRESHOLDS["midSessionJoinP95Ms"],
        },
        "aiSegueP95": {
            "requirement": "REQ-006",
            "measured": segue_p95,
            "threshold": f"< {THRESHOLDS['aiSegueP95Ms']:.0f} ms",
            "passed": segue_p95 < THRESHOLDS["aiSegueP95Ms"],
        },
        "queueOrderConsistency": {
            "requirement": "REQ-027",
            "measured": disagreements,
            "threshold": "== 0 disagreements",
            "passed": disagreements == 0,
        },
        "connectionStability": {
            "requirement": "REQ-007",
            "measured": dropped,
            "threshold": "== 0 dropped sockets",
            "passed": dropped == 0,
        },
    }

    all_passed = all(c["passed"] for c in checks.values())
    failed_checks = [name for name, c in checks.items() if not c["passed"]]
    return {
        "allPassed": all_passed,
        "failedChecks": failed_checks,
        "checks": checks,
    }


def format_markdown_summary(result: Mapping[str, Any]) -> str:
    """Format a compact Markdown table summarizing benchmark results and pass/fail verdicts."""
    ev = result["evaluation"]
    m = result["metrics"]
    lines = [
        "| Benchmark | Requirement | Samples | P50 (ms) | P95 (ms) | Max (ms) | Target | Result |",
        "|---|---|---:|---:|---:|---:|---|---|",
        f"| Non-AI REST Latency | REQ-074 | {m['nonAiRest']['count']} | {m['nonAiRest']['p50Ms']} | {m['nonAiRest']['p95Ms']} | {m['nonAiRest']['maxMs']} | `< 200 ms` P95 | {'PASS' if ev['checks']['nonAiRestP95']['passed'] else 'FAIL'} |",
        f"| Queue Sync Drift ({result['config']['clients']} clients) | REQ-005 / REQ-026 | {m['queueSyncDrift']['count']} | {m['queueSyncDrift']['p50Ms']} | {m['queueSyncDrift']['p95Ms']} | {m['queueSyncDrift']['maxMs']} | `< 100 ms` P95 & Max | {'PASS' if (ev['checks']['queueSyncDriftP95']['passed'] and ev['checks']['queueSyncDriftMax']['passed']) else 'FAIL'} |",
        f"| WS Fan-Out ({result['config']['clients']} clients) | REQ-007 / REQ-075 | {m['wsFanout']['count']} | {m['wsFanout']['p50Ms']} | {m['wsFanout']['p95Ms']} | {m['wsFanout']['maxMs']} | `< 500 ms` P95 | {'PASS' if ev['checks']['wsFanoutP95']['passed'] else 'FAIL'} |",
        f"| Mid-Session Join Snapshot | REQ-028 | {m['midSessionJoin']['count']} | {m['midSessionJoin']['p50Ms']} | {m['midSessionJoin']['p95Ms']} | {m['midSessionJoin']['maxMs']} | `< 2000 ms` P95 | {'PASS' if ev['checks']['midSessionJoinP95']['passed'] else 'FAIL'} |",
        f"| AI DJ Segue Generation | REQ-006 | {m['aiSegue']['count']} | {m['aiSegue']['p50Ms']} | {m['aiSegue']['p95Ms']} | {m['aiSegue']['maxMs']} | `< 3000 ms` P95 | {'PASS' if ev['checks']['aiSegueP95']['passed'] else 'FAIL'} |",
        f"| Concurrent Queue Consistency | REQ-027 | {m['queueConsistency']['clientCount']} clients | — | — | {m['queueConsistency']['disagreements']} disagreements | `0` disagreements | {'PASS' if ev['checks']['queueOrderConsistency']['passed'] else 'FAIL'} |",
        f"| Connection Stability | REQ-007 | {result['config']['clients']} sockets | — | — | {m['droppedConnections']} dropped | `0` dropped | {'PASS' if ev['checks']['connectionStability']['passed'] else 'FAIL'} |",
    ]
    return "\n".join(lines)


# ==============================================================================
# Live Multi-Client WebSocket & HTTP Benchmark Runner
# ==============================================================================


@dataclass
class _WSClientHandle:
    user_id: str
    token: str
    ws: Any
    snapshot_ms: float
    queue_updates: List[Tuple[float, int, List[str]]] = field(default_factory=list)
    chat_by_tag: Dict[str, float] = field(default_factory=dict)
    dropped: bool = False
    drop_reason: Optional[str] = None
    closing: bool = False
    reader_task: Optional[asyncio.Task] = None


def _extract_queue_order(payload: Mapping[str, Any]) -> List[str]:
    queue = payload.get("queue") or []
    return [str(item.get("trackId", "")) for item in queue if isinstance(item, Mapping)]


async def _client_reader_loop(handle: _WSClientHandle) -> None:
    """Continuously read frames from a live WebSocket client and stamp monotonic receipt times."""
    try:
        async for raw in handle.ws:
            recv_ms = time.perf_counter() * 1000.0
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            event = msg.get("event")
            payload = msg.get("payload") or {}
            if event == "lounge.queue.update":
                version = int(payload.get("version") or 0)
                handle.queue_updates.append((recv_ms, version, _extract_queue_order(payload)))
            elif event == "lounge.chat.message":
                body = str(payload.get("body", ""))
                if body.startswith("bench-chat-"):
                    tag = body.split()[0]
                    handle.chat_by_tag[tag] = recv_ms
    except Exception as exc:
        if not handle.closing:
            handle.dropped = True
            handle.drop_reason = f"{type(exc).__name__}: {exc}"


async def _wait_for_condition(
    predicate,
    *,
    timeout_s: float = 15.0,
    poll_s: float = 0.005,
) -> bool:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if predicate():
            return True
        await asyncio.sleep(poll_s)
    return predicate()


def _http_to_ws_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.startswith("https://"):
        return "wss://" + clean[len("https://") :]
    if clean.startswith("http://"):
        return "ws://" + clean[len("http://") :]
    return clean


async def run_benchmark(
    *,
    base_url: str,
    seed_password: str,
    num_clients: int = 50,
    rest_calls: int = 100,
    vote_broadcasts: int = 20,
    concurrent_votes: int = 15,
    chat_broadcasts: int = 20,
    ai_segue_calls: int = 20,
) -> Dict[str, Any]:
    """Execute the full live HTTP + WebSocket benchmark against a running local Uvicorn server."""
    if num_clients < 2 or num_clients > 50:
        raise ValueError("num_clients must be between 2 and 50 (PRD room capacity).")

    ws_base = _http_to_ws_url(base_url)
    run_id = uuid.uuid4().hex[:8]
    started_at = datetime.now(timezone.utc).isoformat()
    errors: List[str] = []

    limits = httpx.Limits(max_connections=100, max_keepalive_connections=60)
    timeout = httpx.Timeout(30.0, connect=10.0)

    async with httpx.AsyncClient(base_url=base_url, limits=limits, timeout=timeout) as http:
        # 0. Verify health
        health_resp = await http.get("/api/v1/health")
        if health_resp.status_code != 200:
            raise RuntimeError(f"Health check failed: HTTP {health_resp.status_code} {health_resp.text}")
        health_data = health_resp.json()

        # 1. Authenticate Host
        login_resp = await http.post(
            "/api/v1/auth/login",
            json={"email": "host@spotify-intern.local", "password": seed_password},
        )
        if login_resp.status_code != 200:
            raise RuntimeError(f"Host login failed: HTTP {login_resp.status_code} {login_resp.text}")
        host_token = login_resp.json()["accessToken"]
        host_user_id = login_resp.json()["user"]["id"]
        host_headers = {"Authorization": f"Bearer {host_token}"}

        # 2. Register (num_clients - 1) distinct listener accounts sequentially so synchronous
        # bcrypt hashing during setup does not starve the single-worker Uvicorn event loop.
        listener_accounts: List[Tuple[str, str]] = []  # (user_id, access_token)
        listener_password = f"BenchPass_{run_id}!"
        for idx in range(1, num_clients):
            resp = await http.post(
                "/api/v1/auth/register",
                json={
                    "email": f"bench_{run_id}_{idx:02d}@spotify-bench.local",
                    "password": listener_password,
                    "displayName": f"Bench Listener {idx:02d}",
                },
            )
            if resp.status_code != 201:
                raise RuntimeError(
                    f"Listener {idx} register failed: HTTP {resp.status_code} {resp.text}"
                )
            body = resp.json()
            listener_accounts.append((body["user"]["id"], body["accessToken"]))

        # 3. Create & start a 50-capacity lounge and populate Next Up queue with 5 tracks
        create_resp = await http.post(
            "/api/v1/lounges",
            headers=host_headers,
            json={
                "vibeProfile": f"Load Benchmark {run_id}",
                "seedTrackId": "t_2001",
                "maxParticipants": 50,
            },
        )
        if create_resp.status_code != 201:
            raise RuntimeError(f"Lounge create failed: HTTP {create_resp.status_code} {create_resp.text}")
        lounge_id = create_resp.json()["loungeId"]
        invite_code = create_resp.json()["inviteCode"]

        start_resp = await http.post(f"/api/v1/lounges/{lounge_id}/start", headers=host_headers)
        if start_resp.status_code != 200:
            raise RuntimeError(f"Lounge start failed: HTTP {start_resp.status_code} {start_resp.text}")

        queued_tracks = ["t_2003", "t_2005", "t_2007", "t_2002", "t_2009"]
        for tid in queued_tracks:
            q_resp = await http.post(
                f"/api/v1/lounges/{lounge_id}/queue",
                headers=host_headers,
                json={"trackId": tid},
            )
            if q_resp.status_code != 201:
                raise RuntimeError(f"Queue add {tid} failed: HTTP {q_resp.status_code} {q_resp.text}")

        # 4. Benchmark 1: Non-AI REST P95 across 100 calls (REQ-074)
        rest_endpoints = [
            ("/api/v1/health", None),
            ("/api/v1/tracks", host_headers),
            (f"/api/v1/lounges/{lounge_id}", host_headers),
            ("/api/v1/users/me/dashboard?includeRecommendations=false", host_headers),
            (f"/api/v1/lounges/{lounge_id}/analytics", host_headers),
        ]
        non_ai_rest_latencies: List[float] = []
        non_ai_by_endpoint: Dict[str, List[float]] = {ep: [] for ep, _ in rest_endpoints}

        # Warm-up 1 pass before timed 100 calls
        for ep, hdrs in rest_endpoints:
            await http.get(ep, headers=hdrs)

        for i in range(rest_calls):
            ep, hdrs = rest_endpoints[i % len(rest_endpoints)]
            t0 = time.perf_counter()
            r = await http.get(ep, headers=hdrs)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                errors.append(f"Non-AI REST {ep} returned HTTP {r.status_code}")
            non_ai_rest_latencies.append(elapsed_ms)
            non_ai_by_endpoint[ep].append(elapsed_ms)

        # 5. Join all listeners via REST before opening WebSockets
        for _, tok in listener_accounts:
            jr = await http.post(
                f"/api/v1/lounges/join/{invite_code}",
                headers={"Authorization": f"Bearer {tok}"},
            )
            if jr.status_code != 200:
                raise RuntimeError(f"Listener join failed: HTTP {jr.status_code} {jr.text}")

        # 6. Benchmark 2: Connect all 50 real WebSockets & measure Mid-Session Join Snapshot (REQ-028)
        all_users: List[Tuple[str, str]] = [(host_user_id, host_token), *listener_accounts]
        handles: List[_WSClientHandle] = []

        async def _connect_ws_client(uid: str, tok: str) -> _WSClientHandle:
            url = f"{ws_base}/ws/lounges/{lounge_id}?token={tok}"
            t0 = time.perf_counter()
            ws = await websockets.connect(url, open_timeout=15, ping_interval=None)
            # Wait for initial lounge.state.snapshot frame
            snapshot_ms = 0.0
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                msg = json.loads(raw)
                if msg.get("event") == "lounge.state.snapshot":
                    snapshot_ms = (time.perf_counter() - t0) * 1000.0
                    break
            handle = _WSClientHandle(user_id=uid, token=tok, ws=ws, snapshot_ms=snapshot_ms)
            handle.reader_task = asyncio.create_task(_client_reader_loop(handle))
            return handle

        try:
            # Connect host first, then listeners in batches of 10 to simulate realistic room ramp-up
            handles.append(await _connect_ws_client(host_user_id, host_token))
            batch_size = 10
            for start_idx in range(1, len(all_users), batch_size):
                batch = all_users[start_idx : start_idx + batch_size]
                connected_batch = await asyncio.gather(
                    *[_connect_ws_client(uid, tok) for uid, tok in batch]
                )
                handles.extend(connected_batch)

            mid_session_join_latencies = [h.snapshot_ms for h in handles]

            # Allow any trailing presence frames to drain before vote measurements
            await asyncio.sleep(0.25)

            # 7. Benchmark 3: Queue Sync Drift (20 sequential vote broadcasts across all 50 clients)
            queue_drift_samples: List[float] = []
            queue_fanout_samples: List[float] = []
            for vote_idx in range(vote_broadcasts):
                voter = handles[1 + (vote_idx % (len(handles) - 1))]
                target_track = queued_tracks[vote_idx % len(queued_tracks)]
                expected_count = len(handles[0].queue_updates) + 1
                send_ts_ms = time.perf_counter() * 1000.0
                await voter.ws.send(
                    json.dumps(
                        {
                            "event": "lounge.queue.vote",
                            "loungeId": lounge_id,
                            "payload": {"trackId": target_track},
                            "ts": int(time.time() * 1000),
                        }
                    )
                )
                ok = await _wait_for_condition(
                    lambda exp=expected_count: all(
                        len(h.queue_updates) >= exp or h.dropped for h in handles
                    ),
                    timeout_s=10.0,
                )
                if not ok:
                    errors.append(f"Vote broadcast {vote_idx} timed out waiting for all clients.")
                    continue
                recv_times = [
                    h.queue_updates[expected_count - 1][0]
                    for h in handles
                    if len(h.queue_updates) >= expected_count
                ]
                if len(recv_times) == len(handles):
                    queue_drift_samples.append(compute_sync_drift_ms(recv_times))
                    queue_fanout_samples.append(round(max(recv_times) - send_ts_ms, 2))
                else:
                    errors.append(
                        f"Vote broadcast {vote_idx} reached only {len(recv_times)}/{len(handles)} clients."
                    )

            # 8. Concurrent Vote Burst (15 simultaneous votes) + Final Queue Order Consistency (REQ-027)
            pre_burst_counts = [len(h.queue_updates) for h in handles]
            min_pre_burst = min(pre_burst_counts)
            expected_after_burst = min_pre_burst + concurrent_votes

            async def _send_concurrent_vote(idx: int) -> None:
                voter = handles[1 + (idx % (len(handles) - 1))]
                tid = queued_tracks[idx % len(queued_tracks)]
                await voter.ws.send(
                    json.dumps(
                        {
                            "event": "lounge.queue.vote",
                            "loungeId": lounge_id,
                            "payload": {"trackId": tid},
                            "ts": int(time.time() * 1000),
                        }
                    )
                )

            await asyncio.gather(*[_send_concurrent_vote(i) for i in range(concurrent_votes)])
            burst_ok = await _wait_for_condition(
                lambda: all(
                    len(h.queue_updates) >= expected_after_burst or h.dropped for h in handles
                ),
                timeout_s=15.0,
            )
            if not burst_ok:
                errors.append("Concurrent vote burst timed out before all clients received updates.")
            await asyncio.sleep(0.15)

            server_lounge_resp = await http.get(f"/api/v1/lounges/{lounge_id}", headers=host_headers)
            server_lounge_body = server_lounge_resp.json()
            server_queue_items = (
                server_lounge_body.get("nextUp")
                or server_lounge_body.get("queue")
                or []
            )
            server_queue_order = [
                str(item.get("trackId", ""))
                for item in server_queue_items
                if isinstance(item, Mapping)
            ]
            # Apply version-monotonic state convergence (mirroring frontend useLoungeWebSocket.js)
            # while also recording whether any out-of-order broadcast frames were observed on the wire.
            client_final_orders: Dict[str, List[str]] = {}
            out_of_order_frames = 0
            for h in handles:
                best_ver = -1
                best_order: List[str] = []
                prev_ver = -1
                for _, ver, order in h.queue_updates:
                    if ver < prev_ver:
                        out_of_order_frames += 1
                    prev_ver = ver
                    if ver >= best_ver:
                        best_ver = ver
                        best_order = order
                client_final_orders[h.user_id] = best_order
            consistency = check_queue_order_consistency(
                client_final_orders, expected_order=server_queue_order
            )
            consistency["outOfOrderFrames"] = out_of_order_frames
            consistency["sampleClientOrder"] = next(iter(client_final_orders.values()), [])

            # 9. Benchmark 4: 50-Client WebSocket Fan-Out via 20 Chat Broadcasts (REQ-007, REQ-075)
            chat_fanout_samples: List[float] = []
            chat_drift_samples: List[float] = []
            for chat_idx in range(chat_broadcasts):
                sender = handles[1 + (chat_idx % (len(handles) - 1))]
                tag = f"bench-chat-{chat_idx:02d}"
                send_ts_ms = time.perf_counter() * 1000.0
                await sender.ws.send(
                    json.dumps(
                        {
                            "event": "lounge.chat.message",
                            "loungeId": lounge_id,
                            "payload": {"body": f"{tag} fire set energy"},
                            "ts": int(time.time() * 1000),
                        }
                    )
                )
                ok = await _wait_for_condition(
                    lambda t=tag: all((t in h.chat_by_tag) or h.dropped for h in handles),
                    timeout_s=10.0,
                )
                if not ok:
                    errors.append(f"Chat broadcast {tag} timed out waiting for all clients.")
                    continue
                recv_times = [h.chat_by_tag[tag] for h in handles if tag in h.chat_by_tag]
                if len(recv_times) == len(handles):
                    chat_fanout_samples.append(round(max(recv_times) - send_ts_ms, 2))
                    chat_drift_samples.append(compute_sync_drift_ms(recv_times))
                else:
                    errors.append(
                        f"Chat broadcast {tag} reached only {len(recv_times)}/{len(handles)} clients."
                    )

            # 10. Benchmark 5: AI DJ Segue P95 across >= 20 HTTP calls (REQ-006)
            ai_segue_latencies: List[float] = []
            for _ in range(ai_segue_calls):
                t0 = time.perf_counter()
                s_resp = await http.post(
                    f"/api/v1/lounges/{lounge_id}/ai/segue",
                    headers=host_headers,
                    json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2003", "t_2004"]},
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if s_resp.status_code != 200:
                    errors.append(f"AI segue returned HTTP {s_resp.status_code}: {s_resp.text}")
                ai_segue_latencies.append(elapsed_ms)

            dropped_details = [
                {"userId": h.user_id, "reason": h.drop_reason}
                for h in handles
                if h.dropped
            ]
        finally:
            # Close all 50 sockets cleanly
            for h in handles:
                h.closing = True
            await asyncio.gather(
                *[h.ws.close() for h in handles],
                return_exceptions=True,
            )
            for h in handles:
                if h.reader_task is not None:
                    h.reader_task.cancel()
            await asyncio.gather(
                *[h.reader_task for h in handles if h.reader_task is not None],
                return_exceptions=True,
            )

        # End lounge cleanly
        await http.post(f"/api/v1/lounges/{lounge_id}/end", headers=host_headers)

    all_fanout_samples = queue_fanout_samples + chat_fanout_samples
    metrics: Dict[str, Any] = {
        "nonAiRest": summarize_latencies(non_ai_rest_latencies),
        "nonAiRestByEndpoint": {
            ep: summarize_latencies(vals) for ep, vals in non_ai_by_endpoint.items()
        },
        "midSessionJoin": summarize_latencies(mid_session_join_latencies),
        "queueSyncDrift": summarize_latencies(queue_drift_samples),
        "queueVoteFanout": summarize_latencies(queue_fanout_samples),
        "chatFanout": summarize_latencies(chat_fanout_samples),
        "chatSyncDrift": summarize_latencies(chat_drift_samples),
        "wsFanout": summarize_latencies(all_fanout_samples),
        "aiSegue": summarize_latencies(ai_segue_latencies),
        "queueConsistency": consistency,
        "droppedConnections": len(dropped_details),
        "droppedDetails": dropped_details,
    }
    evaluation = evaluate_thresholds(metrics)

    return {
        "timestampUtc": started_at,
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpuCount": os.cpu_count(),
            "dbDialect": health_data.get("dbDialect", "unknown"),
            "appVersion": health_data.get("version", "unknown"),
            "baseUrl": base_url,
        },
        "config": {
            "clients": num_clients,
            "restCalls": rest_calls,
            "voteBroadcasts": vote_broadcasts,
            "concurrentVotes": concurrent_votes,
            "chatBroadcasts": chat_broadcasts,
            "aiSegueCalls": ai_segue_calls,
        },
        "metrics": metrics,
        "evaluation": evaluation,
        "errors": errors,
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _run_with_spawned_uvicorn(args: argparse.Namespace) -> Dict[str, Any]:
    """Seed an isolated temp SQLite DB, launch real Uvicorn subprocess, run benchmark, and clean up."""
    repo_root = Path(__file__).resolve().parents[3]
    backend_dir = repo_root / "backend"
    port = args.port or _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    seed_pw = args.seed_password

    with tempfile.TemporaryDirectory(
        prefix="aidj_bench_", ignore_cleanup_errors=True
    ) as tmpdir:
        db_path = Path(tmpdir) / "benchmark.db"
        env = os.environ.copy()
        env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        env["SEED_USER_PASSWORD"] = seed_pw
        env["JWT_SECRET_KEY"] = "benchmark_access_secret_key_32bytes_min_alpha"
        env["JWT_REFRESH_SECRET_KEY"] = "benchmark_refresh_secret_key_32bytes_min_beta"
        env["APP_ENV"] = "development"
        env["LOG_LEVEL"] = "WARNING"
        env["PYTHONPATH"] = str(backend_dir)

        # 1. Seed isolated database
        seed_proc = subprocess.run(
            [sys.executable, "-m", "app.seeds.seed_data"],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if seed_proc.returncode != 0:
            raise RuntimeError(
                f"Database seed failed (rc={seed_proc.returncode}): {seed_proc.stderr}"
            )

        # 2. Spawn real Uvicorn process
        uvicorn_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            # Wait for /api/v1/health to return 200
            ready = False
            async with httpx.AsyncClient(timeout=2.0) as probe:
                for _ in range(60):
                    if uvicorn_proc.poll() is not None:
                        _, err = uvicorn_proc.communicate(timeout=5)
                        raise RuntimeError(f"Uvicorn exited early: {err.decode(errors='replace')}")
                    try:
                        r = await probe.get(f"{base_url}/api/v1/health")
                        if r.status_code == 200:
                            ready = True
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(0.25)
            if not ready:
                raise RuntimeError("Timed out waiting for local Uvicorn server to become healthy.")

            return await run_benchmark(
                base_url=base_url,
                seed_password=seed_pw,
                num_clients=args.clients,
                rest_calls=args.rest_calls,
                vote_broadcasts=args.vote_broadcasts,
                concurrent_votes=args.concurrent_votes,
                chat_broadcasts=args.chat_broadcasts,
                ai_segue_calls=args.ai_segue_calls,
            )
        finally:
            uvicorn_proc.terminate()
            try:
                uvicorn_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                uvicorn_proc.kill()
                uvicorn_proc.wait(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="AI DJ Studio multi-client live HTTP & WebSocket benchmark (Module 15)."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Running backend URL")
    parser.add_argument(
        "--spawn-server",
        action="store_true",
        help="Automatically seed a temporary DB and spawn a real local Uvicorn process",
    )
    parser.add_argument("--port", type=int, default=0, help="Port when using --spawn-server (0 = auto)")
    parser.add_argument(
        "--seed-password",
        default=os.environ.get("SEED_USER_PASSWORD", "BenchSeedPass2026!"),
        help="Seeded host password (defaults to SEED_USER_PASSWORD env var)",
    )
    parser.add_argument("--clients", type=int, default=50, help="Concurrent WebSocket clients (2–50)")
    parser.add_argument("--rest-calls", type=int, default=100, help="Non-AI REST sample count")
    parser.add_argument("--vote-broadcasts", type=int, default=20, help="Sequential vote broadcasts")
    parser.add_argument("--concurrent-votes", type=int, default=15, help="Simultaneous vote burst size")
    parser.add_argument("--chat-broadcasts", type=int, default=20, help="50-client chat broadcasts")
    parser.add_argument("--ai-segue-calls", type=int, default=20, help="AI segue HTTP calls")
    parser.add_argument("--json-out", default="", help="Optional path to write full JSON results")
    args = parser.parse_args()

    if args.spawn_server:
        result = asyncio.run(_run_with_spawned_uvicorn(args))
    else:
        result = asyncio.run(
            run_benchmark(
                base_url=args.base_url,
                seed_password=args.seed_password,
                num_clients=args.clients,
                rest_calls=args.rest_calls,
                vote_broadcasts=args.vote_broadcasts,
                concurrent_votes=args.concurrent_votes,
                chat_broadcasts=args.chat_broadcasts,
                ai_segue_calls=args.ai_segue_calls,
            )
        )

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    print(format_markdown_summary(result))
    print("\nOverall Verdict:", "PASS" if result["evaluation"]["allPassed"] else "FAIL")
    if result["evaluation"]["failedChecks"]:
        print("Failed Checks:", ", ".join(result["evaluation"]["failedChecks"]))
    return 0 if result["evaluation"]["allPassed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
