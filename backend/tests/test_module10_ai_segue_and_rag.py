"""Module 10 Tests: AI DJ Banter & RAG-Grounded Q&A (REQ-006, REQ-036, REQ-037, REQ-040, REQ-059, REQ-067).

Validates:
- Grounded RAG Q&A over track_timeline_events (`sample_credit`, `trivia`, `glossary`) and track acoustic profile.
- Strict machine-readable `sourceEvents` citations containing ONLY events used in the answer.
- Graceful refusal / zero hallucination on unindexed topics (`grounded: False`, `sourceEvents: []`).
- Lounge `ai_verbosity` ('low' | 'normal' | 'high') banter rendering.
- Async LLM timeout & error fallback to deterministic grounded RAG.
- `POST /api/v1/lounges/{id}/ai/qa` contract, RBAC (`assert_lounge_participant`), ended-lounge `409`,
  persistence in `chat_messages` / `queue_events`, `lounge.ai.dj_announcement` broadcast, and `< 3s` P95 latency.
"""

import asyncio
import time
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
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
from app.seeds.seed_data import seed_database
from app.services.rag_generator import (
    MAX_QA_ANSWER_LENGTH,
    RAGStoryteller,
    generate_grounded_banter,
)
from app.services.room_state_manager import room_state_manager

TEST_ACCESS_SECRET = "module10_test_access_secret_key_at_least_32_bytes_long_001"
TEST_REFRESH_SECRET = "module10_test_refresh_secret_key_at_least_32_bytes_long_002"
TEST_SEED_PASSWORD = "TestFixtureSeedPass!2026"


# ==============================================================================
# Unit Tests: RAGStoryteller Grounded Q&A & Anti-Hallucination (REQ-037, REQ-040)
# ==============================================================================

def _sample_track_dict() -> dict:
    return {
        "id": "t_2003",
        "title": "Solar Flare",
        "artist": "Nova Circuit",
        "duration_seconds": 204,
        "bpm": 128.0,
        "camelot_key": "9A",
        "energy": 0.82,
        "valence": 0.70,
        "timeline_events": [
            {
                "id": "evt_5543",
                "ts_seconds": 15,
                "event_type": "trivia",
                "text_body": "Produced during an all-night session in Berlin.",
            },
            {
                "id": "evt_5544",
                "ts_seconds": 75,
                "event_type": "glossary",
                "text_body": "Uses sidechain compression triggered by a 909 kick drum.",
            },
        ],
    }


def test_rag_qa_answers_sample_credit_with_exact_citation():
    """Asking about a sample cites ONLY the sample_credit event ID."""
    storyteller = RAGStoryteller()
    track = {
        "id": "t_2001",
        "title": "Night Drive",
        "artist": "Nova Circuit",
        "bpm": 124.0,
        "camelot_key": "8A",
        "timeline_events": [
            {
                "id": "evt_5541",
                "event_type": "sample_credit",
                "text_body": "Vocal chop sampled from a 1981 soul record.",
            },
            {
                "id": "evt_extra",
                "event_type": "trivia",
                "text_body": "Mixed in London on analog outboard gear.",
            },
        ],
    }

    res = storyteller.answer_question("Where is this sample from?", track)
    assert res.grounded is True
    assert res.track_id == "t_2001"
    assert res.source_events == ["evt_5541"]
    assert "1981 soul record" in res.answer
    assert "London" not in res.answer


def test_rag_qa_answers_trivia_and_glossary_selectively():
    """Trivia and glossary queries each cite only the relevant timeline event."""
    storyteller = RAGStoryteller()
    track = _sample_track_dict()

    trivia_res = storyteller.answer_question("Any trivia about how this track was produced?", track)
    assert trivia_res.grounded is True
    assert trivia_res.source_events == ["evt_5543"]
    assert "Berlin" in trivia_res.answer

    glossary_res = storyteller.answer_question("What is sidechain compression here?", track)
    assert glossary_res.grounded is True
    assert glossary_res.source_events == ["evt_5544"]
    assert "909 kick drum" in glossary_res.answer
    assert "Berlin" not in glossary_res.answer


