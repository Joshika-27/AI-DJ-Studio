"""Module 9 Tests: Acoustic Compatibility & Segue Matching Engine for AI DJ Studio.

Validates:
- BPM Compatibility Rule with ±8% tolerance and half-time/double-time multiples (REQ-031).
- Camelot Wheel Harmonic Compatibility Rule with circular wrap 1 ↔ 12 and relative major/minor (REQ-032, REQ-009).
- Multi-Candidate 50/30/20 Weighted Ranking Formula (REQ-033).
- Grounded RAG Transition Spoken Banter & Metadata Citation (REQ-036, REQ-040).
- 100% Compliance across >= 20 Simulated Segue Decisions (REQ-039).
- Mandatory API Endpoint POST /api/v1/lounges/{id}/ai/segue (REQ-059, PRD Sec 7.3.3).
"""

import random

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.db.session import (
    configure_database,
    create_session_maker,
    drop_db,
    init_db,
)
from app.main import create_app
from app.models.track import VALID_CAMELOT_KEYS
from app.seeds.seed_data import seed_database
from app.services.acoustic_matcher import (
    calculate_energy_curve_fit,
    calculate_harmonic_closeness,
    calculate_recency_score,
    check_bpm_compatibility,
    check_camelot_compatibility,
    evaluate_candidate_segue,
    generate_transition_script,
    parse_camelot_key,
    select_best_segue,
)
from app.services.room_state_manager import room_state_manager

TEST_ACCESS_SECRET = "module9_test_access_secret_key_at_least_32_bytes_long_001"
TEST_REFRESH_SECRET = "module9_test_refresh_secret_key_at_least_32_bytes_long_002"
TEST_SEED_PASSWORD = "TestFixtureSeedPass!2026"


# ==============================================================================
# Unit Tests: Camelot Wheel Harmonic Compatibility (REQ-032, REQ-009)
# ==============================================================================

def test_parse_camelot_key_valid_and_invalid():
    """Verify parsing of Camelot keys 1A..12A, 1B..12B, and invalid strings."""
    for key in VALID_CAMELOT_KEYS:
        num, letter = parse_camelot_key(key)
        assert 1 <= num <= 12
        assert letter in ("A", "B")

    # Lowercase & stripped
    num, letter = parse_camelot_key(" 8a ")
    assert num == 8 and letter == "A"

    # Invalids
    for invalid in ["0A", "13A", "8C", "A8", "", "xyz", None, 12]:
        with pytest.raises((ValueError, AttributeError)):
            parse_camelot_key(invalid)  # type: ignore


def test_camelot_identical_keys():
    """Identical Camelot keys (e.g. 8A -> 8A, 12B -> 12B) are 100% compatible."""
    for key in ("8A", "11B", "1A", "12A", "4B"):
        ok, rel = check_camelot_compatibility(key, key)
        assert ok is True
        assert rel == "identical"


def test_camelot_relative_keys():
    """Same number, opposite letter (relative major/minor) is compatible (e.g. 8A -> 8B)."""
    pairs = [("8A", "8B"), ("8B", "8A"), ("1A", "1B"), ("12B", "12A"), ("5A", "5B")]
    for a, b in pairs:
        ok, rel = check_camelot_compatibility(a, b)
        assert ok is True
        assert rel == "relative"


def test_camelot_adjacent_standard_and_circular_clock_wrap():
    """Adjacent numbers on the same letter, including circular wrap 1 ↔ 12, are compatible."""
    # Standard linear adjacent
    adjacent_pairs = [
        ("8A", "7A"), ("8A", "9A"),
        ("5B", "4B"), ("5B", "6B"),
        ("11A", "10A"), ("11A", "12A"),
    ]
    for a, b in adjacent_pairs:
        ok, rel = check_camelot_compatibility(a, b)
        assert ok is True
        assert rel == "adjacent"

    # Circular clock wrap 1 ↔ 12 (REQ-032)
    circular_pairs = [
        ("1A", "12A"), ("12A", "1A"),
        ("1A", "2A"), ("12A", "11A"),
        ("1B", "12B"), ("12B", "1B"),
    ]
    for a, b in circular_pairs:
        ok, rel = check_camelot_compatibility(a, b)
        assert ok is True
        assert rel == "adjacent"


