"""Focused Unit, Authorization, Concurrency & Atomicity Tests for Module 12 Backend Phase 1: Soundclash Core Engine.

Covers REQ-022, REQ-038, REQ-042, REQ-070, REQ-091:
1. Candidate submission limits (2-4), duplicate rejection, playing-track rejection, unknown track, active-battle block.
2. Battle creation from staged candidates and explicit candidateTrackIds, validation bounds, single-open-battle guard.
3. Lounge-scoped RBAC (Host / lounge Co-DJ / Admin vs Listener and cross-lounge global Co-DJ) and lifecycle restrictions
   (ended lounge, soundclash_enabled=False, mutations_frozen, removed/non-member).
4. Per-battle vote deduplication, vote switching, closed-battle / wrong-lounge / invalid-candidate guards.
5. Concurrent voting serialization under per-lounge lock with exact memory + DB tally consistency.
6. Atomic Next Up slot-1 splicing for both brand-new tracks and already-queued tracks, sparse head re-spacing,
   and transaction rollback recovery.
7. Deterministic tie-breaking (explicit Host tie-break, acoustic compatibility + sentiment, submission-order fallback
   including cold DB hydration).
8. Resolution idempotency (sequential & concurrent), grounded banter citations, post-resolve cleanup, and end_lounge cleanup.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Dict, List
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.exceptions import AppException
from app.core.security import hash_password
from app.db.base import utc_now
from app.db.session import configure_database, create_session_maker, drop_db, init_db
from app.models.chat import ChatMessage
from app.models.lounge import DJLounge
from app.models.queue import QueueEntry, QueueEvent
from app.models.soundclash import SoundclashBattle, SoundclashCandidate
from app.models.track import Track
from app.models.user import User
from app.schemas.lounge import LoungeModerationRequest
from app.seeds.seed_data import seed_database
from app.services.lounge_service import end_lounge, join_lounge_by_invite_code, moderate_lounge
from app.services.room_state_manager import DEFAULT_SPARSE_STEP, room_state_manager
from app.services.sentiment_engine import sentiment_engine
from app.services.soundclash_service import soundclash_service

TEST_SEED_PASSWORD = "TestFixtureSeedPass!2026"


# ==============================================================================
# Fixtures & Helpers
# ==============================================================================


@pytest.fixture
async def soundclash_db_engine() -> AsyncEngine:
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
def clean_in_memory_services():
    """Ensure all in-memory managers start and end clean for every test."""
    room_state_manager.clear_cache_for_testing()
    soundclash_service.clear_for_testing()
    sentiment_engine.clear_for_testing()
    yield
    room_state_manager.clear_cache_for_testing()
    soundclash_service.clear_for_testing()
    sentiment_engine.clear_for_testing()


async def _load_users(session: AsyncSession) -> Dict[str, User]:
    users = (await session.execute(select(User))).scalars().all()
    return {u.id: u for u in users}


async def _create_lounge_with_members(
    session: AsyncSession,
    *,
    lounge_id: str = "lg_sc_001",
    invite_code: str = "SP-SC0001",
    host_user_id: str = "u_501",
    current_track_id: str | None = "t_2001",
    status_value: str = "live",
    soundclash_enabled: bool = True,
    queue_track_ids: List[str] | None = None,
    join_users: List[User] | None = None,
) -> DJLounge:
    """Create a DJLounge with optional initial Next Up entries and joined participants."""
    base_dt = utc_now() - timedelta(minutes=5)
    lounge = DJLounge(
        id=lounge_id,
        invite_code=invite_code,
        host_user_id=host_user_id,
        vibe_profile="High-Energy EDM",
        current_track_id=current_track_id,
        status=status_value,
        max_participants=50,
        bpm_tolerance_pct=8.0,
        soundclash_enabled=soundclash_enabled,
        ai_verbosity="normal",
        is_locked=False,
        queue_version=1,
        created_at=base_dt,
    )
    session.add(lounge)

    for idx, tid in enumerate(queue_track_ids or []):
        session.add(
            QueueEntry(
                id=f"qe_init_{lounge_id}_{idx + 1}",
                lounge_id=lounge_id,
                track_id=tid,
                position=(idx + 1) * DEFAULT_SPARSE_STEP,
                vote_count=0,
                added_by_user_id=host_user_id,
                created_at=base_dt + timedelta(seconds=idx + 1),
            )
        )

    await session.commit()

    for user in join_users or []:
        await join_lounge_by_invite_code(session, invite_code, user)

    return lounge


async def _create_extra_listeners(session: AsyncSession, count: int) -> List[User]:
    """Create extra listener User rows for concurrent vote testing."""
    pw_hash = hash_password(TEST_SEED_PASSWORD)
    created: List[User] = []
    for idx in range(1, count + 1):
        uid = f"u_60{idx}"
        user = User(
            id=uid,
            email=f"voter{idx}@spotify-intern.local",
            display_name=f"Voter {idx}",
            role="listener",
            password_hash=pw_hash,
            preferences={},
        )
        session.add(user)
        created.append(user)
    await session.commit()
    return created


# ==============================================================================
# 1. Candidate Submission Limits & Validation (REQ-022)
# ==============================================================================


@pytest.mark.asyncio
async def test_1_candidate_submission_limits_duplicates_and_validation(
    soundclash_db_engine: AsyncEngine,
):
    """Verify 2-4 candidate staging limit, duplicate rejection, playing-track rejection, and 404 track check."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(session, join_users=[listener])
        lounge_id = "lg_sc_001"

        # Currently playing track (t_2001) cannot be submitted
        with pytest.raises(AppException) as exc_playing:
            await soundclash_service.submit_candidate(session, lounge_id, listener, "t_2001")
        assert exc_playing.value.status_code == 400
        assert exc_playing.value.code == "TRACK_ALREADY_PLAYING"

        # Unknown track rejected with 404
        with pytest.raises(AppException) as exc_missing:
            await soundclash_service.submit_candidate(session, lounge_id, listener, "t_9999")
        assert exc_missing.value.status_code == 404
        assert exc_missing.value.code == "TRACK_NOT_FOUND"

        # Submit up to 4 unique candidates
        r1 = await soundclash_service.submit_candidate(session, lounge_id, listener, "t_2002")
        assert r1.candidate_track_ids == ["t_2002"]
        assert r1.status == "staging"

        # Duplicate candidate rejected
        with pytest.raises(AppException) as exc_dup:
            await soundclash_service.submit_candidate(session, lounge_id, host, "t_2002")
        assert exc_dup.value.status_code == 400
        assert exc_dup.value.code == "DUPLICATE_CANDIDATE"

        await soundclash_service.submit_candidate(session, lounge_id, host, "t_2003")
        await soundclash_service.submit_candidate(session, lounge_id, listener, "t_2004")
        r4 = await soundclash_service.submit_candidate(session, lounge_id, host, "t_2005")
        assert r4.candidate_track_ids == ["t_2002", "t_2003", "t_2004", "t_2005"]

        # 5th candidate exceeds max 4 limit
        with pytest.raises(AppException) as exc_max:
            await soundclash_service.submit_candidate(session, lounge_id, listener, "t_2006")
        assert exc_max.value.status_code == 400
        assert exc_max.value.code == "MAX_CANDIDATES_REACHED"

        # Snapshot reflects staged candidates before battle opens
        snap = soundclash_service.get_soundclash_snapshot(lounge_id)
        assert snap["active"] is False
        assert snap["battleId"] is None
        assert snap["candidates"] == ["t_2002", "t_2003", "t_2004", "t_2005"]


# ==============================================================================
# 2. Battle Creation & Validation Guards (REQ-038)
# ==============================================================================


