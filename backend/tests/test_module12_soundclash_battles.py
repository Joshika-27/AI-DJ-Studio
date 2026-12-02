"""Module 12 Backend Phase 2 Integration Tests: Soundclash REST, WebSocket, Snapshots & Timers.

Covers REQ-022, REQ-026, REQ-028, REQ-038, REQ-042, REQ-060, REQ-061, REQ-065, REQ-066, REQ-067,
REQ-070, REQ-071, REQ-076, REQ-078, REQ-091:
1. Full REST lifecycle (submit -> open -> vote -> resolve) and exact request/response contracts (no staging broadcast).
2. REST & WebSocket RBAC (listener and demoted global Co-DJ rejected; lounge Co-DJ, Host, Admin allowed).
3. Multi-client WebSocket open, vote, tally, force_resolve/resolve, queue splice (reason='battle'), AI DJ announcement,
   and strict cross-lounge isolation.
4. REST & WebSocket mid-session snapshot hydration and reconnect resync (including cold DB hydration).
5. Automatic timer expiry resolution (`user_id=None`, `resolvedBy='system_timer'`) and manual-vs-timer race
   producing strictly one resolution broadcast set.
6. Host disconnect (`mutations_frozen=True`) during an active battle: user mutations stay blocked while system
   timer still resolves the already-open battle cleanly.
7. `end_lounge` timer cancellation, FastAPI lifespan startup recovery (expired + active battles), and graceful shutdown.
8. Invalid/extra payloads, broadcast failure isolation (never undoes committed DB state), and TestClient event-loop isolation.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import time
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.db.base import utc_now
from app.db.session import (
    configure_database,
    create_session_maker,
    drop_db,
    init_db,
)
from app.main import create_app
from app.models.lounge import DJLounge
from app.models.queue import QueueEntry, QueueEvent
from app.models.soundclash import SoundclashBattle, SoundclashCandidate
from app.models.user import User
from app.schemas.websocket import (
    LoungeQueueUpdatePayload,
    LoungeSoundclashOpenBroadcastPayload,
    LoungeSoundclashResolvedBroadcastPayload,
    LoungeSoundclashTallyBroadcastPayload,
    WebSocketEnvelopeSchema,
)
from app.seeds.seed_data import seed_database
from app.services.room_state_manager import room_state_manager
from app.services.sentiment_engine import sentiment_engine
from app.services.soundclash_service import soundclash_service
from app.websocket.connection_manager import connection_manager

TEST_ACCESS_SECRET = "module12_p2_test_access_secret_key_at_least_32_bytes_001"
TEST_REFRESH_SECRET = "module12_p2_test_refresh_secret_key_at_least_32_bytes_002"
TEST_SEED_PASSWORD = "TestFixtureSeedPass!2026"


# ==============================================================================
# Fixtures & Helpers
# ==============================================================================


@pytest.fixture
async def sc_db_engine() -> AsyncEngine:
    """Create an isolated in-memory SQLite database seeded with users, tracks, and timeline events."""
    engine = configure_database("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    session_maker = create_session_maker(engine)
    async with session_maker() as session:
        await seed_database(
            session,
            seed_password=TEST_SEED_PASSWORD,
            app_env="testing",
        )
    yield engine
    await drop_db(engine)
    await engine.dispose()


@pytest.fixture(autouse=True)
def clean_all_managers():
    """Ensure all singleton managers and timers start and end clean for every test."""
    room_state_manager.clear_cache_for_testing()
    connection_manager.clear_for_testing()
    sentiment_engine.clear_for_testing()
    soundclash_service.clear_for_testing()
    yield
    soundclash_service.clear_for_testing()
    room_state_manager.clear_cache_for_testing()
    connection_manager.clear_for_testing()
    sentiment_engine.clear_for_testing()


@pytest.fixture
def sc_settings() -> Settings:
    return Settings(
        _env_file=None,
        APP_NAME="AI DJ Studio Soundclash Phase 2 Test",
        APP_ENV="testing",
        JWT_SECRET_KEY=TEST_ACCESS_SECRET,
        JWT_REFRESH_SECRET_KEY=TEST_REFRESH_SECRET,
    )


def _login_as(client: TestClient, email: str, password: str = TEST_SEED_PASSWORD) -> str:
    res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert res.status_code == 200, f"Login failed for {email}: {res.text}"
    return res.json()["accessToken"]


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_live_lounge(
    client: TestClient,
    host_token: str,
    *,
    seed_track_id: str = "t_2001",
    queue_tracks: List[str] | None = None,
) -> tuple[str, str]:
    create_res = client.post(
        "/api/v1/lounges",
        headers=_auth(host_token),
        json={
            "seedTrackId": seed_track_id,
            "vibeProfile": "High-Energy EDM",
            "maxParticipants": 40,
            "bpmTolerancePct": 8,
            "soundclashEnabled": True,
            "aiVerbosity": "normal",
        },
    )
    assert create_res.status_code == 201, create_res.text
    lounge_id = create_res.json()["loungeId"]
    invite_code = create_res.json()["inviteCode"]

    start_res = client.post(f"/api/v1/lounges/{lounge_id}/start", headers=_auth(host_token))
    assert start_res.status_code == 200, start_res.text

    for tid in queue_tracks or []:
        q_res = client.post(
            f"/api/v1/lounges/{lounge_id}/queue",
            headers=_auth(host_token),
            json={"trackId": tid},
        )
        assert q_res.status_code == 201, q_res.text

    return lounge_id, invite_code


def _recv_until(ws, expected_event: str, max_reads: int = 8) -> Dict[str, Any]:
    """Read messages from a TestClient WebSocket until an envelope with expected_event arrives."""
    seen: List[str] = []
    for _ in range(max_reads):
        msg = ws.receive_json()
        seen.append(str(msg.get("event")))
        if msg.get("event") == expected_event:
            return msg
    raise AssertionError(f"Expected event '{expected_event}' not received; saw: {seen}")


# ==============================================================================
# 1. Full REST Lifecycle & Exact Contracts (No Staging Broadcast)
# ==============================================================================


def test_1_full_rest_lifecycle_and_exact_contracts(
    sc_db_engine: AsyncEngine,
    sc_settings: Settings,
):
    """Verify submit -> open -> vote -> resolve REST contracts, ISO+ms timestamps, and REST-only submit."""
    app = create_app(settings_override=sc_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")

        lounge_id, invite_code = _create_live_lounge(client, host_token, queue_tracks=["t_2002"])
        join_res = client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token))
        assert join_res.status_code == 200

        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={host_token}") as host_ws:
            snap = host_ws.receive_json()
            assert snap["event"] == "lounge.state.snapshot"
            assert snap["payload"]["soundclash"]["active"] is False

            # 1. Submit two challenger tracks (REST-only, NO staging broadcast invented)
            sub1 = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/submit",
                headers=_auth(listener_token),
                json={"trackId": "t_2003"},
            )
            assert sub1.status_code == 201, sub1.text
            assert sub1.json() == {
                "loungeId": lounge_id,
                "candidateTrackIds": ["t_2003"],
                "status": "staging",
            }

            sub2 = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/submit",
                headers=_auth(host_token),
                json={"trackId": "t_2005"},
            )
            assert sub2.status_code == 201, sub2.text
            assert sub2.json()["candidateTrackIds"] == ["t_2003", "t_2005"]

            # Verify no staging broadcast was sent by sending a ping and checking next frame is pong
            host_ws.send_json(
                {"event": "lounge.sync.ping", "loungeId": lounge_id, "payload": {"clientSentAt": 12345}, "ts": 12345}
            )
            pong = host_ws.receive_json()
            assert pong["event"] == "lounge.sync.pong"

            # 2. Open battle from staged candidates (REST ISO timestamps + closesAtMs epoch ms)
            open_res = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/open",
                headers=_auth(host_token),
                json={"durationSeconds": 30},
            )
            assert open_res.status_code == 201, open_res.text
            open_body = open_res.json()
            assert set(open_body.keys()) == {
                "battleId",
                "loungeId",
                "candidateTrackIds",
                "openedAt",
                "closesAt",
                "closesAtMs",
                "votes",
                "status",
            }
            assert open_body["loungeId"] == lounge_id
            assert open_body["candidateTrackIds"] == ["t_2003", "t_2005"]
            assert open_body["openedAt"].endswith("Z")
            assert open_body["closesAt"].endswith("Z")
            assert isinstance(open_body["closesAtMs"], int)
            assert open_body["votes"] == {"t_2003": 0, "t_2005": 0}
            assert open_body["status"] == "open"
            battle_id = open_body["battleId"]

            # WS receives lounge.soundclash.open with epoch ms closesAt
            ws_open = _recv_until(host_ws, "lounge.soundclash.open")
            WebSocketEnvelopeSchema(**ws_open)
            parsed_open = LoungeSoundclashOpenBroadcastPayload(**ws_open["payload"])
            assert parsed_open.battleId == battle_id
            assert parsed_open.candidateTrackIds == ["t_2003", "t_2005"]
            assert parsed_open.closesAt == open_body["closesAtMs"]

            # 3. Vote, duplicate vote, and vote switch over REST
            v1 = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/vote",
                headers=_auth(listener_token),
                json={"trackId": "t_2003"},
            )
            assert v1.status_code == 200, v1.text
            assert v1.json() == {
                "battleId": battle_id,
                "loungeId": lounge_id,
                "trackId": "t_2003",
                "votes": {"t_2003": 1, "t_2005": 0},
                "changed": True,
                "previousTrackId": None,
            }
            ws_tally1 = _recv_until(host_ws, "lounge.soundclash.tally")
            assert LoungeSoundclashTallyBroadcastPayload(**ws_tally1["payload"]).votes == {
                "t_2003": 1,
                "t_2005": 0,
            }

            # Repeat vote -> changed=False (no redundant tally broadcast)
            v_dup = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/vote",
                headers=_auth(listener_token),
                json={"trackId": "t_2003"},
            )
            assert v_dup.status_code == 200
            assert v_dup.json()["changed"] is False

            # Switch vote -> t_2005 takes the lead
            v_sw = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/vote",
                headers=_auth(listener_token),
                json={"trackId": "t_2005"},
            )
            assert v_sw.status_code == 200
            assert v_sw.json()["changed"] is True
            assert v_sw.json()["previousTrackId"] == "t_2003"
            assert v_sw.json()["votes"] == {"t_2003": 0, "t_2005": 1}
            ws_tally2 = _recv_until(host_ws, "lounge.soundclash.tally")
            assert ws_tally2["payload"]["votes"] == {"t_2003": 0, "t_2005": 1}

            # 4. Resolve over REST -> splices t_2005 into slot 1 ahead of t_2002
            res1 = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/resolve",
                headers=_auth(host_token),
                json={},
            )
            assert res1.status_code == 200, res1.text
            res_body = res1.json()
            assert res_body["battleId"] == battle_id
            assert res_body["winningTrackId"] == "t_2005"
            assert res_body["alreadyResolved"] is False
            assert res_body["spliced"] is True
            assert len(res_body["sourceEvents"]) >= 1
            assert [q["trackId"] for q in res_body["queue"]] == ["t_2005", "t_2002"]

            ws_resolved = _recv_until(host_ws, "lounge.soundclash.resolved")
            assert LoungeSoundclashResolvedBroadcastPayload(**ws_resolved["payload"]).winningTrackId == "t_2005"

            ws_q = _recv_until(host_ws, "lounge.queue.update")
            parsed_q = LoungeQueueUpdatePayload(**ws_q["payload"])
            assert parsed_q.reason == "battle"
            assert [item.trackId for item in parsed_q.queue] == ["t_2005", "t_2002"]

            ws_ann = _recv_until(host_ws, "lounge.ai.dj_announcement")
            assert ws_ann["payload"]["relatedTrackId"] == "t_2005"
            assert ws_ann["payload"]["sourceEvents"] == res_body["sourceEvents"]

            # Repeat resolve -> idempotent, alreadyResolved=True, ZERO extra broadcasts
            res_dup = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/resolve",
                headers=_auth(host_token),
                json={},
            )
            assert res_dup.status_code == 200
            assert res_dup.json()["alreadyResolved"] is True
            host_ws.send_json(
                {"event": "lounge.sync.ping", "loungeId": lounge_id, "payload": {"clientSentAt": 999}, "ts": 999}
            )
            assert host_ws.receive_json()["event"] == "lounge.sync.pong"


# ==============================================================================
# 2. REST & WebSocket RBAC (Listener & Demoted Co-DJ Rejection — REQ-070, REQ-071)
# ==============================================================================


def test_2_rest_and_websocket_rbac_including_listener_and_demoted_codj(
    sc_db_engine: AsyncEngine,
    sc_settings: Settings,
):
    """Verify server-side RBAC on both REST and WebSocket, including DB re-validation after role demotion."""
    app = create_app(settings_override=sc_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")
        codj_token = _login_as(client, "codj@spotify-intern.local")  # global role='co_dj' (u_503)

        lounge_id, invite_code = _create_live_lounge(client, host_token)
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(codj_token)).status_code == 200

        # Demote u_503 from co_dj -> listener in this lounge
        demote = client.post(
            f"/api/v1/lounges/{lounge_id}/moderation",
            headers=_auth(host_token),
            json={"action": "set_role", "targetUserId": "u_503", "newRole": "listener"},
        )
        assert demote.status_code == 200

        # REST RBAC: listener and demoted global co_dj receive 403 on /open
        for tok in (listener_token, codj_token):
            r = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/open",
                headers=_auth(tok),
                json={"candidateTrackIds": ["t_2002", "t_2003"], "durationSeconds": 30},
            )
            assert r.status_code == 403
            assert r.json()["error"]["code"] == "FORBIDDEN"

        # WebSocket RBAC: listener & demoted co_dj rejected on lounge.soundclash.open without dropping socket
        with (
            client.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as listener_ws,
            client.websocket_connect(f"/ws/lounges/{lounge_id}?token={codj_token}") as demoted_ws,
            client.websocket_connect(f"/ws/lounges/{lounge_id}?token={host_token}") as host_ws,
        ):
            assert listener_ws.receive_json()["event"] == "lounge.state.snapshot"
            assert demoted_ws.receive_json()["event"] == "lounge.state.snapshot"
            assert host_ws.receive_json()["event"] == "lounge.state.snapshot"

            # Listener tries WS open -> lounge.error FORBIDDEN
            listener_ws.send_json(
                {
                    "event": "lounge.soundclash.open",
                    "loungeId": lounge_id,
                    "payload": {"candidateTrackIds": ["t_2002", "t_2003"], "durationSeconds": 30},
                    "ts": int(time.time() * 1000),
                }
            )
            err_l = _recv_until(listener_ws, "lounge.error")
            assert err_l["payload"]["code"] == "FORBIDDEN"

            # Demoted global co_dj tries WS open -> lounge.error FORBIDDEN (DB role re-validated!)
            demoted_ws.send_json(
                {
                    "event": "lounge.soundclash.open",
                    "loungeId": lounge_id,
                    "payload": {"candidateTrackIds": ["t_2002", "t_2003"], "durationSeconds": 30},
                    "ts": int(time.time() * 1000),
                }
            )
            err_d = _recv_until(demoted_ws, "lounge.error")
            assert err_d["payload"]["code"] == "FORBIDDEN"

            # Host opens battle over WS -> succeeds & broadcasts lounge.soundclash.open
            host_ws.send_json(
                {
                    "event": "lounge.soundclash.open",
                    "loungeId": lounge_id,
                    "payload": {"candidateTrackIds": ["t_2002", "t_2003"], "durationSeconds": 30},
                    "ts": int(time.time() * 1000),
                }
            )
            opened_evt = _recv_until(host_ws, "lounge.soundclash.open")
            battle_id = opened_evt["payload"]["battleId"]

            # REST & WS resolve rejected for listener and demoted co_dj
            assert (
                client.post(
                    f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/resolve",
                    headers=_auth(listener_token),
                    json={},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/resolve",
                    headers=_auth(codj_token),
                    json={},
                ).status_code
                == 403
            )

            listener_ws.send_json(
                {
                    "event": "lounge.soundclash.force_resolve",
                    "loungeId": lounge_id,
                    "payload": {"battleId": battle_id},
                    "ts": int(time.time() * 1000),
                }
            )
            assert _recv_until(listener_ws, "lounge.error")["payload"]["code"] == "FORBIDDEN"

            demoted_ws.send_json(
                {
                    "event": "lounge.soundclash.resolve",
                    "loungeId": lounge_id,
                    "payload": {"battleId": battle_id},
                    "ts": int(time.time() * 1000),
                }
            )
            assert _recv_until(demoted_ws, "lounge.error")["payload"]["code"] == "FORBIDDEN"

            # Promote u_502 (listener) to lounge co_dj -> NOW succeeds resolving via WS!
            promote = client.post(
                f"/api/v1/lounges/{lounge_id}/moderation",
                headers=_auth(host_token),
                json={"action": "set_role", "targetUserId": "u_502", "newRole": "co_dj"},
            )
            assert promote.status_code == 200

            listener_ws.send_json(
                {
                    "event": "lounge.soundclash.force_resolve",
                    "loungeId": lounge_id,
                    "payload": {"battleId": battle_id},
                    "ts": int(time.time() * 1000),
                }
            )
            resolved_evt = _recv_until(host_ws, "lounge.soundclash.resolved")
            assert resolved_evt["payload"]["battleId"] == battle_id


# ==============================================================================
# 3. Multi-Client WS Open, Vote, Tally, Resolve, Queue Splice & Cross-Lounge Isolation
# ==============================================================================


def test_3_multi_client_ws_broadcasts_and_cross_lounge_isolation(
    sc_db_engine: AsyncEngine,
    sc_settings: Settings,
):
    """Verify simultaneous multi-client Soundclash WS broadcasts, slot-1 splice, banter, and zero cross-lounge leakage."""
    app = create_app(settings_override=sc_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")
        admin_token = _login_as(client, "admin@spotify-intern.local")

        lounge_a, code_a = _create_live_lounge(client, host_token, queue_tracks=["t_2002"])
        lounge_b, _code_b = _create_live_lounge(client, admin_token, queue_tracks=["t_2009"])
        assert client.post(f"/api/v1/lounges/join/{code_a}", headers=_auth(listener_token)).status_code == 200

        with (
            client.websocket_connect(f"/ws/lounges/{lounge_a}?token={host_token}") as ws_a_host,
            client.websocket_connect(f"/ws/lounges/{lounge_a}?token={listener_token}") as ws_a_listener,
            client.websocket_connect(f"/ws/lounges/{lounge_b}?token={admin_token}") as ws_b_admin,
        ):
            assert ws_a_host.receive_json()["event"] == "lounge.state.snapshot"
            assert ws_a_listener.receive_json()["event"] == "lounge.state.snapshot"
            assert ws_b_admin.receive_json()["event"] == "lounge.state.snapshot"

            # Open battle in Lounge A
            open_res = client.post(
                f"/api/v1/lounges/{lounge_a}/soundclash/open",
                headers=_auth(host_token),
                json={"candidateTrackIds": ["t_2003", "t_2004", "t_2005"], "durationSeconds": 30},
            )
            assert open_res.status_code == 201
            battle_id = open_res.json()["battleId"]

            open_h = _recv_until(ws_a_host, "lounge.soundclash.open")
            open_l = _recv_until(ws_a_listener, "lounge.soundclash.open")
            assert open_h["payload"] == open_l["payload"]

            # Listener casts WS vote for t_2004
            ws_a_listener.send_json(
                {
                    "event": "lounge.soundclash.vote",
                    "loungeId": lounge_a,
                    "payload": {"battleId": battle_id, "trackId": "t_2004"},
                    "ts": int(time.time() * 1000),
                }
            )
            tally_h = _recv_until(ws_a_host, "lounge.soundclash.tally")
            tally_l = _recv_until(ws_a_listener, "lounge.soundclash.tally")
            assert tally_h["payload"]["votes"] == {"t_2003": 0, "t_2004": 1, "t_2005": 0}
            assert tally_l["payload"]["votes"] == {"t_2003": 0, "t_2004": 1, "t_2005": 0}

            # Host resolves over WS
            ws_a_host.send_json(
                {
                    "event": "lounge.soundclash.resolve",
                    "loungeId": lounge_a,
                    "payload": {"battleId": battle_id},
                    "ts": int(time.time() * 1000),
                }
            )
            for ws in (ws_a_host, ws_a_listener):
                ev_res = _recv_until(ws, "lounge.soundclash.resolved")
                assert ev_res["payload"] == {"battleId": battle_id, "winningTrackId": "t_2004"}
                ev_q = _recv_until(ws, "lounge.queue.update")
                assert ev_q["payload"]["reason"] == "battle"
                assert [item["trackId"] for item in ev_q["payload"]["queue"]] == ["t_2004", "t_2002"]
                ev_ann = _recv_until(ws, "lounge.ai.dj_announcement")
                assert ev_ann["payload"]["relatedTrackId"] == "t_2004"
                assert ev_ann["payload"]["text"]

            # Lounge B received ZERO events from Lounge A (ping -> immediate pong)
            ws_b_admin.send_json(
                {"event": "lounge.sync.ping", "loungeId": lounge_b, "payload": {"clientSentAt": 42}, "ts": 42}
            )
            assert ws_b_admin.receive_json()["event"] == "lounge.sync.pong"


# ==============================================================================
# 4. REST & WebSocket Snapshot Hydration & Reconnect Resync (REQ-028, REQ-078)
# ==============================================================================


def test_4_rest_and_ws_snapshot_hydration_and_reconnect(
    sc_db_engine: AsyncEngine,
    sc_settings: Settings,
):
    """Verify GET lounge detail, invite join, WS mid-session join, and cold-cache reconnect hydrate active Soundclash."""
    app = create_app(settings_override=sc_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")
        codj_token = _login_as(client, "codj@spotify-intern.local")

        lounge_id, invite_code = _create_live_lounge(client, host_token)
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200

        open_res = client.post(
            f"/api/v1/lounges/{lounge_id}/soundclash/open",
            headers=_auth(host_token),
            json={"candidateTrackIds": ["t_2003", "t_2005"], "durationSeconds": 60},
        )
        assert open_res.status_code == 201
        battle_id = open_res.json()["battleId"]
        closes_at_ms = open_res.json()["closesAtMs"]

        assert (
            client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/vote",
                headers=_auth(listener_token),
                json={"trackId": "t_2005"},
            ).status_code
            == 200
        )

        # 1. GET /lounges/{id} returns live Soundclash snapshot
        detail = client.get(f"/api/v1/lounges/{lounge_id}", headers=_auth(host_token))
        assert detail.status_code == 200
        assert detail.json()["soundclash"] == {
            "active": True,
            "battleId": battle_id,
            "candidates": ["t_2003", "t_2005"],
            "votes": {"t_2003": 0, "t_2005": 1},
            "closesAt": closes_at_ms,
        }

        # 2. New participant joining via invite code gets live Soundclash snapshot
        join_codj = client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(codj_token))
        assert join_codj.status_code == 200
        assert join_codj.json()["snapshot"]["soundclash"] == {
            "active": True,
            "battleId": battle_id,
            "candidates": ["t_2003", "t_2005"],
            "votes": {"t_2003": 0, "t_2005": 1},
            "closesAt": closes_at_ms,
        }

        # 3. Mid-session WS connect receives live Soundclash snapshot
        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={codj_token}") as ws1:
            snap1 = ws1.receive_json()
            assert snap1["event"] == "lounge.state.snapshot"
            assert snap1["payload"]["soundclash"] == {
                "active": True,
                "battleId": battle_id,
                "candidates": ["t_2003", "t_2005"],
                "votes": {"t_2003": 0, "t_2005": 1},
                "closesAt": closes_at_ms,
            }

        # 4a. Cold REST detail hydration (with BOTH Soundclash and RoomState caches cleared)
        client.portal.call(soundclash_service.clear_for_testing)
        room_state_manager.clear_cache_for_testing()
        assert client.portal.call(soundclash_service.has_active_timer, lounge_id, battle_id) is False
        assert room_state_manager._rooms.get(lounge_id) is None

        cold_detail = client.get(f"/api/v1/lounges/{lounge_id}", headers=_auth(host_token))
        assert cold_detail.status_code == 200
        assert cold_detail.json()["soundclash"]["active"] is True
        assert cold_detail.json()["soundclash"]["battleId"] == battle_id
        assert cold_detail.json()["soundclash"]["votes"] == {"t_2003": 0, "t_2005": 1}
        assert client.portal.call(soundclash_service.has_active_timer, lounge_id, battle_id) is True
        cold_rest_room = room_state_manager._rooms.get(lounge_id)
        assert cold_rest_room is not None
        assert cold_rest_room.soundclash_stage.status == "active"
        assert cold_rest_room.soundclash_stage.active_battle_id == battle_id
        assert cold_rest_room.soundclash_stage.candidate_track_ids == ["t_2003", "t_2005"]

        # Subsequent queue fetch preserves hydrated RoomState.soundclash_stage
        cold_queue = client.get(f"/api/v1/lounges/{lounge_id}/queue", headers=_auth(host_token))
        assert cold_queue.status_code == 200
        assert room_state_manager._rooms[lounge_id].soundclash_stage.status == "active"
        assert room_state_manager._rooms[lounge_id].soundclash_stage.active_battle_id == battle_id

        # 4b. Evict caches again to simulate cold hydration on WebSocket reconnect
        client.portal.call(soundclash_service.clear_for_testing)
        room_state_manager.clear_cache_for_testing()
        assert client.portal.call(soundclash_service.has_active_timer, lounge_id, battle_id) is False

        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={codj_token}") as ws2:
            snap2 = ws2.receive_json()
            assert snap2["event"] == "lounge.state.snapshot"
            assert snap2["payload"]["soundclash"]["active"] is True
            assert snap2["payload"]["soundclash"]["battleId"] == battle_id
            assert snap2["payload"]["soundclash"]["candidates"] == ["t_2003", "t_2005"]
            assert snap2["payload"]["soundclash"]["votes"] == {"t_2003": 0, "t_2005": 1}
            assert isinstance(snap2["payload"]["soundclash"]["closesAt"], int)
            # Cold hydration MUST restore BOTH RoomState.soundclash_stage AND the expiry timer!
            assert client.portal.call(soundclash_service.has_active_timer, lounge_id, battle_id) is True
            hydrated_room = room_state_manager._rooms.get(lounge_id)
            assert hydrated_room is not None
            assert hydrated_room.soundclash_stage.status == "active"
            assert hydrated_room.soundclash_stage.active_battle_id == battle_id
            assert hydrated_room.soundclash_stage.candidate_track_ids == ["t_2003", "t_2005"]


# ==============================================================================
# 5. Timer Expiry Auto-Resolution & Manual-vs-Timer Exactly-Once Race
# ==============================================================================


@pytest.mark.asyncio
async def test_5_timer_expiry_auto_resolve_and_manual_vs_timer_race(
    sc_db_engine: AsyncEngine,
):
    """Verify automatic timer expiry resolves with system actor (user_id=None) and races produce exactly one broadcast."""
    session_maker = create_session_maker(sc_db_engine)
    async with session_maker() as setup_s:
        users = {u.id: u for u in (await setup_s.execute(select(User))).scalars().all()}
        host = users["u_501"]
        listener = users["u_502"]

        lounge = DJLounge(
            id="lg_timer_001",
            invite_code="SP-TMR001",
            host_user_id=host.id,
            vibe_profile="High-Energy EDM",
            current_track_id="t_2001",
            status="live",
            max_participants=40,
            bpm_tolerance_pct=8.0,
            soundclash_enabled=True,
            ai_verbosity="normal",
            is_locked=False,
            queue_version=1,
            created_at=utc_now() - timedelta(minutes=2),
        )
        setup_s.add(lounge)
        setup_s.add(
            QueueEntry(
                id="qe_timer_init",
                lounge_id="lg_timer_001",
                track_id="t_2002",
                position=1000,
                vote_count=0,
                added_by_user_id=host.id,
            )
        )
        setup_s.add(
            QueueEvent(
                id="qev_join_tmr",
                lounge_id="lg_timer_001",
                user_id=listener.id,
                event_type="presence",
                payload={"action": "joined", "participantId": listener.id, "role": "listener", "participantCount": 2},
                ts=int(time.time() * 1000),
            )
        )
        await setup_s.commit()

        # Part A: Schedule a short 80ms expiry timer and verify auto-resolution + broadcast trio
        opened = await soundclash_service.open_battle(
            setup_s, "lg_timer_001", host, candidate_track_ids=["t_2003", "t_2005"], duration_seconds=30
        )
        await soundclash_service.vote_candidate(setup_s, "lg_timer_001", opened.battle_id, listener, "t_2005")

    emitted_events: List[Dict[str, Any]] = []

    async def _capture_broadcast(lid: str, envelope: Dict[str, Any], **kwargs):
        emitted_events.append(envelope)

    with patch.object(connection_manager, "broadcast", side_effect=_capture_broadcast):
        short_closes_ms = int((time.time() + 0.08) * 1000)
        task = soundclash_service.schedule_battle_timer("lg_timer_001", opened.battle_id, short_closes_ms)
        assert task is not None
        assert soundclash_service.has_active_timer("lg_timer_001", opened.battle_id) is True
        await task

    assert soundclash_service.has_active_timer("lg_timer_001") is False
    event_names = [e["event"] for e in emitted_events]
    assert event_names == [
        "lounge.soundclash.resolved",
        "lounge.queue.update",
        "lounge.ai.dj_announcement",
    ]
    assert emitted_events[0]["payload"] == {"battleId": opened.battle_id, "winningTrackId": "t_2005"}
    assert emitted_events[1]["payload"]["reason"] == "battle"
    assert [q["trackId"] for q in emitted_events[1]["payload"]["queue"]] == ["t_2005", "t_2002"]

    async with session_maker() as verify_s:
        db_battle = (
            await verify_s.execute(select(SoundclashBattle).where(SoundclashBattle.id == opened.battle_id))
        ).scalar_one()
        assert db_battle.status == "resolved"
        assert db_battle.winning_track_id == "t_2005"

        evts = (
            await verify_s.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == "lg_timer_001",
                    QueueEvent.event_type == "battleResolved",
                )
            )
        ).scalars().all()
        assert len(evts) == 1
        assert evts[0].user_id is None  # System actor recorded as user_id=None
        assert evts[0].payload["resolvedBy"] == "system_timer"

        # Part B: Race manual resolve_battle_and_broadcast vs timer expiry worker -> strictly ONE broadcast set
        b2 = await soundclash_service.open_battle(
            verify_s, "lg_timer_001", host, candidate_track_ids=["t_2004", "t_2006"], duration_seconds=30
        )
        await soundclash_service.vote_candidate(verify_s, "lg_timer_001", b2.battle_id, listener, "t_2004")

    race_events: List[Dict[str, Any]] = []

    async def _capture_race(lid: str, envelope: Dict[str, Any], **kwargs):
        race_events.append(envelope)

    async def _manual_resolve():
        async with session_maker() as s:
            return await soundclash_service.resolve_battle_and_broadcast(s, "lg_timer_001", b2.battle_id, host)

    async def _timer_resolve():
        return await soundclash_service._battle_expiry_worker("lg_timer_001", b2.battle_id, 0.0)

    with patch.object(connection_manager, "broadcast", side_effect=_capture_race):
        await asyncio.gather(_manual_resolve(), _timer_resolve())

    # Strictly ONE resolved + ONE queue update + ONE dj_announcement despite concurrent race
    assert [e["event"] for e in race_events].count("lounge.soundclash.resolved") == 1
    assert [e["event"] for e in race_events].count("lounge.queue.update") == 1
    assert [e["event"] for e in race_events].count("lounge.ai.dj_announcement") == 1


# ==============================================================================
# 6. Host Disconnect During Active Battle (System Timer Resolves, User Ops Frozen)
# ==============================================================================


def test_6_host_disconnect_during_active_battle_timer_resolves_while_user_blocked(
    sc_db_engine: AsyncEngine,
    sc_settings: Settings,
):
    """Verify Host disconnect freezes user mutations while system timer still resolves an already-open battle."""
    app = create_app(settings_override=sc_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")

        lounge_id, invite_code = _create_live_lounge(client, host_token, queue_tracks=["t_2002"])
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200

        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as listener_ws:
            assert listener_ws.receive_json()["event"] == "lounge.state.snapshot"

            with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={host_token}") as host_ws:
                assert host_ws.receive_json()["event"] == "lounge.state.snapshot"

                open_res = client.post(
                    f"/api/v1/lounges/{lounge_id}/soundclash/open",
                    headers=_auth(host_token),
                    json={"candidateTrackIds": ["t_2003", "t_2005"], "durationSeconds": 30},
                )
                assert open_res.status_code == 201
                battle_id = open_res.json()["battleId"]
                assert _recv_until(listener_ws, "lounge.soundclash.open")["payload"]["battleId"] == battle_id

                # Listener casts a vote while Host is connected
                assert (
                    client.post(
                        f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/vote",
                        headers=_auth(listener_token),
                        json={"trackId": "t_2005"},
                    ).status_code
                    == 200
                )
                _recv_until(listener_ws, "lounge.soundclash.tally")

            # Host socket closed -> room enters host_disconnected with mutationsFrozen=True
            host_status_evt = _recv_until(listener_ws, "lounge.host.status")
            assert host_status_evt["payload"]["status"] == "host_disconnected"
            assert host_status_evt["payload"]["mutationsFrozen"] is True
            assert room_state_manager.is_mutations_frozen(lounge_id) is True

            # User vote & manual user resolve MUST remain blocked (403 MUTATIONS_FROZEN)
            blocked_vote = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/vote",
                headers=_auth(listener_token),
                json={"trackId": "t_2003"},
            )
            assert blocked_vote.status_code == 403
            assert blocked_vote.json()["error"]["code"] == "MUTATIONS_FROZEN"

            blocked_resolve = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/resolve",
                headers=_auth(host_token),
                json={},
            )
            assert blocked_resolve.status_code == 403
            assert blocked_resolve.json()["error"]["code"] == "MUTATIONS_FROZEN"

            # WebSocket Soundclash vote is also blocked while mutations are frozen
            listener_ws.send_json(
                {
                    "event": "lounge.soundclash.vote",
                    "loungeId": lounge_id,
                    "payload": {"battleId": battle_id, "trackId": "t_2003"},
                    "ts": int(time.time() * 1000),
                }
            )
            assert _recv_until(listener_ws, "lounge.error")["payload"]["code"] == "MUTATIONS_FROZEN"

            # System expiry timer fires on the portal loop while mutations_frozen=True -> resolves cleanly!
            client.portal.call(
                soundclash_service.schedule_battle_timer,
                lounge_id,
                battle_id,
                int((time.time() + 0.05) * 1000),
            )

            ws_resolved = _recv_until(listener_ws, "lounge.soundclash.resolved")
            assert ws_resolved["payload"] == {"battleId": battle_id, "winningTrackId": "t_2005"}
            ws_q = _recv_until(listener_ws, "lounge.queue.update")
            assert ws_q["payload"]["reason"] == "battle"
            assert [q["trackId"] for q in ws_q["payload"]["queue"]] == ["t_2005", "t_2002"]
            ws_ann = _recv_until(listener_ws, "lounge.ai.dj_announcement")
            assert ws_ann["payload"]["relatedTrackId"] == "t_2005"

            # Ordinary user mutations remain frozen until Host reconnects
            assert room_state_manager.is_mutations_frozen(lounge_id) is True


# ==============================================================================
# 7. Lounge-End Timer Cancellation, Startup Recovery & Graceful Shutdown
# ==============================================================================


@pytest.mark.asyncio
async def test_7_lounge_end_cancellation_startup_recovery_and_shutdown(
    sc_db_engine: AsyncEngine,
    sc_settings: Settings,
):
    """Verify end_lounge cancels timers, startup recovers active + expired battles, and shutdown cancels pending tasks."""
    session_maker = create_session_maker(sc_db_engine)
    now_dt = utc_now()

    # Seed two lounges with persisted 'open' battles BEFORE app startup (simulating restart recovery):
    # - lg_rec_expired: closes_at in the past -> must resolve immediately on startup
    # - lg_rec_active: closes_at in the future -> must hydrate into memory and schedule timer
    async with session_maker() as s:
        s.add_all(
            [
                DJLounge(
                    id="lg_rec_expired",
                    invite_code="SP-REC001",
                    host_user_id="u_501",
                    vibe_profile="High-Energy EDM",
                    current_track_id="t_2001",
                    status="live",
                    max_participants=40,
                    bpm_tolerance_pct=8.0,
                    soundclash_enabled=True,
                    ai_verbosity="normal",
                    is_locked=False,
                    queue_version=1,
                    created_at=now_dt - timedelta(minutes=5),
                ),
                DJLounge(
                    id="lg_rec_active",
                    invite_code="SP-REC002",
                    host_user_id="u_501",
                    vibe_profile="High-Energy EDM",
                    current_track_id="t_2001",
                    status="live",
                    max_participants=40,
                    bpm_tolerance_pct=8.0,
                    soundclash_enabled=True,
                    ai_verbosity="normal",
                    is_locked=False,
                    queue_version=1,
                    created_at=now_dt - timedelta(minutes=5),
                ),
                QueueEntry(
                    id="qe_rec_exp_1",
                    lounge_id="lg_rec_expired",
                    track_id="t_2002",
                    position=1000,
                    vote_count=0,
                    added_by_user_id="u_501",
                ),
                SoundclashBattle(
                    id="bt_rec_expired",
                    lounge_id="lg_rec_expired",
                    opened_at=now_dt - timedelta(seconds=60),
                    closes_at=now_dt - timedelta(seconds=10),
                    status="open",
                    winning_track_id=None,
                ),
                SoundclashCandidate(
                    id="sc_00_exp1",
                    battle_id="bt_rec_expired",
                    track_id="t_2003",
                    submitted_by_user_id="u_502",
                    vote_count=3,
                ),
                SoundclashCandidate(
                    id="sc_01_exp2",
                    battle_id="bt_rec_expired",
                    track_id="t_2004",
                    submitted_by_user_id="u_501",
                    vote_count=1,
                ),
                SoundclashBattle(
                    id="bt_rec_active",
                    lounge_id="lg_rec_active",
                    opened_at=now_dt - timedelta(seconds=5),
                    closes_at=now_dt + timedelta(seconds=45),
                    status="open",
                    winning_track_id=None,
                ),
                SoundclashCandidate(
                    id="sc_00_act1",
                    battle_id="bt_rec_active",
                    track_id="t_2005",
                    submitted_by_user_id="u_502",
                    vote_count=2,
                ),
                SoundclashCandidate(
                    id="sc_01_act2",
                    battle_id="bt_rec_active",
                    track_id="t_2006",
                    submitted_by_user_id="u_501",
                    vote_count=0,
                ),
            ]
        )
        await s.commit()

    # Boot app -> lifespan triggers recover_open_battles_on_startup()
    app = create_app(settings_override=sc_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        # 1. Expired battle was resolved immediately on startup and winner spliced to slot 1
        host_token = _login_as(client, "host@spotify-intern.local")
        exp_detail = client.get("/api/v1/lounges/lg_rec_expired", headers=_auth(host_token))
        assert exp_detail.status_code == 200
        assert exp_detail.json()["soundclash"]["active"] is False
        assert [q["trackId"] for q in exp_detail.json()["nextUp"]] == ["t_2003", "t_2002"]

        # 2. Active battle was hydrated into memory with an active countdown timer on the portal loop
        act_detail = client.get("/api/v1/lounges/lg_rec_active", headers=_auth(host_token))
        assert act_detail.status_code == 200
        assert act_detail.json()["soundclash"]["active"] is True
        assert act_detail.json()["soundclash"]["battleId"] == "bt_rec_active"
        assert act_detail.json()["soundclash"]["votes"] == {"t_2005": 2, "t_2006": 0}
        assert client.portal.call(soundclash_service.has_active_timer, "lg_rec_active", "bt_rec_active") is True

        # 3. end_lounge cancels the active timer and closes the battle in DB
        end_res = client.post("/api/v1/lounges/lg_rec_active/end", headers=_auth(host_token))
        assert end_res.status_code == 200
        assert client.portal.call(soundclash_service.has_active_timer, "lg_rec_active") is False

        # 4. Open another battle on a fresh lounge and leave its timer running to verify lifespan shutdown cancels it
        lounge_shut, _ = _create_live_lounge(client, host_token)
        open_shut = client.post(
            f"/api/v1/lounges/{lounge_shut}/soundclash/open",
            headers=_auth(host_token),
            json={"candidateTrackIds": ["t_2007", "t_2008"], "durationSeconds": 120},
        )
        assert open_shut.status_code == 201
        assert client.portal.call(soundclash_service.has_active_timer, lounge_shut) is True

    # Verify DB state after startup recovery + end_lounge + clean shutdown
    async with session_maker() as check_s:
        b_exp = (
            await check_s.execute(select(SoundclashBattle).where(SoundclashBattle.id == "bt_rec_expired"))
        ).scalar_one()
        assert b_exp.status == "resolved"
        assert b_exp.winning_track_id == "t_2003"

        exp_evt = (
            await check_s.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == "lg_rec_expired",
                    QueueEvent.event_type == "battleResolved",
                )
            )
        ).scalar_one()
        assert exp_evt.user_id is None
        assert exp_evt.payload["resolvedBy"] == "system_timer"

        b_act = (
            await check_s.execute(select(SoundclashBattle).where(SoundclashBattle.id == "bt_rec_active"))
        ).scalar_one()
        assert b_act.status == "resolved"
        assert b_act.winning_track_id is None


# ==============================================================================
# 8. Invalid Payloads, Broadcast Failure Isolation & TestClient Loop Isolation
# ==============================================================================


def test_8_invalid_payloads_broadcast_failure_isolation_and_loop_isolation(
    sc_db_engine: AsyncEngine,
    sc_settings: Settings,
):
    """Verify strict payload validation, broadcast failure isolation, and clean TestClient loop isolation."""
    app1 = create_app(settings_override=sc_settings)
    with TestClient(app1, raise_server_exceptions=False) as client1:
        host_token = _login_as(client1, "host@spotify-intern.local")
        listener_token = _login_as(client1, "listener@spotify-intern.local")
        lounge_id, invite_code = _create_live_lounge(client1, host_token, queue_tracks=["t_2002"])
        assert client1.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200

        # 1. Extra/invalid REST fields rejected cleanly (400 via centralized validation handler)
        assert (
            client1.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/submit",
                headers=_auth(listener_token),
                json={"trackId": "t_2003", "extra": True},
            ).status_code
            == 400
        )
        assert (
            client1.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/open",
                headers=_auth(host_token),
                json={"candidateTrackIds": ["t_2003", "t_2004"], "durationSeconds": 1},
            ).status_code
            == 400
        )

        # 2. Malformed & cross-lounge WS Soundclash payloads return lounge.error without dropping socket
        with client1.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as ws:
            assert ws.receive_json()["event"] == "lounge.state.snapshot"

            # Missing loungeId
            ws.send_json({"event": "lounge.soundclash.vote", "payload": {"battleId": "bt_1", "trackId": "t_2003"}})
            assert _recv_until(ws, "lounge.error")["payload"]["code"] == "INVALID_PAYLOAD"

            # Cross-lounge loungeId
            ws.send_json(
                {
                    "event": "lounge.soundclash.vote",
                    "loungeId": "lg_other_room",
                    "payload": {"battleId": "bt_1", "trackId": "t_2003"},
                }
            )
            assert _recv_until(ws, "lounge.error")["payload"]["code"] == "FORBIDDEN"

            # Extra spoofed field in vote payload
            ws.send_json(
                {
                    "event": "lounge.soundclash.vote",
                    "loungeId": lounge_id,
                    "payload": {"battleId": "bt_1", "trackId": "t_2003", "userId": "u_501"},
                }
            )
            assert _recv_until(ws, "lounge.error")["payload"]["code"] == "INVALID_PAYLOAD"

            # Socket remains alive
            ws.send_json({"event": "lounge.sync.ping", "loungeId": lounge_id, "payload": {"clientSentAt": 7}})
            assert _recv_until(ws, "lounge.sync.pong")["payload"]["clientSentAt"] == 7

        # 3. Broadcast failure isolation: transport errors NEVER undo committed open, vote, or resolve
        with patch.object(
            connection_manager,
            "broadcast",
            new=AsyncMock(side_effect=RuntimeError("simulated socket fan-out failure")),
        ):
            open_ok = client1.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/open",
                headers=_auth(host_token),
                json={"candidateTrackIds": ["t_2003", "t_2005"], "durationSeconds": 30},
            )
            assert open_ok.status_code == 201
            battle_id = open_ok.json()["battleId"]

            vote_ok = client1.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/vote",
                headers=_auth(listener_token),
                json={"trackId": "t_2005"},
            )
            assert vote_ok.status_code == 200
            assert vote_ok.json()["votes"] == {"t_2003": 0, "t_2005": 1}

            resolve_ok = client1.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{battle_id}/resolve",
                headers=_auth(host_token),
                json={},
            )
            assert resolve_ok.status_code == 200
            assert resolve_ok.json()["winningTrackId"] == "t_2005"
            assert [q["trackId"] for q in resolve_ok.json()["queue"]] == ["t_2005", "t_2002"]

        # Open a battle with active timer before closing client1 to test cross-loop isolation
        open_loop1 = client1.post(
            f"/api/v1/lounges/{lounge_id}/soundclash/open",
            headers=_auth(host_token),
            json={"candidateTrackIds": ["t_2004", "t_2006"], "durationSeconds": 60},
        )
        assert open_loop1.status_code == 201

    # 4. Second independent TestClient spins up a brand-new AnyIO event loop and cleanly recovers/resolves!
    app2 = create_app(settings_override=sc_settings)
    with TestClient(app2, raise_server_exceptions=False) as client2:
        host_token2 = _login_as(client2, "host@spotify-intern.local")
        detail2 = client2.get(f"/api/v1/lounges/{lounge_id}", headers=_auth(host_token2))
        assert detail2.status_code == 200
        assert detail2.json()["soundclash"]["active"] is True
        recovered_bid = detail2.json()["soundclash"]["battleId"]
        assert client2.portal.call(soundclash_service.has_active_timer, lounge_id, recovered_bid) is True

        res2 = client2.post(
            f"/api/v1/lounges/{lounge_id}/soundclash/{recovered_bid}/resolve",
            headers=_auth(host_token2),
            json={},
        )
        assert res2.status_code == 200
        assert res2.json()["alreadyResolved"] is False
        assert client2.portal.call(soundclash_service.has_active_timer, lounge_id) is False


# ==============================================================================
# 9. Mid-Broadcast Cancellation Protection (Timer Wins Race vs Manual Resolve)
# ==============================================================================


@pytest.mark.asyncio
async def test_9_timer_winning_race_not_cancelled_mid_broadcast_by_manual_resolve(
    sc_db_engine: AsyncEngine,
):
    """Verify manual resolve returning already_resolved=True NEVER cancels a timer worker mid-broadcast."""
    session_maker = create_session_maker(sc_db_engine)
    async with session_maker() as setup_s:
        users = {u.id: u for u in (await setup_s.execute(select(User))).scalars().all()}
        host = users["u_501"]
        listener = users["u_502"]

        setup_s.add(
            DJLounge(
                id="lg_mid_bcast",
                invite_code="SP-MID001",
                host_user_id=host.id,
                vibe_profile="High-Energy EDM",
                current_track_id="t_2001",
                status="live",
                max_participants=40,
                bpm_tolerance_pct=8.0,
                soundclash_enabled=True,
                ai_verbosity="normal",
                is_locked=False,
                queue_version=1,
                created_at=utc_now() - timedelta(minutes=2),
            )
        )
        setup_s.add(
            QueueEntry(
                id="qe_mid_init",
                lounge_id="lg_mid_bcast",
                track_id="t_2002",
                position=1000,
                vote_count=0,
                added_by_user_id=host.id,
            )
        )
        setup_s.add(
            QueueEvent(
                id="qev_join_mid",
                lounge_id="lg_mid_bcast",
                user_id=listener.id,
                event_type="presence",
                payload={"action": "joined", "participantId": listener.id, "role": "listener", "participantCount": 2},
                ts=int(time.time() * 1000),
            )
        )
        await setup_s.commit()

        opened = await soundclash_service.open_battle(
            setup_s, "lg_mid_bcast", host, candidate_track_ids=["t_2003", "t_2005"], duration_seconds=30
        )
        await soundclash_service.vote_candidate(setup_s, "lg_mid_bcast", opened.battle_id, listener, "t_2005")
        battle_id = opened.battle_id

    first_broadcast_entered = asyncio.Event()
    release_broadcast = asyncio.Event()
    delivered_events: List[str] = []

    async def _slow_broadcast(lid: str, envelope: Dict[str, Any], **kwargs):
        ev_name = envelope["event"]
        if ev_name == "lounge.soundclash.resolved":
            first_broadcast_entered.set()
            await release_broadcast.wait()
        delivered_events.append(ev_name)

    with patch.object(connection_manager, "broadcast", side_effect=_slow_broadcast):
        # Register a real expiry task via schedule_battle_timer firing immediately
        timer_task = soundclash_service.schedule_battle_timer(
            "lg_mid_bcast",
            battle_id,
            int(time.time() * 1000),
        )
        assert timer_task is not None

        # Wait until timer worker has committed DB resolution and is mid-broadcast
        await first_broadcast_entered.wait()

        # Concurrent manual resolve runs while timer is mid-broadcast -> must NOT cancel timer_task!
        async with session_maker() as manual_s:
            manual_res = await soundclash_service.resolve_battle_and_broadcast(
                manual_s, "lg_mid_bcast", battle_id, host
            )
        assert manual_res.already_resolved is True
        assert not timer_task.cancelled()

        release_broadcast.set()
        await timer_task

    # All 3 resolution broadcasts delivered strictly once (zero dropped or duplicated broadcasts)
    assert delivered_events == [
        "lounge.soundclash.resolved",
        "lounge.queue.update",
        "lounge.ai.dj_announcement",
    ]


# ==============================================================================
# 10. Stale Timer Scheduling Cannot Orphan or Cancel a Newer Battle's Timer
# ==============================================================================


@pytest.mark.asyncio
async def test_10_stale_timer_cannot_orphan_or_cancel_newer_battle_timer(
    sc_db_engine: AsyncEngine,
):
    """Verify schedule_battle_timer refuses stale/ended battles and never cancels a newer battle's timer."""
    session_maker = create_session_maker(sc_db_engine)
    async with session_maker() as s:
        users = {u.id: u for u in (await s.execute(select(User))).scalars().all()}
        host = users["u_501"]

        s.add(
            DJLounge(
                id="lg_stale_tmr",
                invite_code="SP-STL001",
                host_user_id=host.id,
                vibe_profile="High-Energy EDM",
                current_track_id="t_2001",
                status="live",
                max_participants=40,
                bpm_tolerance_pct=8.0,
                soundclash_enabled=True,
                ai_verbosity="normal",
                is_locked=False,
                queue_version=1,
                created_at=utc_now() - timedelta(minutes=2),
            )
        )
        await s.commit()

        # Open battle 1 (registers timer atomically inside open_battle) and resolve it
        b1 = await soundclash_service.open_battle_and_broadcast(
            s, "lg_stale_tmr", host, candidate_track_ids=["t_2002", "t_2003"], duration_seconds=60
        )
        assert soundclash_service.has_active_timer("lg_stale_tmr", b1.battle_id) is True

        await soundclash_service.resolve_battle_and_broadcast(s, "lg_stale_tmr", b1.battle_id, host)
        assert soundclash_service.has_active_timer("lg_stale_tmr") is False

        # Open battle 2 -> registers timer T2
        b2 = await soundclash_service.open_battle_and_broadcast(
            s, "lg_stale_tmr", host, candidate_track_ids=["t_2004", "t_2005"], duration_seconds=60
        )
        assert soundclash_service.has_active_timer("lg_stale_tmr", b2.battle_id) is True

        # Delayed/stale attempt to schedule battle 1's timer MUST be ignored and MUST NOT cancel b2's timer
        stale_task = soundclash_service.schedule_battle_timer(
            "lg_stale_tmr", b1.battle_id, int((time.time() + 10) * 1000)
        )
        assert stale_task is None
        assert soundclash_service.has_active_timer("lg_stale_tmr", b2.battle_id) is True

        # End lounge -> cancels b2's timer; stale schedule call afterwards cannot orphan a new task
        from app.services.lounge_service import end_lounge

        await end_lounge(s, "lg_stale_tmr", host)
        assert soundclash_service.has_active_timer("lg_stale_tmr") is False

        after_end_task = soundclash_service.schedule_battle_timer(
            "lg_stale_tmr", b2.battle_id, int((time.time() + 10) * 1000)
        )
        assert after_end_task is None
        assert soundclash_service.has_active_timer("lg_stale_tmr") is False

        await soundclash_service.shutdown_timers()