def test_camelot_harmonic_clash_hard_rejection():
    """Harmonic clashes (> 1 step difference or diagonal non-relative) are strictly rejected (REQ-009)."""
    clash_pairs = [
        ("8A", "6A"), ("8A", "10A"),
        ("8A", "7B"), ("8A", "9B"), ("8A", "10B"),
        ("1A", "3A"), ("1A", "11A"),
        ("12A", "2A"), ("12A", "10A"),
        ("2B", "5B"), ("4A", "11B"),
    ]
    for a, b in clash_pairs:
        ok, rel = check_camelot_compatibility(a, b)
        assert ok is False
        assert rel == "clash"


# ==============================================================================
# Unit Tests: BPM Compatibility Rule & Multiples (REQ-031)
# ==============================================================================

def test_bpm_standard_tempo_and_boundary_checks():
    """Standard tempo (1x) within ±8% tolerance window."""
    base_bpm = 120.0

    # Exact match (0% delta)
    ok, delta, mode = check_bpm_compatibility(base_bpm, 120.0, tolerance_pct=8.0)
    assert ok is True
    assert delta == 0.0
    assert mode == "standard"

    # Exact upper boundary: 120 * 1.08 = 129.6
    ok_upper, delta_upper, _ = check_bpm_compatibility(base_bpm, 129.6, tolerance_pct=8.0)
    assert ok_upper is True
    assert delta_upper <= 8.0

    # Exact lower boundary: 120 * 0.92 = 110.4
    ok_lower, delta_lower, _ = check_bpm_compatibility(base_bpm, 110.4, tolerance_pct=8.0)
    assert ok_lower is True
    assert delta_lower <= 8.0

    # Outside tolerance window (> 8.0%)
    ok_over, delta_over, _ = check_bpm_compatibility(base_bpm, 130.0, tolerance_pct=8.0)
    assert ok_over is False
    assert delta_over > 8.0

    ok_under, delta_under, _ = check_bpm_compatibility(base_bpm, 110.0, tolerance_pct=8.0)
    assert ok_under is False
    assert delta_under > 8.0


def test_bpm_half_time_multiples():
    """Clean half-time (0.5x) candidate within ±8% tolerance of half-target (REQ-031)."""
    current_bpm = 128.0  # half-time target = 64.0

    # Exact half-time (64.0 BPM)
    ok, delta, mode = check_bpm_compatibility(current_bpm, 64.0, tolerance_pct=8.0)
    assert ok is True
    assert delta == 0.0
    assert mode == "half_time"

    # Half-time within +5% (64 * 1.05 = 67.2)
    ok, delta, mode = check_bpm_compatibility(current_bpm, 67.2, tolerance_pct=8.0)
    assert ok is True
    assert mode == "half_time"
    assert delta <= 8.0

    # Half-time outside 8% (64 * 1.10 = 70.4)
    ok, delta, mode = check_bpm_compatibility(current_bpm, 70.4, tolerance_pct=8.0)
    assert ok is False


def test_bpm_double_time_multiples():
    """Clean double-time (2.0x) candidate within ±8% tolerance of double-target (REQ-031)."""
    current_bpm = 70.0  # double-time target = 140.0

    # Exact double-time (140.0 BPM)
    ok, delta, mode = check_bpm_compatibility(current_bpm, 140.0, tolerance_pct=8.0)
    assert ok is True
    assert delta == 0.0
    assert mode == "double_time"

    # Double-time within -4% (140 * 0.96 = 134.4)
    ok, delta, mode = check_bpm_compatibility(current_bpm, 134.4, tolerance_pct=8.0)
    assert ok is True
    assert mode == "double_time"
    assert delta <= 8.0

    # Double-time outside 8% (140 * 1.10 = 154.0)
    ok, delta, mode = check_bpm_compatibility(current_bpm, 154.0, tolerance_pct=8.0)
    assert ok is False


