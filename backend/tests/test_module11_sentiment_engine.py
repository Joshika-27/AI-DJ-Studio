"""Module 11 Backend Tests: Live Chat Sentiment Analysis Pipeline (REQ-008, REQ-035, REQ-041, REQ-064, REQ-092).

Validates:
1. Classifier accuracy >= 85% across a manually labeled 50-message DJ lounge dataset (text, slang, emojis, negations).
2. Score bounds [0.0, 1.0], valid bucket constraints, emoji-only and negation edge cases.
3. Rolling 60-second window aggregation, time-based sample expiration, multi-lounge isolation, and lounge cleanup.
4. WebSocket chat pipeline integration: `sentimentBucket` on `lounge.chat.message`, paired `lounge.sentiment.score`
   broadcasts, live snapshot/REST sentiment sync, and single-window reaction to positive -> negative chat tone bursts.
5. Persistence of `chat_messages.sentiment_score`/`sentiment_bucket` and `queue_events` (`sentimentTick`) across
   both synchronous commit and `batch_persistence` modes, plus rollback isolation on DB failure.
6. Live rolling sentiment feeding into AI DJ segue candidate selection (`POST /api/v1/lounges/{id}/ai/segue`)
   without explicit override, shifting between high-energy (`t_2003`) and half-time pullback (`t_2008`).
"""

from __future__ import annotations

import asyncio
from typing import List, Tuple
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.exceptions import AppException
from app.db.session import (
    configure_database,
    create_session_maker,
    drop_db,
    get_session_maker,
    init_db,
)
from app.main import create_app
from app.models.chat import ChatMessage, VALID_SENTIMENT_BUCKETS
from app.models.queue import QueueEvent
from app.models.user import User
from app.schemas.websocket import (
    LoungeChatBroadcastPayload,
    LoungeChatMessagePayload,
    LoungeSentimentScorePayload,
    WebSocketEnvelopeSchema,
)
from app.seeds.seed_data import seed_database
from app.services.lounge_service import send_lounge_chat_message
from app.services.room_state_manager import room_state_manager
from app.services.sentiment_engine import (
    DEFAULT_SENTIMENT_WINDOW_SECONDS,
    SentimentEngine,
    score_sentiment,
    sentiment_engine,
)
from app.websocket.batch_persistence import batch_persistence
from app.websocket.connection_manager import connection_manager

TEST_ACCESS_SECRET = "module11_test_access_secret_key_at_least_32_bytes_long_001"
TEST_REFRESH_SECRET = "module11_test_refresh_secret_key_at_least_32_bytes_long_002"
TEST_SEED_PASSWORD = "TestFixtureSeedPass!2026"


# ==============================================================================
# Genuinely Held-Out 50-Message DJ Lounge Sentiment Evaluation Dataset (REQ-008)
# ==============================================================================