# ==============================================================================
# 11. Startup Recovery: Ended Lounge Audit, Frozen Lounge & Per-Battle Fault Isolation
# ==============================================================================


@pytest.mark.asyncio
async def test_11_startup_recovery_ended_lounge_frozen_lounge_and_per_battle_fault_isolation(
    sc_db_engine: AsyncEngine,
):
    """Verify startup recovery logs ended-lounge closures, resolves frozen-lounge expired battles, and isolates errors."""
    session_maker = create_session_maker(sc_db_engine)
    now_dt = utc_now()

    async with session_maker() as s:
        s.add_all(
            [
                # 1. Ended lounge with an expired open battle -> close with battleResolved(reason='lounge_ended'), NO splice
                DJLounge(
                    id="lg_rec_ended",
                    invite_code="SP-REND01",
                    host_user_id="u_501",
                    vibe_profile="High-Energy EDM",
                    current_track_id="t_2001",
                    status="ended",
                    ended_at=now_dt - timedelta(seconds=30),
                    max_participants=40,
                    bpm_tolerance_pct=8.0,
                    soundclash_enabled=True,
                    ai_verbosity="normal",
                    is_locked=False,
                    queue_version=1,
                    created_at=now_dt - timedelta(minutes=5),
                ),
                # 2. Frozen live lounge with an expired open battle -> still resolves via system timer path
                DJLounge(
                    id="lg_rec_frozen",
                    invite_code="SP-RFRZ01",
                    host_user_id="u_501",
                    vibe_profile="High-Energy EDM",
                    current_track_id="t_2001",
                    status="live",
                    max_participants=40,
                    bpm_tolerance_pct=8.0,
                    soundclash_enabled=True,
                    ai_verbosity="normal",
                    is_locked=False,
                    queue_version=1,
                    created_at=now_dt - timedelta(minutes=5),
                ),
                # 3. Healthy active lounge whose recovery must still succeed even if another battle errors
                DJLounge(
                    id="lg_rec_good",
                    invite_code="SP-RGOD01",
                    host_user_id="u_501",
                    vibe_profile="High-Energy EDM",
                    current_track_id="t_2001",
                    status="live",
                    max_participants=40,
                    bpm_tolerance_pct=8.0,
                    soundclash_enabled=True,
                    ai_verbosity="normal",
                    is_locked=False,
                    queue_version=1,
                    created_at=now_dt - timedelta(minutes=5),
                ),
                SoundclashBattle(
                    id="bt_rec_ended",
                    lounge_id="lg_rec_ended",
                    opened_at=now_dt - timedelta(seconds=90),
                    closes_at=now_dt - timedelta(seconds=60),
                    status="open",
                    winning_track_id=None,
                ),
                SoundclashCandidate(
                    id="sc_00_end1",
                    battle_id="bt_rec_ended",
                    track_id="t_2002",
                    submitted_by_user_id="u_502",
                    vote_count=4,
                ),
                SoundclashCandidate(
                    id="sc_01_end2",
                    battle_id="bt_rec_ended",
                    track_id="t_2003",
                    submitted_by_user_id="u_501",
                    vote_count=1,
                ),
                SoundclashBattle(
                    id="bt_rec_frozen",
                    lounge_id="lg_rec_frozen",
                    opened_at=now_dt - timedelta(seconds=60),
                    closes_at=now_dt - timedelta(seconds=5),
                    status="open",
                    winning_track_id=None,
                ),
                SoundclashCandidate(
                    id="sc_00_frz1",
                    battle_id="bt_rec_frozen",
                    track_id="t_2004",
                    submitted_by_user_id="u_502",
                    vote_count=1,
                ),
                SoundclashCandidate(
                    id="sc_01_frz2",
                    battle_id="bt_rec_frozen",
                    track_id="t_2005",
                    submitted_by_user_id="u_501",
                    vote_count=3,
                ),
                SoundclashBattle(
                    id="bt_rec_good",
                    lounge_id="lg_rec_good",
                    opened_at=now_dt - timedelta(seconds=5),
                    closes_at=now_dt + timedelta(seconds=60),
                    status="open",
                    winning_track_id=None,
                ),
                SoundclashCandidate(
                    id="sc_00_god1",
                    battle_id="bt_rec_good",
                    track_id="t_2006",
                    submitted_by_user_id="u_502",
                    vote_count=0,
                ),
                SoundclashCandidate(
                    id="sc_01_god2",
                    battle_id="bt_rec_good",
                    track_id="t_2007",
                    submitted_by_user_id="u_501",
                    vote_count=0,
                ),
            ]
        )
        await s.commit()

    # Cold caches before startup recovery; freeze lg_rec_frozen to simulate Host disconnected
    room_state_manager.clear_cache_for_testing()
    room_state_manager.set_mutations_frozen("lg_rec_frozen", True)
    assert room_state_manager._rooms.get("lg_rec_good") is None

    stats = await soundclash_service.recover_open_battles_on_startup()
    assert stats == {"scheduled": 1, "resolved_expired": 1, "closed_ended": 1, "errors": 0}
    assert soundclash_service.has_active_timer("lg_rec_good", "bt_rec_good") is True
    recovered_good_room = room_state_manager._rooms.get("lg_rec_good")
    assert recovered_good_room is not None
    assert recovered_good_room.soundclash_stage.status == "active"
    assert recovered_good_room.soundclash_stage.active_battle_id == "bt_rec_good"
    assert recovered_good_room.soundclash_stage.candidate_track_ids == ["t_2006", "t_2007"]

    async with session_maker() as verify_s:
        # 1. Ended lounge battle closed with battleResolved(reason='lounge_ended') and ZERO queue splice
        b_end = (
            await verify_s.execute(select(SoundclashBattle).where(SoundclashBattle.id == "bt_rec_ended"))
        ).scalar_one()
        assert b_end.status == "resolved"
        assert b_end.winning_track_id is None

        end_evts = (
            await verify_s.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == "lg_rec_ended",
                    QueueEvent.event_type == "battleResolved",
                )
            )
        ).scalars().all()
        assert len(end_evts) == 1
        assert end_evts[0].user_id is None
        assert end_evts[0].payload["reason"] == "lounge_ended"
        assert end_evts[0].payload["spliced"] is False

        ended_queue = (
            await verify_s.execute(select(QueueEntry).where(QueueEntry.lounge_id == "lg_rec_ended"))
        ).scalars().all()
        assert ended_queue == []

        # 2. Frozen lounge expired battle resolved cleanly via system timer path and winner spliced
        b_frz = (
            await verify_s.execute(select(SoundclashBattle).where(SoundclashBattle.id == "bt_rec_frozen"))
        ).scalar_one()
        assert b_frz.status == "resolved"
        assert b_frz.winning_track_id == "t_2005"

        frz_queue = (
            await verify_s.execute(select(QueueEntry).where(QueueEntry.lounge_id == "lg_rec_frozen"))
        ).scalars().all()
        assert [q.track_id for q in frz_queue] == ["t_2005"]

    # 3. Per-battle fault isolation: an error on one battle must NOT abort recovery of remaining battles
    await soundclash_service.shutdown_timers()
    soundclash_service.clear_for_testing()

    async with session_maker() as s2:
        s2.add_all(
            [
                SoundclashBattle(
                    id="bt_rec_fail_target",
                    lounge_id="lg_rec_frozen",
                    opened_at=now_dt - timedelta(seconds=60),
                    closes_at=now_dt - timedelta(seconds=1),
                    status="open",
                    winning_track_id=None,
                ),
                SoundclashCandidate(
                    id="sc_00_flt1",
                    battle_id="bt_rec_fail_target",
                    track_id="t_2008",
                    submitted_by_user_id="u_502",
                    vote_count=1,
                ),
                SoundclashCandidate(
                    id="sc_01_flt2",
                    battle_id="bt_rec_fail_target",
                    track_id="t_2009",
                    submitted_by_user_id="u_501",
                    vote_count=0,
                ),
            ]
        )
        await s2.commit()

    orig_timeout_resolve = soundclash_service.resolve_battle_on_timeout

    async def _fail_only_first(db, lounge_id: str, battle_id: str):
        if battle_id == "bt_rec_fail_target":
            raise RuntimeError("simulated single-battle recovery failure")
        return await orig_timeout_resolve(db, lounge_id, battle_id)

    with patch.object(soundclash_service, "resolve_battle_on_timeout", side_effect=_fail_only_first):
        stats_fault = await soundclash_service.recover_open_battles_on_startup()

    # bt_rec_fail_target failed, yet bt_rec_good was STILL recovered & scheduled!
    assert stats_fault["errors"] == 1
    assert stats_fault["scheduled"] == 1
    assert soundclash_service.has_active_timer("lg_rec_good", "bt_rec_good") is True

    await soundclash_service.shutdown_timers()