def test_bpm_custom_lounge_tolerance():
    """Verify custom lounge tolerance (e.g. 5.0% or 12.0%)."""
    current_bpm = 100.0
    # Candidate 106 is 6% away
    ok_strict, _, _ = check_bpm_compatibility(current_bpm, 106.0, tolerance_pct=5.0)
    assert ok_strict is False

    ok_lenient, _, _ = check_bpm_compatibility(current_bpm, 106.0, tolerance_pct=8.0)
    assert ok_lenient is True


def test_bpm_invalid_values():
    """Zero or negative BPM should be marked incompatible."""
    assert check_bpm_compatibility(0.0, 120.0)[0] is False
    assert check_bpm_compatibility(120.0, -10.0)[0] is False


# ==============================================================================
# Unit Tests: 50/30/20 Multi-Candidate Ranking Formula (REQ-033)
# ==============================================================================

def test_harmonic_closeness_ordering():
    """Identical key ranks higher than relative key, which ranks higher than adjacent key."""
    closeness_ident = calculate_harmonic_closeness("identical", bpm_delta_pct=1.0)
    closeness_rel = calculate_harmonic_closeness("relative", bpm_delta_pct=1.0)
    closeness_adj = calculate_harmonic_closeness("adjacent", bpm_delta_pct=1.0)
    closeness_clash = calculate_harmonic_closeness("clash", bpm_delta_pct=1.0)

    assert closeness_ident > closeness_rel > closeness_adj > closeness_clash
    assert closeness_clash == 0.0


def test_energy_curve_fit_matching():
    """Energy curve fit is maximized when candidate energy matches sentiment score."""
    fit_exact = calculate_energy_curve_fit(0.75, current_sentiment_score=0.75)
    fit_close = calculate_energy_curve_fit(0.70, current_sentiment_score=0.75)
    fit_far = calculate_energy_curve_fit(0.20, current_sentiment_score=0.75)

    assert fit_exact == 1.0
    assert fit_exact > fit_close > fit_far


def test_recency_score_deprioritization():
    """Recently played track is deprioritized compared to fresh track."""
    recent = ["t_1", "t_2", "t_3"]
    score_unplayed = calculate_recency_score("t_99", recent_track_ids=recent)
    score_just_played = calculate_recency_score("t_3", recent_track_ids=recent)
    score_played_earlier = calculate_recency_score("t_1", recent_track_ids=recent)

    assert score_unplayed == 1.0
    assert score_just_played < score_played_earlier
    assert score_just_played < score_unplayed