def test_rag_qa_answers_verified_acoustic_and_track_metadata():
    """Questions about BPM, Camelot key, energy, duration, or artist use verified profile data."""
    storyteller = RAGStoryteller()
    track = _sample_track_dict()

    res = storyteller.answer_question("What BPM and Camelot key is this track?", track)
    assert res.grounded is True
    assert res.source_events == []
    assert "128 BPM" in res.answer
    assert "9A" in res.answer

    artist_res = storyteller.answer_question("Who is the artist?", track)
    assert artist_res.grounded is True
    assert "Nova Circuit" in artist_res.answer


def test_rag_qa_refuses_unindexed_topics_without_hallucinating():
    """REQ-040: Questions on unindexed topics return grounded=False, sourceEvents=[], and refuse gracefully."""
    storyteller = RAGStoryteller()
    track = _sample_track_dict()

    unindexed_questions = [
        "Which Grammy awards did this song win?",
        "What did the singer eat for breakfast?",
        "Which movie soundtrack featured this track?",
        "Where is this sample from?",  # t_2003 has no sample_credit event
    ]
    for q in unindexed_questions:
        res = storyteller.answer_question(q, track)
        assert res.grounded is False, f"Expected refusal for unindexed question: {q}"
        assert res.source_events == []
        assert "don't have ingested metadata" in res.answer.lower()


def test_rag_qa_refuses_adversarial_overlap_and_unindexed_topics():
    """Adversarial generic-word overlaps and unindexed topics refuse unless the source directly supports the fact."""
    storyteller = RAGStoryteller()
    track_with_record = {
        "id": "t_2001",
        "title": "Night Drive",
        "artist": "Nova Circuit",
        "bpm": 124.0,
        "camelot_key": "8A",
        "timeline_events": [
            {
                "id": "evt_5541",
                "event_type": "sample_credit",
                "text_body": "Vocal chop sampled from a 1981 soul record.",
            }
        ],
    }
    for q in (
        "Did this record win a Grammy?",
        "What year was this record released?",
        "How many copies did this record sell?",
    ):
        res = storyteller.answer_question(q, track_with_record)
        assert res.grounded is False, f"Expected refusal for adversarial prompt: {q}"
        assert res.source_events == []

    track_studio = _sample_track_dict()
    for q in (
        "How much did the studio cost?",
        "How fast did this album sell?",
        "How long was the concert tour?",
        "What is the meaning of life?",
        "Explain why the sky is blue",
    ):
        res = storyteller.answer_question(q, track_studio)
        assert res.grounded is False, f"Expected refusal for adversarial prompt: {q}"
        assert res.source_events == []

    # Positive check: when ingested metadata genuinely mentions a Grammy, it IS matched
    track_with_grammy = {
        "id": "t_grammy",
        "title": "Gold Cut",
        "artist": "Nova Circuit",
        "timeline_events": [
            {
                "id": "evt_grammy",
                "event_type": "trivia",
                "text_body": "Won the 2024 Grammy for Best Electronic Track.",
            }
        ],
    }
    res_supported = storyteller.answer_question("Did this record win a Grammy?", track_with_grammy)
    assert res_supported.grounded is True
    assert res_supported.source_events == ["evt_grammy"]


def test_rag_qa_respects_verbosity_modes():
    """Q&A phrasing adapts to 'low' | 'normal' | 'high' verbosity while preserving identical sourceEvents."""
    storyteller = RAGStoryteller()
    track = _sample_track_dict()

    low = storyteller.answer_question("What is sidechain compression?", track, verbosity="low")
    norm = storyteller.answer_question("What is sidechain compression?", track, verbosity="normal")
    high = storyteller.answer_question("What is sidechain compression?", track, verbosity="high")

    assert low.source_events == norm.source_events == high.source_events == ["evt_5544"]
    assert low.grounded is norm.grounded is high.grounded is True
    assert len(low.answer) < len(norm.answer) < len(high.answer)
    assert "909 kick drum" in low.answer
    assert "909 kick drum" in high.answer


