"""Module 14 Phase 1 Tests: User Dashboard & Event-Log Reconciled Session Analytics (REQ-015, REQ-043, REQ-045, REQ-048).

Covers:
1. Full multi-user DJ Lounge session simulation (create, start, joins, WS chat burst, grounded + ungrounded AI Q&A,
   completed + lounge-end-cancelled Soundclash battles, moderation removal, end lounge) with independent SQL audit
   verifying 100% reconciliation across all 5 authoritative metrics.
2. Deliberate tampering / mismatch tests for ALL 5 reconciliation checks (duration drift & missing ended_at,
   peak participants drift, Soundclash battle count/ID mismatch, grounded AI Q&A mismatch, sentiment timeline
   tampering & missing chat), proving discrepancies are NEVER masked (`verified == False`).
3. Live lounge analytics with batch_persistence flush, empty scheduled lounge, 60-second sentiment window expiry
   replay accuracy, and deterministic floor-seconds duration rounding.
4. Personal User Dashboard (`GET /api/v1/users/me/dashboard`): hosted/attended/active quick-rejoin lounges,
   removed-user exclusion from activeLounges, weighted acoustic taste profile from positive interactions,
   skip-only & zero-interaction clean empty defaults (zero NaN/fabrication), and embedded Module 13 recommendations.
5. Auth (401), 4-role access (200), 404 missing lounge, and query validation (400).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select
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
from app.models.chat import ChatMessage
from app.models.lounge import DJLounge
from app.models.queue import QueueEvent
from app.models.soundclash import SoundclashBattle
from app.seeds.seed_data import seed_database
from app.services.room_state_manager import room_state_manager
from app.services.sentiment_engine import DEFAULT_SENTIMENT_WINDOW_SECONDS, SentimentEngine, sentiment_engine
from app.services.soundclash_service import soundclash_service
from app.websocket.batch_persistence import batch_persistence
from app.websocket.connection_manager import connection_manager

TEST_ACCESS_SECRET = "module14_p1_test_access_secret_key_at_least_32_bytes_001"
TEST_REFRESH_SECRET = "module14_p1_test_refresh_secret_key_at_least_32_bytes_002"
TEST_SEED_PASSWORD = "TestFixtureSeedPass!2026"


# ==============================================================================
# Fixtures & Helpers
# ==============================================================================


@pytest.fixture
async def m14_db_engine() -> AsyncEngine:
    """Create an isolated in-memory SQLite DB seeded with Module 4 users & 10 tracks."""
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
def clean_managers():
    room_state_manager.clear_cache_for_testing()
    connection_manager.clear_for_testing()
    sentiment_engine.clear_for_testing()
    soundclash_service.clear_for_testing()
    batch_persistence.reset_for_testing()
    yield
    soundclash_service.clear_for_testing()
    room_state_manager.clear_cache_for_testing()
    connection_manager.clear_for_testing()
    sentiment_engine.clear_for_testing()
    batch_persistence.reset_for_testing()


@pytest.fixture
def m14_settings() -> Settings:
    return Settings(
        APP_ENV="testing",
        DATABASE_URL="sqlite+aiosqlite:///:memory:",
        JWT_ACCESS_SECRET=TEST_ACCESS_SECRET,
        JWT_REFRESH_SECRET=TEST_REFRESH_SECRET,
    )


def _login_as(client: TestClient, email: str, password: str = TEST_SEED_PASSWORD) -> str:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
    return resp.json()["accessToken"]


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_and_start_lounge(
    client: TestClient,
    host_token: str,
    *,
    seed_track_id: str = "t_2001",
    vibe_profile: str = "High-Energy EDM",
) -> Tuple[str, str]:
    created = client.post(
        "/api/v1/lounges",
        headers=_auth(host_token),
        json={
            "seedTrackId": seed_track_id,
            "vibeProfile": vibe_profile,
            "maxParticipants": 20,
            "bpmTolerancePct": 8,
            "soundclashEnabled": True,
            "aiVerbosity": "normal",
        },
    )
    assert created.status_code == 201, created.text
    lounge_id = created.json()["loungeId"]
    invite_code = created.json()["inviteCode"]
    started = client.post(f"/api/v1/lounges/{lounge_id}/start", headers=_auth(host_token))
    assert started.status_code == 200, started.text
    return lounge_id, invite_code


# ==============================================================================
# 1. Full Multi-User Session Simulation & 100% Independent Raw-Table Reconciliation
# ==============================================================================


def test_1_full_multi_user_session_simulation_and_100pct_raw_table_reconciliation(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
):
    """Simulate a full multi-user session and verify 100% exact equality against raw DB tables (REQ-045, REQ-048)."""
    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")
        codj_token = _login_as(client, "codj@spotify-intern.local")

        # 1. Host creates & starts lounge (peak=1)
        lounge_id, invite_code = _create_and_start_lounge(client, host_token)

        # 2. Listener (u_502) and Co-DJ (u_503) join (peak reaches 3)
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(codj_token)).status_code == 200

        # 3. Host stays connected while listener joins WS, chats, asks AI Q&A, runs Soundclash, and moderates
        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={host_token}") as ws_host:
            _ = ws_host.receive_json()  # host snapshot

            with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as ws_listener:
                _ = ws_host.receive_json()  # listener presence joined
                _ = ws_listener.receive_json()  # listener snapshot

                for body in (
                    "This drop is pure fire 🔥🔥",
                    "Loving this smooth transition!",
                    "Getting a bit too slow and boring 😴",
                ):
                    ws_listener.send_json(
                        {
                            "event": "lounge.chat.message",
                            "loungeId": lounge_id,
                            "payload": {"body": body},
                            "ts": int(utc_now().timestamp() * 1000),
                        }
                    )
                    chat_evt = ws_listener.receive_json()
                    assert chat_evt["event"] == "lounge.chat.message", chat_evt
                    sent_evt = ws_listener.receive_json()
                    assert sent_evt["event"] == "lounge.sentiment.score", sent_evt
                    # Drain host socket frames cleanly
                    _ = ws_host.receive_json()
                    _ = ws_host.receive_json()

            # 4. AI DJ Q&A: 1 grounded public question + 1 private ungrounded refusal
            grounded_qa = client.post(
                f"/api/v1/lounges/{lounge_id}/ai/qa",
                headers=_auth(listener_token),
                json={"question": "Where is the vocal sample from in this track?", "trackId": "t_2001"},
            )
            assert grounded_qa.status_code == 200
            assert grounded_qa.json()["grounded"] is True

            ungrounded_qa = client.post(
                f"/api/v1/lounges/{lounge_id}/ai/qa",
                headers=_auth(listener_token),
                json={"question": "What is the capital of Mars?", "trackId": "t_2001"},
            )
            assert ungrounded_qa.status_code == 200
            assert ungrounded_qa.json()["grounded"] is False

            # 5. Soundclash Battle #1: open, vote, resolve cleanly (completed battle)
            b1_open = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/open",
                headers=_auth(host_token),
                json={"candidateTrackIds": ["t_2003", "t_2005"], "durationSeconds": 45},
            )
            assert b1_open.status_code == 201, b1_open.text
            b1_id = b1_open.json()["battleId"]
            assert (
                client.post(
                    f"/api/v1/lounges/{lounge_id}/soundclash/{b1_id}/vote",
                    headers=_auth(listener_token),
                    json={"trackId": "t_2003"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/lounges/{lounge_id}/soundclash/{b1_id}/resolve",
                    headers=_auth(host_token),
                    json={},
                ).status_code
                == 200
            )

            # 6. Soundclash Battle #2: leave open so end_lounge auto-closes it (cancelled on lounge end)
            b2_open = client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/open",
                headers=_auth(host_token),
                json={"candidateTrackIds": ["t_2004", "t_2006"], "durationSeconds": 60},
            )
            assert b2_open.status_code == 201, b2_open.text

            # 7. Moderation: Host removes u_502 (active drops 3 -> 2, peak remains 3)
            mod_resp = client.post(
                f"/api/v1/lounges/{lounge_id}/moderation",
                headers=_auth(host_token),
                json={"action": "remove", "targetUserId": "u_502"},
            )
            assert mod_resp.status_code == 200

            # 8. Host ends lounge
            end_resp = client.post(f"/api/v1/lounges/{lounge_id}/end", headers=_auth(host_token))
            assert end_resp.status_code == 200

        # 9. Fetch Session Analytics
        analytics_resp = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token))
        assert analytics_resp.status_code == 200, analytics_resp.text
        data = analytics_resp.json()

    # 10. Independent direct SQL audit over raw tables (REQ-048)
    async def _raw_audit() -> Dict[str, object]:
        session_maker = create_session_maker(m14_db_engine)
        async with session_maker() as s:
            lounge = (await s.execute(select(DJLounge).where(DJLounge.id == lounge_id))).scalar_one()
            q_events = (
                await s.execute(
                    select(QueueEvent)
                    .where(QueueEvent.lounge_id == lounge_id)
                    .order_by(QueueEvent.ts.asc(), QueueEvent.created_at.asc(), QueueEvent.id.asc())
                )
            ).scalars().all()
            chats = (
                await s.execute(
                    select(ChatMessage)
                    .where(ChatMessage.lounge_id == lounge_id)
                    .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
                )
            ).scalars().all()
            battles = (
                await s.execute(
                    select(SoundclashBattle).where(
                        SoundclashBattle.lounge_id == lounge_id,
                        SoundclashBattle.status == "resolved",
                    )
                )
            ).scalars().all()

            created_dt = lounge.created_at.replace(tzinfo=timezone.utc) if lounge.created_at.tzinfo is None else lounge.created_at
            ended_dt = lounge.ended_at.replace(tzinfo=timezone.utc) if lounge.ended_at.tzinfo is None else lounge.ended_at
            raw_duration = max(0, int((ended_dt - created_dt).total_seconds()))

            # Replay presence independently
            active = set()
            raw_peak = 0
            for e in q_events:
                if e.event_type != "presence":
                    continue
                act = str((e.payload or {}).get("action", "")).lower()
                mod = str((e.payload or {}).get("moderationAction", "")).lower()
                pid = str((e.payload or {}).get("participantId") or (e.payload or {}).get("targetUserId") or e.user_id or "")
                if act == "joined" and pid:
                    active.add(pid)
                elif (act == "left" or mod == "remove") and pid:
                    active.discard(pid)
                raw_peak = max(raw_peak, len(active))

            # Replay sentiment independently over raw chat_messages (msg_type='chat')
            eng = SentimentEngine(window_seconds=DEFAULT_SENTIMENT_WINDOW_SECONDS)
            raw_timeline = []
            for m in chats:
                if m.msg_type != "chat":
                    continue
                dt = m.created_at.replace(tzinfo=timezone.utc) if m.created_at.tzinfo is None else m.created_at
                _, snap = eng.ingest_chat_message(lounge_id, m.body, message_id=m.id, now=dt.timestamp())
                raw_timeline.append((snap.rolling_score, snap.sample_size))

            return {
                "duration": raw_duration,
                "peak": raw_peak,
                "lounge_peak_col": lounge.peak_participants,
                "battles_resolved": len(battles),
                "battles_completed": sum(1 for b in battles if b.winning_track_id is not None),
                "battles_cancelled": sum(1 for b in battles if b.winning_track_id is None),
                "battle_events": sum(1 for e in q_events if e.event_type == "battleResolved"),
                "ai_qa_events": sum(1 for e in q_events if e.event_type == "ai_qa"),
                "ai_answer_msgs": sum(1 for m in chats if m.msg_type == "ai_answer"),
                "raw_timeline": raw_timeline,
            }

    audit = asyncio.run(_raw_audit())

    assert data["loungeId"] == lounge_id
    assert data["status"] == "ended"
    assert data["durationSeconds"] == audit["duration"]
    assert data["peakConcurrentParticipants"] == audit["peak"] == audit["lounge_peak_col"] == 3
    assert data["soundclashBattlesHeld"] == audit["battles_resolved"] == audit["battle_events"] == 2
    assert data["completedSoundclashBattles"] == audit["battles_completed"] == 1
    assert data["cancelledSoundclashBattles"] == audit["battles_cancelled"] == 1
    assert data["aiQuestionsAsked"] == audit["ai_qa_events"] == 2
    assert data["groundedAiAnswers"] == audit["ai_answer_msgs"] == 1
    assert data["ungroundedAiRefusals"] == 1
    assert len(data["sentimentTimeline"]) == len(audit["raw_timeline"]) == 3
    for pt, (expected_score, expected_size) in zip(data["sentimentTimeline"], audit["raw_timeline"]):
        assert abs(pt["rollingScore"] - expected_score) <= 1e-4
        assert pt["sampleSize"] == expected_size

    rec = data["reconciliation"]
    assert rec["verified"] is True
    assert rec["mismatches"] == []
    assert rec["duration"]["matched"] is True
    assert rec["peakConcurrentParticipants"]["matched"] is True
    assert rec["soundclashBattlesHeld"]["matched"] is True
    assert rec["aiQuestionsAsked"]["matched"] is True
    assert rec["sentimentTimeline"]["matched"] is True


# ==============================================================================
# 2. Deliberate Reconciliation Mismatches Must Never Be Masked
# ==============================================================================


def test_2_deliberate_reconciliation_mismatches_never_masked(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
):
    """Tamper with each of the 5 authoritative sources in turn and prove verified=False every time."""
    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")

        lounge_id, invite_code = _create_and_start_lounge(client, host_token)
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200

        # Add 1 WS chat, 1 grounded Q&A, 1 resolved Soundclash battle, then end lounge
        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as ws:
            _ = ws.receive_json()
            ws.send_json(
                {
                    "event": "lounge.chat.message",
                    "loungeId": lounge_id,
                    "payload": {"body": "Absolute banger 🔥"},
                    "ts": int(utc_now().timestamp() * 1000),
                }
            )
            assert ws.receive_json()["event"] == "lounge.chat.message"
            assert ws.receive_json()["event"] == "lounge.sentiment.score"

        assert (
            client.post(
                f"/api/v1/lounges/{lounge_id}/ai/qa",
                headers=_auth(listener_token),
                json={"question": "Where is the vocal sample from?", "trackId": "t_2001"},
            ).status_code
            == 200
        )
        b_open = client.post(
            f"/api/v1/lounges/{lounge_id}/soundclash/open",
            headers=_auth(host_token),
            json={"candidateTrackIds": ["t_2003", "t_2005"], "durationSeconds": 45},
        )
        b_id = b_open.json()["battleId"]
        assert (
            client.post(
                f"/api/v1/lounges/{lounge_id}/soundclash/{b_id}/resolve",
                headers=_auth(host_token),
                json={"tieBreakTrackId": "t_2003"},
            ).status_code
            == 200
        )
        assert client.post(f"/api/v1/lounges/{lounge_id}/end", headers=_auth(host_token)).status_code == 200

        # Baseline passes 100%
        base_res = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token)).json()
        assert base_res["reconciliation"]["verified"] is True

        session_maker = create_session_maker(m14_db_engine)

        # Mismatch A: Drift ended_at by +120s (and restore after check)
        async def _corrupt_duration(delta_sec: Optional[int]) -> datetime:
            async with session_maker() as s:
                lg = (await s.execute(select(DJLounge).where(DJLounge.id == lounge_id))).scalar_one()
                orig = lg.ended_at
                lg.ended_at = None if delta_sec is None else orig + timedelta(seconds=delta_sec)
                await s.commit()
                return orig

        async def _restore_ended_at(orig: datetime) -> None:
            async with session_maker() as s:
                lg = (await s.execute(select(DJLounge).where(DJLounge.id == lounge_id))).scalar_one()
                lg.ended_at = orig
                await s.commit()

        orig_ended = asyncio.run(_corrupt_duration(120))
        res_a = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token)).json()
        assert res_a["reconciliation"]["verified"] is False
        assert res_a["reconciliation"]["duration"]["matched"] is False
        assert any(m.startswith("duration:") for m in res_a["reconciliation"]["mismatches"])

        # Also test missing ended_at on ended lounge
        asyncio.run(_corrupt_duration(None))
        res_a2 = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token)).json()
        assert res_a2["durationSeconds"] is None
        assert res_a2["reconciliation"]["verified"] is False
        assert res_a2["reconciliation"]["duration"]["matched"] is False
        asyncio.run(_restore_ended_at(orig_ended))

        # Mismatch B: Corrupt peak_participants on dj_lounges
        async def _set_peak(val: int) -> None:
            async with session_maker() as s:
                lg = (await s.execute(select(DJLounge).where(DJLounge.id == lounge_id))).scalar_one()
                lg.peak_participants = val
                await s.commit()

        asyncio.run(_set_peak(9))
        res_b = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token)).json()
        assert res_b["reconciliation"]["verified"] is False
        assert res_b["reconciliation"]["peakConcurrentParticipants"]["matched"] is False
        assert res_b["reconciliation"]["peakConcurrentParticipants"]["primaryValue"] == 9
        assert res_b["reconciliation"]["peakConcurrentParticipants"]["eventLogValue"] == 2
        asyncio.run(_set_peak(2))

        # Mismatch C: Insert orphan resolved SoundclashBattle with no matching battleResolved QueueEvent
        async def _add_orphan_battle() -> str:
            async with session_maker() as s:
                b = SoundclashBattle(
                    id="bt_orphan_m14",
                    lounge_id=lounge_id,
                    opened_at=utc_now(),
                    closes_at=utc_now(),
                    status="resolved",
                    winning_track_id="t_2004",
                )
                s.add(b)
                await s.commit()
                return b.id

        async def _del_orphan_battle(bid: str) -> None:
            async with session_maker() as s:
                await s.execute(delete(SoundclashBattle).where(SoundclashBattle.id == bid))
                await s.commit()

        orphan_bid = asyncio.run(_add_orphan_battle())
        res_c = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token)).json()
        assert res_c["reconciliation"]["verified"] is False
        assert res_c["reconciliation"]["soundclashBattlesHeld"]["matched"] is False
        asyncio.run(_del_orphan_battle(orphan_bid))

        # Mismatch D: Delete grounded ChatMessage(ai_answer) while QueueEvent(ai_qa, grounded=True) remains
        async def _delete_ai_answer() -> ChatMessage:
            async with session_maker() as s:
                msg = (
                    await s.execute(
                        select(ChatMessage).where(
                            ChatMessage.lounge_id == lounge_id,
                            ChatMessage.msg_type == "ai_answer",
                        )
                    )
                ).scalar_one()
                snapshot = {
                    "id": msg.id,
                    "lounge_id": msg.lounge_id,
                    "user_id": msg.user_id,
                    "msg_type": msg.msg_type,
                    "body": msg.body,
                    "source_events": list(msg.source_events or []),
                    "ts_seconds": msg.ts_seconds,
                    "created_at": msg.created_at,
                }
                await s.delete(msg)
                await s.commit()
                return snapshot

        async def _restore_ai_answer(snap: Dict[str, object]) -> None:
            async with session_maker() as s:
                s.add(ChatMessage(**snap))
                await s.commit()

        ai_snap = asyncio.run(_delete_ai_answer())
        res_d = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token)).json()
        assert res_d["reconciliation"]["verified"] is False
        assert res_d["reconciliation"]["aiQuestionsAsked"]["matched"] is False
        asyncio.run(_restore_ai_answer(ai_snap))

        # Mismatch E: Tamper with sentimentTick rollingScore in queue_events
        async def _tamper_sentiment_tick() -> None:
            async with session_maker() as s:
                evt = (
                    await s.execute(
                        select(QueueEvent).where(
                            QueueEvent.lounge_id == lounge_id,
                            QueueEvent.event_type == "sentimentTick",
                        )
                    )
                ).scalar_one()
                new_payload = dict(evt.payload)
                new_payload["rollingScore"] = 0.01
                evt.payload = new_payload
                await s.commit()

        asyncio.run(_tamper_sentiment_tick())
        res_e = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(host_token)).json()
        assert res_e["reconciliation"]["verified"] is False
        assert res_e["reconciliation"]["sentimentTimeline"]["matched"] is False


# ==============================================================================
# 3. Live Lounge Flush, Empty Lounge & 60s Sentiment Window Replay
# ==============================================================================


def test_3_live_lounge_batch_flush_empty_lounge_and_60s_window_replay(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
):
    """Verify live lounge batch flush, empty lounge clean zeros, and >60s rolling window replay accuracy."""
    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")

        # Part A: Empty scheduled lounge (0 chats, 0 battles, 0 Q&A)
        created = client.post(
            "/api/v1/lounges",
            headers=_auth(host_token),
            json={
                "seedTrackId": "t_2001",
                "vibeProfile": "Lo-Fi Chill",
                "maxParticipants": 10,
                "bpmTolerancePct": 8,
                "soundclashEnabled": True,
                "aiVerbosity": "normal",
            },
        )
        assert created.status_code == 201
        empty_lg_id = created.json()["loungeId"]

        empty_res = client.get(f"/api/v1/lounges/{empty_lg_id}/analytics", headers=_auth(host_token))
        assert empty_res.status_code == 200
        ed = empty_res.json()
        assert ed["status"] == "scheduled"
        assert ed["endedAt"] is None
        assert ed["durationSeconds"] >= 0
        assert ed["peakConcurrentParticipants"] == 1
        assert ed["soundclashBattlesHeld"] == 0
        assert ed["aiQuestionsAsked"] == 0
        assert ed["sentimentTimeline"] == []
        assert ed["reconciliation"]["verified"] is True

        # Part B: Live lounge with buffered batch_persistence events flushed on analytics query
        live_lg_id, _ = _create_and_start_lounge(client, host_token)

        async def _enqueue_buffered_chat_and_tick() -> None:
            session_maker = create_session_maker(m14_db_engine)
            async with session_maker() as s:
                lg = (await s.execute(select(DJLounge).where(DJLounge.id == live_lg_id))).scalar_one()
                lg_created = lg.created_at.replace(tzinfo=timezone.utc) if lg.created_at.tzinfo is None else lg.created_at

            now_dt = utc_now()
            cls = sentiment_engine.classify("Pure fire drop 🔥")
            snap = SentimentEngine(window_seconds=60).record_sample(live_lg_id, cls, message_id="msg_buf_1", now=now_dt.timestamp())
            msg = ChatMessage(
                id="msg_buf_1",
                lounge_id=live_lg_id,
                user_id="u_501",
                msg_type="chat",
                body="Pure fire drop 🔥",
                sentiment_score=cls.score,
                sentiment_bucket=cls.bucket,
                source_events=[],
                ts_seconds=max(0, int((now_dt - lg_created).total_seconds())),
                created_at=now_dt,
            )
            tick = QueueEvent(
                id="qev_buf_1",
                lounge_id=live_lg_id,
                user_id="u_501",
                event_type="sentimentTick",
                payload={
                    "rollingScore": snap.rolling_score,
                    "windowSeconds": 60,
                    "sampleSize": snap.sample_size,
                    "messageId": "msg_buf_1",
                    "sentimentScore": cls.score,
                    "sentimentBucket": cls.bucket,
                },
                ts=int(now_dt.timestamp() * 1000),
                created_at=now_dt,
            )
            batch_persistence.enqueue_chat_message(msg)
            batch_persistence.enqueue_queue_event(tick)

        asyncio.run(_enqueue_buffered_chat_and_tick())
        live_res = client.get(f"/api/v1/lounges/{live_lg_id}/analytics", headers=_auth(host_token))
        assert live_res.status_code == 200
        ld = live_res.json()
        assert len(ld["sentimentTimeline"]) == 1
        assert ld["sentimentTimeline"][0]["sampleSize"] == 1
        assert ld["reconciliation"]["verified"] is True

        # Part C: 60-second sliding window expiration replay & deterministic duration floor
        async def _seed_windowed_session() -> str:
            session_maker = create_session_maker(m14_db_engine)
            t0 = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
            t1 = t0 + timedelta(seconds=10)
            t2 = t0 + timedelta(seconds=85)  # 75s after t1 -> t1 expired outside 60s window!
            t_end = t0 + timedelta(seconds=125, milliseconds=800)  # floor -> 125s

            eng = SentimentEngine(window_seconds=60)
            c1 = eng.classify("Pure fire drop 🔥")
            s1 = eng.record_sample("lg_win_60", c1, message_id="msg_w1", now=t1.timestamp())
            c2 = eng.classify("So boring 😴")
            s2 = eng.record_sample("lg_win_60", c2, message_id="msg_w2", now=t2.timestamp())
            assert s1.sample_size == 1
            assert s2.sample_size == 1  # confirms t1 expired

            async with session_maker() as s:
                s.add(
                    DJLounge(
                        id="lg_win_60",
                        invite_code="SP-WIN6",
                        host_user_id="u_501",
                        vibe_profile="High-Energy EDM",
                        current_track_id="t_2001",
                        status="ended",
                        max_participants=20,
                        bpm_tolerance_pct=8.0,
                        soundclash_enabled=True,
                        ai_verbosity="normal",
                        peak_participants=1,
                        is_locked=False,
                        created_at=t0,
                        ended_at=t_end,
                    )
                )
                s.add_all(
                    [
                        QueueEvent(
                            id="qev_w_join",
                            lounge_id="lg_win_60",
                            user_id="u_501",
                            event_type="presence",
                            payload={"participantId": "u_501", "action": "joined", "role": "host"},
                            ts=int(t0.timestamp() * 1000),
                            created_at=t0,
                        ),
                        ChatMessage(
                            id="msg_w1",
                            lounge_id="lg_win_60",
                            user_id="u_501",
                            msg_type="chat",
                            body="Pure fire drop 🔥",
                            sentiment_score=c1.score,
                            sentiment_bucket=c1.bucket,
                            source_events=[],
                            ts_seconds=10,
                            created_at=t1,
                        ),
                        QueueEvent(
                            id="qev_w_t1",
                            lounge_id="lg_win_60",
                            user_id="u_501",
                            event_type="sentimentTick",
                            payload={
                                "rollingScore": s1.rolling_score,
                                "windowSeconds": 60,
                                "sampleSize": s1.sample_size,
                                "messageId": "msg_w1",
                            },
                            ts=int(t1.timestamp() * 1000),
                            created_at=t1,
                        ),
                        ChatMessage(
                            id="msg_w2",
                            lounge_id="lg_win_60",
                            user_id="u_501",
                            msg_type="chat",
                            body="So boring 😴",
                            sentiment_score=c2.score,
                            sentiment_bucket=c2.bucket,
                            source_events=[],
                            ts_seconds=85,
                            created_at=t2,
                        ),
                        QueueEvent(
                            id="qev_w_t2",
                            lounge_id="lg_win_60",
                            user_id="u_501",
                            event_type="sentimentTick",
                            payload={
                                "rollingScore": s2.rolling_score,
                                "windowSeconds": 60,
                                "sampleSize": s2.sample_size,
                                "messageId": "msg_w2",
                            },
                            ts=int(t2.timestamp() * 1000),
                            created_at=t2,
                        ),
                        QueueEvent(
                            id="qev_w_end",
                            lounge_id="lg_win_60",
                            user_id="u_501",
                            event_type="lounge_ended",
                            payload={"loungeId": "lg_win_60", "hostUserId": "u_501", "peakParticipants": 1},
                            ts=int(t_end.timestamp() * 1000),
                            created_at=t_end,
                        ),
                    ]
                )
                await s.commit()
            return "lg_win_60"

        win_lg_id = asyncio.run(_seed_windowed_session())
        win_res = client.get(f"/api/v1/lounges/{win_lg_id}/analytics", headers=_auth(host_token)).json()
        assert win_res["durationSeconds"] == 125
        assert [p["tsSeconds"] for p in win_res["sentimentTimeline"]] == [10, 85]
        assert [p["sampleSize"] for p in win_res["sentimentTimeline"]] == [1, 1]
        assert win_res["sentimentTimeline"][0]["rollingScore"] > 0.6
        assert win_res["sentimentTimeline"][1]["rollingScore"] < 0.4
        assert win_res["reconciliation"]["verified"] is True


# ==============================================================================
# 4. Personal User Dashboard: Lounges, Taste Profile, Quick-Rejoin & Recommendations
# ==============================================================================


def test_4_user_dashboard_lounges_taste_profile_recommendations_and_cold_start(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
):
    """Verify GET /api/v1/users/me/dashboard for cold-start, skip-only, host, and listener journeys (REQ-043)."""
    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")

        # 1. Brand-new user with 0 interactions & 0 lounges -> clean empty defaults, zero NaN/fabrication
        reg = client.post(
            "/api/v1/auth/register",
            json={
                "email": "fresh_dash@spotify-intern.local",
                "password": "FreshDashUser!2026",
                "displayName": "Fresh User",
            },
        )
        assert reg.status_code == 201
        fresh_token = reg.json()["accessToken"]

        fresh_dash = client.get("/api/v1/users/me/dashboard", headers=_auth(fresh_token))
        assert fresh_dash.status_code == 200
        fd = fresh_dash.json()
        assert fd["hostedLounges"] == []
        assert fd["attendedLounges"] == []
        assert fd["activeLounges"] == []
        tp = fd["acousticTasteProfile"]
        assert tp["bpmRange"] == []
        assert tp["minBpm"] is None
        assert tp["maxBpm"] is None
        assert tp["avgBpm"] is None
        assert tp["preferredKeys"] == []
        assert tp["avgEnergy"] is None
        assert tp["avgValence"] is None
        assert tp["interactionCount"] == 0
        assert tp["positiveInteractionCount"] == 0
        # Still embeds Module 13 cold-start recommendations
        assert len(fd["recommendations"]) == 5

        # 2. Skip-only interaction must NOT fabricate preferred BPM / keys
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(fresh_token),
                json={
                    "trackId": "t_2009",
                    "playedSeconds": 10,
                    "completed": False,
                    "liked": False,
                    "coListenedWith": [],
                },
            ).status_code
            == 201
        )
        skip_dash = client.get("/api/v1/users/me/dashboard", headers=_auth(fresh_token)).json()
        assert skip_dash["acousticTasteProfile"]["interactionCount"] == 1
        assert skip_dash["acousticTasteProfile"]["positiveInteractionCount"] == 0
        assert skip_dash["acousticTasteProfile"]["bpmRange"] == []

        # 3. Host creates 3 lounges: live_lg (active), ended_lg (ended), removed_lg (live, listener removed)
        live_lg, live_code = _create_and_start_lounge(client, host_token, seed_track_id="t_2001")
        ended_lg, ended_code = _create_and_start_lounge(client, host_token, seed_track_id="t_2002", vibe_profile="Lo-Fi Chill")
        removed_lg, removed_code = _create_and_start_lounge(client, host_token, seed_track_id="t_2003")

        assert client.post(f"/api/v1/lounges/join/{live_code}", headers=_auth(listener_token)).status_code == 200
        assert client.post(f"/api/v1/lounges/join/{ended_code}", headers=_auth(listener_token)).status_code == 200
        assert client.post(f"/api/v1/lounges/join/{removed_code}", headers=_auth(listener_token)).status_code == 200

        assert client.post(f"/api/v1/lounges/{ended_lg}/end", headers=_auth(host_token)).status_code == 200
        assert (
            client.post(
                f"/api/v1/lounges/{removed_lg}/moderation",
                headers=_auth(host_token),
                json={"action": "remove", "targetUserId": "u_502"},
            ).status_code
            == 200
        )

        # 4. Listener logs 2 positive interactions: t_2001 (124 BPM, 8A, liked=2.0) & t_2003 (128 BPM, 9A, completed=1.5)
        # plus 1 early skip on t_2009 (96 BPM, 3A -> excluded from positive taste profile)
        for payload in (
            {"trackId": "t_2001", "playedSeconds": 200, "completed": True, "liked": True, "coListenedWith": []},
            {"trackId": "t_2003", "playedSeconds": 195, "completed": True, "liked": False, "coListenedWith": []},
            {"trackId": "t_2009", "playedSeconds": 12, "completed": False, "liked": False, "coListenedWith": []},
        ):
            assert client.post("/api/v1/interactions", headers=_auth(listener_token), json=payload).status_code == 201

        listener_dash = client.get("/api/v1/users/me/dashboard?recommendationLimit=4", headers=_auth(listener_token)).json()
        assert listener_dash["hostedLounges"] == []
        attended_ids = {lg["loungeId"] for lg in listener_dash["attendedLounges"]}
        assert attended_ids == {live_lg, ended_lg, removed_lg}

        # Only live_lg is eligible for quick-rejoin (ended_lg is ended; removed_lg kicked u_502)
        active_ids = [lg["loungeId"] for lg in listener_dash["activeLounges"]]
        assert active_ids == [live_lg]
        assert listener_dash["activeLounges"][0]["canRejoin"] is True
        assert listener_dash["activeLounges"][0]["inviteCode"] == live_code

        # Verify weighted acoustic taste profile: t_2001 (w=2.0, bpm=124, 8A) + t_2003 (w=1.5, bpm=128, 9A)
        ltp = listener_dash["acousticTasteProfile"]
        assert ltp["interactionCount"] == 3
        assert ltp["positiveInteractionCount"] == 2
        expected_avg_bpm = round((124.0 * 2.0 + 128.0 * 1.5) / 3.5, 2)
        assert ltp["bpmRange"] == [124.0, 128.0, expected_avg_bpm]
        assert ltp["preferredKeys"] == ["8A", "9A"]
        assert 0.0 <= ltp["avgEnergy"] <= 1.0
        assert 0.0 <= ltp["avgValence"] <= 1.0
        assert len(listener_dash["recommendations"]) == 4

        # Host dashboard shows all 3 in hostedLounges and 2 live lounges in activeLounges
        host_dash = client.get("/api/v1/users/me/dashboard", headers=_auth(host_token)).json()
        assert {lg["loungeId"] for lg in host_dash["hostedLounges"]} == {live_lg, ended_lg, removed_lg}
        assert {lg["loungeId"] for lg in host_dash["activeLounges"]} == {live_lg, removed_lg}
        assert host_dash["attendedLounges"] == []


# ==============================================================================
# 5. Auth, 4-Role Access, 404 & Validation Error Handling
# ==============================================================================


def test_5_auth_validation_and_404_error_handling(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
):
    """Verify JWT authentication (401), 4-role access (200), 404 missing lounge, and 400 validation."""
    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        # Unauthenticated rejected with 401
        assert client.get("/api/v1/users/me/dashboard").status_code == 401
        assert client.get("/api/v1/lounges/lg_any/analytics").status_code == 401

        listener_token = _login_as(client, "listener@spotify-intern.local")
        codj_token = _login_as(client, "codj@spotify-intern.local")
        host_token = _login_as(client, "host@spotify-intern.local")
        admin_token = _login_as(client, "admin@spotify-intern.local")

        lounge_id, _ = _create_and_start_lounge(client, host_token)

        # All 4 authenticated roles can access dashboard & session analytics
        for tok in (listener_token, codj_token, host_token, admin_token):
            assert client.get("/api/v1/users/me/dashboard", headers=_auth(tok)).status_code == 200
            assert client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(tok)).status_code == 200

        # Nonexistent lounge -> 404
        missing = client.get("/api/v1/lounges/lg_does_not_exist/analytics", headers=_auth(listener_token))
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "LOUNGE_NOT_FOUND"

        # Invalid recommendationLimit -> 400
        assert client.get("/api/v1/users/me/dashboard?recommendationLimit=0", headers=_auth(listener_token)).status_code == 400
        assert client.get("/api/v1/users/me/dashboard?recommendationLimit=21", headers=_auth(listener_token)).status_code == 400


# ==============================================================================
# 6. Audit Regressions: Capacity Boundaries (L2), Join+WS Idempotency (M1),
#    and includeRecommendations=false (L3)
# ==============================================================================


def test_6_can_rejoin_capacity_and_lock_boundaries(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
):
    """L2: Full lounge must set canRejoin=False for non-members while allowing existing members & host."""
    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")
        codj_token = _login_as(client, "codj@spotify-intern.local")

        # Create a 2-seat lounge: host (u_501) + listener (u_502) fills it to capacity.
        create_resp = client.post(
            "/api/v1/lounges",
            headers=_auth(host_token),
            json={
                "vibeProfile": "Two-Seat VIP",
                "seedTrackId": "t_2001",
                "maxParticipants": 2,
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        lounge_id = create_resp.json()["loungeId"]
        invite_code = create_resp.json()["inviteCode"]
        assert client.post(f"/api/v1/lounges/{lounge_id}/start", headers=_auth(host_token)).status_code == 200

        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200

        # Non-member u_503 attempts to join full lounge -> 409 LOUNGE_FULL
        full_join = client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(codj_token))
        assert full_join.status_code == 409
        assert full_join.json()["error"]["code"] == "LOUNGE_FULL"

        # Give u_503 an interaction referencing this lounge so it appears in u_503's attendedLounges
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(codj_token),
                json={
                    "trackId": "t_2001",
                    "loungeId": lounge_id,
                    "playedSeconds": 180,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": [],
                },
            ).status_code
            == 201
        )

        # Non-member u_503 must see canRejoin=False and must NOT see the full lounge in activeLounges
        codj_dash = client.get("/api/v1/users/me/dashboard", headers=_auth(codj_token)).json()
        codj_row = next(lg for lg in codj_dash["attendedLounges"] if lg["loungeId"] == lounge_id)
        assert codj_row["canRejoin"] is False
        assert all(lg["loungeId"] != lounge_id for lg in codj_dash["activeLounges"])

        # Existing member u_502 still sees canRejoin=True even though the lounge is full
        listener_dash = client.get("/api/v1/users/me/dashboard", headers=_auth(listener_token)).json()
        listener_row = next(lg for lg in listener_dash["attendedLounges"] if lg["loungeId"] == lounge_id)
        assert listener_row["canRejoin"] is True
        assert any(lg["loungeId"] == lounge_id and lg["canRejoin"] is True for lg in listener_dash["activeLounges"])

        # Host u_501 still sees canRejoin=True
        host_dash = client.get("/api/v1/users/me/dashboard", headers=_auth(host_token)).json()
        host_row = next(lg for lg in host_dash["hostedLounges"] if lg["loungeId"] == lounge_id)
        assert host_row["canRejoin"] is True
        assert any(lg["loungeId"] == lounge_id and lg["canRejoin"] is True for lg in host_dash["activeLounges"])


def test_7_quick_rejoin_endpoint_and_ws_handshake_idempotency(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
):
    """M1: Re-calling POST /api/v1/lounges/join/{code} + WS connect is idempotent and preserves analytics."""
    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")

        lounge_id, invite_code = _create_and_start_lounge(client, host_token)

        # Initial join by listener
        j1 = client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token))
        assert j1.status_code == 200
        assert j1.json()["loungeId"] == lounge_id

        # Second join (Quick-Rejoin from Dashboard) must succeed idempotently
        j2 = client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token))
        assert j2.status_code == 200
        assert j2.json()["loungeId"] == lounge_id

        # Subsequent WebSocket handshake must also be idempotent
        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as ws:
            snap = ws.receive_json()
            assert snap["event"] == "lounge.state.snapshot"
            assert snap["loungeId"] == lounge_id

        # Verify presence events were not duplicated and analytics reconcile 100%
        async def _count_presence() -> int:
            session_maker = create_session_maker(m14_db_engine)
            async with session_maker() as s:
                events = (
                    await s.execute(
                        select(QueueEvent).where(
                            QueueEvent.lounge_id == lounge_id,
                            QueueEvent.event_type == "presence",
                        )
                    )
                ).scalars().all()
                return len(events)

        # Exactly 2 presence joined events: 1 for host on create + 1 for listener on first join
        assert asyncio.run(_count_presence()) == 2

        analytics = client.get(f"/api/v1/lounges/{lounge_id}/analytics", headers=_auth(listener_token)).json()
        assert analytics["peakConcurrentParticipants"] == 2
        assert analytics["reconciliation"]["verified"] is True
        assert analytics["reconciliation"]["peakConcurrentParticipants"]["matched"] is True


def test_8_dashboard_include_recommendations_flag(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """L3: includeRecommendations=false skips recommendation computation while default preserves it."""
    import app.services.analytics.session_analytics as sa_mod

    call_count = 0
    orig_fn = sa_mod.get_recommendations_for_user

    async def _counting_recs(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return await orig_fn(*args, **kwargs)

    monkeypatch.setattr(sa_mod, "get_recommendations_for_user", _counting_recs)

    app = create_app(settings_override=m14_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        listener_token = _login_as(client, "listener@spotify-intern.local")

        # When includeRecommendations=false, engine is NOT invoked and recommendations == []
        r_skip = client.get(
            "/api/v1/users/me/dashboard?includeRecommendations=false",
            headers=_auth(listener_token),
        )
        assert r_skip.status_code == 200, r_skip.text
        assert r_skip.json()["recommendations"] == []
        assert call_count == 0

        # Default behavior (omitted or true) still computes recommendations
        r_default = client.get("/api/v1/users/me/dashboard", headers=_auth(listener_token))
        assert r_default.status_code == 200, r_default.text
        assert len(r_default.json()["recommendations"]) == 5
        assert call_count == 1


def test_9_dashboard_presence_query_scoped_to_relevant_lounges(
    m14_db_engine: AsyncEngine,
    m14_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """Module 15 Phase 1: Dashboard presence query is scoped to relevant lounges (no full-table scan)."""
    from sqlalchemy import event as sa_event
    import app.services.analytics.session_analytics as sa_mod

    app = create_app(settings_override=m14_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")
        codj_token = _login_as(client, "codj@spotify-intern.local")
        admin_token = _login_as(client, "admin@spotify-intern.local")

        # Relevant lounge: host + listener (u_502)
        relevant_id, relevant_code = _create_and_start_lounge(client, host_token, seed_track_id="t_2001")
        assert client.post(f"/api/v1/lounges/join/{relevant_code}", headers=_auth(listener_token)).status_code == 200

        # Unrelated lounge: host + co_dj + admin (u_502 NEVER joins, chats, or interacts here)
        unrelated_id, unrelated_code = _create_and_start_lounge(
            client, host_token, seed_track_id="t_2002", vibe_profile="Unrelated VIP"
        )
        assert client.post(f"/api/v1/lounges/join/{unrelated_code}", headers=_auth(codj_token)).status_code == 200
        assert client.post(f"/api/v1/lounges/join/{unrelated_code}", headers=_auth(admin_token)).status_code == 200

        # Instrument SQL queries on queue_events AND _replay_presence_membership calls
        queue_event_sqls: List[str] = []
        replayed_lounge_ids: List[str] = []
        orig_replay = sa_mod._replay_presence_membership

        def _capture_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            stmt_lower = " ".join(str(statement).lower().split())
            if "from queue_events" in stmt_lower:
                queue_event_sqls.append(stmt_lower)

        def _tracking_replay(presence_events, host_user_id):
            for evt in presence_events:
                replayed_lounge_ids.append(evt.lounge_id)
            return orig_replay(presence_events, host_user_id)

        monkeypatch.setattr(sa_mod, "_replay_presence_membership", _tracking_replay)
        sa_event.listen(m14_db_engine.sync_engine, "before_cursor_execute", _capture_sql)
        try:
            resp = client.get(
                "/api/v1/users/me/dashboard?includeRecommendations=false",
                headers=_auth(listener_token),
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
        finally:
            sa_event.remove(m14_db_engine.sync_engine, "before_cursor_execute", _capture_sql)

        # 1. Every queue_events query MUST filter by user_id or lounge_id IN (...) — zero full-table scan
        assert len(queue_event_sqls) == 2
        assert any("queue_events.user_id =" in q for q in queue_event_sqls)
        assert any("queue_events.lounge_id in" in q for q in queue_event_sqls)
        for q in queue_event_sqls:
            assert ("queue_events.user_id =" in q) or ("queue_events.lounge_id in" in q), (
                f"Unscoped queue_events query detected: {q}"
            )

        # 2. Unrelated lounge's presence events were NEVER loaded or replayed
        assert replayed_lounge_ids, "Expected relevant lounge presence events to be replayed"
        assert set(replayed_lounge_ids) == {relevant_id}
        assert unrelated_id not in replayed_lounge_ids

        # 3. Dashboard response contains only relevant_id with accurate participantCount=2
        attended_ids = [lg["loungeId"] for lg in data["attendedLounges"]]
        assert attended_ids == [relevant_id]
        assert unrelated_id not in attended_ids
        assert data["attendedLounges"][0]["participantCount"] == 2
        assert [lg["loungeId"] for lg in data["activeLounges"]] == [relevant_id]