@pytest.mark.asyncio
async def test_2_open_battle_validation_staged_and_single_active_guard(
    soundclash_db_engine: AsyncEngine,
):
    """Verify open_battle bounds (<2, >4, duplicates, duration), staged open, and single-active-battle conflict."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(session, join_users=[listener])
        lounge_id = "lg_sc_001"

        # Invalid duration bounds
        with pytest.raises(AppException) as exc_dur:
            await soundclash_service.open_battle(
                session, lounge_id, host, candidate_track_ids=["t_2002", "t_2003"], duration_seconds=2
            )
        assert exc_dur.value.code == "INVALID_DURATION"

        # Fewer than 2 candidates rejected
        await soundclash_service.submit_candidate(session, lounge_id, listener, "t_2002")
        with pytest.raises(AppException) as exc_min:
            await soundclash_service.open_battle(session, lounge_id, host)
        assert exc_min.value.code == "INVALID_CANDIDATE_COUNT"

        # Explicit >4 candidates rejected
        with pytest.raises(AppException) as exc_max:
            await soundclash_service.open_battle(
                session,
                lounge_id,
                host,
                candidate_track_ids=["t_2002", "t_2003", "t_2004", "t_2005", "t_2006"],
            )
        assert exc_max.value.code == "INVALID_CANDIDATE_COUNT"

        # Explicit duplicates rejected
        with pytest.raises(AppException) as exc_dup:
            await soundclash_service.open_battle(
                session, lounge_id, host, candidate_track_ids=["t_2002", "t_2002"]
            )
        assert exc_dup.value.code == "DUPLICATE_CANDIDATE"

        # Stage 2nd candidate and open from staged queue
        await soundclash_service.submit_candidate(session, lounge_id, host, "t_2003")
        opened = await soundclash_service.open_battle(session, lounge_id, host, duration_seconds=30)
        assert opened.status == "open"
        assert opened.candidate_track_ids == ["t_2002", "t_2003"]
        assert opened.votes == {"t_2002": 0, "t_2003": 0}

        # Verify persisted DB rows
        db_battle = (
            await session.execute(
                select(SoundclashBattle).where(SoundclashBattle.id == opened.battle_id)
            )
        ).scalar_one()
        assert db_battle.status == "open"
        assert db_battle.winning_track_id is None
        db_cands = (
            await session.execute(
                select(SoundclashCandidate).where(SoundclashCandidate.battle_id == opened.battle_id)
            )
        ).scalars().all()
        assert sorted(c.track_id for c in db_cands) == ["t_2002", "t_2003"]

        # Submitting or opening another battle while one is open fails with 409
        with pytest.raises(AppException) as exc_submit_active:
            await soundclash_service.submit_candidate(session, lounge_id, listener, "t_2004")
        assert exc_submit_active.value.status_code == 409
        assert exc_submit_active.value.code == "BATTLE_ALREADY_ACTIVE"

        with pytest.raises(AppException) as exc_open_active:
            await soundclash_service.open_battle(
                session, lounge_id, host, candidate_track_ids=["t_2004", "t_2005"]
            )
        assert exc_open_active.value.status_code == 409
        assert exc_open_active.value.code == "BATTLE_ALREADY_ACTIVE"


# ==============================================================================
# 3. Lounge-Scoped RBAC & Lifecycle Restrictions (REQ-070, REQ-091)
# ==============================================================================


@pytest.mark.asyncio
async def test_3_lounge_scoped_rbac_and_lifecycle_restrictions(
    soundclash_db_engine: AsyncEngine,
):
    """Verify lounge-scoped Host/Co-DJ/Admin RBAC and disabled/frozen/ended/kicked/non-member guards."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]
        global_codj = users["u_503"]  # Global User.role == 'co_dj'
        admin = users["u_504"]

        await _create_lounge_with_members(session, join_users=[listener, global_codj])
        await _create_lounge_with_members(
            session,
            lounge_id="lg_sc_other",
            invite_code="SP-SCOTH2",
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"

        # Non-member global co_dj cannot open a battle in a lounge they have not joined
        with pytest.raises(AppException) as exc_non_member:
            await soundclash_service.open_battle(
                session, "lg_sc_other", global_codj, candidate_track_ids=["t_2002", "t_2003"]
            )
        assert exc_non_member.value.status_code == 403
        assert exc_non_member.value.code == "NOT_LOUNGE_MEMBER"

        # Listener cannot open a battle
        with pytest.raises(AppException) as exc_listener:
            await soundclash_service.open_battle(
                session, lounge_id, listener, candidate_track_ids=["t_2002", "t_2003"]
            )
        assert exc_listener.value.status_code == 403
        assert exc_listener.value.code == "FORBIDDEN"

        # Global co_dj demoted to listener in THIS lounge cannot open a battle (lounge-scoped role beats global role)
        await moderate_lounge(
            session,
            lounge_id,
            host,
            LoungeModerationRequest(action="set_role", targetUserId=global_codj.id, newRole="listener"),
        )
        with pytest.raises(AppException) as exc_demoted_codj:
            await soundclash_service.open_battle(
                session, lounge_id, global_codj, candidate_track_ids=["t_2002", "t_2003"]
            )
        assert exc_demoted_codj.value.status_code == 403
        assert exc_demoted_codj.value.code == "FORBIDDEN"

        # Promote listener (u_502) to lounge-scoped co_dj in lg_sc_001 ONLY:
        # allowed in lg_sc_001, still forbidden in lg_sc_other
        await moderate_lounge(
            session,
            lounge_id,
            host,
            LoungeModerationRequest(action="set_role", targetUserId=listener.id, newRole="co_dj"),
        )
        with pytest.raises(AppException) as exc_other_lounge_codj:
            await soundclash_service.open_battle(
                session, "lg_sc_other", listener, candidate_track_ids=["t_2002", "t_2003"]
            )
        assert exc_other_lounge_codj.value.status_code == 403
        assert exc_other_lounge_codj.value.code == "FORBIDDEN"

        opened = await soundclash_service.open_battle(
            session, lounge_id, listener, candidate_track_ids=["t_2002", "t_2003"]
        )
        assert opened.status == "open"

        # Demoted listener (global_codj) cannot resolve the open battle
        with pytest.raises(AppException) as exc_listener_res:
            await soundclash_service.resolve_battle(session, lounge_id, opened.battle_id, global_codj)
        assert exc_listener_res.value.status_code == 403

        # Frozen lounge blocks voting and resolution (REQ-029)
        room_state_manager.set_mutations_frozen(lounge_id, True)
        with pytest.raises(AppException) as exc_frozen_vote:
            await soundclash_service.vote_candidate(
                session, lounge_id, opened.battle_id, global_codj, "t_2002"
            )
        assert exc_frozen_vote.value.status_code == 403
        assert exc_frozen_vote.value.code == "MUTATIONS_FROZEN"

        with pytest.raises(AppException) as exc_frozen_res:
            await soundclash_service.resolve_battle(session, lounge_id, opened.battle_id, host)
        assert exc_frozen_res.value.status_code == 403
        assert exc_frozen_res.value.code == "MUTATIONS_FROZEN"
        room_state_manager.set_mutations_frozen(lounge_id, False)

        # Kicked/removed participant cannot vote
        await moderate_lounge(
            session,
            lounge_id,
            host,
            LoungeModerationRequest(action="remove", targetUserId=global_codj.id),
        )
        with pytest.raises(AppException) as exc_kicked:
            await soundclash_service.vote_candidate(
                session, lounge_id, opened.battle_id, global_codj, "t_2002"
            )
        assert exc_kicked.value.status_code == 403
        assert exc_kicked.value.code == "USER_REMOVED"

        # Admin can resolve cleanly
        resolved = await soundclash_service.resolve_battle(session, lounge_id, opened.battle_id, admin)
        assert resolved.already_resolved is False

        # Disabled Soundclash lounge blocks submission & battle creation
        await _create_lounge_with_members(
            session,
            lounge_id="lg_sc_disabled",
            invite_code="SP-SCDIS1",
            soundclash_enabled=False,
        )
        with pytest.raises(AppException) as exc_disabled:
            await soundclash_service.submit_candidate(session, "lg_sc_disabled", host, "t_2002")
        assert exc_disabled.value.status_code == 400
        assert exc_disabled.value.code == "SOUNDCLASH_DISABLED"

        # Ended lounge blocks all operations
        await end_lounge(session, lounge_id, host)
        with pytest.raises(AppException) as exc_ended:
            await soundclash_service.open_battle(
                session, lounge_id, host, candidate_track_ids=["t_2004", "t_2005"]
            )
        assert exc_ended.value.status_code == 409
        assert exc_ended.value.code == "LOUNGE_ENDED"


# ==============================================================================
# 4. Vote Deduplication, Vote Switching & Isolation Guards
# ==============================================================================


@pytest.mark.asyncio
async def test_4_vote_deduplication_switching_and_guards(
    soundclash_db_engine: AsyncEngine,
):
    """Verify 1 vote per user per battle, idempotent repeat votes, clean vote switching, and isolation guards."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(session, join_users=[listener])
        await _create_lounge_with_members(
            session,
            lounge_id="lg_sc_other",
            invite_code="SP-SCOTH1",
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"

        opened = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2002", "t_2003", "t_2004"]
        )

        # First vote counts
        v1 = await soundclash_service.vote_candidate(
            session, lounge_id, opened.battle_id, listener, "t_2002"
        )
        assert v1.changed is True
        assert v1.previous_track_id is None
        assert v1.votes == {"t_2002": 1, "t_2003": 0, "t_2004": 0}

        # Duplicate vote for same candidate is idempotent no-op
        v_dup = await soundclash_service.vote_candidate(
            session, lounge_id, opened.battle_id, listener, "t_2002"
        )
        assert v_dup.changed is False
        assert v_dup.previous_track_id == "t_2002"
        assert v_dup.votes == {"t_2002": 1, "t_2003": 0, "t_2004": 0}

        # Switching candidate decrements previous and increments new (total remains 1)
        v_switch = await soundclash_service.vote_candidate(
            session, lounge_id, opened.battle_id, listener, "t_2004"
        )
        assert v_switch.changed is True
        assert v_switch.previous_track_id == "t_2002"
        assert v_switch.votes == {"t_2002": 0, "t_2003": 0, "t_2004": 1}

        # Invalid candidate rejected with 404
        with pytest.raises(AppException) as exc_invalid:
            await soundclash_service.vote_candidate(
                session, lounge_id, opened.battle_id, host, "t_2009"
            )
        assert exc_invalid.value.status_code == 404
        assert exc_invalid.value.code == "INVALID_CANDIDATE"

        # Wrong lounge cannot access battle
        with pytest.raises(AppException) as exc_wrong_lounge:
            await soundclash_service.vote_candidate(
                session, "lg_sc_other", opened.battle_id, listener, "t_2004"
            )
        assert exc_wrong_lounge.value.status_code == 404
        assert exc_wrong_lounge.value.code == "BATTLE_NOT_FOUND"

        # Resolving closes battle to further votes
        await soundclash_service.resolve_battle(session, lounge_id, opened.battle_id, host)
        with pytest.raises(AppException) as exc_closed:
            await soundclash_service.vote_candidate(
                session, lounge_id, opened.battle_id, host, "t_2003"
            )
        assert exc_closed.value.status_code == 400
        assert exc_closed.value.code == "BATTLE_CLOSED"


# ==============================================================================
# 5. Concurrent Voting Serialization & DB Consistency
# ==============================================================================


@pytest.mark.asyncio
async def test_5_concurrent_votes_serialize_with_exact_tallies(
    soundclash_db_engine: AsyncEngine,
):
    """Verify concurrent asyncio.gather voting from distinct & duplicate voters yields exact memory + DB tallies."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as setup_session:
        users = await _load_users(setup_session)
        host = users["u_501"]
        extra_voters = await _create_extra_listeners(setup_session, 6)
        all_voters = [users["u_502"], users["u_503"], *extra_voters]

        await _create_lounge_with_members(setup_session, join_users=all_voters)
        lounge_id = "lg_sc_001"
        opened = await soundclash_service.open_battle(
            setup_session, lounge_id, host, candidate_track_ids=["t_2003", "t_2004", "t_2005"]
        )
        battle_id = opened.battle_id

    # Fan out 8 unique voters + 2 concurrent duplicate retries for voter 0 (expected: t_2003=5, t_2004=2, t_2005=1)
    vote_assignments = [
        (all_voters[0], "t_2003"),
        (all_voters[0], "t_2003"),  # duplicate concurrent click
        (all_voters[0], "t_2003"),  # duplicate concurrent click
        (all_voters[1], "t_2003"),
        (all_voters[2], "t_2003"),
        (all_voters[3], "t_2003"),
        (all_voters[4], "t_2003"),
        (all_voters[5], "t_2004"),
        (all_voters[6], "t_2004"),
        (all_voters[7], "t_2005"),
    ]

    async def _cast_vote(voter: User, tid: str):
        async with session_maker() as s:
            return await soundclash_service.vote_candidate(s, lounge_id, battle_id, voter, tid)

    results = await asyncio.gather(*(_cast_vote(u, tid) for u, tid in vote_assignments))
    assert len(results) == 10

    # Verify in-memory snapshot tallies
    snap = soundclash_service.get_soundclash_snapshot(lounge_id)
    assert snap["active"] is True
    assert snap["votes"] == {"t_2003": 5, "t_2004": 2, "t_2005": 1}

    # Verify persisted DB vote_count tallies match identically
    async with session_maker() as verify_session:
        cands = (
            await verify_session.execute(
                select(SoundclashCandidate).where(SoundclashCandidate.battle_id == battle_id)
            )
        ).scalars().all()
        db_votes = {c.track_id: c.vote_count for c in cands}
        assert db_votes == {"t_2003": 5, "t_2004": 2, "t_2005": 1}


# ==============================================================================
# 6. Atomic Queue Splicing (New Track, Existing Track, Re-Spacing & Rollback)
# ==============================================================================


@pytest.mark.asyncio
async def test_6_atomic_queue_splicing_new_track_existing_track_respace_and_rollback(
    soundclash_db_engine: AsyncEngine,
):
    """Verify slot-1 splicing for brand-new tracks, already-queued tracks, sparse head re-spacing, and rollback safety."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        # Queue starts with [t_2002 (1000), t_2003 (2000), t_2004 (3000)]
        await _create_lounge_with_members(
            session,
            queue_track_ids=["t_2002", "t_2003", "t_2004"],
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"

        # --- Case A: Brand-new challenger (t_2005) spliced into slot 1 ---
        b1 = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2005", "t_2006"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b1.battle_id, listener, "t_2005")
        res1 = await soundclash_service.resolve_battle(session, lounge_id, b1.battle_id, host)

        assert res1.winning_track_id == "t_2005"
        assert [e.track_id for e in res1.queue_state.next_up] == ["t_2005", "t_2002", "t_2003", "t_2004"]
        assert res1.queue_state.next_up[0].position == 500
        assert res1.queue_state.queue_version == 2

        db_entries_1 = (
            await session.execute(
                select(QueueEntry)
                .where(QueueEntry.lounge_id == lounge_id)
                .order_by(QueueEntry.position.asc())
            )
        ).scalars().all()
        assert [e.track_id for e in db_entries_1] == ["t_2005", "t_2002", "t_2003", "t_2004"]
        assert db_entries_1[0].position == 500

        # --- Case B: Already-queued challenger (t_2004 at slot 4) moved to slot 1 without duplication ---
        b2 = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2004", "t_2006"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b2.battle_id, listener, "t_2004")
        res2 = await soundclash_service.resolve_battle(session, lounge_id, b2.battle_id, host)

        assert res2.winning_track_id == "t_2004"
        assert [e.track_id for e in res2.queue_state.next_up] == ["t_2004", "t_2005", "t_2002", "t_2003"]
        assert len(res2.queue_state.next_up) == 4  # strictly no duplicate
        assert res2.queue_state.next_up[0].position == 250
        assert res2.queue_state.queue_version == 3

        db_entries_2 = (
            await session.execute(
                select(QueueEntry)
                .where(QueueEntry.lounge_id == lounge_id)
                .order_by(QueueEntry.position.asc())
            )
        ).scalars().all()
        assert [e.track_id for e in db_entries_2] == ["t_2004", "t_2005", "t_2002", "t_2003"]
        assert len(db_entries_2) == 4

        # --- Case C: Sparse head exhaustion (head_pos == 1) triggers clean re-spacing ---
        await session.execute(
            update(QueueEntry)
            .where(QueueEntry.lounge_id == lounge_id, QueueEntry.track_id == "t_2004")
            .values(position=1)
        )
        await session.commit()
        room_state_manager.clear_cache_for_testing()

        b3 = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2007", "t_2008"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b3.battle_id, listener, "t_2007")
        res3 = await soundclash_service.resolve_battle(session, lounge_id, b3.battle_id, host)

        assert [e.track_id for e in res3.queue_state.next_up] == [
            "t_2007",
            "t_2004",
            "t_2005",
            "t_2002",
            "t_2003",
        ]
        assert [e.position for e in res3.queue_state.next_up] == [1000, 2000, 3000, 4000, 5000]

        # --- Case D: Atomic rollback restores DB + RoomState snapshot if commit fails ---
        b4 = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2009", "t_2010"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b4.battle_id, listener, "t_2009")

        pre_room = await room_state_manager.get_or_hydrate_room(session, lounge_id)
        pre_track_order = [e.track_id for e in pre_room.next_up]
        pre_qv = pre_room.queue_version

        with patch.object(session, "commit", new=AsyncMock(side_effect=RuntimeError("simulated DB outage"))):
            with pytest.raises(AppException) as exc_fail:
                await soundclash_service.resolve_battle(session, lounge_id, b4.battle_id, host)
            assert exc_fail.value.code == "PERSISTENCE_FAILED"

        # In-memory room state AND Soundclash battle remain unmutated & open
        post_fail_room = await room_state_manager.get_or_hydrate_room(session, lounge_id)
        assert [e.track_id for e in post_fail_room.next_up] == pre_track_order
        assert post_fail_room.queue_version == pre_qv
        assert soundclash_service.get_soundclash_snapshot(lounge_id)["active"] is True

        db_b4 = (
            await session.execute(select(SoundclashBattle).where(SoundclashBattle.id == b4.battle_id))
        ).scalar_one()
        assert db_b4.status == "open"
        assert db_b4.winning_track_id is None


# ==============================================================================
# 7. Deterministic Tie-Breaking (Explicit, Acoustic Compatibility, Submission Order)
# ==============================================================================


@pytest.mark.asyncio
async def test_7_deterministic_tie_breaking_all_modes(
    soundclash_db_engine: AsyncEngine,
):
    """Verify explicit Host tie-break, automatic acoustic compatibility tie-break, and submission-order fallback."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(session, current_track_id="t_2001", join_users=[listener])
        lounge_id = "lg_sc_001"

        # --- Mode A: Explicit Host tie-break & invalid tie-break track rejection ---
        b_explicit = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2002", "t_2003", "t_2004"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b_explicit.battle_id, host, "t_2002")
        await soundclash_service.vote_candidate(session, lounge_id, b_explicit.battle_id, listener, "t_2003")

        # Non-tied trailing candidate (t_2004 has 0 votes) cannot be forced via tieBreakTrackId
        with pytest.raises(AppException) as exc_bad_tb:
            await soundclash_service.resolve_battle(
                session, lounge_id, b_explicit.battle_id, host, tie_break_track_id="t_2004"
            )
        assert exc_bad_tb.value.status_code == 400
        assert exc_bad_tb.value.code == "INVALID_TIE_BREAK_TRACK"

        res_explicit = await soundclash_service.resolve_battle(
            session, lounge_id, b_explicit.battle_id, host, tie_break_track_id="t_2003"
        )
        assert res_explicit.winning_track_id == "t_2003"
        assert res_explicit.tie_broken_by == "explicit_host_tiebreak"

        # --- Mode B: Automatic acoustic compatibility tie-break ---
        # Now Playing is t_2001 (124 BPM, 8A). t_2002 (95 BPM, 3B clash) vs t_2005 (126 BPM, 8A exact key match).
        # Even though t_2002 is submitted first, t_2005 MUST win deterministically on acoustic compatibility!
        b_acoustic = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2002", "t_2005"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b_acoustic.battle_id, host, "t_2002")
        await soundclash_service.vote_candidate(session, lounge_id, b_acoustic.battle_id, listener, "t_2005")

        res_acoustic = await soundclash_service.resolve_battle(
            session, lounge_id, b_acoustic.battle_id, host
        )
        assert res_acoustic.winning_track_id == "t_2005"
        assert res_acoustic.tie_broken_by == "acoustic_compatibility"

        # --- Mode C: Pure submission-order fallback (no active current_track + cold DB hydration) ---
        await _create_lounge_with_members(
            session,
            lounge_id="lg_sc_no_track",
            invite_code="SP-SCNOT1",
            current_track_id=None,
            join_users=[listener],
        )
        b_order = await soundclash_service.open_battle(
            session, "lg_sc_no_track", host, candidate_track_ids=["t_2006", "t_2004"]
        )
        await soundclash_service.vote_candidate(session, "lg_sc_no_track", b_order.battle_id, host, "t_2006")
        await soundclash_service.vote_candidate(session, "lg_sc_no_track", b_order.battle_id, listener, "t_2004")

        # Simulate process restart / cold DB hydration before resolve -> monotonic sc_00_ id preserves t_2006 first!
        soundclash_service.clear_for_testing()
        res_order = await soundclash_service.resolve_battle(
            session, "lg_sc_no_track", b_order.battle_id, host
        )
        assert res_order.winning_track_id == "t_2006"
        assert res_order.tie_broken_by == "submission_order"


# ==============================================================================
# 8. Resolution Idempotency, Concurrent Double-Resolve, Citations & Cleanup
# ==============================================================================


@pytest.mark.asyncio
async def test_8_resolution_idempotency_concurrent_resolve_banter_and_cleanup(
    soundclash_db_engine: AsyncEngine,
):
    """Verify repeated & concurrent resolve_battle idempotency, grounded banter citations, and safe state cleanup."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as setup_session:
        users = await _load_users(setup_session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(
            setup_session,
            queue_track_ids=["t_2002"],
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"

        opened = await soundclash_service.open_battle(
            setup_session, lounge_id, host, candidate_track_ids=["t_2003", "t_2004"]
        )
        await soundclash_service.vote_candidate(
            setup_session, lounge_id, opened.battle_id, listener, "t_2003"
        )
        battle_id = opened.battle_id

    # Fire 3 concurrent resolve_battle calls simultaneously
    async def _resolve_once():
        async with session_maker() as s:
            return await soundclash_service.resolve_battle(s, lounge_id, battle_id, host)

    concurrent_results = await asyncio.gather(_resolve_once(), _resolve_once(), _resolve_once())
    fresh_calls = [r for r in concurrent_results if not r.already_resolved]
    idempotent_calls = [r for r in concurrent_results if r.already_resolved]

    assert len(fresh_calls) == 1
    assert len(idempotent_calls) == 2

    primary = fresh_calls[0]
    assert primary.winning_track_id == "t_2003"
    assert primary.votes == {"t_2003": 1, "t_2004": 0}
    assert primary.announcement
    assert len(primary.source_events) >= 1  # seeded t_2003 has timeline events

    # Every idempotent call returns exact same winner, announcement, and citations
    for dup_res in idempotent_calls:
        assert dup_res.winning_track_id == primary.winning_track_id
        assert dup_res.votes == primary.votes
        assert dup_res.announcement == primary.announcement
        assert dup_res.source_events == primary.source_events

    async with session_maker() as verify_session:
        # Strictly ONE battleResolved QueueEvent
        battle_events = (
            await verify_session.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == lounge_id,
                    QueueEvent.event_type == "battleResolved",
                )
            )
        ).scalars().all()
        assert len(battle_events) == 1
        assert battle_events[0].payload["battleId"] == battle_id
        assert battle_events[0].payload["winningTrackId"] == "t_2003"

        # Strictly ONE dj_announcement ChatMessage
        announcements = (
            await verify_session.execute(
                select(ChatMessage).where(
                    ChatMessage.lounge_id == lounge_id,
                    ChatMessage.msg_type == "dj_announcement",
                )
            )
        ).scalars().all()
        assert len(announcements) == 1
        assert announcements[0].source_events == primary.source_events

        # Queue version incremented strictly once (1 -> 2) and no duplicate t_2003 entry
        lounge_row = (
            await verify_session.execute(select(DJLounge).where(DJLounge.id == lounge_id))
        ).scalar_one()
        assert lounge_row.queue_version == 2

        queue_rows = (
            await verify_session.execute(
                select(QueueEntry)
                .where(QueueEntry.lounge_id == lounge_id)
                .order_by(QueueEntry.position.asc())
            )
        ).scalars().all()
        assert [q.track_id for q in queue_rows] == ["t_2003", "t_2002"]

        # Safe cleanup allows immediate subsequent staging & battle creation
        assert soundclash_service.get_soundclash_snapshot(lounge_id)["active"] is False
        await soundclash_service.submit_candidate(verify_session, lounge_id, listener, "t_2005")
        await soundclash_service.submit_candidate(verify_session, lounge_id, host, "t_2006")
        assert soundclash_service.get_soundclash_snapshot(lounge_id)["candidates"] == ["t_2005", "t_2006"]

        # end_lounge cleanly purges remaining Soundclash in-memory staging state
        await end_lounge(verify_session, lounge_id, host)
        assert soundclash_service.get_soundclash_snapshot(lounge_id) == {
            "active": False,
            "battleId": None,
            "candidates": [],
            "votes": {},
            "closesAt": None,
        }


# ==============================================================================
# 9. Concurrent Candidate Submissions (Duplicate & 4-Candidate Cap)
# ==============================================================================


@pytest.mark.asyncio
async def test_9_concurrent_candidate_submissions_dedup_and_four_cap(
    soundclash_db_engine: AsyncEngine,
):
    """Verify concurrent submit_candidate races enforce duplicate rejection and the 4-candidate limit."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as setup_session:
        users = await _load_users(setup_session)
        host = users["u_501"]
        listener = users["u_502"]
        codj = users["u_503"]
        await _create_lounge_with_members(setup_session, join_users=[listener, codj])
        lounge_id = "lg_sc_001"

    async def _submit(user: User, track_id: str):
        async with session_maker() as s:
            try:
                res = await soundclash_service.submit_candidate(s, lounge_id, user, track_id)
                return ("ok", res.candidate_track_ids)
            except AppException as exc:
                return ("err", exc.code)

    # Part A: 3 concurrent submissions for the exact same track -> strictly 1 succeeds, 2 DUPLICATE_CANDIDATE
    dup_outcomes = await asyncio.gather(
        _submit(host, "t_2002"),
        _submit(listener, "t_2002"),
        _submit(codj, "t_2002"),
    )
    assert sum(1 for kind, _ in dup_outcomes if kind == "ok") == 1
    assert sorted(val for kind, val in dup_outcomes if kind == "err") == [
        "DUPLICATE_CANDIDATE",
        "DUPLICATE_CANDIDATE",
    ]
    assert soundclash_service.get_soundclash_snapshot(lounge_id)["candidates"] == ["t_2002"]

    # Part B: 5 concurrent distinct tracks submitted when 1 is already staged -> 3 succeed, 2 MAX_CANDIDATES_REACHED
    cap_outcomes = await asyncio.gather(
        _submit(host, "t_2003"),
        _submit(listener, "t_2004"),
        _submit(codj, "t_2005"),
        _submit(host, "t_2006"),
        _submit(listener, "t_2007"),
    )
    assert sum(1 for kind, _ in cap_outcomes if kind == "ok") == 3
    assert sorted(val for kind, val in cap_outcomes if kind == "err") == [
        "MAX_CANDIDATES_REACHED",
        "MAX_CANDIDATES_REACHED",
    ]
    final_staged = soundclash_service.get_soundclash_snapshot(lounge_id)["candidates"]
    assert len(final_staged) == 4
    assert len(set(final_staged)) == 4


# ==============================================================================
# 10. Vote Persistence Rollback on DB Failure
# ==============================================================================


@pytest.mark.asyncio
async def test_10_vote_persistence_rollback_restores_in_memory_and_db_state(
    soundclash_db_engine: AsyncEngine,
):
    """Verify vote_candidate restores both in-memory tallies/user-vote map and DB state on commit failure."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(session, join_users=[listener])
        lounge_id = "lg_sc_001"

        opened = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2002", "t_2003"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, opened.battle_id, listener, "t_2002")

        # Simulate DB commit failure on both a vote switch (listener) and a new vote (host)
        with patch.object(session, "commit", new=AsyncMock(side_effect=RuntimeError("simulated DB failure"))):
            with pytest.raises(AppException) as exc_switch_fail:
                await soundclash_service.vote_candidate(
                    session, lounge_id, opened.battle_id, listener, "t_2003"
                )
            assert exc_switch_fail.value.code == "PERSISTENCE_FAILED"

            with pytest.raises(AppException) as exc_new_fail:
                await soundclash_service.vote_candidate(
                    session, lounge_id, opened.battle_id, host, "t_2003"
                )
            assert exc_new_fail.value.code == "PERSISTENCE_FAILED"

        # In-memory snapshot and user deduplication state are fully restored
        snap = soundclash_service.get_soundclash_snapshot(lounge_id)
        assert snap["votes"] == {"t_2002": 1, "t_2003": 0}

        # Listener's original vote for t_2002 is still remembered (deduplicated as changed=False)
        dup_check = await soundclash_service.vote_candidate(
            session, lounge_id, opened.battle_id, listener, "t_2002"
        )
        assert dup_check.changed is False
        assert dup_check.votes == {"t_2002": 1, "t_2003": 0}

        # DB counts match identically
        db_cands = (
            await session.execute(
                select(SoundclashCandidate).where(SoundclashCandidate.battle_id == opened.battle_id)
            )
        ).scalars().all()
        assert {c.track_id: c.vote_count for c in db_cands} == {"t_2002": 1, "t_2003": 0}


# ==============================================================================
# 11. Empty Next Up Queue & Winner Already at Slot 1 (Normal + Position Collision)
# ==============================================================================


@pytest.mark.asyncio
async def test_11_splice_empty_next_up_and_winner_already_at_slot_1(
    soundclash_db_engine: AsyncEngine,
):
    """Verify splicing into an empty queue and resolving a winner already at Next Up slot 1 (with/without collision)."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        # Start with completely empty Next Up queue
        await _create_lounge_with_members(session, queue_track_ids=[], join_users=[listener])
        lounge_id = "lg_sc_001"

        # Part A: Winner spliced into empty Next Up gets DEFAULT_SPARSE_STEP (1000)
        b_empty = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2003", "t_2004"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b_empty.battle_id, listener, "t_2003")
        res_empty = await soundclash_service.resolve_battle(session, lounge_id, b_empty.battle_id, host)

        assert res_empty.spliced is True
        assert [e.track_id for e in res_empty.queue_state.next_up] == ["t_2003"]
        assert res_empty.queue_state.next_up[0].position == DEFAULT_SPARSE_STEP
        assert res_empty.queue_state.queue_version == 2

        # Add a second track (t_2004 at pos 2000) so queue is [t_2003 (1000), t_2004 (2000)]
        await room_state_manager.add_track(session, lounge_id, "t_2004", host.id)

        # Part B: Winner (t_2003) is ALREADY at slot 1 with strict position < slot 2 -> no duplicate, position preserved
        b_slot1 = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2003", "t_2005"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b_slot1.battle_id, listener, "t_2003")
        res_slot1 = await soundclash_service.resolve_battle(session, lounge_id, b_slot1.battle_id, host)

        assert [e.track_id for e in res_slot1.queue_state.next_up] == ["t_2003", "t_2004"]
        assert [e.position for e in res_slot1.queue_state.next_up] == [1000, 2000]

        # Part C: Force a position collision at slot 1 & slot 2 (both position=1000) -> splice resolves collision
        await session.execute(
            update(QueueEntry)
            .where(QueueEntry.lounge_id == lounge_id, QueueEntry.track_id == "t_2004")
            .values(position=1000)
        )
        await session.commit()
        room_state_manager.clear_cache_for_testing()

        b_collide = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2003", "t_2006"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b_collide.battle_id, listener, "t_2003")
        res_collide = await soundclash_service.resolve_battle(session, lounge_id, b_collide.battle_id, host)

        assert [e.track_id for e in res_collide.queue_state.next_up] == ["t_2003", "t_2004"]
        assert res_collide.queue_state.next_up[0].position == 500
        assert res_collide.queue_state.next_up[1].position == 1000


# ==============================================================================
# 12. Ending a Lounge With an Open Battle & Concurrent End/Open Race
# ==============================================================================


@pytest.mark.asyncio
async def test_12_end_lounge_closes_open_battle_and_prevents_post_end_battles(
    soundclash_db_engine: AsyncEngine,
):
    """Verify end_lounge closes open Soundclash battles in DB, clears memory, and races cleanly with open_battle."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(session, join_users=[listener])
        lounge_id = "lg_sc_001"

        opened = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2002", "t_2003"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, opened.battle_id, listener, "t_2002")

        # End lounge while battle is actively open
        await end_lounge(session, lounge_id, host)

        # Open battle MUST be transitioned cleanly in DB (no orphaned 'open' battle)
        db_battle = (
            await session.execute(
                select(SoundclashBattle).where(SoundclashBattle.id == opened.battle_id)
            )
        ).scalar_one()
        assert db_battle.status == "resolved"
        assert db_battle.winning_track_id is None

        # Audit event recorded for lounge-ended closure
        end_battle_evts = (
            await session.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == lounge_id,
                    QueueEvent.event_type == "battleResolved",
                )
            )
        ).scalars().all()
        assert len(end_battle_evts) == 1
        assert end_battle_evts[0].payload["battleId"] == opened.battle_id
        assert end_battle_evts[0].payload["reason"] == "lounge_ended"
        assert end_battle_evts[0].payload["spliced"] is False

        # In-memory Soundclash state is empty/idle
        assert soundclash_service.get_soundclash_snapshot(lounge_id) == {
            "active": False,
            "battleId": None,
            "candidates": [],
            "votes": {},
            "closesAt": None,
        }

        # All Soundclash mutations rejected on ended lounge
        for coro in (
            soundclash_service.submit_candidate(session, lounge_id, host, "t_2004"),
            soundclash_service.open_battle(session, lounge_id, host, candidate_track_ids=["t_2004", "t_2005"]),
            soundclash_service.vote_candidate(session, lounge_id, opened.battle_id, listener, "t_2002"),
            soundclash_service.resolve_battle(session, lounge_id, opened.battle_id, host),
        ):
            with pytest.raises(AppException) as exc_end:
                await coro
            assert exc_end.value.status_code == 409
            assert exc_end.value.code == "LOUNGE_ENDED"

    # Concurrent race: end_lounge vs open_battle on a second lounge -> zero orphaned open battles or stale memory
    async with session_maker() as setup_s:
        users = await _load_users(setup_s)
        host = users["u_501"]
        await _create_lounge_with_members(
            setup_s,
            lounge_id="lg_sc_race_end",
            invite_code="SP-SCRACE",
        )

    async def _run_end():
        async with session_maker() as s:
            return await end_lounge(s, "lg_sc_race_end", host)

    async def _run_open():
        async with session_maker() as s:
            try:
                return await soundclash_service.open_battle(
                    s, "lg_sc_race_end", host, candidate_track_ids=["t_2002", "t_2003"]
                )
            except AppException as exc:
                return exc.code

    await asyncio.gather(_run_end(), _run_open())

    async with session_maker() as check_s:
        lounge_row = (
            await check_s.execute(select(DJLounge).where(DJLounge.id == "lg_sc_race_end"))
        ).scalar_one()
        assert lounge_row.status == "ended"
        still_open = (
            await check_s.execute(
                select(SoundclashBattle).where(
                    SoundclashBattle.lounge_id == "lg_sc_race_end",
                    SoundclashBattle.status == "open",
                )
            )
        ).scalars().all()
        assert still_open == []
        assert soundclash_service.get_soundclash_snapshot("lg_sc_race_end")["active"] is False


# ==============================================================================
# 13. Zero-Vote Tie & Equal Acoustic-Score Submission-Order Fallback
# ==============================================================================


@pytest.mark.asyncio
async def test_13_zero_vote_tie_and_equal_acoustic_score_fallback(
    soundclash_db_engine: AsyncEngine,
):
    """Verify 0-0 zero-vote tie resolution and equal-acoustic-score fallback to submission order with active track."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        # Create two tracks with identical acoustic profiles (126 BPM, 8A, energy 0.78, valence 0.65)
        session.add_all(
            [
                Track(
                    id="t_eq_first",
                    title="Mirror Pulse Alpha",
                    artist="Synth Duo",
                    duration_seconds=200,
                    audio_asset_url="/assets/audio/t_2005.wav",
                    bpm=126.0,
                    camelot_key="8A",
                    energy=0.78,
                    valence=0.65,
                ),
                Track(
                    id="t_eq_second",
                    title="Mirror Pulse Beta",
                    artist="Synth Duo",
                    duration_seconds=200,
                    audio_asset_url="/assets/audio/t_2005.wav",
                    bpm=126.0,
                    camelot_key="8A",
                    energy=0.78,
                    valence=0.65,
                ),
            ]
        )
        await session.commit()

        await _create_lounge_with_members(session, current_track_id="t_2001", join_users=[listener])
        lounge_id = "lg_sc_001"

        # Part A: 0-0 zero-vote tie against t_2001 (124 BPM, 8A) -> t_2005 (8A) beats t_2002 (3B clash)
        b_zero = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2002", "t_2005"]
        )
        res_zero = await soundclash_service.resolve_battle(session, lounge_id, b_zero.battle_id, host)
        assert res_zero.votes == {"t_2002": 0, "t_2005": 0}
        assert res_zero.winning_track_id == "t_2005"
        assert res_zero.tie_broken_by == "acoustic_compatibility"

        # Part B: Equal acoustic scores with active current_track (t_2001) -> falls back to submission order
        b_eq = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_eq_second", "t_eq_first"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, b_eq.battle_id, host, "t_eq_second")
        await soundclash_service.vote_candidate(session, lounge_id, b_eq.battle_id, listener, "t_eq_first")

        res_eq = await soundclash_service.resolve_battle(session, lounge_id, b_eq.battle_id, host)
        # t_eq_second was submitted first (index 0) even though 't_eq_first' is lexicographically smaller
        assert res_eq.winning_track_id == "t_eq_second"
        assert res_eq.tie_broken_by == "submission_order"