def test_multi_candidate_ranking_formula_weights():
    """Test exact 50/30/20 weighting formula and recency impact."""
    curr = {"id": "c_curr", "bpm": 124.0, "camelot_key": "8A"}

    cand_best = {"id": "c_best", "bpm": 124.0, "camelot_key": "8A", "energy": 0.8}
    cand_good = {"id": "c_good", "bpm": 128.0, "camelot_key": "9A", "energy": 0.6}
    cand_clash = {"id": "c_clash", "bpm": 124.0, "camelot_key": "4B", "energy": 0.8}

    ev_best = evaluate_candidate_segue(curr, cand_best, current_sentiment_score=0.8)
    ev_good = evaluate_candidate_segue(curr, cand_good, current_sentiment_score=0.8)
    ev_clash = evaluate_candidate_segue(curr, cand_clash, current_sentiment_score=0.8)

    assert ev_best.is_compatible is True
    assert ev_good.is_compatible is True
    assert ev_clash.is_compatible is False

    # Verify exact 50% Harmonic + 30% Energy + 20% Recency formula
    assert ev_best.total_score == round(
        0.50 * ev_best.harmonic_closeness
        + 0.30 * ev_best.energy_fit
        + 0.20 * ev_best.recency_score,
        4,
    )
    assert ev_good.total_score == round(
        0.50 * ev_good.harmonic_closeness
        + 0.30 * ev_good.energy_fit
        + 0.20 * ev_good.recency_score,
        4,
    )
    assert ev_best.total_score > ev_good.total_score
    assert ev_clash.total_score == 0.0

    # Verify recency deprioritization changes selection between otherwise identical candidates
    cand_fresh = {"id": "c_fresh", "bpm": 124.0, "camelot_key": "8A", "energy": 0.8}
    best_with_recency, _ = select_best_segue(
        current_track=curr,
        candidate_tracks=[cand_best, cand_fresh],
        current_sentiment_score=0.8,
        recent_track_ids=["c_best"],
    )
    assert best_with_recency is not None
    assert best_with_recency.track_id == "c_fresh"


def test_self_segue_rejected_by_matcher():
    """Matcher rejects candidate whose ID matches current track ID."""
    curr = {"id": "t_same", "bpm": 124.0, "camelot_key": "8A", "energy": 0.8}
    same_cand = {"id": "t_same", "bpm": 124.0, "camelot_key": "8A", "energy": 0.8}
    other_cand = {"id": "t_other", "bpm": 126.0, "camelot_key": "9A", "energy": 0.75}

    ev_self = evaluate_candidate_segue(curr, same_cand)
    assert ev_self.is_compatible is False
    assert ev_self.total_score == 0.0

    best_only_self, _ = select_best_segue(curr, [same_cand])
    assert best_only_self is None

    best_mixed, _ = select_best_segue(curr, [same_cand, other_cand])
    assert best_mixed is not None
    assert best_mixed.track_id == "t_other"


# ==============================================================================
# Unit Tests: REQ-039 100% Compliance Across >= 20 Simulated Decisions
# ==============================================================================

def _oracle_camelot_compatible(key_a: str, key_b: str) -> bool:
    """Independent Camelot wheel oracle (not calling functions under test)."""
    num_a, letter_a = int(key_a[:-1]), key_a[-1]
    num_b, letter_b = int(key_b[:-1]), key_b[-1]
    if num_a == num_b:
        return True  # identical (same letter) or relative major/minor (opposite letter)
    if letter_a == letter_b and ((num_b - num_a) % 12) in (1, 11):
        return True  # adjacent with circular wrap 1 <-> 12
    return False


def _oracle_bpm_compatible(bpm_a: float, bpm_b: float, tol_pct: float = 8.0) -> bool:
    """Independent BPM compatibility oracle supporting 1x, 0.5x, and 2.0x within ±tol_pct."""
    deltas = [
        abs(bpm_b - target) / target * 100.0
        for target in (bpm_a, bpm_a * 0.5, bpm_a * 2.0)
    ]
    return min(deltas) <= (tol_pct + 1e-6)