# ==============================================================================
# 12. Repeat Invite Join Releases DB Row Lock Before Soundclash Hydration
# ==============================================================================


@pytest.mark.asyncio
async def test_12_repeat_invite_join_releases_row_lock_before_soundclash_hydration(
    sc_db_engine: AsyncEngine,
):
    """Verify join_lounge_by_invite_code (already_member=True) releases FOR UPDATE before acquiring Soundclash/RoomState locks."""
    from app.services.lounge_service import join_lounge_by_invite_code

    session_maker = create_session_maker(sc_db_engine)
    async with session_maker() as setup_s:
        users = {u.id: u for u in (await setup_s.execute(select(User))).scalars().all()}
        host = users["u_501"]
        listener = users["u_502"]

        setup_s.add(
            DJLounge(
                id="lg_join_lock",
                invite_code="SP-JLK001",
                host_user_id=host.id,
                vibe_profile="High-Energy EDM",
                current_track_id="t_2001",
                status="live",
                max_participants=40,
                bpm_tolerance_pct=8.0,
                soundclash_enabled=True,
                ai_verbosity="normal",
                is_locked=False,
                queue_version=1,
                created_at=utc_now() - timedelta(minutes=2),
            )
        )
        setup_s.add(
            QueueEvent(
                id="qev_join_lck",
                lounge_id="lg_join_lock",
                user_id=listener.id,
                event_type="presence",
                payload={"action": "joined", "participantId": listener.id, "role": "listener", "participantCount": 2},
                ts=int(time.time() * 1000),
            )
        )
        await setup_s.commit()

        opened = await soundclash_service.open_battle(
            setup_s, "lg_join_lock", host, candidate_track_ids=["t_2002", "t_2003"], duration_seconds=60
        )
        battle_id = opened.battle_id

    # Evict caches so repeat invite join must perform cold hydration of BOTH Soundclash and RoomState
    soundclash_service.clear_for_testing()
    room_state_manager.clear_cache_for_testing()

    observed_in_tx: List[bool] = []
    orig_hydrate = soundclash_service.get_or_hydrate_soundclash_snapshot

    async def _spy_hydrate(db, lounge_id: str):
        # Must NOT hold an uncommitted FOR UPDATE transaction when entering Soundclash/RoomState lock acquisition!
        observed_in_tx.append(bool(db.in_transaction()))
        return await orig_hydrate(db=db, lounge_id=lounge_id)

    with patch.object(soundclash_service, "get_or_hydrate_soundclash_snapshot", side_effect=_spy_hydrate):
        async with session_maker() as join_s:
            join_resp = await join_lounge_by_invite_code(join_s, "SP-JLK001", listener)

    assert observed_in_tx == [False]
    assert join_resp.snapshot.soundclash["active"] is True
    assert join_resp.snapshot.soundclash["battleId"] == battle_id
    # Cold invite join ALSO hydrated RoomState.soundclash_stage and restored the expiry timer
    assert soundclash_service.has_active_timer("lg_join_lock", battle_id) is True
    hydrated_room = room_state_manager._rooms.get("lg_join_lock")
    assert hydrated_room is not None
    assert hydrated_room.soundclash_stage.status == "active"
    assert hydrated_room.soundclash_stage.active_battle_id == battle_id
    assert hydrated_room.soundclash_stage.candidate_track_ids == ["t_2002", "t_2003"]

    # Concurrent repeat invite join + active Soundclash vote complete cleanly with zero lock inversion
    async def _repeat_join():
        async with session_maker() as s:
            return await join_lounge_by_invite_code(s, "SP-JLK001", listener)

    async def _cast_vote():
        async with session_maker() as s:
            return await soundclash_service.vote_candidate(s, "lg_join_lock", battle_id, listener, "t_2003")

    join_res2, vote_res = await asyncio.gather(_repeat_join(), _cast_vote())
    assert join_res2.loungeId == "lg_join_lock"
    assert vote_res.votes == {"t_2002": 0, "t_2003": 1}

    await soundclash_service.shutdown_timers()