# ==============================================================================
# 14. Already-Playing Winner Resolution (Promoted Mid-Battle)
# ==============================================================================


@pytest.mark.asyncio
async def test_14_already_playing_winner_resolves_cleanly_without_duplicating_queue(
    soundclash_db_engine: AsyncEngine,
):
    """Verify battle resolves cleanly without sticking open or duplicating Next Up if winner entered Now Playing."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as session:
        users = await _load_users(session)
        host = users["u_501"]
        listener = users["u_502"]

        await _create_lounge_with_members(
            session,
            current_track_id="t_2001",
            queue_track_ids=["t_2002", "t_2003"],
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"

        opened = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2003", "t_2004"]
        )
        await soundclash_service.vote_candidate(session, lounge_id, opened.battle_id, listener, "t_2003")

        # Mid-battle: Host force-segues into t_2003 so t_2003 is now Now Playing!
        await room_state_manager.force_segue(session, lounge_id, host.id, target_track_id="t_2003")
        pre_room = await room_state_manager.get_or_hydrate_room(session, lounge_id)
        assert pre_room.now_playing is not None and pre_room.now_playing.track_id == "t_2003"
        assert [e.track_id for e in pre_room.next_up] == ["t_2002"]
        pre_qv = pre_room.queue_version

        # Resolve must succeed (not 409) and close battle without duplicating t_2003 into Next Up
        res = await soundclash_service.resolve_battle(session, lounge_id, opened.battle_id, host)
        assert res.already_resolved is False
        assert res.winning_track_id == "t_2003"
        assert res.spliced is False
        assert "already playing" in res.announcement.lower()
        assert [e.track_id for e in res.queue_state.next_up] == ["t_2002"]
        assert res.queue_state.queue_version == pre_qv

        # DB battle is resolved and audit event records spliced=False, spliceSkippedReason='already_playing'
        db_battle = (
            await session.execute(
                select(SoundclashBattle).where(SoundclashBattle.id == opened.battle_id)
            )
        ).scalar_one()
        assert db_battle.status == "resolved"
        assert db_battle.winning_track_id == "t_2003"

        evt = (
            await session.execute(
                select(QueueEvent).where(
                    QueueEvent.lounge_id == lounge_id,
                    QueueEvent.event_type == "battleResolved",
                )
            )
        ).scalar_one()
        assert evt.payload["spliced"] is False
        assert evt.payload["spliceSkippedReason"] == "already_playing"

        # Repeat resolution returns exact idempotent result with spliced=False
        res_dup = await soundclash_service.resolve_battle(session, lounge_id, opened.battle_id, host)
        assert res_dup.already_resolved is True
        assert res_dup.winning_track_id == "t_2003"
        assert res_dup.spliced is False

        # Lounge is unblocked for a subsequent battle
        b_next = await soundclash_service.open_battle(
            session, lounge_id, host, candidate_track_ids=["t_2005", "t_2006"]
        )
        assert b_next.status == "open"


# ==============================================================================
# 15. RoomState Lock Held Through Commit/Rollback & FOR UPDATE Verification
# ==============================================================================


@pytest.mark.asyncio
async def test_15_resolve_holds_room_lock_through_commit_rollback_and_uses_for_update(
    soundclash_db_engine: AsyncEngine,
):
    """Verify RoomState lock stays held across splice+commit+rollback (no uncommitted reads) and FOR UPDATE is applied."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as setup_session:
        users = await _load_users(setup_session)
        host = users["u_501"]
        listener = users["u_502"]
        await _create_lounge_with_members(
            setup_session,
            queue_track_ids=["t_2002"],
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"
        opened = await soundclash_service.open_battle(
            setup_session, lounge_id, host, candidate_track_ids=["t_2005", "t_2006"]
        )
        await soundclash_service.vote_candidate(
            setup_session, lounge_id, opened.battle_id, listener, "t_2005"
        )
        battle_id = opened.battle_id

    # Part A: Pause inside resolve_battle's db.commit(), launch a concurrent RoomState reader, then fail commit.
    # Because RoomState lock is held through commit & rollback, the reader MUST block until rollback finishes
    # and NEVER observe the uncommitted spliced winner (t_2005)!
    commit_entered = asyncio.Event()
    release_commit = asyncio.Event()
    observed_lock_held_at_commit = False
    reader_finished_before_rollback = False
    reader_observed_tracks: List[str] = []

    async def _run_failing_resolve():
        nonlocal observed_lock_held_at_commit
        async with session_maker() as s:
            async def _delayed_failing_commit():
                nonlocal observed_lock_held_at_commit
                observed_lock_held_at_commit = room_state_manager.get_room_lock(lounge_id).locked()
                commit_entered.set()
                await release_commit.wait()
                raise RuntimeError("forced commit failure")

            with patch.object(s, "commit", new=AsyncMock(side_effect=_delayed_failing_commit)):
                with pytest.raises(AppException) as exc:
                    await soundclash_service.resolve_battle(s, lounge_id, battle_id, host)
                assert exc.value.code == "PERSISTENCE_FAILED"

    async def _run_concurrent_reader():
        nonlocal reader_finished_before_rollback, reader_observed_tracks
        await commit_entered.wait()
        async with session_maker() as s:
            room = await room_state_manager.get_or_hydrate_room(s, lounge_id)
            if not release_commit.is_set():
                reader_finished_before_rollback = True
            reader_observed_tracks = [e.track_id for e in room.next_up]

    resolve_task = asyncio.create_task(_run_failing_resolve())
    reader_task = asyncio.create_task(_run_concurrent_reader())

    await commit_entered.wait()
    await asyncio.sleep(0.05)  # Give reader a chance to attempt acquiring get_room_lock while commit is paused
    assert not reader_task.done(), "RoomState reader bypassed room lock before commit/rollback!"
    release_commit.set()

    await asyncio.gather(resolve_task, reader_task)
    assert observed_lock_held_at_commit is True
    assert reader_finished_before_rollback is False
    assert reader_observed_tracks == ["t_2002"]  # Uncommitted t_2005 was NEVER exposed

    # Part B: Verify SELECT ... FOR UPDATE is emitted in strict DB lock order (dj_lounges -> soundclash_battles)
    # across resolve_battle, open_battle, and vote_candidate, plus idempotent resolution when frozen
    async with session_maker() as verify_session:
        orig_execute = verify_session.execute

        def _capture_for_update():
            captured: List[str] = []

            async def _spying_execute(statement, *args, **kwargs):
                if getattr(statement, "_for_update_arg", None) is not None:
                    sql_text = str(statement)
                    if "FROM dj_lounges" in sql_text:
                        captured.append("dj_lounges")
                    elif "FROM soundclash_battles" in sql_text:
                        captured.append("soundclash_battles")
                return await orig_execute(statement, *args, **kwargs)

            return captured, _spying_execute

        # 1. resolve_battle locks dj_lounges -> soundclash_battles
        res_locks, res_spy = _capture_for_update()
        with patch.object(verify_session, "execute", side_effect=res_spy):
            res_ok = await soundclash_service.resolve_battle(verify_session, lounge_id, battle_id, host)

        assert res_ok.already_resolved is False
        assert res_ok.winning_track_id == "t_2005"
        assert res_locks[:2] == ["dj_lounges", "soundclash_battles"]

        # 2. Idempotent repeat returns committed result even if mutations are now frozen
        room_state_manager.set_mutations_frozen(lounge_id, True)
        res_frozen_repeat = await soundclash_service.resolve_battle(
            verify_session, lounge_id, battle_id, host
        )
        assert res_frozen_repeat.already_resolved is True
        assert res_frozen_repeat.winning_track_id == "t_2005"
        assert res_frozen_repeat.spliced is True
        room_state_manager.set_mutations_frozen(lounge_id, False)

        # 3. open_battle locks dj_lounges -> soundclash_battles
        open_locks, open_spy = _capture_for_update()
        with patch.object(verify_session, "execute", side_effect=open_spy):
            b2 = await soundclash_service.open_battle(
                verify_session, lounge_id, host, candidate_track_ids=["t_2007", "t_2008"]
            )
        assert open_locks[:2] == ["dj_lounges", "soundclash_battles"]

        # 4. vote_candidate locks dj_lounges -> soundclash_battles
        vote_locks, vote_spy = _capture_for_update()
        with patch.object(verify_session, "execute", side_effect=vote_spy):
            await soundclash_service.vote_candidate(
                verify_session, lounge_id, b2.battle_id, listener, "t_2007"
            )
        assert vote_locks[:2] == ["dj_lounges", "soundclash_battles"]


# ==============================================================================
# 16. submit_candidate Lock Order, No FOR UPDATE, Clean Read-Only Transaction
# ==============================================================================


@pytest.mark.asyncio
async def test_16_submit_candidate_lock_order_no_for_update_and_clean_tx(
    soundclash_db_engine: AsyncEngine,
):
    """Verify submit_candidate acquires Soundclash -> RoomState lock before DB reads, uses no FOR UPDATE, and leaves no open tx."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as setup_session:
        users = await _load_users(setup_session)
        host = users["u_501"]
        listener = users["u_502"]
        await _create_lounge_with_members(
            setup_session,
            queue_track_ids=["t_2002"],
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"

    # Part A: Verify exact lock acquisition order (Soundclash -> RoomState -> DB query),
    # zero FOR UPDATE row locks, and clean transaction closure on return
    events: List[str] = []
    for_update_count = 0

    async with session_maker() as s:
        assert not s.in_transaction()
        orig_sc_get = soundclash_service._get_lock
        orig_rm_get = room_state_manager.get_room_lock
        orig_execute = s.execute

        class _TrackingLock:
            def __init__(self, inner: asyncio.Lock, label: str):
                self._inner = inner
                self._label = label

            async def __aenter__(self):
                await self._inner.acquire()
                events.append(f"acquire:{self._label}")
                return self

            async def __aexit__(self, exc_type, exc, tb):
                events.append(f"release:{self._label}")
                self._inner.release()

        def _wrapped_sc(lid: str):
            return _TrackingLock(orig_sc_get(lid), "soundclash")

        def _wrapped_rm(lid: str):
            return _TrackingLock(orig_rm_get(lid), "room_state")

        async def _spying_execute(statement, *args, **kwargs):
            nonlocal for_update_count
            if getattr(statement, "_for_update_arg", None) is not None:
                for_update_count += 1
            if "first_db_query" not in events:
                events.append("first_db_query")
            return await orig_execute(statement, *args, **kwargs)

        with (
            patch.object(soundclash_service, "_get_lock", side_effect=_wrapped_sc),
            patch.object(room_state_manager, "get_room_lock", side_effect=_wrapped_rm),
            patch.object(s, "execute", side_effect=_spying_execute),
        ):
            res = await soundclash_service.submit_candidate(s, lounge_id, listener, "t_2003")

        assert res.candidate_track_ids == ["t_2003"]
        # Soundclash lock -> RoomState lock -> DB queries -> RoomState release -> Soundclash release
        assert events == [
            "acquire:soundclash",
            "acquire:room_state",
            "first_db_query",
            "release:room_state",
            "release:soundclash",
        ]
        # No FOR UPDATE row locks used for in-memory candidate staging
        assert for_update_count == 0
        # No database transaction left open on successful read-only submission
        assert s.in_transaction() is False

    # Part B: Concurrent submit_candidate + RoomStateManager.add_track run without deadlock
    async def _submit_more():
        async with session_maker() as s1:
            return await soundclash_service.submit_candidate(s1, lounge_id, host, "t_2004")

    async def _add_queue_track():
        async with session_maker() as s2:
            return await room_state_manager.add_track(s2, lounge_id, "t_2005", host.id)

    submit_res, room_res = await asyncio.gather(_submit_more(), _add_queue_track())
    assert submit_res.candidate_track_ids == ["t_2003", "t_2004"]
    assert [e.track_id for e in room_res.next_up] == ["t_2002", "t_2005"]


# ==============================================================================
# 17. Failed resolve_battle Rollback Cannot Overwrite Concurrent Queue Mutation
# ==============================================================================


@pytest.mark.asyncio
async def test_17_failed_resolve_rollback_cannot_overwrite_concurrent_queue_mutation(
    soundclash_db_engine: AsyncEngine,
):
    """Verify a failed resolve_battle rollback blocks concurrent queue writers until restored and never clobbers them."""
    session_maker = create_session_maker(soundclash_db_engine)
    async with session_maker() as setup_session:
        users = await _load_users(setup_session)
        host = users["u_501"]
        listener = users["u_502"]
        await _create_lounge_with_members(
            setup_session,
            queue_track_ids=["t_2002"],
            join_users=[listener],
        )
        lounge_id = "lg_sc_001"
        opened = await soundclash_service.open_battle(
            setup_session, lounge_id, host, candidate_track_ids=["t_2005", "t_2006"]
        )
        await soundclash_service.vote_candidate(
            setup_session, lounge_id, opened.battle_id, listener, "t_2005"
        )
        battle_id = opened.battle_id

    commit_entered = asyncio.Event()
    release_commit = asyncio.Event()
    writer_completed_before_rollback = False

    async def _failing_resolve():
        async with session_maker() as s:
            async def _paused_failing_commit():
                commit_entered.set()
                await release_commit.wait()
                raise RuntimeError("simulated DB commit failure during resolve")

            with patch.object(s, "commit", new=AsyncMock(side_effect=_paused_failing_commit)):
                with pytest.raises(AppException) as exc:
                    await soundclash_service.resolve_battle(s, lounge_id, battle_id, host)
                assert exc.value.code == "PERSISTENCE_FAILED"

    async def _concurrent_queue_writer():
        nonlocal writer_completed_before_rollback
        await commit_entered.wait()
        async with session_maker() as s:
            updated_room = await room_state_manager.add_track(s, lounge_id, "t_2008", host.id)
            if not release_commit.is_set():
                writer_completed_before_rollback = True
            return updated_room

    resolve_task = asyncio.create_task(_failing_resolve())
    writer_task = asyncio.create_task(_concurrent_queue_writer())

    await commit_entered.wait()
    await asyncio.sleep(0.05)  # Give concurrent writer time to attempt acquiring RoomState lock
    assert not writer_task.done(), "Concurrent queue writer acquired RoomState lock before resolve rollback finished!"
    release_commit.set()

    _, writer_room = await asyncio.gather(resolve_task, writer_task)
    assert writer_completed_before_rollback is False
    # Concurrent add_track("t_2008") succeeded cleanly on top of the rolled-back state (no uncommitted t_2005!)
    assert [e.track_id for e in writer_room.next_up] == ["t_2002", "t_2008"]

    # Verify DB and RoomState cache both preserve t_2008 and still keep battle open for clean retry
    async with session_maker() as verify_session:
        cached_room = await room_state_manager.get_or_hydrate_room(verify_session, lounge_id)
        assert [e.track_id for e in cached_room.next_up] == ["t_2002", "t_2008"]

        db_entries = (
            await verify_session.execute(
                select(QueueEntry)
                .where(QueueEntry.lounge_id == lounge_id)
                .order_by(QueueEntry.position.asc())
            )
        ).scalars().all()
        assert [e.track_id for e in db_entries] == ["t_2002", "t_2008"]

        db_battle = (
            await verify_session.execute(
                select(SoundclashBattle).where(SoundclashBattle.id == battle_id)
            )
        ).scalar_one()
        assert db_battle.status == "open"

        # Retrying resolution now succeeds and splices t_2005 cleanly ahead of [t_2002, t_2008]
        retry_res = await soundclash_service.resolve_battle(verify_session, lounge_id, battle_id, host)
        assert retry_res.already_resolved is False
        assert retry_res.winning_track_id == "t_2005"
        assert [e.track_id for e in retry_res.queue_state.next_up] == ["t_2005", "t_2002", "t_2008"]