def test_automated_20_simulated_segue_decisions_100_percent_compliance():
    """REQ-039: Assert 100% compliance with Camelot key and BPM tolerance across >= 20 completed decisions."""
    keys = list(VALID_CAMELOT_KEYS)
    rng = random.Random(42)

    total_scenarios = 25
    decisions_made = 0

    for i in range(total_scenarios):
        curr_bpm = rng.uniform(90.0, 140.0)
        curr_key = keys[i % len(keys)]  # Covers all 24 keys including 1A/12A wrap
        curr_num, curr_letter = int(curr_key[:-1]), curr_key[-1]
        curr_track = {
            "id": f"curr_{i}",
            "bpm": curr_bpm,
            "camelot_key": curr_key,
            "energy": rng.uniform(0.3, 0.9),
        }

        # Build valid key options independently to guarantee at least one valid candidate per scenario
        valid_keys = [
            curr_key,
            f"{curr_num}{'B' if curr_letter == 'A' else 'A'}",
            f"{12 if curr_num == 1 else curr_num - 1}{curr_letter}",
            f"{1 if curr_num == 12 else curr_num + 1}{curr_letter}",
        ]
        # Mixed pool: guaranteed compatible candidate + random candidates (clashes, out-of-range BPMs, self-id)
        candidates = [
            {
                "id": f"curr_{i}",  # Self-segue trap: must never be chosen
                "bpm": curr_bpm,
                "camelot_key": curr_key,
                "energy": 0.7,
            },
            {
                "id": f"cand_{i}_valid",
                "bpm": rng.choice([
                    curr_bpm * rng.uniform(0.93, 1.07),
                    curr_bpm * 0.5 * rng.uniform(0.94, 1.06),
                    curr_bpm * 2.0 * rng.uniform(0.94, 1.06),
                ]),
                "camelot_key": rng.choice(valid_keys),
                "energy": rng.uniform(0.3, 0.9),
            },
        ]
        for j in range(5):
            cand_bpm = rng.choice([
                curr_bpm * rng.uniform(0.94, 1.06),
                curr_bpm * 0.5 * rng.uniform(0.95, 1.05),
                curr_bpm * 2.0 * rng.uniform(0.95, 1.05),
                curr_bpm * rng.uniform(1.15, 1.35),
            ])
            candidates.append({
                "id": f"cand_{i}_{j}",
                "bpm": cand_bpm,
                "camelot_key": rng.choice(keys),
                "energy": rng.uniform(0.2, 0.95),
            })

        best, all_evals = select_best_segue(
            current_track=curr_track,
            candidate_tracks=candidates,
            current_sentiment_score=0.7,
            bpm_tolerance_pct=8.0,
        )

        assert best is not None, f"Scenario {i} failed to pick a compatible segue"
        decisions_made += 1

        # Independent oracle assertions (no reliance on functions under test)
        assert best.track_id != curr_track["id"], f"Scenario {i} selected self-segue"
        assert _oracle_camelot_compatible(curr_key, best.metadata["camelotKey"]), (
            f"Decision {i} violated Camelot rule: {curr_key} -> {best.metadata['camelotKey']}"
        )
        assert _oracle_bpm_compatible(curr_bpm, best.metadata["bpm"], tol_pct=8.0), (
            f"Decision {i} violated BPM rule: {curr_bpm} -> {best.metadata['bpm']}"
        )

        # Verify every evaluation's compatibility flag matches the independent oracle
        for ev in all_evals:
            expected_ok = (
                ev.track_id != curr_track["id"]
                and _oracle_camelot_compatible(curr_key, ev.metadata["camelotKey"])
                and _oracle_bpm_compatible(curr_bpm, ev.metadata["bpm"], tol_pct=8.0)
            )
            assert ev.is_compatible is expected_ok

    assert decisions_made >= 20, f"REQ-039 requires >= 20 completed segue decisions, got {decisions_made}"


# ==============================================================================
# Unit Tests: Transition Script & RAG Citation (REQ-036, REQ-040)
# ==============================================================================

def test_transition_script_cites_metadata_timeline_events():
    """REQ-036: Transition spoken banter cites ingested timeline events without hallucination."""
    curr_track = {
        "id": "t_curr",
        "title": "Neon Sunset",
        "artist": "Starlight",
        "camelot_key": "8A",
    }
    selected_track = {
        "id": "t_sel",
        "title": "Solar Flare",
        "artist": "Nova Circuit",
        "camelot_key": "9A",
        "timeline_events": [
            {
                "id": "evt_5541",
                "event_type": "sample_credit",
                "text_body": "Vocal chop sampled from a 1981 soul record.",
            }
        ],
    }
    match_reason = {
        "bpmDeltaPct": 3.2,
        "camelotRelation": "adjacent",
        "energyFit": 0.9,
        "tempoMode": "standard",
    }

    script, source_events = generate_transition_script(
        current_track=curr_track,
        selected_track=selected_track,
        match_reason=match_reason,
        sentiment_score=0.75,
    )

    assert "evt_5541" in source_events
    assert "Solar Flare" in script
    assert "Nova Circuit" in script
    assert "Vocal chop sampled from a 1981 soul record" in script
    assert "9A" in script