# ==============================================================================
# 13. Expiry Worker Unregisters Before DB Session Close (Survives New Battle Open)
# ==============================================================================


@pytest.mark.asyncio
async def test_13_expiry_worker_unregisters_before_db_close_survives_new_battle_open(
    sc_db_engine: AsyncEngine,
):
    """Verify winning timer unregisters right after commit so a new battle opened during db.close() cannot cancel it."""
    import app.services.soundclash_service as sc_mod

    session_maker = create_session_maker(sc_db_engine)
    async with session_maker() as setup_s:
        users = {u.id: u for u in (await setup_s.execute(select(User))).scalars().all()}
        host = users["u_501"]
        listener = users["u_502"]

        setup_s.add(
            DJLounge(
                id="lg_db_close_race",
                invite_code="SP-DBC001",
                host_user_id=host.id,
                vibe_profile="High-Energy EDM",
                current_track_id="t_2001",
                status="live",
                max_participants=40,
                bpm_tolerance_pct=8.0,
                soundclash_enabled=True,
                ai_verbosity="normal",
                is_locked=False,
                queue_version=1,
                created_at=utc_now() - timedelta(minutes=2),
            )
        )
        setup_s.add(
            QueueEntry(
                id="qe_dbc_init",
                lounge_id="lg_db_close_race",
                track_id="t_2002",
                position=1000,
                vote_count=0,
                added_by_user_id=host.id,
            )
        )
        setup_s.add(
            QueueEvent(
                id="qev_join_dbc",
                lounge_id="lg_db_close_race",
                user_id=listener.id,
                event_type="presence",
                payload={"action": "joined", "participantId": listener.id, "role": "listener", "participantCount": 2},
                ts=int(time.time() * 1000),
            )
        )
        await setup_s.commit()

        b1 = await soundclash_service.open_battle(
            setup_s, "lg_db_close_race", host, candidate_track_ids=["t_2003", "t_2005"], duration_seconds=30
        )
        await soundclash_service.vote_candidate(setup_s, "lg_db_close_race", b1.battle_id, listener, "t_2005")

    db_close_entered = asyncio.Event()
    release_db_close = asyncio.Event()
    delivered: List[Dict[str, Any]] = []

    class _PausedCloseSessionCtx:
        def __init__(self) -> None:
            self._inner = session_maker()

        async def __aenter__(self):
            return await self._inner.__aenter__()

        async def __aexit__(self, exc_type, exc, tb):
            # Pause right after resolve_battle_on_timeout returns and BEFORE session close finishes
            db_close_entered.set()
            await release_db_close.wait()
            return await self._inner.__aexit__(exc_type, exc, tb)

    async def _capture_broadcast(lid: str, envelope: Dict[str, Any], **kwargs):
        delivered.append(envelope)

    with (
        patch.object(sc_mod, "get_session_maker", return_value=lambda: _PausedCloseSessionCtx()),
        patch.object(connection_manager, "broadcast", side_effect=_capture_broadcast),
    ):
        timer_task_b1 = soundclash_service.schedule_battle_timer(
            "lg_db_close_race", b1.battle_id, int(time.time() * 1000)
        )
        assert timer_task_b1 is not None

        # Wait until b1 committed resolution and entered db.close()
        await db_close_entered.wait()

        # Timer for b1 MUST already be unregistered BEFORE db.close() completes!
        assert soundclash_service.has_active_timer("lg_db_close_race", b1.battle_id) is False

        # Open brand-new battle b2 while b1's worker is still paused inside db.close()!
        async with session_maker() as open_s:
            b2 = await soundclash_service.open_battle_and_broadcast(
                open_s, "lg_db_close_race", host, candidate_track_ids=["t_2004", "t_2006"], duration_seconds=60
            )
        assert soundclash_service.has_active_timer("lg_db_close_race", b2.battle_id) is True
        assert not timer_task_b1.cancelled()

        # Release db.close() -> b1's worker must complete all 3 resolution broadcasts untouched!
        release_db_close.set()
        await timer_task_b1

    # Verify b1's 3 resolution broadcasts AND b2's open broadcast all arrived, and b2's timer is still intact!
    b1_resolved = [
        e for e in delivered if e["event"] == "lounge.soundclash.resolved" and e["payload"]["battleId"] == b1.battle_id
    ]
    b1_queue = [e for e in delivered if e["event"] == "lounge.queue.update" and e["payload"]["reason"] == "battle"]
    b1_ann = [
        e
        for e in delivered
        if e["event"] == "lounge.ai.dj_announcement" and e["payload"]["relatedTrackId"] == "t_2005"
    ]
    assert len(b1_resolved) == 1
    assert len(b1_queue) == 1
    assert len(b1_ann) == 1
    # b1's finally block must NOT have unregistered b2's newer timer!
    assert soundclash_service.has_active_timer("lg_db_close_race", b2.battle_id) is True

    await soundclash_service.shutdown_timers()
