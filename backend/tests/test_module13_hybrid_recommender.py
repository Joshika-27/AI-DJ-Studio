"""Module 13 Backend Phase 1 Tests: Hybrid Recommendation Engine (REQ-010, REQ-044, REQ-047).

Covers:
1. 5D acoustic vector encoding (circular Camelot key proximity), 80% completion alignment across
   evaluator and training weights/signals, accurate Camelot mode ('A'/'B') display, and skip-only user handling.
2. Strict chronological 70/30 per-user split with zero data leakage, repeated-track exclusion,
   cross-user D_test isolation, and evaluator input guardrails (k >= 1, 0 < train_ratio < 1).
3. Transparent offline Precision@5 evaluation:
   - Real empty/unseeded-interactions DB honestly returns meanPrecisionAt5=0.0, passed=False (zero fabrication).
   - Realistic 72-track, 18-user overlapping-sub-genre benchmark with intra-neighborhood unseen distractors
     and globally chronological train->test timestamps: proves Content-Only is non-trivially challenged while
     Hybrid achieves Mean Precision@5 >= 0.60 and strictly outperforms Content-Only (both unit & DB API).
4. Cold-Start calibration, monotonicity (no warm-vs-cold score inversion), User Cold-Start via genreAffinity
   and live-lounge vibeProfile (for listeners/Co-DJs, excluding ended lounges), and Track Cold-Start.
5. Live-lounge interaction ingestion (WebSocket presence enrichment), dynamic online updates (REQ-047),
   coListenedWith validation, and collaborative graph poisoning prevention.
6. REST schema validation (extra="forbid", 400/404) and 4-role RBAC (401 unauthenticated,
   403 for listener/co_dj on /recommendations/evaluate, 200 for host/admin).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.security import hash_password
from app.db.base import utc_now
from app.db.session import (
    configure_database,
    create_session_maker,
    drop_db,
    init_db,
)
from app.main import create_app
from app.models.interaction import Interaction
from app.models.track import Track
from app.models.user import User
from app.seeds.seed_data import seed_database
from app.services.recommendation.evaluator import (
    chronological_train_test_split,
    evaluate_hybrid_recommender,
    is_relevant_interaction,
)
from app.services.recommendation.hybrid_recommender import (
    TRACK_COLD_START_PRIOR_SCALE,
    HybridRecommenderModel,
    InteractionRecord,
    TrackRecord,
    UserProfileInput,
    cosine_similarity_unit,
    encode_track_vector,
    interaction_positive_signal,
    interaction_profile_weight,
)
from app.services.room_state_manager import room_state_manager
from app.services.sentiment_engine import sentiment_engine
from app.services.soundclash_service import soundclash_service
from app.websocket.connection_manager import connection_manager

TEST_ACCESS_SECRET = "module13_p1_test_access_secret_key_at_least_32_bytes_001"
TEST_REFRESH_SECRET = "module13_p1_test_refresh_secret_key_at_least_32_bytes_002"
TEST_SEED_PASSWORD = "TestFixtureSeedPass!2026"


# ==============================================================================
# Fixtures & Helpers
# ==============================================================================


@pytest.fixture
async def rec_db_engine() -> AsyncEngine:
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
    yield
    soundclash_service.clear_for_testing()
    room_state_manager.clear_cache_for_testing()
    connection_manager.clear_for_testing()
    sentiment_engine.clear_for_testing()


@pytest.fixture
def rec_settings() -> Settings:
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


def _build_realistic_overlapping_benchmark() -> Tuple[
    List[TrackRecord],
    List[InteractionRecord],
    Dict[str, UserProfileInput],
]:
    """Build a realistic, non-trivial 72-track, 18-user synthetic evaluation benchmark.

    Design properties (not artificially easy):
    - 3 broad acoustic neighborhoods, each split into 2 acoustically OVERLAPPING sub-tastes
      (6 sub-tastes x 12 tracks = 72 tracks):
      1. Club Electronic (124-128 BPM, keys 8A/9A/8B, energy 0.81-0.89, valence 0.64-0.73):
         - `edm` (12 tracks) & `techno` (12 tracks) share the EXACT same acoustic region!
      2. Groove / Funk (115-120 BPM, keys 11B/12B/1B, energy 0.70-0.79, valence 0.78-0.87):
         - `disco` (12 tracks) & `funk` (12 tracks) share the EXACT same acoustic region!
      3. Downtempo / Chill (87-94 BPM, keys 2A/3A/4A/3B, energy 0.30-0.41, valence 0.40-0.49):
         - `lofi` (12 tracks) & `ambient` (12 tracks) share the EXACT same acoustic region!
    - For every user in sub-taste A (e.g. `edm`), sibling sub-taste B (`techno`) supplies 9-12
      unseen, acoustically near-identical NON-RELEVANT distractor tracks. Content-only similarity
      alone cannot cleanly separate A from B, so collaborative co-listening genuinely matters.
    - Globally chronological split:
      - ALL D_train interactions across ALL 18 users occur during Day 1-3 (2026-11-01..2026-11-03),
        with co-listening peers sharing simultaneous lounge timestamps.
      - ALL D_test interactions across ALL 18 users occur during Day 5-6 (2026-11-05..2026-11-06),
        strictly AFTER every user's D_train window (`max(D_train) < min(D_test)`).
    - Each user has 20 interactions -> exact 70/30 split = 14 train / 6 test:
      - D_train (14): 7 positive own-sub-taste tracks + 3 early skips from overlapping sibling
        sub-taste + 3 early skips from distant neighborhoods + 1 cross-taste positive (noise).
      - D_test (6): 5 strictly unseen relevant own-sub-taste tracks + 1 strictly unseen early skip
        from overlapping sibling sub-taste.
    """
    neighborhood_specs = {
        "club": {
            "subs": ("edm", "techno"),
            "keys": ["8A", "9A", "8B", "9A", "8A", "9A", "8B", "8A", "9A", "8A", "9A", "8B"],
            "bpm_base": 124.0,
            "bpm_span": 5,
            "energy_base": 0.81,
            "valence_base": 0.64,
            "genres": {"edm": ("High-Energy EDM",), "techno": ("Melodic Techno",)},
        },
        "groove": {
            "subs": ("disco", "funk"),
            "keys": ["11B", "12B", "1B", "12B", "11B", "1B", "12B", "11B", "12B", "1B", "11B", "12B"],
            "bpm_base": 115.0,
            "bpm_span": 6,
            "energy_base": 0.70,
            "valence_base": 0.78,
            "genres": {"disco": ("Nu-Disco",), "funk": ("Funk",)},
        },
        "chill": {
            "subs": ("lofi", "ambient"),
            "keys": ["3A", "2A", "4A", "3B", "3A", "2A", "3A", "4A", "3B", "3A", "2A", "3A"],
            "bpm_base": 87.0,
            "bpm_span": 7,
            "energy_base": 0.30,
            "valence_base": 0.40,
            "genres": {"lofi": ("Lo-Fi Chill",), "ambient": ("Ambient",)},
        },
    }

    sub_tracks: Dict[str, List[TrackRecord]] = {}
    tracks: List[TrackRecord] = []
    for n_name, spec in neighborhood_specs.items():
        for s_idx, sub in enumerate(spec["subs"]):
            sub_list: List[TrackRecord] = []
            for i in range(12):
                # Slight interleaved jitter inside the EXACT same acoustic box so both sibling
                # sub-tastes overlap heavily in 5D acoustic vector space.
                jitter_idx = (i + s_idx * 2) % 12
                tr = TrackRecord(
                    id=f"ev_{sub}_{i + 1:02d}",
                    title=f"{sub.upper()} Cut {i + 1}",
                    artist=f"{sub.title()} Artist {(i % 4) + 1}",
                    duration_seconds=195 + (i % 4) * 5,
                    bpm=spec["bpm_base"] + (jitter_idx % spec["bpm_span"]) + (0.2 if s_idx == 1 else 0.0),
                    camelot_key=spec["keys"][jitter_idx],
                    energy=round(spec["energy_base"] + (jitter_idx % 5) * 0.02, 3),
                    valence=round(spec["valence_base"] + (jitter_idx % 4) * 0.025, 3),
                )
                sub_list.append(tr)
            sub_tracks[sub] = sub_list
            tracks.extend(sub_list)

    all_subs = ["edm", "techno", "disco", "funk", "lofi", "ambient"]
    sibling_map = {
        "edm": "techno",
        "techno": "edm",
        "disco": "funk",
        "funk": "disco",
        "lofi": "ambient",
        "ambient": "lofi",
    }
    genre_map = {
        "edm": ("High-Energy EDM",),
        "techno": ("Melodic Techno",),
        "disco": ("Nu-Disco",),
        "funk": ("Funk",),
        "lofi": ("Lo-Fi Chill",),
        "ambient": ("Ambient",),
    }

    train_base = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
    test_base = datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)

    interactions: List[InteractionRecord] = []
    profiles: Dict[str, UserProfileInput] = {}
    seq = 0

    for s_pos, sub in enumerate(all_subs):
        own = sub_tracks[sub]
        sib = sub_tracks[sibling_map[sub]]
        distant_subs = [x for x in all_subs if x not in (sub, sibling_map[sub])]
        distant = [tr for d in distant_subs for tr in sub_tracks[d]]

        uids = [f"u_eval_{sub}_{u + 1}" for u in range(3)]
        for u_idx, uid in enumerate(uids):
            profiles[uid] = UserProfileInput(user_id=uid, genre_affinity=genre_map[sub])
            peers = tuple(p for p in uids if p != uid)

            # Rotate own-sub-taste tracks so peers cover each user's 5 unseen test tracks in D_train
            shift = u_idx * 4
            rotated = own[shift:] + own[:shift]
            train_own = rotated[:7]
            test_own = rotated[7:12]  # 5 strictly unseen relevant tracks

            # Distractors from overlapping sibling sub-taste + distant neighborhoods
            sib_train_skips = [sib[(u_idx * 3 + j) % len(sib)] for j in range(3)]
            sib_test_skip = sib[(u_idx * 3 + 5) % len(sib)]
            distant_skips = [distant[(s_pos * 5 + u_idx * 3 + j) % len(distant)] for j in range(3)]
            # 1 mild cross-taste positive (realistic listening noise)
            noise_pos = distant[(s_pos * 7 + u_idx * 4 + 9) % len(distant)]

            # 14 chronological training interactions (all within Day 1-2, simultaneous peer window)
            train_plan: List[Tuple[TrackRecord, bool, bool, int, Tuple[str, ...]]] = []
            for idx_p, tr in enumerate(train_own):
                liked = idx_p % 2 == 0
                # Partial co-listening: ~70% in shared lounge, ~30% solo listening
                co_set = peers if idx_p % 3 != 2 else ()
                train_plan.append((tr, True, liked, int(tr.duration_seconds * 0.92), co_set))
            for idx_s, sk in enumerate(sib_train_skips):
                train_plan.append((sk, False, False, 14, peers if idx_s == 0 else ()))
            for sk in distant_skips:
                train_plan.append((sk, False, False, 12, ()))
            train_plan.append((noise_pos, True, False, int(noise_pos.duration_seconds * 0.88), ()))

            # Simultaneous lounge timeline per sub-taste (offset only by sub-taste session slot)
            t_train = train_base + timedelta(hours=s_pos * 2)
            for step_i, (tr, completed, liked, played_sec, co_set) in enumerate(train_plan):
                seq += 1
                interactions.append(
                    InteractionRecord(
                        id=f"int_eval_{seq:04d}",
                        user_id=uid,
                        track_id=tr.id,
                        lounge_id=f"lg_eval_{sub}" if co_set else None,
                        played_seconds=played_sec,
                        completed=completed,
                        liked=liked,
                        co_listened_with=co_set,
                        created_at=t_train + timedelta(minutes=step_i * 6),
                    )
                )

            # 6 chronological held-out test interactions (strictly after ALL users' D_train!)
            test_plan: List[Tuple[TrackRecord, bool, bool, int]] = [
                (tr, True, idx_t % 2 == 0, int(tr.duration_seconds * 0.90))
                for idx_t, tr in enumerate(test_own)
            ]
            test_plan.append((sib_test_skip, False, False, 15))

            t_test = test_base + timedelta(hours=s_pos * 2)
            for step_j, (tr, completed, liked, played_sec) in enumerate(test_plan):
                seq += 1
                interactions.append(
                    InteractionRecord(
                        id=f"int_eval_{seq:04d}",
                        user_id=uid,
                        track_id=tr.id,
                        lounge_id=None,
                        played_seconds=played_sec,
                        completed=completed,
                        liked=liked,
                        co_listened_with=(),
                        created_at=t_test + timedelta(minutes=step_j * 6),
                    )
                )

    return tracks, interactions, profiles


# ==============================================================================
# 1. 5D Encoding, 80% Completion Alignment, Camelot Mode & Skip-Only Fallback
# ==============================================================================


def test_1_acoustic_5d_encoding_relevance_and_camelot_mode_hint():
    """Verify circular 5D encoding, 80% completion alignment across training & evaluator, Camelot B display, and skip-only users."""
    t_12a = TrackRecord("t1", "A", "Art", 200, 126.0, "12A", 0.85, 0.70)
    t_1a = TrackRecord("t2", "B", "Art", 200, 126.0, "1A", 0.85, 0.70)
    t_6a = TrackRecord("t3", "C", "Art", 200, 126.0, "6A", 0.85, 0.70)

    v_12a = encode_track_vector(t_12a)
    v_1a = encode_track_vector(t_1a)
    v_6a = encode_track_vector(t_6a)

    assert len(v_12a) == 5
    assert cosine_similarity_unit(v_12a, v_1a) > cosine_similarity_unit(v_12a, v_6a)

    now = utc_now()
    liked_evt = InteractionRecord("i1", "u1", "t1", None, 20, False, True, (), now)
    comp_80 = InteractionRecord("i2", "u1", "t1", None, 160, True, False, (), now)
    comp_79 = InteractionRecord("i3", "u1", "t1", None, 159, True, False, (), now)
    skip_evt = InteractionRecord("i4", "u1", "t1", None, 10, False, False, (), now)

    # Evaluator ground-truth relevance
    assert is_relevant_interaction(liked_evt, 200) is True
    assert is_relevant_interaction(comp_80, 200) is True
    assert is_relevant_interaction(comp_79, 200) is False
    assert is_relevant_interaction(skip_evt, 200) is False

    # Training weights & positive signals MUST align with the same 80% completion threshold!
    assert interaction_profile_weight(liked_evt, 200) == 2.0
    assert interaction_profile_weight(comp_80, 200) == 1.5
    assert interaction_profile_weight(comp_79, 200) == 0.2
    assert interaction_profile_weight(skip_evt, 200) == 0.2

    assert interaction_positive_signal(liked_evt, 200) == 1.0
    assert interaction_positive_signal(comp_80, 200) == 0.95
    assert interaction_positive_signal(comp_79, 200) == 0.0
    assert interaction_positive_signal(skip_evt, 200) == 0.0

    # Major-key ('B') listener gets 'B' in taste hint (not hardcoded 'A')
    t_disco1 = TrackRecord("td1", "Groove 1", "Art", 200, 118.0, "12B", 0.76, 0.84)
    t_disco2 = TrackRecord("td2", "Groove 2", "Art", 200, 118.0, "11B", 0.75, 0.82)
    t_lofi = TrackRecord("tl1", "Chill 1", "Art", 180, 90.0, "3A", 0.34, 0.44)
    m_mode = HybridRecommenderModel().fit(
        [t_disco1, t_disco2, t_lofi],
        [InteractionRecord("im1", "u_major", "td1", None, 190, True, True, (), now)],
    )
    major_recs = m_mode.recommend(UserProfileInput("u_major"), limit=2, exclude_track_ids={"td1"})
    assert major_recs[0].track.id == "td2"
    assert "B / ~118 BPM" in major_recs[0].reason

    # Skip-only user MUST NOT build a positive taste centroid from skipped tracks
    t_lofi2 = TrackRecord("tl2", "Chill 2", "Art", 180, 90.0, "3A", 0.34, 0.44)
    m_skip = HybridRecommenderModel().fit(
        [t_disco1, t_lofi, t_lofi2],
        [InteractionRecord("is1", "u_skipper", "tl1", None, 10, False, False, (), now)],
    )
    skip_recs = m_skip.recommend(
        UserProfileInput("u_skipper", genre_affinity=("Nu-Disco",)),
        limit=2,
        exclude_track_ids=m_skip.get_user_seen_tracks("u_skipper"),
    )
    # Falls back to declared Nu-Disco preference rather than recommending the skipped Lo-Fi genre
    assert skip_recs[0].track.id == "td1"
    assert skip_recs[0].cold_start_mode in ("user_cold_start", "user_and_track_cold_start")


# ==============================================================================
# 2. Chronological Split, Cross-User Leakage Isolation & Evaluator Guardrails
# ==============================================================================


def test_2_chronological_split_zero_leakage_cross_user_and_k_validation():
    """Verify per-user 70/30 split, repeated-track exclusion, cross-user D_test isolation, and k validation."""
    base = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)
    tracks = [
        TrackRecord(f"t_{i}", f"Track {i}", "Art", 200, 124.0 + (i % 3), "8A", 0.80, 0.65)
        for i in range(1, 12)
    ]

    ordered_tracks = ["t_1", "t_2", "t_3", "t_4", "t_5", "t_6", "t_7", "t_1", "t_8", "t_9"]
    raw_events = [
        InteractionRecord(
            id=f"int_{idx:02d}",
            user_id="u_chrono",
            track_id=tid,
            lounge_id=None,
            played_seconds=190,
            completed=True,
            liked=True,
            co_listened_with=(),
            created_at=base + timedelta(minutes=idx * 5),
        )
        for idx, tid in enumerate(ordered_tracks)
    ]
    shuffled = list(reversed(raw_events))

    train, test_by_user = chronological_train_test_split(shuffled, train_ratio=0.70)
    assert len(train) == 7
    assert len(test_by_user["u_chrono"]) == 3
    assert max(e.created_at for e in train) < min(e.created_at for e in test_by_user["u_chrono"])
    assert [e.track_id for e in train] == ["t_1", "t_2", "t_3", "t_4", "t_5", "t_6", "t_7"]
    assert [e.track_id for e in test_by_user["u_chrono"]] == ["t_1", "t_8", "t_9"]

    eval_res = evaluate_hybrid_recommender(tracks=tracks, interactions=shuffled, k=5)
    assert eval_res.evaluatedUserCount == 1
    diag = eval_res.evaluatedUsers[0]
    assert "t_1" not in diag.top5TrackIds
    assert "t_1" not in diag.relevantTrackIds
    assert diag.relevantTrackIds == ["t_8", "t_9"]
    assert set(diag.top5TrackIds).isdisjoint({"t_1", "t_2", "t_3", "t_4", "t_5", "t_6", "t_7"})

    # Cross-user D_test isolation: peer u_peer likes t_10 ONLY in u_peer's held-out D_test (events 8-10).
    # Verify t_10 has 0 training interactions and u_chrono gets NO collaborative signal from u_peer's D_test!
    peer_events = [
        InteractionRecord(
            id=f"p_int_{idx:02d}",
            user_id="u_peer",
            track_id=f"t_{(idx % 5) + 1}" if idx < 7 else "t_10",
            lounge_id="lg_1" if idx >= 7 else None,
            played_seconds=195,
            completed=True,
            liked=True,
            co_listened_with=("u_chrono",) if idx >= 7 else (),
            created_at=base + timedelta(minutes=idx * 5),
        )
        for idx in range(10)
    ]
    combined_train, combined_test = chronological_train_test_split(raw_events + peer_events, train_ratio=0.70)
    assert all(e.track_id != "t_10" for e in combined_train)
    assert any(e.track_id == "t_10" for e in combined_test["u_peer"])

    fitted = HybridRecommenderModel().fit(tracks, combined_train)
    recs_for_u = fitted.recommend(UserProfileInput("u_chrono"), limit=11, exclude_track_ids=fitted.get_user_seen_tracks("u_chrono"))
    t10_rec = next(r for r in recs_for_u if r.track.id == "t_10")
    assert t10_rec.cold_start_mode == "track_cold_start"
    assert t10_rec.collab_score == 0.0

    # Evaluator guardrails: invalid k or train_ratio rejected cleanly
    with pytest.raises(ValueError, match="k must be"):
        evaluate_hybrid_recommender(tracks=tracks, interactions=shuffled, k=0)
    with pytest.raises(ValueError, match="train_ratio"):
        evaluate_hybrid_recommender(tracks=tracks, interactions=shuffled, train_ratio=1.0)


# ==============================================================================
# 3. Transparent Offline Precision@5 Evaluation (Real Empty DB vs. Realistic Benchmark)
# ==============================================================================


def test_3_precision_at_5_real_empty_db_and_realistic_overlapping_benchmark(
    rec_db_engine: AsyncEngine,
    rec_settings: Settings,
):
    """Verify honest 0.0 on real DB (0 interactions) AND non-trivial overlapping benchmark >= 0.60."""
    app = create_app(settings_override=rec_settings)

    # Part A: Real seeded DB (10 tracks, 0 interactions) -> MUST NOT fabricate passing Precision@5!
    with TestClient(app, raise_server_exceptions=False) as client:
        admin_token = _login_as(client, "admin@spotify-intern.local")
        empty_eval = client.get("/api/v1/recommendations/evaluate", headers=_auth(admin_token))
        assert empty_eval.status_code == 200
        body = empty_eval.json()
        assert body["totalInteractions"] == 0
        assert body["evaluatedUserCount"] == 0
        assert body["meanPrecisionAt5"] == 0.0
        assert body["passed"] is False
        assert body["target"] == 0.6
        assert body["evaluatedUsers"] == []

    # Part B: Pure-Python evaluation on realistic 72-track, 18-user overlapping-sub-genre benchmark
    tracks, interactions, profiles = _build_realistic_overlapping_benchmark()

    # Verify global chronological integrity: ALL D_train timestamps strictly precede ALL D_test timestamps
    train_split, test_split = chronological_train_test_split(interactions, train_ratio=0.70)
    max_train_ts = max(e.created_at for e in train_split)
    min_test_ts = min(e.created_at for evts in test_split.values() for e in evts)
    assert max_train_ts < min_test_ts

    report = evaluate_hybrid_recommender(
        tracks=tracks,
        interactions=interactions,
        user_profiles=profiles,
        k=5,
        train_ratio=0.70,
        target=0.60,
    )

    assert report.evaluatedUserCount == 18
    assert report.totalInteractions == len(interactions)
    assert report.trainInteractions + report.testInteractions == report.totalInteractions
    # Prove benchmark is NOT artificially easy: Content-Only cannot trivially score 1.00 on overlapping sub-tastes!
    assert report.contentOnlyPrecisionAt5 < 0.85, (
        f"Benchmark is too easy: contentOnlyPrecisionAt5={report.contentOnlyPrecisionAt5}"
    )
    # Hybrid must beat Content-Only AND exceed the 0.60 PRD target
    assert report.meanPrecisionAt5 >= 0.60, f"Expected Precision@5 >= 0.60, got {report}"
    assert report.meanPrecisionAt5 > report.contentOnlyPrecisionAt5
    assert report.passed is True
    for user_diag in report.evaluatedUsers:
        assert user_diag.trainCount == 14
        assert user_diag.testCount == 6
        assert user_diag.relevantTestCount == 5
        assert len(user_diag.top5TrackIds) == 5
        assert user_diag.precisionAt5 >= 0.60

    # Part C: Persist benchmark into DB alongside the 10 unplayed seed tracks (82 tracks total)
    # and verify GET /api/v1/recommendations/evaluate maintains high Precision@5 with zero cold-track hijacking!
    async def _seed_eval_rows() -> None:
        session_maker = create_session_maker(rec_db_engine)
        pw_hash = hash_password(TEST_SEED_PASSWORD)
        async with session_maker() as s:
            for tr in tracks:
                s.add(
                    Track(
                        id=tr.id,
                        title=tr.title,
                        artist=tr.artist,
                        duration_seconds=tr.duration_seconds,
                        audio_asset_url=f"/assets/audio/{tr.id}.wav",
                        bpm=tr.bpm,
                        camelot_key=tr.camelot_key,
                        energy=tr.energy,
                        valence=tr.valence,
                    )
                )
            for uid, prof in profiles.items():
                s.add(
                    User(
                        id=uid,
                        email=f"{uid}@eval.local",
                        password_hash=pw_hash,
                        display_name=uid,
                        role="listener",
                        preferences={"genreAffinity": list(prof.genre_affinity)},
                    )
                )
            await s.flush()
            for inter in interactions:
                s.add(
                    Interaction(
                        id=inter.id,
                        user_id=inter.user_id,
                        track_id=inter.track_id,
                        lounge_id=None,
                        played_seconds=inter.played_seconds,
                        completed=inter.completed,
                        liked=inter.liked,
                        co_listened_with=list(inter.co_listened_with),
                        created_at=inter.created_at,
                    )
                )
            await s.commit()

    asyncio.run(_seed_eval_rows())

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        api_eval = client.get("/api/v1/recommendations/evaluate", headers=_auth(host_token))
        assert api_eval.status_code == 200
        api_data = api_eval.json()
        assert api_data["evaluatedUserCount"] == 18
        assert api_data["meanPrecisionAt5"] >= 0.60
        assert api_data["meanPrecisionAt5"] > api_data["contentOnlyPrecisionAt5"]
        assert api_data["passed"] is True
        assert api_data["target"] == 0.6
        # Verify calibrated Track Cold-Start prevents unplayed seed tracks from collapsing any user's P@5
        for u_diag in api_data["evaluatedUsers"]:
            assert u_diag["precisionAt5"] >= 0.60, f"Unexpected per-user collapse: {u_diag}"


# ==============================================================================
# 4. Cold-Start Monotonicity, Live Lounge Vibe Fallback & Track Cold-Start
# ==============================================================================


def test_4_cold_start_monotonicity_lounge_vibe_and_track_cold_start(
    rec_db_engine: AsyncEngine,
    rec_settings: Settings,
):
    """Verify cold-start monotonicity, listener live-lounge vibeProfile fallback, and Track Cold-Start."""
    # Part A: Pure-Python monotonicity check (adding positive signals NEVER lowers score below 0-play track!)
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
    t_hist = TrackRecord("t_hist", "Hist", "A", 200, 128.0, "9A", 0.88, 0.75)
    t_peer_like = TrackRecord("t_peer_like", "Peer Like", "A", 200, 128.0, "9A", 0.88, 0.75)
    t_peer_comp = TrackRecord("t_peer_comp", "Peer Comp", "A", 200, 128.0, "9A", 0.88, 0.75)
    t_stranger_like = TrackRecord("t_stranger_like", "Stranger Like", "A", 200, 128.0, "9A", 0.88, 0.75)
    t_cold = TrackRecord("t_cold", "Zero Plays", "A", 200, 128.0, "9A", 0.88, 0.75)
    t_stranger_skip = TrackRecord("t_stranger_skip", "Stranger Skip", "A", 200, 128.0, "9A", 0.88, 0.75)
    t_peer_skip = TrackRecord("t_peer_skip", "Peer Skip", "A", 200, 128.0, "9A", 0.88, 0.75)

    mono_tracks = [t_hist, t_peer_like, t_peer_comp, t_stranger_like, t_cold, t_stranger_skip, t_peer_skip]
    mono_inters = [
        InteractionRecord("m1", "u_t", "t_hist", "lg_m", 195, True, True, ("u_p",), now),
        InteractionRecord("m2", "u_p", "t_peer_like", "lg_m", 195, True, True, ("u_t",), now + timedelta(minutes=1)),
        InteractionRecord("m3", "u_p", "t_peer_comp", "lg_m", 190, True, False, ("u_t",), now + timedelta(minutes=2)),
        InteractionRecord("m4", "u_s", "t_stranger_like", None, 195, True, True, (), now + timedelta(minutes=3)),
        InteractionRecord("m5", "u_s", "t_stranger_skip", None, 10, False, False, (), now + timedelta(minutes=4)),
        InteractionRecord("m6", "u_p", "t_peer_skip", "lg_m", 10, False, False, ("u_t",), now + timedelta(minutes=5)),
    ]
    mono_model = HybridRecommenderModel(alpha=0.55).fit(mono_tracks, mono_inters)

    # Warm-user monotonicity
    warm_scores = {
        r.track.id: r.score
        for r in mono_model.recommend(UserProfileInput("u_t"), limit=10, exclude_track_ids={"t_hist"})
    }
    assert warm_scores["t_peer_like"] >= warm_scores["t_peer_comp"]
    assert warm_scores["t_peer_comp"] > warm_scores["t_stranger_like"]
    assert warm_scores["t_stranger_like"] > warm_scores["t_cold"]
    assert warm_scores["t_cold"] > warm_scores["t_stranger_skip"] > warm_scores["t_peer_skip"]

    # Cold-user monotonicity (liked warm tracks MUST beat 0-play tracks, which MUST beat skipped tracks)
    cold_scores = {
        r.track.id: r.score
        for r in mono_model.recommend(
            UserProfileInput("u_new", genre_affinity=("High-Energy EDM",)),
            limit=10,
        )
    }
    assert cold_scores["t_stranger_like"] > cold_scores["t_cold"] > cold_scores["t_stranger_skip"]

    # Part B: REST API User Cold-Start (genreAffinity + Live Lounge vibeProfile for listener) & Track Cold-Start
    app = create_app(settings_override=rec_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        admin_token = _login_as(client, "admin@spotify-intern.local")
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")

        # 1. Register brand-new listener with empty genreAffinity and connect them to a LIVE Lo-Fi Chill lounge
        reg = client.post(
            "/api/v1/auth/register",
            json={
                "email": "coldstart_vibe@spotify-intern.local",
                "password": "ColdStartUser!2026",
                "displayName": "Live Vibe Newcomer",
            },
        )
        assert reg.status_code == 201
        cold_token = reg.json()["accessToken"]

        # Create & start a live Lo-Fi Chill lounge hosted by u_501
        lg_resp = client.post(
            "/api/v1/lounges",
            headers=_auth(host_token),
            json={
                "seedTrackId": "t_2009",
                "vibeProfile": "Lo-Fi Chill",
                "maxParticipants": 20,
                "bpmTolerancePct": 8,
                "soundclashEnabled": True,
                "aiVerbosity": "normal",
            },
        )
        assert lg_resp.status_code == 201
        lounge_id = lg_resp.json()["loungeId"]
        invite_code = lg_resp.json()["inviteCode"]
        assert client.post(f"/api/v1/lounges/{lounge_id}/start", headers=_auth(host_token)).status_code == 200
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(cold_token)).status_code == 200

        # Record a like on t_2009 (Lo-Fi Rain) so it is a warm Lo-Fi track
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={
                    "trackId": "t_2009",
                    "playedSeconds": 170,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": [],
                },
            ).status_code
            == 201
        )

        # While connected to the live Lo-Fi lounge via WebSocket, cold-start listener receives Lo-Fi Chill recs!
        with client.websocket_connect(f"/ws/lounges/{lounge_id}?token={cold_token}") as ws:
            _snap = ws.receive_json()
            vibe_recs_resp = client.get("/api/v1/recommendations?limit=5", headers=_auth(cold_token))
            assert vibe_recs_resp.status_code == 200
            vibe_recs = vibe_recs_resp.json()["recommendations"]
            assert len(vibe_recs) == 5
            assert vibe_recs[0]["trackId"] == "t_2009"
            assert vibe_recs[0]["coldStartMode"] == "user_cold_start"
            assert "Lo-Fi Chill" in vibe_recs[0]["reason"]

        # 2. Track Cold-Start: warm EDM listener + Admin uploads brand-new EDM track with 0 interactions
        for tid in ("t_2001", "t_2003", "t_2005"):
            assert (
                client.post(
                    "/api/v1/interactions",
                    headers=_auth(listener_token),
                    json={
                        "trackId": tid,
                        "playedSeconds": 195,
                        "completed": True,
                        "liked": True,
                        "coListenedWith": [],
                    },
                ).status_code
                == 201
            )

        upload = client.post(
            "/api/v1/admin/tracks",
            headers=_auth(admin_token),
            json={
                "trackId": "t_new_edm_cold",
                "title": "Brand New Peak Anthem",
                "artist": "Fresh Studio",
                "durationSeconds": 205,
                "audioAssetUrl": "/assets/audio/t_2001.wav",
                "acoustic": {
                    "bpm": 126,
                    "camelotKey": "8A",
                    "energy": 0.84,
                    "valence": 0.70,
                },
                "timeline": [
                    {"ts": 10, "type": "trivia", "text": "Freshly mastered EDM release."}
                ],
            },
        )
        assert upload.status_code == 201

        warm_user_recs = client.get("/api/v1/recommendations?limit=5", headers=_auth(listener_token))
        assert warm_user_recs.status_code == 200
        recs_list = warm_user_recs.json()["recommendations"]
        new_track_rec = next((r for r in recs_list if r["trackId"] == "t_new_edm_cold"), None)
        assert new_track_rec is not None, f"Expected brand-new EDM track in top 5, got {recs_list}"
        assert new_track_rec["coldStartMode"] == "track_cold_start"
        assert new_track_rec["collabScore"] == 0.0
        assert new_track_rec["score"] == round(new_track_rec["contentScore"] * TRACK_COLD_START_PRIOR_SCALE, 4)


# ==============================================================================
# 5. Live-Lounge Enrichment, Dynamic Updates & Poisoning Protection (REQ-047)
# ==============================================================================


def test_5_live_lounge_ingestion_dynamic_updates_and_poisoning_protection(
    rec_db_engine: AsyncEngine,
    rec_settings: Settings,
):
    """Verify live-lounge co-listener enrichment (no 500), dynamic updates, and poisoning prevention."""
    app = create_app(settings_override=rec_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        host_token = _login_as(client, "host@spotify-intern.local")
        listener_token = _login_as(client, "listener@spotify-intern.local")

        # Create & start a real live lounge and join listener u_502
        lg_resp = client.post(
            "/api/v1/lounges",
            headers=_auth(host_token),
            json={
                "seedTrackId": "t_2009",
                "vibeProfile": "Lo-Fi Chill",
                "maxParticipants": 20,
                "bpmTolerancePct": 8,
                "soundclashEnabled": True,
                "aiVerbosity": "normal",
            },
        )
        assert lg_resp.status_code == 201
        lounge_id = lg_resp.json()["loungeId"]
        invite_code = lg_resp.json()["inviteCode"]
        assert client.post(f"/api/v1/lounges/{lounge_id}/start", headers=_auth(host_token)).status_code == 200
        assert client.post(f"/api/v1/lounges/join/{invite_code}", headers=_auth(listener_token)).status_code == 200

        # Initial baseline for u_502 (High-Energy EDM preferences, 0 interactions)
        before_resp = client.get("/api/v1/recommendations?limit=5", headers=_auth(listener_token))
        assert before_resp.status_code == 200
        before_ids = [r["trackId"] for r in before_resp.json()["recommendations"]]

        # Connect BOTH host (u_501) and listener (u_502) to the live lounge WebSocket
        with (
            client.websocket_connect(f"/ws/lounges/{lounge_id}?token={host_token}") as ws_host,
            client.websocket_connect(f"/ws/lounges/{lounge_id}?token={listener_token}") as ws_listener,
        ):
            _ = ws_host.receive_json()
            _ = ws_listener.receive_json()

            # 1. Live-lounge ingestion with EMPTY coListenedWith MUST succeed (201) & auto-enrich live peers!
            host_post_1 = client.post(
                "/api/v1/interactions",
                headers=_auth(host_token),
                json={
                    "trackId": "t_2002",
                    "loungeId": lounge_id,
                    "playedSeconds": 175,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": [],
                },
            )
            assert host_post_1.status_code == 201, host_post_1.text
            assert host_post_1.json()["coListenedWith"] == ["u_502"]

            host_post_2 = client.post(
                "/api/v1/interactions",
                headers=_auth(host_token),
                json={
                    "trackId": "t_2009",
                    "loungeId": lounge_id,
                    "playedSeconds": 175,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": [],
                },
            )
            assert host_post_2.status_code == 201
            assert host_post_2.json()["coListenedWith"] == ["u_502"]

            # 2. Spoofing a user NOT connected in this live lounge (u_503) is rejected with 400!
            spoof_live = client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={
                    "trackId": "t_2009",
                    "loungeId": lounge_id,
                    "playedSeconds": 170,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": ["u_503"],
                },
            )
            assert spoof_live.status_code == 400
            assert spoof_live.json()["error"]["code"] == "CO_LISTENER_NOT_IN_LOUNGE"

            # 3. Listener logs interaction with empty coListenedWith -> auto-enriched with live host u_501!
            listener_post = client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={
                    "trackId": "t_2009",
                    "loungeId": lounge_id,
                    "playedSeconds": 170,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": [],
                },
            )
            assert listener_post.status_code == 201
            assert listener_post.json()["coListenedWith"] == ["u_501"]

        # 4. Subsequent GET /api/v1/recommendations immediately updates (REQ-047):
        # t_2002 (95 BPM, 3B, liked by co-listener u_501) jumps to #1 with coldStartMode='none'!
        after_resp = client.get("/api/v1/recommendations?limit=5", headers=_auth(listener_token))
        assert after_resp.status_code == 200
        after_recs = after_resp.json()["recommendations"]
        after_ids = [r["trackId"] for r in after_recs]

        assert after_ids != before_ids
        assert after_recs[0]["trackId"] == "t_2002"
        assert after_recs[0]["coldStartMode"] == "none"
        assert after_recs[0]["collabScore"] > 0.5
        assert "co-listeners" in after_recs[0]["reason"]

        # 5. Reject coListenedWith without loungeId and unknown user IDs
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={
                    "trackId": "t_2001",
                    "playedSeconds": 150,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": ["u_501"],
                },
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={
                    "trackId": "t_2001",
                    "loungeId": lounge_id,
                    "playedSeconds": 150,
                    "completed": True,
                    "liked": True,
                    "coListenedWith": ["u_nonexistent_999"],
                },
            ).status_code
            == 400
        )

    # 6. Model-level poisoning resistance: mallory unilaterally claiming co_listened_with=("victim",)
    # MUST NOT give mallory any collaborative influence over victim's recommendations!
    now = utc_now()
    t_v_like = TrackRecord("tv1", "Victim Fav", "A", 200, 126.0, "8A", 0.85, 0.72)
    t_m_junk = TrackRecord("tm1", "Mallory Junk", "A", 200, 90.0, "3A", 0.32, 0.42)
    t_clean = TrackRecord("tc1", "Clean EDM", "A", 200, 126.0, "8A", 0.84, 0.71)
    poison_model = HybridRecommenderModel().fit(
        [t_v_like, t_m_junk, t_clean],
        [
            InteractionRecord("pi1", "victim", "tv1", None, 195, True, True, (), now),
            InteractionRecord("pi2", "mallory", "tm1", "lg_fake", 195, True, True, ("victim",), now),
        ],
    )
    victim_recs = poison_model.recommend(
        UserProfileInput("victim"),
        limit=5,
        exclude_track_ids={"tv1"},
    )
    junk_rec = next(r for r in victim_recs if r.track.id == "tm1")
    # Victim has ZERO peer affinity toward mallory, so reason must NOT say "co-listeners" and clean EDM stays #1
    assert "co-listeners" not in junk_rec.reason
    assert victim_recs[0].track.id == "tc1"


# ==============================================================================
# 6. Validation, Error Handling & 4-Role RBAC
# ==============================================================================


def test_6_validation_error_handling_and_rbac(
    rec_db_engine: AsyncEngine,
    rec_settings: Settings,
):
    """Verify strict schema validation (400/404) and 4-role RBAC across all Module 13 endpoints."""
    app = create_app(settings_override=rec_settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        # 1. Unauthenticated requests rejected with 401
        assert client.post("/api/v1/interactions", json={"trackId": "t_2001"}).status_code == 401
        assert client.get("/api/v1/recommendations").status_code == 401
        assert client.get("/api/v1/recommendations/evaluate").status_code == 401

        listener_token = _login_as(client, "listener@spotify-intern.local")
        codj_token = _login_as(client, "codj@spotify-intern.local")
        host_token = _login_as(client, "host@spotify-intern.local")
        admin_token = _login_as(client, "admin@spotify-intern.local")

        # 2. RBAC on GET /api/v1/recommendations/evaluate (Host & Admin only)
        assert client.get("/api/v1/recommendations/evaluate", headers=_auth(listener_token)).status_code == 403
        assert client.get("/api/v1/recommendations/evaluate", headers=_auth(codj_token)).status_code == 403
        assert client.get("/api/v1/recommendations/evaluate", headers=_auth(host_token)).status_code == 200
        assert client.get("/api/v1/recommendations/evaluate", headers=_auth(admin_token)).status_code == 200

        # 3. Validation errors on POST /api/v1/interactions (400 on bad fields/extra fields, 404 on missing FK)
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={"trackId": "t_2001", "playedSeconds": -5},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={"trackId": "t_2001", "userId": "u_501"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={"trackId": "t_nonexistent", "playedSeconds": 50},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/interactions",
                headers=_auth(listener_token),
                json={"trackId": "t_2001", "loungeId": "lg_missing", "playedSeconds": 50},
            ).status_code
            == 404
        )

        # 4. Query param validation on GET /api/v1/recommendations
        assert client.get("/api/v1/recommendations?limit=0", headers=_auth(listener_token)).status_code == 400
        assert client.get("/api/v1/recommendations?limit=51", headers=_auth(listener_token)).status_code == 400