def test_banter_respects_verbosity_modes_and_single_citation():
    """Verbosity ('low' | 'normal' | 'high') changes phrasing while preserving single exact citation."""
    curr = {"id": "t_1", "title": "Night Drive", "artist": "Nova Circuit", "camelot_key": "8A", "bpm": 124.0}
    sel = {
        "id": "t_2",
        "title": "Solar Flare",
        "artist": "Nova Circuit",
        "camelot_key": "9A",
        "bpm": 128.0,
        "timeline_events": [
            {"id": "evt_triv", "event_type": "trivia", "text_body": "Session in Berlin."},
            {"id": "evt_samp", "event_type": "sample_credit", "text_body": "1979 funk bassline."},
        ],
    }
    reason = {"bpmDeltaPct": 3.2, "camelotRelation": "adjacent", "tempoMode": "standard"}

    low_script, low_evts = generate_grounded_banter(curr, sel, reason, sentiment_score=0.8, verbosity="low")
    norm_script, norm_evts = generate_grounded_banter(curr, sel, reason, sentiment_score=0.8, verbosity="normal")
    high_script, high_evts = generate_grounded_banter(curr, sel, reason, sentiment_score=0.8, verbosity="high")

    assert low_evts == norm_evts == high_evts == ["evt_samp"]
    assert "1979 funk bassline." in low_script
    assert "1979 funk bassline." in norm_script
    assert "1979 funk bassline." in high_script
    assert len(low_script) < len(high_script)
    assert "128 BPM" in high_script


async def test_rag_qa_async_llm_timeout_and_error_fallback():
    """LLM timeout (> timeout budget) or runtime error falls back cleanly to deterministic grounded RAG."""
    track = _sample_track_dict()

    async def slow_llm(question: str, context: dict) -> str:
        await asyncio.sleep(0.5)
        return "Should time out"

    storyteller_timeout = RAGStoryteller(llm_timeout_seconds=0.05, llm_callable=slow_llm)
    t0 = time.perf_counter()
    res_timeout = await storyteller_timeout.answer_question_async("What is sidechain compression?", track)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.4
    assert res_timeout.grounded is True
    assert res_timeout.source_events == ["evt_5544"]
    assert "909 kick drum" in res_timeout.answer

    async def failing_llm(question: str, context: dict) -> str:
        raise RuntimeError("Upstream LLM unavailable")

    storyteller_err = RAGStoryteller(llm_timeout_seconds=0.2, llm_callable=failing_llm)
    res_err = await storyteller_err.answer_question_async("Any trivia about Berlin?", track)
    assert res_err.grounded is True
    assert res_err.source_events == ["evt_5543"]