LABELED_DJ_LOUNGE_DATASET: List[Tuple[str, str]] = [
    # --- 17 Positive Messages (natural listener hype, praise, dancefloor energy, emojis) ---
    ("This synth arpeggio is insanely good! 🔥", "positive"),
    ("Crowd is going wild right now 🎉", "positive"),
    ("Obsessed with that deep bassline", "positive"),
    ("Chills every single time that breakdown hits", "positive"),
    ("DJ totally nailed that beatmatch 🙌", "positive"),
    ("Vibes are unreal in here tonight", "positive"),
    ("Dancing around my living room 💃", "positive"),
    ("Such a groovy percussion layer", "positive"),
    ("Bravo on the tracklist tonight!", "positive"),
    ("Give us an encore after this one!!", "positive"),
    ("That vocal chop sounds heavenly ✨", "positive"),
    ("Super crisp percussion and tight groove", "positive"),
    ("Legendary selection, straight heat 🚀", "positive"),
    ("🔥⚡🥳", "positive"),
    ("Really uplifting melody on this cut ❤️", "positive"),
    ("What an epic build into the chorus 🤩", "positive"),
    ("Phenomenal energy from start to finish 💯", "positive"),
    # --- 17 Neutral Messages (questions including 'next song', greetings, room logistics) ---
    ("When does the next song start?", "neutral"),
    ("What is the next song in the queue?", "neutral"),
    ("Who is singing on this track?", "neutral"),
    ("Just hopped in from mobile", "neutral"),
    ("How many people are in here right now?", "neutral"),
    ("What genre is this lounge set to?", "neutral"),
    ("Checking the audio levels on my speakers", "neutral"),
    ("Is this an original release or a remix?", "neutral"),
    ("Reading the track lore in the drawer", "neutral"),
    ("Queue has five songs left", "neutral"),
    ("Hello everyone from Toronto", "neutral"),
    ("Is the tempo 124 BPM or 128 BPM?", "neutral"),
    ("Wait is there a Soundclash after this one?", "neutral"),
    ("Upvoted track two in Next Up", "neutral"),
    ("Can someone drop the invite code again?", "neutral"),
    ("First evening checking out this room", "neutral"),
    ("Audio stream synced up on my end", "neutral"),
    # --- 16 Negative Messages (fatigue, boredom, audio complaints, negations, emojis) ---
    ("Feeling kinda bored tbh", "negative"),
    ("This mix feels really sloppy", "negative"),
    ("Kind of mid honestly 😒", "negative"),
    ("Sounds muddy and distorted on the low end", "negative"),
    ("Getting a headache from that shrill lead", "negative"),
    ("Really underwhelming drop", "negative"),
    ("Way too sluggish for peak hour", "negative"),
    ("Overplayed tune, ready to skip", "negative"),
    ("😴💤👎", "negative"),
    ("Next song please, this one is dragging", "negative"),
    ("Not good at all, feels totally flat", "negative"),
    ("Pretty dull and lifeless arrangement 🥱", "negative"),
    ("Horrible clash between those two loops 😡", "negative"),
    ("Honestly awful, total garbage 🤮", "negative"),
    ("Exhausted listening to this generic loop", "negative"),
    ("Clunky beatmatch, sounded really awkward 😬", "negative"),
]


# ==============================================================================
# Fixtures & Helpers
# ==============================================================================

@pytest.fixture
async def ws_db_engine() -> AsyncEngine:
    """Create an isolated in-memory sqlite database seeded with catalog tracks and accounts."""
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
def clean_state():
    room_state_manager.clear_cache_for_testing()
    connection_manager.clear_for_testing()
    sentiment_engine.clear_for_testing()
    batch_persistence.reset_for_testing()
    yield
    room_state_manager.clear_cache_for_testing()
    connection_manager.clear_for_testing()
    sentiment_engine.clear_for_testing()
    batch_persistence.reset_for_testing()


@pytest.fixture
def ws_settings() -> Settings:
    return Settings(
        _env_file=None,
        APP_NAME="AI DJ Studio Module 11 Sentiment Test",
        APP_ENV="testing",
        JWT_SECRET_KEY=TEST_ACCESS_SECRET,
        JWT_REFRESH_SECRET_KEY=TEST_REFRESH_SECRET,
    )


@pytest.fixture
def client(
    ws_db_engine: AsyncEngine,
    ws_settings: Settings,
) -> TestClient:
    app = create_app(settings_override=ws_settings)
    return TestClient(app, raise_server_exceptions=False)


def _login_as(client: TestClient, email: str, password: str = TEST_SEED_PASSWORD) -> str:
    res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert res.status_code == 200, f"Login failed for {email}: {res.text}"
    return res.json()["accessToken"]