def test_transition_script_cites_only_used_event_and_prioritizes_sample_credit():
    """sourceEvents contains ONLY the event ID actually cited, prioritizing sample_credit over earlier trivia/glossary."""
    curr_track = {"id": "t_curr", "title": "Night Drive", "artist": "Nova", "camelot_key": "8A"}
    selected_track = {
        "id": "t_sel",
        "title": "Solar Flare",
        "artist": "Nova Circuit",
        "camelot_key": "9A",
        "timeline_events": [
            {
                "id": "evt_trivia_1",
                "event_type": "trivia",
                "text_body": "Produced during an all-night session in Berlin.",
            },
            {
                "id": "evt_glossary_2",
                "event_type": "glossary",
                "text_body": "Uses sidechain compression triggered by a 909 kick drum.",
            },
            {
                "id": "evt_sample_3",
                "event_type": "sample_credit",
                "text_body": "Iconic 1979 funk bassline.",
            },
        ],
    }
    match_reason = {"bpmDeltaPct": 2.0, "camelotRelation": "adjacent", "tempoMode": "standard"}

    script, source_events = generate_transition_script(curr_track, selected_track, match_reason, sentiment_score=0.7)

    assert source_events == ["evt_sample_3"]
    assert "Iconic 1979 funk bassline." in script
    assert "all-night session in Berlin" not in script
    assert "909 kick drum" not in script


def test_transition_script_fallback_without_events():
    """Transition script produces clean spoken line even if no timeline events are present."""
    curr = {"id": "t_1", "title": "A", "artist": "ArtA", "camelot_key": "8A"}
    cand = {"id": "t_2", "title": "B", "artist": "ArtB", "camelot_key": "8A"}
    match = {"bpmDeltaPct": 0.5, "camelotRelation": "identical", "tempoMode": "standard"}

    script, events = generate_transition_script(curr, cand, match, sentiment_score=0.5)
    assert isinstance(script, str)
    assert len(script) > 10
    assert events == []
    assert "8A" in script


# ==============================================================================
# API Integration Tests: POST /api/v1/lounges/{id}/ai/segue (REQ-059, PRD Sec 7.3.3)
# ==============================================================================

@pytest.fixture
async def segue_db_engine() -> AsyncEngine:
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
def segue_settings() -> Settings:
    return Settings(
        _env_file=None,
        APP_NAME="AI DJ Studio Module 9 Segue Test",
        APP_ENV="testing",
        JWT_SECRET_KEY=TEST_ACCESS_SECRET,
        JWT_REFRESH_SECRET_KEY=TEST_REFRESH_SECRET,
    )


@pytest.fixture
def client(
    segue_db_engine: AsyncEngine,
    segue_settings: Settings,
) -> TestClient:
    app = create_app(settings_override=segue_settings)
    return TestClient(app, raise_server_exceptions=False)


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": TEST_SEED_PASSWORD},
    )
    assert res.status_code == 200, res.text
    return res.json()["accessToken"]