async def test_rag_qa_async_llm_success_validation_length_and_skip():
    """Verify LLM success sanitization, ungrounded/overlength fallback, and skip on ungrounded refusal."""
    track = _sample_track_dict()

    # 1. Valid grounded LLM output is sanitized and returned with citations
    async def good_llm(question: str, context: dict) -> str:
        return "<b>Solar Flare</b> uses sidechain compression triggered by a 909 kick drum."

    st_good = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=good_llm)
    res_good = await st_good.answer_question_async("What is sidechain compression?", track)
    assert res_good.grounded is True
    assert res_good.source_events == ["evt_5544"]
    assert "<b>" not in res_good.answer
    assert "909 kick drum" in res_good.answer

    # 2. Hallucinated / ungrounded LLM output (omits cited facts) falls back to deterministic answer
    async def hallucinating_llm(question: str, context: dict) -> str:
        return "It was recorded underwater in Antarctica with dolphins."

    st_hall = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=hallucinating_llm)
    res_hall = await st_hall.answer_question_async("What is sidechain compression?", track)
    assert res_hall.grounded is True
    assert res_hall.source_events == ["evt_5544"]
    assert "Antarctica" not in res_hall.answer
    assert "909 kick drum" in res_hall.answer

    # 3. Over-length LLM output (> MAX_QA_ANSWER_LENGTH) falls back to deterministic answer
    async def verbose_llm(question: str, context: dict) -> str:
        return ("Uses sidechain compression triggered by a 909 kick drum. " * 25).strip()

    assert len(await verbose_llm("", {})) > MAX_QA_ANSWER_LENGTH
    st_long = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=verbose_llm)
    res_long = await st_long.answer_question_async("What is sidechain compression?", track)
    assert res_long.grounded is True
    assert len(res_long.answer) <= MAX_QA_ANSWER_LENGTH
    assert res_long.source_events == ["evt_5544"]

    # 4. LLM is skipped entirely when deterministic result is ungrounded
    called = False

    async def should_not_run(question: str, context: dict) -> str:
        nonlocal called
        called = True
        return "Fabricated Grammy win"

    st_skip = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=should_not_run)
    res_skip = await st_skip.answer_question_async("Which Grammy awards did this song win?", track)
    assert called is False
    assert res_skip.grounded is False
    assert res_skip.source_events == []

    # 5. Single inflected-stem overlap ("triggered") must NOT count as 2 matches and bypass validation
    async def single_stem_bypass_llm(question: str, context: dict) -> str:
        return "It triggered a massive wave of lawsuits in 1995."

    st_stem = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=single_stem_bypass_llm)
    res_stem = await st_stem.answer_question_async("What is sidechain compression?", track)
    assert res_stem.grounded is True
    assert res_stem.source_events == ["evt_5544"]
    assert "lawsuits" not in res_stem.answer
    assert "909 kick drum" in res_stem.answer

    # 6. Profile-grounded LLM answers: wrong BPM (128 -> 95) or wrong Camelot key (9A -> 4B) fall back; accurate passes
    async def wrong_bpm_llm(question: str, context: dict) -> str:
        return "Solar Flare by Nova Circuit runs at 95 BPM in key 9A."

    st_wrong_bpm = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=wrong_bpm_llm)
    res_wrong_bpm = await st_wrong_bpm.answer_question_async("What BPM and Camelot key is this track?", track)
    assert res_wrong_bpm.grounded is True
    assert "128 BPM" in res_wrong_bpm.answer
    assert "95 BPM" not in res_wrong_bpm.answer

    async def wrong_key_llm(question: str, context: dict) -> str:
        return "Solar Flare is 128 BPM and sits in Camelot key 4B."

    st_wrong_key = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=wrong_key_llm)
    res_wrong_key = await st_wrong_key.answer_question_async("What BPM and Camelot key is this track?", track)
    assert res_wrong_key.grounded is True
    assert "9A" in res_wrong_key.answer
    assert "4B" not in res_wrong_key.answer

    async def accurate_profile_llm(question: str, context: dict) -> str:
        return "Solar Flare cruises at 128 BPM in Camelot key 9A."

    st_acc_profile = RAGStoryteller(llm_timeout_seconds=0.5, llm_callable=accurate_profile_llm)
    res_acc_profile = await st_acc_profile.answer_question_async("What BPM and Camelot key is this track?", track)
    assert res_acc_profile.grounded is True
    assert res_acc_profile.answer == "Solar Flare cruises at 128 BPM in Camelot key 9A."


# ==============================================================================
# API Integration Tests: POST /api/v1/lounges/{id}/ai/qa & Persistence/Broadcast
# ==============================================================================

@pytest.fixture
async def rag_db_engine() -> AsyncEngine:
    """Isolated in-memory database seeded with catalog tracks and accounts."""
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
def clean_cache():
    room_state_manager.clear_cache_for_testing()
    yield
    room_state_manager.clear_cache_for_testing()


@pytest.fixture
def rag_settings() -> Settings:
    return Settings(
        _env_file=None,
        APP_NAME="AI DJ Studio Module 10 RAG Test",
        APP_ENV="testing",
        JWT_SECRET_KEY=TEST_ACCESS_SECRET,
        JWT_REFRESH_SECRET_KEY=TEST_REFRESH_SECRET,
    )


@pytest.fixture
def client(
    rag_db_engine: AsyncEngine,
    rag_settings: Settings,
) -> TestClient:
    app = create_app(settings_override=rag_settings)
    return TestClient(app, raise_server_exceptions=False)


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": TEST_SEED_PASSWORD},
    )
    assert res.status_code == 200, res.text
    return res.json()["accessToken"]