def _create_lounge(
    client: TestClient,
    host_token: str,
    seed_track: str = "t_2001",
) -> Tuple[str, str]:
    res = client.post(
        "/api/v1/lounges",
        json={
            "seedTrackId": seed_track,
            "vibeProfile": "High-Energy EDM",
            "maxParticipants": 30,
            "bpmTolerancePct": 8.0,
            "soundclashEnabled": True,
            "aiVerbosity": "normal",
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return body["loungeId"], body["inviteCode"]


def _join_lounge(client: TestClient, invite_code: str, token: str) -> None:
    res = client.post(
        f"/api/v1/lounges/join/{invite_code}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 200, res.text


def _send_chat_and_receive_pair(ws_sender, ws_receivers, lounge_id: str, body: str, ts: int):
    """Send a chat message and receive the paired (chat, sentiment) broadcasts on every socket."""
    ws_sender.send_json({
        "event": "lounge.chat.message",
        "loungeId": lounge_id,
        "payload": {"body": body},
        "ts": ts,
    })
    results = []
    for ws in ws_receivers:
        chat_evt = ws.receive_json()
        sent_evt = ws.receive_json()
        results.append((chat_evt, sent_evt))
    return results


# ==============================================================================
# 1. Classifier Accuracy & Edge-Case Unit Tests (REQ-008)
# ==============================================================================

def test_1_classifier_achieves_at_least_85_pct_accuracy_on_50_labeled_samples():
    """REQ-008: Sentiment classifier achieves >= 85% accuracy on 50 labeled DJ lounge messages."""
    assert len(LABELED_DJ_LOUNGE_DATASET) == 50

    correct = 0
    mismatches = []
    for text, expected_bucket in LABELED_DJ_LOUNGE_DATASET:
        result = score_sentiment(text)
        assert 0.0 <= result.score <= 1.0
        assert result.bucket in VALID_SENTIMENT_BUCKETS
        if result.bucket == expected_bucket:
            correct += 1
        else:
            mismatches.append((text, expected_bucket, result.bucket, result.score))

    accuracy = correct / len(LABELED_DJ_LOUNGE_DATASET)
    assert accuracy >= 0.85, (
        f"Expected >= 85% accuracy on 50 labeled messages, got {accuracy:.1%} "
        f"({correct}/50). Mismatches: {mismatches}"
    )


def test_2_classifier_handles_emojis_negations_and_empty_inputs():
    """Verify emoji-only scoring, negation flipping, intensifiers, and empty-string neutral fallback."""
    # Empty / whitespace fallback
    empty_res = score_sentiment("   ")
    assert empty_res.score == 0.5
    assert empty_res.bucket == "neutral"

    # Emoji-only inputs
    fire_res = score_sentiment("🔥🔥🔥")
    assert fire_res.bucket == "positive"
    assert fire_res.score > 0.70

    sleep_res = score_sentiment("😴💤")
    assert sleep_res.bucket == "negative"
    assert sleep_res.score < 0.30

    # Negation inversion
    pos_good = score_sentiment("This mix is good")
    neg_good = score_sentiment("This mix is not good")
    assert pos_good.bucket == "positive"
    assert neg_good.bucket == "negative"
    assert neg_good.score < 0.42

    neg_boring = score_sentiment("Never boring at all")
    assert neg_boring.score > 0.5

    # Neutral informational 'next song' questions must NOT trigger false negatives,
    # while explicit skip requests remain negative.
    neutral_q = score_sentiment("When does the next song start?")
    assert neutral_q.bucket == "neutral"
    assert neutral_q.score == 0.5

    skip_req = score_sentiment("Next song please!")
    assert skip_req.bucket == "negative"
    assert skip_req.score < 0.42


# ==============================================================================
# 2. Rolling 60-Second Window Aggregator Unit Tests (REQ-041, REQ-064)
# ==============================================================================

def test_3_rolling_window_updates_expiration_and_lounge_isolation():
    """Verify 60-second sliding window aggregation, sample expiration, isolation, and lounge cleanup."""
    engine = SentimentEngine(window_seconds=60)
    t0 = 1_700_000_000.0

    # Fresh lounge defaults to neutral 0.5 with sampleSize 0
    initial = engine.get_room_sentiment("lg_a", now=t0)
    assert initial.rolling_score == 0.5
    assert initial.window_seconds == 60
    assert initial.sample_size == 0

    # Positive burst at t0..t0+10
    _, snap1 = engine.ingest_chat_message("lg_a", "Absolute banger! 🔥", message_id="m1", now=t0)
    _, snap2 = engine.ingest_chat_message("lg_a", "Love this drop 🚀", message_id="m2", now=t0 + 10)
    assert snap2.sample_size == 2
    assert snap2.rolling_score > 0.75

    # Lounge B remains strictly isolated at neutral 0.5
    snap_b = engine.get_room_sentiment("lg_b", now=t0 + 10)
    assert snap_b.rolling_score == 0.5
    assert snap_b.sample_size == 0

    # Negative burst at t0+30 pulls Lounge A downward within same window
    _, snap3 = engine.ingest_chat_message("lg_a", "So boring, skip this 😴", message_id="m3", now=t0 + 30)
    _, snap4 = engine.ingest_chat_message("lg_a", "Awful vibe killer 👎", message_id="m4", now=t0 + 35)
    _, snap5 = engine.ingest_chat_message("lg_a", "Terrible, room is dead 😡", message_id="m5", now=t0 + 40)
    assert snap5.sample_size == 5
    assert snap5.rolling_score < snap2.rolling_score

    # At t0+75, the t0 and t0+10 positive samples are >60s old and pruned -> only 3 negative samples remain
    pruned_snap = engine.get_room_sentiment("lg_a", now=t0 + 75)
    assert pruned_snap.sample_size == 3
    assert pruned_snap.rolling_score < 0.30

    # At t0+120, all samples expired -> resets cleanly to neutral default
    expired_snap = engine.get_room_sentiment("lg_a", now=t0 + 120)
    assert expired_snap.sample_size == 0
    assert expired_snap.rolling_score == 0.5

    # Clear lounge removes active state immediately
    engine.ingest_chat_message("lg_a", "Unreal energy 🔥", message_id="m6", now=t0 + 125)
    assert engine.get_room_sentiment("lg_a", now=t0 + 125).sample_size == 1
    engine.clear_lounge("lg_a")
    assert engine.get_room_sentiment("lg_a", now=t0 + 125).sample_size == 0


# ==============================================================================
# 3. WebSocket Chat Broadcast, Snapshot Sync & DB Persistence (REQ-041, REQ-064)
# ==============================================================================

def test_4_websocket_chat_emits_sentiment_bucket_and_rolling_score_shift(
    client: TestClient,
    ws_db_engine: AsyncEngine,
):
    """WebSocket chat carries sentimentBucket, broadcasts lounge.sentiment.score, shifts in 1 window, and persists DB rows."""
    host_token = _login_as(client, "host@spotify-intern.local")
    listener_token = _login_as(client, "listener@spotify-intern.local")
    codj_token = _login_as(client, "codj@spotify-intern.local")
    lounge_id, invite_code = _create_lounge(client, host_token, seed_track="t_2001")
    _join_lounge(client, invite_code, listener_token)
    _join_lounge(client, invite_code, codj_token)

    with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={host_token}") as ws_host:
        host_snap = ws_host.receive_json()
        assert host_snap["payload"]["sentiment"] == {
            "rollingScore": 0.5,
            "windowSeconds": DEFAULT_SENTIMENT_WINDOW_SECONDS,
            "sampleSize": 0,
        }

        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as ws_listener:
            _ = ws_host.receive_json()  # presence joined
            _ = ws_listener.receive_json()  # listener snapshot

            # 1. Positive chat burst
            positive_messages = [
                "This drop is unbelievable! 🔥🔥🔥",
                "Absolute banger, love this energy! 🚀",
                "Smooth transition, best set tonight! 🙌",
            ]
            last_positive_score = 0.5
            for idx, text in enumerate(positive_messages):
                pairs = _send_chat_and_receive_pair(
                    ws_listener,
                    [ws_listener, ws_host],
                    lounge_id,
                    text,
                    ts=110001 + idx,
                )
                for chat_evt, sent_evt in pairs:
                    chat_env = WebSocketEnvelopeSchema(**chat_evt)
                    assert chat_env.event == "lounge.chat.message"
                    chat_payload = LoungeChatBroadcastPayload(**chat_env.payload)
                    assert chat_payload.sentimentBucket == "positive"

                    sent_env = WebSocketEnvelopeSchema(**sent_evt)
                    assert sent_env.event == "lounge.sentiment.score"
                    assert sent_env.loungeId == lounge_id
                    sent_payload = LoungeSentimentScorePayload(**sent_env.payload)
                    assert sent_payload.windowSeconds == 60
                    assert sent_payload.sampleSize == idx + 1
                    assert sent_payload.rollingScore > 0.70
                    last_positive_score = sent_payload.rollingScore

            # Mid-session joiner immediately receives live rolling sentiment in snapshot & REST detail
            with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={codj_token}") as ws_codj:
                codj_snap = ws_codj.receive_json()
                assert codj_snap["event"] == "lounge.state.snapshot"
                assert codj_snap["payload"]["sentiment"]["rollingScore"] == last_positive_score
                assert codj_snap["payload"]["sentiment"]["sampleSize"] == 3
                _ = ws_host.receive_json()  # presence joined
                _ = ws_listener.receive_json()  # presence joined

            detail_res = client.get(
                f"/api/v1/lounges/{lounge_id}",
                headers={"Authorization": f"Bearer {host_token}"},
            )
            assert detail_res.status_code == 200
            assert detail_res.json()["sentimentScore"] == last_positive_score

            # 2. Negative tone burst shifts rolling score downward within 1 aggregation window (REQ-041)
            negative_messages = [
                "So boring, falling asleep 😴",
                "Skip this please, total vibe killer 👎",
                "Awful track, room is dead 😡",
                "Way too repetitive and dull 🥱",
                "Terrible mix, hurts my ears 🤮",
                "This sucks, change the song!",
            ]
            last_negative_score = last_positive_score
            for idx, text in enumerate(negative_messages):
                pairs = _send_chat_and_receive_pair(
                    ws_listener,
                    [ws_listener, ws_host],
                    lounge_id,
                    text,
                    ts=110101 + idx,
                )
                chat_evt, sent_evt = pairs[0]
                assert chat_evt["payload"]["sentimentBucket"] == "negative"
                assert sent_evt["event"] == "lounge.sentiment.score"
                last_negative_score = sent_evt["payload"]["rollingScore"]

            assert last_negative_score < 0.45
            assert (last_positive_score - last_negative_score) >= 0.35

    # Verify DB persistence of chat_messages sentiment fields AND sentimentTick queue_events
    session_maker = create_session_maker(ws_db_engine)

    async def _verify_db_rows():
        async with session_maker() as session:
            msgs = (
                await session.execute(
                    select(ChatMessage)
                    .where(ChatMessage.lounge_id == lounge_id, ChatMessage.msg_type == "chat")
                    .order_by(ChatMessage.created_at.asc())
                )
            ).scalars().all()
            ticks = (
                await session.execute(
                    select(QueueEvent)
                    .where(QueueEvent.lounge_id == lounge_id, QueueEvent.event_type == "sentimentTick")
                    .order_by(QueueEvent.ts.asc())
                )
            ).scalars().all()
            return msgs, ticks

    persisted_msgs, persisted_ticks = asyncio.run(_verify_db_rows())
    assert len(persisted_msgs) == 9
    assert all(m.sentiment_score is not None and 0.0 <= m.sentiment_score <= 1.0 for m in persisted_msgs)
    assert [m.sentiment_bucket for m in persisted_msgs[:3]] == ["positive", "positive", "positive"]
    assert all(m.sentiment_bucket == "negative" for m in persisted_msgs[3:])

    assert len(persisted_ticks) == 9
    assert persisted_ticks[0].payload["sampleSize"] == 1
    assert persisted_ticks[0].payload["windowSeconds"] == 60
    assert persisted_ticks[0].payload["sentimentBucket"] == "positive"
    assert persisted_ticks[-1].payload["sampleSize"] == 9
    assert persisted_ticks[-1].payload["rollingScore"] == last_negative_score


@pytest.mark.asyncio
async def test_5_batch_persistence_and_rollback_safety(ws_db_engine: AsyncEngine):
    """Verify batch persistence enqueues both ChatMessage and sentimentTick, and DB failures do not pollute rolling sentiment."""
    session_maker = get_session_maker()
    async with session_maker() as session:
        host = (
            await session.execute(select(User).where(User.email == "host@spotify-intern.local"))
        ).scalar_one()

        from app.models.lounge import DJLounge

        lounge_id = "lg_m11_batch"
        lounge = DJLounge(
            id=lounge_id,
            invite_code="SP-M11BAT",
            host_user_id=host.id,
            status="live",
            vibe_profile="Deep House",
            current_track_id="t_2001",
        )
        session.add(lounge)
        await session.commit()

        # 1. Rollback safety when synchronous commit fails -> rolling sentiment must remain untouched (sampleSize == 0)
        with patch.object(session, "commit", new=AsyncMock(side_effect=RuntimeError("DB write error"))):
            with pytest.raises(AppException) as exc_info:
                await send_lounge_chat_message(
                    db=session,
                    lounge_id=lounge_id,
                    current_user=host,
                    payload=LoungeChatMessagePayload(body="Absolute banger! 🔥"),
                    use_batch_persistence=False,
                )
            assert exc_info.value.code == "PERSISTENCE_FAILED"

        snap_after_fail = sentiment_engine.get_room_sentiment(lounge_id)
        assert snap_after_fail.sample_size == 0
        assert snap_after_fail.rolling_score == 0.5

        # Reload host after rollback expired ORM state in session
        host = (
            await session.execute(select(User).where(User.email == "host@spotify-intern.local"))
        ).scalar_one()

        # 2. Batch persistence enqueues ChatMessage (with sentiment) + sentimentTick QueueEvent
        msg = await send_lounge_chat_message(
            db=session,
            lounge_id=lounge_id,
            current_user=host,
            payload=LoungeChatMessagePayload(body="Unreal energy tonight! 🔥"),
            use_batch_persistence=True,
        )
        assert msg.sentiment_bucket == "positive"
        assert msg.sentiment_score is not None and msg.sentiment_score > 0.70
        assert batch_persistence.pending_chat_count == 1
        assert batch_persistence.pending_event_count == 1

        flushed = await batch_persistence.flush(lounge_id=lounge_id)
        assert flushed == 2

        db_msg = (
            await session.execute(select(ChatMessage).where(ChatMessage.id == msg.id))
        ).scalar_one()
        assert db_msg.sentiment_bucket == "positive"
        assert db_msg.sentiment_score == msg.sentiment_score

        db_ticks = (
            await session.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == lounge_id,
                    QueueEvent.event_type == "sentimentTick",
                )
            )
        ).scalars().all()
        assert len(db_ticks) == 1
        assert db_ticks[0].payload["messageId"] == msg.id
        assert db_ticks[0].payload["sampleSize"] == 1


# ==============================================================================
# 4. Sentiment-Driven AI DJ Segue Candidate Selection (REQ-035, REQ-092)
# ==============================================================================

def test_6_live_rolling_sentiment_alters_ai_dj_segue_candidate_selection(
    client: TestClient,
    ws_db_engine: AsyncEngine,
):
    """REQ-035 & REQ-092: Live chat sentiment shifts AI DJ segue selection between high-energy (t_2003) and pullback (t_2008).

    Both t_2003 (128 BPM, 9A, energy=0.82) and t_2008 (64 BPM half-time, 9A, energy=0.58)
    have identical harmonic closeness (0.6789) relative to t_2001 (124 BPM, 8A).
    Therefore, live rolling room sentiment is the sole decisive factor when currentSentimentScore is omitted.
    """
    host_token = _login_as(client, "host@spotify-intern.local")
    listener_token = _login_as(client, "listener@spotify-intern.local")

    # --- Scenario A: Positive hype lounge -> AI DJ picks high-energy t_2003 (energy 0.82) ---
    lounge_hype, invite_hype = _create_lounge(client, host_token, seed_track="t_2001")
    _join_lounge(client, invite_hype, listener_token)

    with client.websocket_connect(f"/ws/lounges/{lounge_hype}?token={listener_token}") as ws_hype:
        _ = ws_hype.receive_json()  # snapshot
        for idx, msg in enumerate([
            "This drop is unbelievable! 🔥🔥🔥",
            "Absolute banger, keep this energy up! 🚀",
            "Pure euphoria, hands up!! 🎉",
        ]):
            _send_chat_and_receive_pair(ws_hype, [ws_hype], lounge_hype, msg, ts=210001 + idx)

    segue_hype_res = client.post(
        f"/api/v1/lounges/{lounge_hype}/ai/segue",
        json={
            "currentTrackId": "t_2001",
            "currentTs": 180,
            "candidateTrackIds": ["t_2003", "t_2008"],
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert segue_hype_res.status_code == 200, segue_hype_res.text
    segue_hype = segue_hype_res.json()
    assert segue_hype["selectedTrackId"] == "t_2003"

    # --- Scenario B: Fatigued / negative lounge -> AI DJ picks lower-energy half-time pullback t_2008 (energy 0.58) ---
    lounge_tired, invite_tired = _create_lounge(client, host_token, seed_track="t_2001")
    _join_lounge(client, invite_tired, listener_token)

    with client.websocket_connect(f"/ws/lounges/{lounge_tired}?token={listener_token}") as ws_tired:
        _ = ws_tired.receive_json()  # snapshot
        for idx, msg in enumerate([
            "So boring, falling asleep 😴",
            "Getting tired, way too repetitive 🥱",
            "Room is dead, awful vibe killer 👎",
        ]):
            _send_chat_and_receive_pair(ws_tired, [ws_tired], lounge_tired, msg, ts=220001 + idx)

    segue_tired_res = client.post(
        f"/api/v1/lounges/{lounge_tired}/ai/segue",
        json={
            "currentTrackId": "t_2001",
            "currentTs": 180,
            "candidateTrackIds": ["t_2003", "t_2008"],
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert segue_tired_res.status_code == 200, segue_tired_res.text
    segue_tired = segue_tired_res.json()
    assert segue_tired["selectedTrackId"] == "t_2008"

    # --- Scenario C: Explicit currentSentimentScore override still works (backward compatibility) ---
    segue_override_res = client.post(
        f"/api/v1/lounges/{lounge_tired}/ai/segue",
        json={
            "currentTrackId": "t_2001",
            "currentTs": 180,
            "candidateTrackIds": ["t_2003", "t_2008"],
            "currentSentimentScore": 0.90,
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert segue_override_res.status_code == 200, segue_override_res.text
    assert segue_override_res.json()["selectedTrackId"] == "t_2003"

    # --- Scenario D: Ending lounge clears in-memory rolling sentiment ---
    end_res = client.post(
        f"/api/v1/lounges/{lounge_hype}/end",
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert end_res.status_code == 200
    assert sentiment_engine.get_room_sentiment(lounge_hype).sample_size == 0
    assert sentiment_engine.get_room_sentiment(lounge_hype).rolling_score == 0.5


@pytest.mark.asyncio
async def test_7_concurrent_sync_chat_messages_keep_sentiment_ticks_and_window_consistent(
    ws_db_engine: AsyncEngine,
):
    """Concurrent synchronous send_lounge_chat_message calls serialize cleanly per lounge with zero TOCTOU drift."""
    from app.models.lounge import DJLounge

    session_maker = get_session_maker()
    lounge_id = "lg_m11_concurrent"

    async with session_maker() as setup_session:
        host = (
            await setup_session.execute(select(User).where(User.email == "host@spotify-intern.local"))
        ).scalar_one()
        lounge = DJLounge(
            id=lounge_id,
            invite_code="SP-M11CNC",
            host_user_id=host.id,
            status="live",
            vibe_profile="High-Energy EDM",
            current_track_id="t_2001",
        )
        setup_session.add(lounge)
        await setup_session.commit()

    bodies = [
        "Insanely good synth line! 🔥",
        "Crowd is going wild 🎉",
        "When does the next song start?",
        "Feeling kinda bored tbh 😴",
        "Horrible clash on that loop 😡",
    ]

    async def _send_one(body: str) -> None:
        async with session_maker() as session:
            await send_lounge_chat_message(
                db=session,
                lounge_id=lounge_id,
                current_user=host,
                payload=LoungeChatMessagePayload(body=body),
                use_batch_persistence=False,
            )

    await asyncio.gather(*(_send_one(b) for b in bodies))

    live_snap = sentiment_engine.get_room_sentiment(lounge_id)
    assert live_snap.sample_size == len(bodies)

    async with session_maker() as verify_session:
        ticks = (
            await verify_session.execute(
                select(QueueEvent)
                .where(QueueEvent.lounge_id == lounge_id, QueueEvent.event_type == "sentimentTick")
                .order_by(QueueEvent.ts.asc())
            )
        ).scalars().all()

    assert len(ticks) == len(bodies)
    assert [t.payload["sampleSize"] for t in ticks] == [1, 2, 3, 4, 5]
    assert ticks[-1].payload["rollingScore"] == live_snap.rolling_score