def _create_test_lounge(client: TestClient, host_token: str, seed_track: str = "t_2001") -> tuple[str, str]:
    res = client.post(
        "/api/v1/lounges",
        json={
            "seedTrackId": seed_track,
            "vibeProfile": "Deep House Sunset",
            "maxParticipants": 40,
            "bpmTolerancePct": 8.0,
            "soundclashEnabled": True,
            "aiVerbosity": "normal",
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return body["loungeId"], body["inviteCode"]


def test_api_successful_segue_decision_and_schema_contract(client: TestClient):
    """Host requests AI segue decision for seed track t_2001 (8A, 124 BPM).

    Candidate pool includes:
    - t_2003 (9A, 128 BPM) -> Compatible (adjacent, ~3.2% BPM delta)
    - t_2004 (8B, 122 BPM) -> Compatible (relative, ~1.6% BPM delta)
    - t_2002 (3B, 95 BPM) -> Incompatible (clash + BPM delta > 20%)

    Expects 200 OK and verbatim PRD Section 7.3.3 response shape.
    """
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token, seed_track="t_2001")

    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={
            "currentTrackId": "t_2001",
            "currentTs": 120,
            "candidateTrackIds": ["t_2002", "t_2003", "t_2004"],
            "currentSentimentScore": 0.85,
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )

    assert res.status_code == 200, res.text
    data = res.json()

    # Assert exact PRD Section 7.3.3 fields
    assert "selectedTrackId" in data
    assert data["selectedTrackId"] in ("t_2003", "t_2004")
    assert data["selectedTrackId"] != "t_2002"  # Incompatible must never be chosen

    assert "matchReason" in data
    match_reason = data["matchReason"]
    assert "bpmDeltaPct" in match_reason
    assert match_reason["bpmDeltaPct"] <= 8.0
    assert match_reason["camelotRelation"] in ("identical", "adjacent", "relative")
    assert "energyFit" in match_reason

    assert "transitionScript" in data
    assert isinstance(data["transitionScript"], str)
    assert len(data["transitionScript"]) > 10

    assert "sourceEvents" in data
    assert isinstance(data["sourceEvents"], list)

    assert "generatedAt" in data
    assert data["generatedAt"].endswith("Z")


def test_api_segue_empty_candidate_list_returns_400(client: TestClient):
    """Empty candidateTrackIds list returns 400 Bad Request."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token)

    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={
            "currentTrackId": "t_2001",
            "candidateTrackIds": [],
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


def test_api_segue_invalid_sentiment_score_returns_400(client: TestClient):
    """currentSentimentScore outside [0.0, 1.0] returns 400 validation error."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token)

    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={
            "currentTrackId": "t_2001",
            "currentSentimentScore": 1.5,
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


def test_api_segue_nonexistent_lounge_returns_404(client: TestClient):
    """Non-existent lounge returns 404 Not Found."""
    host_token = _login(client, "host@spotify-intern.local")
    res = client.post(
        "/api/v1/lounges/nonexistent_lounge_999/ai/segue",
        json={"currentTrackId": "t_2001"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "LOUNGE_NOT_FOUND"


def test_api_segue_zero_compatible_candidates_returns_422(client: TestClient):
    """When all candidate tracks clash or fail BPM tolerance, return 422 Unprocessable Entity."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token, seed_track="t_2001")

    # t_2002 is 3B, 95 BPM (clash with 8A, 124 BPM)
    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={
            "currentTrackId": "t_2001",
            "candidateTrackIds": ["t_2002"],
        },
        headers={"Authorization": f"Bearer {host_token}"},
    )

    assert res.status_code == 422
    assert res.json()["error"]["code"] == "NO_COMPATIBLE_SEGUE_CANDIDATES"


def test_api_segue_unauthorized_non_member_returns_403(client: TestClient):
    """Listener who has not joined the lounge cannot request segue decisions."""
    host_token = _login(client, "host@spotify-intern.local")
    listener_token = _login(client, "listener@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token)

    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={"currentTrackId": "t_2001"},
        headers={"Authorization": f"Bearer {listener_token}"},
    )
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "NOT_LOUNGE_MEMBER"


def test_api_segue_non_member_global_host_and_codj_returns_403(client: TestClient):
    """Global host/co-DJ roles must NOT authorize access to another lounge they have not joined."""
    host_token = _login(client, "host@spotify-intern.local")
    codj_token = _login(client, "codj@spotify-intern.local")
    admin_token = _login(client, "admin@spotify-intern.local")

    # 1. Lounge owned by host -> non-member global co_dj must be rejected (403)
    host_lounge_id, _ = _create_test_lounge(client, host_token, seed_track="t_2001")
    res_codj = client.post(
        f"/api/v1/lounges/{host_lounge_id}/ai/segue",
        json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2003"]},
        headers={"Authorization": f"Bearer {codj_token}"},
    )
    assert res_codj.status_code == 403
    assert res_codj.json()["error"]["code"] == "NOT_LOUNGE_MEMBER"

    # 2. Lounge owned by admin -> non-member global host must be rejected (403)
    admin_lounge_id, _ = _create_test_lounge(client, admin_token, seed_track="t_2001")
    res_host = client.post(
        f"/api/v1/lounges/{admin_lounge_id}/ai/segue",
        json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2003"]},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_host.status_code == 403
    assert res_host.json()["error"]["code"] == "NOT_LOUNGE_MEMBER"


def test_api_segue_rejects_self_segue_explicit_and_queue(client: TestClient):
    """Self-segue candidates are rejected for both explicit candidateTrackIds and queue candidates."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token, seed_track="t_2001")

    # 1. Explicit candidate list containing only currentTrackId -> 422
    res_only_self = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2001"]},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_only_self.status_code == 422
    assert res_only_self.json()["error"]["code"] == "NO_COMPATIBLE_SEGUE_CANDIDATES"

    # 2. Explicit list containing currentTrackId plus valid candidate -> picks non-self track
    res_mixed = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2001", "t_2003"]},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_mixed.status_code == 200, res_mixed.text
    assert res_mixed.json()["selectedTrackId"] == "t_2003"

    # 3. Queue containing only t_2003 when currentTrackId is t_2003 -> 422 (self-segue rejected)
    add_res = client.post(
        f"/api/v1/lounges/{lounge_id}/queue",
        json={"trackId": "t_2003"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert add_res.status_code == 201
    res_queue_self = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={"currentTrackId": "t_2003"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res_queue_self.status_code == 422
    assert res_queue_self.json()["error"]["code"] == "NO_COMPATIBLE_SEGUE_CANDIDATES"


def test_api_segue_ended_lounge_returns_409(client: TestClient):
    """Segue requests for an ended lounge are rejected with 409 LOUNGE_ENDED."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token, seed_track="t_2001")

    start_res = client.post(
        f"/api/v1/lounges/{lounge_id}/start",
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert start_res.status_code == 200, start_res.text

    end_res = client.post(
        f"/api/v1/lounges/{lounge_id}/end",
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert end_res.status_code == 200, end_res.text

    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={"currentTrackId": "t_2001", "candidateTrackIds": ["t_2003"]},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "LOUNGE_ENDED"


def test_api_segue_fallback_to_queue_when_candidates_omitted(client: TestClient):
    """When candidateTrackIds is omitted, tracks from the lounge Next Up queue are evaluated."""
    host_token = _login(client, "host@spotify-intern.local")
    lounge_id, _ = _create_test_lounge(client, host_token, seed_track="t_2001")

    # Add t_2003 to queue
    add_res = client.post(
        f"/api/v1/lounges/{lounge_id}/queue",
        json={"trackId": "t_2003"},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert add_res.status_code == 201

    # Request segue without candidateTrackIds
    res = client.post(
        f"/api/v1/lounges/{lounge_id}/ai/segue",
        json={},
        headers={"Authorization": f"Bearer {host_token}"},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["selectedTrackId"] == "t_2003"
    # t_2003 has 2 timeline events (evt_5543 trivia, evt_5544 glossary); only the cited one should be in sourceEvents
    assert data["sourceEvents"] == ["evt_5543"]