def _create_lounge(
    client: TestClient,
    host_token: str,
    seed_track: str = "t_2001",
    ai_verbosity: str = "normal",
) -> tuple[str, str]:
    res = client.post(
        "/api/v1/lounges",
        json={
            "seedTrackId": seed_track,
            "vibeProfile": "Deep House Sunset",
            "maxParticipants": 40,
            "bpmTolerancePct": 8.0,
            "soundclashEnabled": True,
            "aiVerbosity": ai_verbosity,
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


def test_api_qa_grounded_sample_question_on_active_track(client: TestClient):
    """POST /api/v1/lounges/{id}/ai/qa returns grounded answer citing evt_5541 for active track t_2001."""
    host_token = _login(client, "host@spotify-intern.local")
    listener_token = _login(client, "listener@spotify-intern.local")
    lounge_id, invite_code = _create_lounge(client, host_token, seed_track="t_2001")
    _join_lounge(client, invite_code, listener_token)

    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?"},
        headers={"Authorization": f"Bearer {listener_token}"},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["trackId"] == "t_2001"
    assert data["grounded"] is True
    assert data["sourceEvents"] == ["evt_5541"]
    assert "1981 soul record" in data["answer"]
    assert data["generatedAt"].endswith("Z")


def test_api_qa_explicit_track_id_and_unindexed_refusal(client: TestClient):
    """Explicit trackId answers glossary query selectively and refuses unindexed topic cleanly."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_lounge(client, host_token, seed_track="t_2001")

    res_glossary = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Explain the sidechain compression used here", "trackId": "t_2003"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_glossary.status_code == 200, res_glossary.text
    g_data = res_glossary.json()
    assert g_data["trackId"] == "t_2003"
    assert g_data["grounded"] is True
    assert g_data["sourceEvents"] == ["evt_5544"]
    assert "909 kick drum" in g_data["answer"]

    res_unindexed = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Which Grammy award did this track win?", "trackId": "t_2003"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_unindexed.status_code == 200, res_unindexed.text
    u_data = res_unindexed.json()
    assert u_data["trackId"] == "t_2003"
    assert u_data["grounded"] is False
    assert u_data["sourceEvents"] == []


async def test_api_qa_and_segue_persist_chat_messages_and_queue_events(
    client: TestClient,
    rag_db_engine: AsyncEngine,
):
    """Verify ai_answer/dj_announcement persist in chat_messages and ai_qa/segue persist in queue_events."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_lounge(client, host_token, seed_track="t_2001", ai_verbosity="high")

    qa_res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert qa_res.status_code == 200, qa_res.text

    segue_res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2003"]},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert segue_res.status_code == 200, segue_res.text
    assert "128 BPM" in segue_res.json()["transitionScript"]  # high verbosity honored

    session_maker = create_session_maker(rag_db_engine)
    async with session_maker() as session:
        msgs = (
            await session.execute(
                select(ChatMessage).where(ChatMessage.lounge_id == lounge_id)
            )
        ).scalars().all()
        msg_by_type = {m.msg_type: m for m in msgs}
        assert "ai_answer" in msg_by_type
        assert msg_by_type["ai_answer"].source_events == ["evt_5541"]
        assert msg_by_type["ai_answer"].user_id is None

        assert "dj_announcement" in msg_by_type
        assert msg_by_type["dj_announcement"].source_events == ["evt_5543"]
        assert msg_by_type["dj_announcement"].user_id is None

        events = (
            await session.execute(
                select(QueueEvent).where(QueueEvent.lounge_id == lounge_id)
            )
        ).scalars().all()
        event_types = {e.event_type for e in events}
        assert "ai_qa" in event_types
        assert "segue" in event_types


def test_api_qa_broadcasts_dj_announcement_and_isolates_ws_errors(client: TestClient):
    """POST /ai/qa emits lounge.ai.dj_announcement envelope and succeeds even if broadcast raises."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_lounge(client, host_token, seed_track="t_2001")

    with patch(
        "app.services.lounge_service.connection_manager.broadcast",
        new_callable=AsyncMock,
    ) as mock_broadcast:
        res = client.post(
            f"/api/v1/lounges/{lounge_id}/ai/qa",
            json={"question": "Where is this sample from?"},
            headers={"Authorization": f"Bearer {host_token}"},
        )
        assert res.status_code == 200, res.text
        mock_broadcast.assert_awaited_once()
        b_lounge_id, envelope = mock_broadcast.call_args.args
        assert b_lounge_id == lounge_id
        assert envelope["event"] == "lounge.ai.dj_announcement"
        assert envelope["loungeId"] == lounge_id
        assert envelope["payload"]["relatedTrackId"] == "t_2001"
        assert envelope["payload"]["sourceEvents"] == ["evt_5541"]
        assert "1981 soul record" in envelope["payload"]["text"]

    # Broadcast failure must not fail committed HTTP response and logs WARNING with loungeId context
    with (
        patch(
            "app.services.lounge_service.connection_manager.broadcast",
            new_callable=AsyncMock,
            side_effect=RuntimeError("Socket closed"),
        ),
        patch("app.services.lounge_service.logger.warning") as mock_warn,
    ):
        res_err = client.post(
            f"/api/v1/lounges/{lounge_id}/ai/qa",
            json={"question": "Where is this sample from?"},
            headers={"Authorization": f"Bearer {host_token}"},
        )
        assert res_err.status_code == 200, res_err.text
        mock_warn.assert_called_once()
        _, kwargs = mock_warn.call_args
        assert kwargs["extra"]["loungeId"] == lounge_id
        assert "Socket closed" in kwargs["extra"]["error"]


async def test_api_qa_ungrounded_refusal_is_private_not_broadcast_or_chat_persisted(
    client: TestClient,
    rag_db_engine: AsyncEngine,
):
    """Ungrounded refusals return privately with analytics QueueEvent only — no room ChatMessage or WS broadcast."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_lounge(client, host_token, seed_track="t_2001")

    with patch(
        "app.services.lounge_service.connection_manager.broadcast",
        new_callable=AsyncMock,
    ) as mock_broadcast:
        res = client.post(
            f"/api/v1/lounges/{lounge_id}/ai/qa",
            json={"question": "Did this record win a Grammy?"},
            headers={"Authorization": f"Bearer {host_token}"},
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["grounded"] is False
        assert data["sourceEvents"] == []
        mock_broadcast.assert_not_awaited()

    session_maker = create_session_maker(rag_db_engine)
    async with session_maker() as session:
        msgs = (
            await session.execute(
                select(ChatMessage).where(
                    ChatMessage.lounge_id == lounge_id,
                    ChatMessage.msg_type == "ai_answer",
                )
            )
        ).scalars().all()
        assert msgs == []

        qa_events = (
            await session.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == lounge_id,
                    QueueEvent.event_type == "ai_qa",
                )
            )
        ).scalars().all()
        assert len(qa_events) == 1
        assert qa_events[0].payload["grounded"] is False


async def test_api_qa_removed_member_and_no_current_track_and_validation_edges(
    client: TestClient,
    rag_db_engine: AsyncEngine,
):
    """Verify removed member (403 USER_REMOVED), no current track (404 NO_CURRENT_TRACK), >500-char question, and blank trackId."""
    host_token = _login(client, "host@spotify-intern.local")
    listener_token = _login(client, "listener@spotify-intern.local")
    lounge_id, invite_code = _create_lounge(client, host_token, seed_track="t_2001")
    _join_lounge(client, invite_code, listener_token)

    # Validation: >500-char question and blank trackId
    res_long = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "q" * 501},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_long.status_code == 400
    assert res_long.json()["error"]["code"] == "VALIDATION_ERROR"

    res_blank_tid = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?", "trackId": "   "},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_blank_tid.status_code == 400
    assert res_blank_tid.json()["error"]["code"] == "VALIDATION_ERROR"

    # Host removes listener -> listener receives 403 USER_REMOVED
    mod_res = client.post(
        f"/api/v1/lounges/{lounge_id}/moderation",
        json={"action": "remove", "targetUserId": "u_502"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert mod_res.status_code == 200, mod_res.text

    res_removed = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?"},
        headers={"Authorization": f"Bearer {listener_token}"},
    )
    assert res_removed.status_code == 403
    assert res_removed.json()["error"]["code"] == "USER_REMOVED"

    # Clear active track -> omitted trackId returns 404 NO_CURRENT_TRACK
    session_maker = create_session_maker(rag_db_engine)
    async with session_maker() as session:
        await session.execute(
            update(DJLounge).where(DJLounge.id == lounge_id).values(current_track_id=None)
        )
        await session.commit()
    room_state_manager.clear_cache_for_testing()

    res_no_track = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_no_track.status_code == 404
    assert res_no_track.json()["error"]["code"] == "NO_CURRENT_TRACK"


def test_api_qa_validation_auth_not_found_and_ended_lounge(client: TestClient):
    """Verify 400 validation, 401 unauthenticated, 403 cross-lounge RBAC, 404 not found, and 409 ended lounge."""
    host_token = _login(client, "host@spotify-intern.local")
    listener_token = _login(client, "listener@spotify-intern.local")
    codj_token = _login(client, "codj@spotify-intern.local")
    admin_token = _login(client, "admin@spotify-intern.local")

    lounge_id, _ = _create_lounge(client, host_token, seed_track="t_2001")

    # 401 unauthenticated
    res_401 = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?"},
    )
    assert res_401.status_code == 401

    # 400 empty / whitespace / HTML-only question
    for bad_q in ("", "   ", "<b></b>"):
        res_400 = client.post(
            f"/api/v1/lounges/{lounge_id}/ai/qa",
            json={"question": bad_q},
            headers={"Authorization": f"Bearer {host_token}"},
        )
        assert res_400.status_code == 400
        assert res_400.json()["error"]["code"] == "VALIDATION_ERROR"

    # 403 non-member listener and non-member global co_dj
    for tok in (listener_token, codj_token):
        res_403 = client.post(
            f"/api/v1/lounges/{lounge_id}/ai/qa",
            json={"question": "Where is this sample from?"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert res_403.status_code == 403
        assert res_403.json()["error"]["code"] == "NOT_LOUNGE_MEMBER"

    # 403 non-member global host against another lounge owned by admin
    admin_lounge_id, _ = _create_lounge(client, admin_token, seed_track="t_2001")
    res_host_403 = client.post(
        f"/api/v1/lounges/{admin_lounge_id}/ai/qa",
        json={"question": "Where is this sample from?"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_host_403.status_code == 403
    assert res_host_403.json()["error"]["code"] == "NOT_LOUNGE_MEMBER"

    # 404 nonexistent lounge and nonexistent track
    res_404_lounge = client.post(
        "/api/v1/lounges/missing_lounge_999/ai/qa",
        json={"question": "Where is this sample from?"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_404_lounge.status_code == 404
    assert res_404_lounge.json()["error"]["code"] == "LOUNGE_NOT_FOUND"

    res_404_track = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?", "trackId": "t_missing_999"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_404_track.status_code == 404
    assert res_404_track.json()["error"]["code"] == "TRACK_NOT_FOUND"

    # 409 ended lounge
    assert client.post(
        f"/api/v1/lounges/{lounge_id}/start",
        headers={"Authorization": f"Bearer {host_token}"},
    ).status_code == 200
    assert client.post(
        f"/api/v1/lounges/{lounge_id}/end",
        headers={"Authorization": f"Bearer {host_token}"},
    ).status_code == 200
    res_409 = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/qa",
        json={"question": "Where is this sample from?"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_409.status_code == 409
    assert res_409.json()["error"]["code"] == "LOUNGE_ENDED"


def test_api_qa_and_segue_p95_latency_under_3_seconds(client: TestClient):
    """REQ-006: P95 latency for AI DJ Q&A and segue generation stays well under 3.0 seconds."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_lounge(client, host_token, seed_track="t_2001")

    latencies: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        r1 = client.post(
            f"/api/v1/lounges/{lounge_id}/ai/qa",
            json={"question": "Where is this sample from?"},
            headers={"Authorization": f"Bearer {host_token}"},
        )
        latencies.append(time.perf_counter() - t0)
        assert r1.status_code == 200

        t1 = time.perf_counter()
        r2 = client.post(
            f"/api/v1/lounges/{lounge_id}/ai/segue",
            json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2003", "t_2004"]},
            headers={"Authorization": f"Bearer {host_token}"},
        )
        latencies.append(time.perf_counter() - t1)
        assert r2.status_code == 200

    latencies.sort()
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert p95 < 3.0, f"Expected P95 latency < 3.0s (REQ-006), got {p95:.3f}s"
