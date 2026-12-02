"""Soundclash Queue Battles Core Engine (Module 12 Backend Phase 1 — REQ-022, REQ-038, REQ-042, REQ-070, REQ-091).

Implements the authoritative domain service for crowd Soundclash Queue Battles:
1. Candidate submission & staging (2–4 unique valid challenger tracks, rejecting currently playing track).
2. Battle creation (`open_battle`) with lounge-scoped Host/Co-DJ/Admin authorization and DB persistence.
3. Real-time voting (`vote_candidate`) with per-lounge serialization and strict per-user vote deduplication
   (1 active vote per user per battle; duplicate identical votes are idempotent no-ops; switching candidate
   moves the user's single vote cleanly).
4. Deterministic battle resolution (`resolve_battle`) with explicit Host/Co-DJ tie-breaking, automatic
   acoustic-compatibility + submission-order fallback tie-breaking, RAG-grounded winner banter,
   strict resolution idempotency, atomic slot-1 Next Up queue splicing via `RoomStateManager`,
   graceful handling when a winning candidate entered Now Playing mid-battle, and safe post-resolution
   / lounge-end state cleanup.

CONCURRENCY, LOCK ORDERING & MULTI-WORKER BOUNDARY DOCUMENTATION:
=================================================================
1. Strict Lock Hierarchy (Zero Deadlocks):
   - In-process asyncio locks: ALWAYS acquire `SoundclashService._get_lock(lounge_id)` BEFORE
     `RoomStateManager.get_room_lock(lounge_id)`. `RoomStateManager` never acquires Soundclash locks.
   - Database row locks: ALWAYS acquire `SELECT ... FOR UPDATE` on `DJLounge` FIRST, then
     `SELECT ... FOR UPDATE` on `SoundclashBattle` SECOND, matching `RoomStateManager` and `end_lounge`.
   - Resolution Atomicity: `resolve_battle` holds BOTH `SoundclashService._get_lock(lounge_id)` AND
     `RoomStateManager.get_room_lock(lounge_id)` across splice, DB commit, and rollback restoration so
     no concurrent reader or writer can ever observe uncommitted `RoomState` cache mutations.

2. Single-Process, Non-Restart-Durable `votes_by_user` Limitation (Phase 1 MVP Scope):
   - The frozen PRD Section 7.2.2 database schema defines `soundclash_battles` and
     `soundclash_candidates` without a dedicated `soundclash_votes` join table.
   - Accordingly, per-user vote identity (`_ActiveBattleState.votes_by_user`) is held in process
     memory per open battle (consistent with `RoomStateManager` and `SentimentEngine` single-worker
     MVP boundaries).
   - Within a single process lifetime, per-user vote deduplication and vote switching are strictly
     enforced, and `SELECT ... FOR UPDATE` protects aggregate `SoundclashCandidate.vote_count`,
     single-open-battle integrity, and resolution idempotency in PostgreSQL.
   - LIMITATION: Across a process restart mid-battle or across multiple Gunicorn/Uvicorn workers,
     `_build_active_state_from_db` restores aggregate `vote_count` from PostgreSQL while resetting
     `votes_by_user = {}`. Therefore, per-user deduplication across restarts or horizontal workers
     is NOT durable in Phase 1 and will require either a `soundclash_votes(battle_id, user_id, track_id)`
     table with `UNIQUE(battle_id, user_id)` or `QueueEvent` vote-log replay in a future hardening phase.

Phase 1 scope: core domain engine only (no REST routers, WebSocket handlers, frontend, or background timers).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid
from weakref import WeakKeyDictionary

from fastapi import status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import AppException
from app.core.logging import get_logger
from app.db.base import utc_now
from app.db.session import get_session_maker
from app.models.chat import ChatMessage
from app.models.lounge import DJLounge
from app.models.queue import QueueEntry, QueueEvent
from app.models.soundclash import SoundclashBattle, SoundclashCandidate
from app.models.track import Track
from app.models.user import User
from app.schemas.lounge import format_iso_utc
from app.schemas.websocket import make_ws_envelope
from app.services.acoustic_matcher import evaluate_candidate_segue
from app.services.lounge_service import (
    _load_lounge_with_relations,
    _next_event_ts_ms,
    assert_lounge_participant,
    broadcast_queue_update,
)
from app.services.rag_generator import _pick_priority_event
from app.services.room_state_manager import RoomState, SoundclashStageState, room_state_manager
from app.services.sentiment_engine import sentiment_engine
from app.websocket.connection_manager import connection_manager

logger = get_logger("services.soundclash")

MIN_SOUNDCLASH_CANDIDATES = 2
MAX_SOUNDCLASH_CANDIDATES = 4
DEFAULT_BATTLE_DURATION_SECONDS = 30
MIN_BATTLE_DURATION_SECONDS = 5
MAX_BATTLE_DURATION_SECONDS = 300


# ==============================================================================
# Result & In-Memory State Data Structures
# ==============================================================================

@dataclass(frozen=True)
class StagedCandidate:
    """A challenger track staged for the next Soundclash battle."""

    track_id: str
    submitted_by_user_id: str
    submitted_at: datetime


@dataclass
class _ActiveBattleState:
    """Authoritative in-memory state for an open Soundclash battle."""

    battle_id: str
    lounge_id: str
    candidate_track_ids: List[str]
    candidate_ids_by_track: Dict[str, str]
    votes_by_track: Dict[str, int]
    votes_by_user: Dict[str, str] = field(default_factory=dict)
    opened_at: datetime = field(default_factory=utc_now)
    closes_at: datetime = field(default_factory=utc_now)

    def clone(self) -> "_ActiveBattleState":
        return _ActiveBattleState(
            battle_id=self.battle_id,
            lounge_id=self.lounge_id,
            candidate_track_ids=list(self.candidate_track_ids),
            candidate_ids_by_track=dict(self.candidate_ids_by_track),
            votes_by_track=dict(self.votes_by_track),
            votes_by_user=dict(self.votes_by_user),
            opened_at=self.opened_at,
            closes_at=self.closes_at,
        )


@dataclass
class _LoungeSoundclashState:
    """Per-lounge container holding staged candidates and optional active battle."""

    staged_candidates: List[StagedCandidate] = field(default_factory=list)
    active_battle: Optional[_ActiveBattleState] = None


@dataclass(frozen=True)
class SoundclashSubmitResult:
    """Result of staging a Soundclash challenger track."""

    lounge_id: str
    candidate_track_ids: List[str]
    status: str = "staging"


@dataclass(frozen=True)
class SoundclashOpenResult:
    """Result of opening a timed Soundclash battle."""

    battle_id: str
    lounge_id: str
    candidate_track_ids: List[str]
    opened_at: str
    closes_at: str
    closes_at_ms: int
    votes: Dict[str, int]
    status: str = "open"


@dataclass(frozen=True)
class SoundclashVoteResult:
    """Result of casting or switching a listener vote in an open battle."""

    battle_id: str
    lounge_id: str
    track_id: str
    user_id: str
    votes: Dict[str, int]
    changed: bool
    previous_track_id: Optional[str] = None


@dataclass(frozen=True)
class SoundclashResolveResult:
    """Result of resolving a Soundclash battle and splicing the winner into Next Up slot 1."""

    battle_id: str
    lounge_id: str
    winning_track_id: str
    votes: Dict[str, int]
    tie_broken_by: Optional[str]
    already_resolved: bool
    announcement: str
    source_events: List[str]
    queue_state: Optional[RoomState] = None
    spliced: bool = True


# ==============================================================================
# Soundclash Core Service
# ==============================================================================

class SoundclashService:
    """Core Soundclash battle engine managing submissions, battles, votes, tie-breaks, and splicing."""

    def __init__(self) -> None:
        self._lounge_states: Dict[str, _LoungeSoundclashState] = {}
        self._locks: "WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
            WeakKeyDictionary()
        )
        self._timers: "WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, Tuple[str, asyncio.Task[None]]]]" = (
            WeakKeyDictionary()
        )

    def get_lounge_lock(self, lounge_id: str) -> asyncio.Lock:
        """Public accessor for the per-lounge Soundclash asyncio.Lock (strict order: Lounge -> Soundclash -> RoomState)."""
        return self._get_lock(lounge_id)

    def _get_lock(self, lounge_id: str) -> asyncio.Lock:
        """Return a per-lounge asyncio.Lock bound to the active running event loop.

        Strict lock hierarchy: ALWAYS acquire SoundclashService._get_lock(lounge_id)
        BEFORE RoomStateManager.get_room_lock(lounge_id) to guarantee zero deadlocks.
        """
        loop = asyncio.get_running_loop()
        loop_locks = self._locks.get(loop)
        if loop_locks is None:
            loop_locks = {}
            self._locks[loop] = loop_locks
        lock = loop_locks.get(lounge_id)
        if lock is None:
            lock = asyncio.Lock()
            loop_locks[lounge_id] = lock
        return lock

    def _get_state(self, lounge_id: str) -> _LoungeSoundclashState:
        state = self._lounge_states.get(lounge_id)
        if state is None:
            state = _LoungeSoundclashState()
            self._lounge_states[lounge_id] = state
        return state

    # --------------------------------------------------------------------------
    # Authorization & Lifecycle Guards
    # --------------------------------------------------------------------------

    @staticmethod
    def _assert_lounge_operational(
        lounge: DJLounge,
        lounge_id: str,
        *,
        require_enabled: bool = True,
        require_not_frozen: bool = True,
    ) -> None:
        if lounge.status == "ended":
            raise AppException(
                message="Soundclash operations are not allowed in an ended DJ Lounge.",
                status_code=status.HTTP_409_CONFLICT,
                code="LOUNGE_ENDED",
            )
        if require_enabled and not bool(lounge.soundclash_enabled):
            raise AppException(
                message="Soundclash Queue Battles are disabled for this DJ Lounge.",
                status_code=status.HTTP_400_BAD_REQUEST,
                code="SOUNDCLASH_DISABLED",
            )
        if require_not_frozen and room_state_manager.is_mutations_frozen(lounge_id):
            raise AppException(
                message="Soundclash mutations are frozen while the Host is disconnected.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="MUTATIONS_FROZEN",
            )

    @staticmethod
    def _assert_battle_controller(
        lounge: DJLounge,
        current_user: User,
        membership: Dict[str, Any],
    ) -> None:
        """Enforce strictly lounge-scoped Host, Co-DJ, or global Admin privileges (REQ-015, REQ-070, REQ-091).

        Never falls back to global User.role == 'co_dj' for privileges in an unrelated lounge.
        """
        lounge_role = membership["participantRoles"].get(current_user.id, "listener")
        is_admin = current_user.role == "admin"
        is_host = (current_user.id == lounge.host_user_id) or (lounge_role == "host")
        is_co_dj = lounge_role == "co_dj"

        if not (is_admin or is_host or is_co_dj):
            raise AppException(
                message="Only the Host, a lounge Co-DJ, or an Admin may open or resolve a Soundclash battle.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="FORBIDDEN",
            )

    @staticmethod
    async def _find_open_battle_in_db(
        db: AsyncSession,
        lounge_id: str,
        *,
        for_update: bool = False,
    ) -> Optional[SoundclashBattle]:
        stmt = (
            select(SoundclashBattle)
            .where(
                SoundclashBattle.lounge_id == lounge_id,
                SoundclashBattle.status == "open",
            )
            .options(selectinload(SoundclashBattle.candidates))
            .order_by(SoundclashBattle.opened_at.desc())
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await db.execute(stmt)).scalars().first()

    @staticmethod
    def _build_active_state_from_db(battle: SoundclashBattle) -> _ActiveBattleState:
        ordered_candidates = sorted(list(battle.candidates or []), key=lambda c: c.id)
        candidate_track_ids = [c.track_id for c in ordered_candidates]
        candidate_ids_by_track = {c.track_id: c.id for c in ordered_candidates}
        votes_by_track = {c.track_id: int(c.vote_count or 0) for c in ordered_candidates}
        opened_at = battle.opened_at
        if opened_at.tzinfo is None:
            opened_at = opened_at.replace(tzinfo=timezone.utc)
        closes_at = battle.closes_at
        if closes_at.tzinfo is None:
            closes_at = closes_at.replace(tzinfo=timezone.utc)
        return _ActiveBattleState(
            battle_id=battle.id,
            lounge_id=battle.lounge_id,
            candidate_track_ids=candidate_track_ids,
            candidate_ids_by_track=candidate_ids_by_track,
            votes_by_track=votes_by_track,
            votes_by_user={},
            opened_at=opened_at,
            closes_at=closes_at,
        )

    @staticmethod
    def _build_winner_announcement(
        winning_track: Track,
        votes: Dict[str, int],
        tie_broken_by: Optional[str],
        verbosity: str = "normal",
        already_playing: bool = False,
    ) -> Tuple[str, List[str]]:
        """Generate grounded AI DJ winner banter citing only verified track timeline metadata (REQ-038, REQ-040)."""
        win_votes = votes.get(winning_track.id, 0)
        vote_word = "vote" if win_votes == 1 else "votes"

        tie_clause = ""
        if tie_broken_by == "explicit_host_tiebreak":
            tie_clause = " after a Host tie-break"
        elif tie_broken_by == "acoustic_compatibility":
            tie_clause = " on acoustic compatibility tie-break"
        elif tie_broken_by == "submission_order":
            tie_clause = " on earliest-challenger tie-break"

        priority_evt = _pick_priority_event(winning_track)
        source_events: List[str] = []
        fact_clause = ""
        if priority_evt is not None:
            evt_id, _evt_type, evt_text = priority_evt
            source_events.append(evt_id)
            clean_fact = evt_text.strip().rstrip(".")
            if verbosity != "low" and clean_fact:
                fact_clause = f" Fun note: {clean_fact}."

        bpm_str = (
            str(int(winning_track.bpm))
            if float(winning_track.bpm).is_integer()
            else f"{float(winning_track.bpm):.1f}"
        )

        if already_playing:
            if verbosity == "low":
                script = (
                    f"Soundclash winner: '{winning_track.title}' by {winning_track.artist} "
                    f"({win_votes} {vote_word}{tie_clause}) — already playing in Now Playing; "
                    f"battle closed without duplicating into Next Up."
                )
                source_events = []
            else:
                script = (
                    f"Soundclash decided: '{winning_track.title}' by {winning_track.artist} takes it "
                    f"with {win_votes} {vote_word}{tie_clause}! It is already playing in Now Playing "
                    f"({bpm_str} BPM, {winning_track.camelot_key}), so the battle is closed without "
                    f"duplicating it into Next Up.{fact_clause}"
                )
            return script, source_events

        if verbosity == "low":
            script = (
                f"Soundclash winner: '{winning_track.title}' by {winning_track.artist} "
                f"({win_votes} {vote_word}{tie_clause}) — locked into Next Up slot 1."
            )
            source_events = []
        elif verbosity == "high":
            script = (
                f"Soundclash crown goes to '{winning_track.title}' by {winning_track.artist} "
                f"with {win_votes} {vote_word}{tie_clause}! Splicing this {bpm_str} BPM "
                f"({winning_track.camelot_key}) challenger straight into Next Up slot 1.{fact_clause}"
            )
        else:
            script = (
                f"Soundclash decided: '{winning_track.title}' by {winning_track.artist} takes it "
                f"with {win_votes} {vote_word}{tie_clause} — spliced into Next Up slot 1 "
                f"({bpm_str} BPM, {winning_track.camelot_key}).{fact_clause}"
            )

        return script, source_events

    # --------------------------------------------------------------------------
    # 1. Candidate Submission (REQ-022)
    # --------------------------------------------------------------------------

    async def submit_candidate(
        self,
        db: AsyncSession,
        lounge_id: str,
        current_user: User,
        track_id: str,
    ) -> SoundclashSubmitResult:
        """Stage a challenger track for the next Soundclash battle in this lounge."""
        cleaned_track_id = (track_id or "").strip()
        if not cleaned_track_id:
            raise AppException(
                message="trackId must be a non-empty string.",
                status_code=status.HTTP_400_BAD_REQUEST,
                code="INVALID_TRACK_ID",
            )

        # Strict lock order: Soundclash lock -> RoomState lock -> read-only DB queries (no FOR UPDATE).
        # Never acquire RoomState lock while holding an uncommitted DB row lock, and close any
        # autobegun read-only transaction on return so no transaction or lock is left open.
        async with self._get_lock(lounge_id):
            async with room_state_manager.get_room_lock(lounge_id):
                started_tx = not db.in_transaction()
                try:
                    lounge = await _load_lounge_with_relations(db, lounge_id, for_update=False)
                    await assert_lounge_participant(db, lounge, current_user)
                    self._assert_lounge_operational(lounge, lounge_id)

                    state = self._get_state(lounge_id)
                    if state.active_battle is not None:
                        raise AppException(
                            message="Cannot submit new challengers while a Soundclash battle is already open.",
                            status_code=status.HTTP_409_CONFLICT,
                            code="BATTLE_ALREADY_ACTIVE",
                        )

                    open_db_battle = await self._find_open_battle_in_db(db, lounge_id, for_update=False)
                    if open_db_battle is not None:
                        state.active_battle = self._build_active_state_from_db(open_db_battle)
                        raise AppException(
                            message="Cannot submit new challengers while a Soundclash battle is already open.",
                            status_code=status.HTTP_409_CONFLICT,
                            code="BATTLE_ALREADY_ACTIVE",
                        )

                    if lounge.current_track_id and cleaned_track_id == lounge.current_track_id:
                        raise AppException(
                            message=f"Track '{cleaned_track_id}' is currently playing and cannot be submitted as a challenger.",
                            status_code=status.HTTP_400_BAD_REQUEST,
                            code="TRACK_ALREADY_PLAYING",
                        )

                    if any(c.track_id == cleaned_track_id for c in state.staged_candidates):
                        raise AppException(
                            message=f"Track '{cleaned_track_id}' has already been submitted to the Soundclash Stage.",
                            status_code=status.HTTP_400_BAD_REQUEST,
                            code="DUPLICATE_CANDIDATE",
                        )

                    if len(state.staged_candidates) >= MAX_SOUNDCLASH_CANDIDATES:
                        raise AppException(
                            message=f"Soundclash Stage is full (maximum {MAX_SOUNDCLASH_CANDIDATES} candidates).",
                            status_code=status.HTTP_400_BAD_REQUEST,
                            code="MAX_CANDIDATES_REACHED",
                        )

                    track_obj = (
                        await db.execute(select(Track).where(Track.id == cleaned_track_id))
                    ).scalar_one_or_none()
                    if track_obj is None:
                        raise AppException(
                            message=f"Track '{cleaned_track_id}' was not found in the catalog.",
                            status_code=status.HTTP_404_NOT_FOUND,
                            code="TRACK_NOT_FOUND",
                        )
                finally:
                    if (
                        started_tx
                        and db.in_transaction()
                        and not db.new
                        and not db.dirty
                        and not db.deleted
                    ):
                        await db.commit()

                state.staged_candidates.append(
                    StagedCandidate(
                        track_id=cleaned_track_id,
                        submitted_by_user_id=current_user.id,
                        submitted_at=utc_now(),
                    )
                )
                candidate_ids = [c.track_id for c in state.staged_candidates]
                room_state_manager.set_soundclash_stage(
                    lounge_id=lounge_id,
                    status_value="staging",
                    candidate_track_ids=candidate_ids,
                    active_battle_id=None,
                )

                return SoundclashSubmitResult(
                    lounge_id=lounge_id,
                    candidate_track_ids=candidate_ids,
                    status="staging",
                )

    # --------------------------------------------------------------------------
    # 2. Battle Creation / Open (REQ-038, REQ-065)
    # --------------------------------------------------------------------------

    async def open_battle(
        self,
        db: AsyncSession,
        lounge_id: str,
        current_user: User,
        candidate_track_ids: Optional[Sequence[str]] = None,
        duration_seconds: int = DEFAULT_BATTLE_DURATION_SECONDS,
        *,
        schedule_timer: bool = False,
    ) -> SoundclashOpenResult:
        """Open a timed Soundclash battle for 2–4 unique candidates (Host/Co-DJ/Admin only)."""
        if (
            not isinstance(duration_seconds, int)
            or isinstance(duration_seconds, bool)
            or duration_seconds < MIN_BATTLE_DURATION_SECONDS
            or duration_seconds > MAX_BATTLE_DURATION_SECONDS
        ):
            raise AppException(
                message=(
                    f"durationSeconds must be an integer between "
                    f"{MIN_BATTLE_DURATION_SECONDS} and {MAX_BATTLE_DURATION_SECONDS}."
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
                code="INVALID_DURATION",
            )

        async with self._get_lock(lounge_id):
            # Lock DJLounge row FIRST (uniform DB lock order: DJLounge -> SoundclashBattle)
            lounge = await _load_lounge_with_relations(db, lounge_id, for_update=True)
            membership = await assert_lounge_participant(db, lounge, current_user)
            self._assert_battle_controller(lounge, current_user, membership)
            self._assert_lounge_operational(lounge, lounge_id)

            state = self._get_state(lounge_id)
            if state.active_battle is not None:
                raise AppException(
                    message="A Soundclash battle is already active in this DJ Lounge.",
                    status_code=status.HTTP_409_CONFLICT,
                    code="BATTLE_ALREADY_ACTIVE",
                )

            open_db_battle = await self._find_open_battle_in_db(db, lounge_id, for_update=True)
            if open_db_battle is not None:
                state.active_battle = self._build_active_state_from_db(open_db_battle)
                raise AppException(
                    message="A Soundclash battle is already active in this DJ Lounge.",
                    status_code=status.HTTP_409_CONFLICT,
                    code="BATTLE_ALREADY_ACTIVE",
                )

            staged_by_track = {c.track_id: c.submitted_by_user_id for c in state.staged_candidates}
            if candidate_track_ids is not None:
                raw_ids = [str(tid).strip() for tid in candidate_track_ids]
                if any(not tid for tid in raw_ids):
                    raise AppException(
                        message="All candidateTrackIds must be non-empty track identifiers.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                        code="INVALID_TRACK_ID",
                    )
                if len(set(raw_ids)) != len(raw_ids):
                    raise AppException(
                        message="Soundclash battle candidates must be unique tracks.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                        code="DUPLICATE_CANDIDATE",
                    )
                resolved_track_ids = raw_ids
            else:
                resolved_track_ids = [c.track_id for c in state.staged_candidates]

            if (
                len(resolved_track_ids) < MIN_SOUNDCLASH_CANDIDATES
                or len(resolved_track_ids) > MAX_SOUNDCLASH_CANDIDATES
            ):
                raise AppException(
                    message=(
                        f"A Soundclash battle requires between {MIN_SOUNDCLASH_CANDIDATES} and "
                        f"{MAX_SOUNDCLASH_CANDIDATES} candidate tracks (got {len(resolved_track_ids)})."
                    ),
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="INVALID_CANDIDATE_COUNT",
                )

            if lounge.current_track_id and lounge.current_track_id in resolved_track_ids:
                raise AppException(
                    message=f"Currently playing track '{lounge.current_track_id}' cannot enter a Soundclash battle.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="TRACK_ALREADY_PLAYING",
                )

            # Verify every candidate track exists in the catalog
            existing_tracks = (
                await db.execute(select(Track.id).where(Track.id.in_(resolved_track_ids)))
            ).scalars().all()
            existing_set = set(existing_tracks)
            missing = [tid for tid in resolved_track_ids if tid not in existing_set]
            if missing:
                raise AppException(
                    message=f"Candidate track(s) not found in catalog: {missing}.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="TRACK_NOT_FOUND",
                )

            opened_at = utc_now()
            closes_at = opened_at + timedelta(seconds=duration_seconds)
            battle_id = f"bt_{uuid.uuid4().hex[:8]}"

            battle = SoundclashBattle(
                id=battle_id,
                lounge_id=lounge_id,
                opened_at=opened_at,
                closes_at=closes_at,
                status="open",
                winning_track_id=None,
            )

            candidate_rows: List[SoundclashCandidate] = []
            candidate_ids_by_track: Dict[str, str] = {}
            for idx, tid in enumerate(resolved_track_ids):
                cand_id = f"sc_{idx:02d}_{uuid.uuid4().hex[:8]}"
                candidate_ids_by_track[tid] = cand_id
                candidate_rows.append(
                    SoundclashCandidate(
                        id=cand_id,
                        battle_id=battle_id,
                        track_id=tid,
                        submitted_by_user_id=staged_by_track.get(tid, current_user.id),
                        vote_count=0,
                    )
                )

            try:
                db.add(battle)
                db.add_all(candidate_rows)
                await db.commit()
            except Exception as exc:
                await db.rollback()
                logger.error(f"Failed to open Soundclash battle in lounge '{lounge_id}': {exc}", exc_info=exc)
                raise AppException(
                    message="Failed to create Soundclash battle.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    code="PERSISTENCE_FAILED",
                ) from exc

            votes_init = {tid: 0 for tid in resolved_track_ids}
            state.staged_candidates.clear()
            state.active_battle = _ActiveBattleState(
                battle_id=battle_id,
                lounge_id=lounge_id,
                candidate_track_ids=list(resolved_track_ids),
                candidate_ids_by_track=candidate_ids_by_track,
                votes_by_track=votes_init,
                votes_by_user={},
                opened_at=opened_at,
                closes_at=closes_at,
            )
            closes_at_ms = int(closes_at.timestamp() * 1000)
            async with room_state_manager.get_room_lock(lounge_id):
                room_state_manager.set_soundclash_stage(
                    lounge_id=lounge_id,
                    status_value="active",
                    candidate_track_ids=resolved_track_ids,
                    active_battle_id=battle_id,
                )

            if schedule_timer:
                # Register expiry task while STILL holding self._get_lock(lounge_id) so end_lounge
                # or resolve_battle cannot race ahead of timer registration or get clobbered.
                self._schedule_battle_timer_unlocked(
                    lounge_id=lounge_id,
                    battle_id=battle_id,
                    closes_at_ms=closes_at_ms,
                )

            return SoundclashOpenResult(
                battle_id=battle_id,
                lounge_id=lounge_id,
                candidate_track_ids=list(resolved_track_ids),
                opened_at=format_iso_utc(opened_at) or "",
                closes_at=format_iso_utc(closes_at) or "",
                closes_at_ms=closes_at_ms,
                votes=dict(votes_init),
                status="open",
            )

    # --------------------------------------------------------------------------
    # 3. Battle Voting with Per-User Deduplication (REQ-022, REQ-038)
    # --------------------------------------------------------------------------

    async def vote_candidate(
        self,
        db: AsyncSession,
        lounge_id: str,
        battle_id: str,
        current_user: User,
        track_id: str,
    ) -> SoundclashVoteResult:
        """Cast or switch a participant's single vote in an open Soundclash battle."""
        cleaned_track_id = (track_id or "").strip()
        if not cleaned_track_id:
            raise AppException(
                message="trackId must be a non-empty string.",
                status_code=status.HTTP_400_BAD_REQUEST,
                code="INVALID_TRACK_ID",
            )

        async with self._get_lock(lounge_id):
            # Uniform DB lock order: DJLounge FOR UPDATE -> SoundclashBattle FOR UPDATE
            lounge = await _load_lounge_with_relations(db, lounge_id, for_update=True)
            await assert_lounge_participant(db, lounge, current_user)
            self._assert_lounge_operational(lounge, lounge_id)

            battle_stmt = (
                select(SoundclashBattle)
                .where(
                    SoundclashBattle.id == battle_id,
                    SoundclashBattle.lounge_id == lounge_id,
                )
                .with_for_update()
                .options(selectinload(SoundclashBattle.candidates))
            )
            battle = (await db.execute(battle_stmt)).scalar_one_or_none()
            if battle is None:
                raise AppException(
                    message=f"Soundclash battle '{battle_id}' was not found in lounge '{lounge_id}'.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="BATTLE_NOT_FOUND",
                )

            if battle.status != "open":
                raise AppException(
                    message=f"Soundclash battle '{battle_id}' is already resolved and closed for voting.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="BATTLE_CLOSED",
                )

            state = self._get_state(lounge_id)
            if state.active_battle is None or state.active_battle.battle_id != battle_id:
                state.active_battle = self._build_active_state_from_db(battle)
            else:
                # Synchronize aggregate counts from locked DB candidate rows before applying delta
                for cand in battle.candidates:
                    if cand.track_id in state.active_battle.votes_by_track:
                        state.active_battle.votes_by_track[cand.track_id] = int(cand.vote_count or 0)

            active = state.active_battle
            if cleaned_track_id not in active.votes_by_track:
                raise AppException(
                    message=f"Track '{cleaned_track_id}' is not a candidate in battle '{battle_id}'.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="INVALID_CANDIDATE",
                )

            prev_track_id = active.votes_by_user.get(current_user.id)
            if prev_track_id == cleaned_track_id:
                # Strict per-user deduplication: identical repeat vote is an idempotent no-op
                return SoundclashVoteResult(
                    battle_id=battle_id,
                    lounge_id=lounge_id,
                    track_id=cleaned_track_id,
                    user_id=current_user.id,
                    votes=dict(active.votes_by_track),
                    changed=False,
                    previous_track_id=prev_track_id,
                )

            snapshot = active.clone()
            if prev_track_id is not None and prev_track_id in active.votes_by_track:
                active.votes_by_track[prev_track_id] = max(0, active.votes_by_track[prev_track_id] - 1)
            active.votes_by_track[cleaned_track_id] += 1
            active.votes_by_user[current_user.id] = cleaned_track_id

            try:
                if prev_track_id is not None and prev_track_id in active.candidate_ids_by_track:
                    await db.execute(
                        update(SoundclashCandidate)
                        .where(SoundclashCandidate.id == active.candidate_ids_by_track[prev_track_id])
                        .values(vote_count=active.votes_by_track[prev_track_id])
                    )
                await db.execute(
                    update(SoundclashCandidate)
                    .where(SoundclashCandidate.id == active.candidate_ids_by_track[cleaned_track_id])
                    .values(vote_count=active.votes_by_track[cleaned_track_id])
                )
                await db.commit()
            except Exception as exc:
                await db.rollback()
                state.active_battle = snapshot
                logger.error(
                    f"Failed to persist Soundclash vote in battle '{battle_id}' for lounge '{lounge_id}': {exc}",
                    exc_info=exc,
                )
                raise AppException(
                    message="Failed to record Soundclash vote.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    code="PERSISTENCE_FAILED",
                ) from exc

            return SoundclashVoteResult(
                battle_id=battle_id,
                lounge_id=lounge_id,
                track_id=cleaned_track_id,
                user_id=current_user.id,
                votes=dict(active.votes_by_track),
                changed=True,
                previous_track_id=prev_track_id,
            )

    # --------------------------------------------------------------------------
    # 4. Deterministic Battle Resolution, Splicing & Idempotency (REQ-038, REQ-042)
    # --------------------------------------------------------------------------

    async def resolve_battle(
        self,
        db: AsyncSession,
        lounge_id: str,
        battle_id: str,
        current_user: User,
        tie_break_track_id: Optional[str] = None,
    ) -> SoundclashResolveResult:
        """Resolve an open Soundclash battle deterministically and splice winner into Next Up slot 1.

        Idempotent: repeated calls against an already-resolved battle return the committed result
        without re-splicing the queue or duplicating QueueEvent / ChatMessage records.
        """
        cleaned_tie_break = tie_break_track_id.strip() if isinstance(tie_break_track_id, str) else None
        if cleaned_tie_break == "":
            cleaned_tie_break = None

        # Strict lock order: Soundclash lock -> RoomState lock -> DB DJLounge FOR UPDATE -> SoundclashBattle FOR UPDATE.
        # Both asyncio locks stay held across splice, DB commit, and rollback restoration so no concurrent
        # reader/writer can ever observe uncommitted RoomState mutations or race with restore_room_snapshot.
        async with self._get_lock(lounge_id):
            async with room_state_manager.get_room_lock(lounge_id):
                lounge = await _load_lounge_with_relations(db, lounge_id, for_update=True)
                membership = await assert_lounge_participant(db, lounge, current_user)
                self._assert_battle_controller(lounge, current_user, membership)
                self._assert_lounge_operational(
                    lounge,
                    lounge_id,
                    require_enabled=False,  # allow resolving an already-opened battle cleanly
                    require_not_frozen=False,  # check frozen only if battle is still open
                )

                battle_stmt = (
                    select(SoundclashBattle)
                    .where(
                        SoundclashBattle.id == battle_id,
                        SoundclashBattle.lounge_id == lounge_id,
                    )
                    .with_for_update()
                    .options(selectinload(SoundclashBattle.candidates))
                )
                battle = (await db.execute(battle_stmt)).scalar_one_or_none()
                if battle is None:
                    raise AppException(
                        message=f"Soundclash battle '{battle_id}' was not found in lounge '{lounge_id}'.",
                        status_code=status.HTTP_404_NOT_FOUND,
                        code="BATTLE_NOT_FOUND",
                    )

                state = self._get_state(lounge_id)

                # Strict idempotency guard for repeated or concurrent resolution calls (under FOR UPDATE)
                if battle.status == "resolved":
                    if state.active_battle is not None and state.active_battle.battle_id == battle.id:
                        state.active_battle = None
                        room_state_manager.set_soundclash_stage(
                            lounge_id=lounge_id,
                            status_value="idle",
                            candidate_track_ids=[],
                            active_battle_id=None,
                        )
                    room_state, _ = await room_state_manager._get_or_hydrate_room_unlocked(
                        db=db,
                        lounge_id=lounge_id,
                        locked_lounge=lounge,
                    )
                    recorded_votes = {c.track_id: int(c.vote_count or 0) for c in battle.candidates}
                    existing_evt_stmt = (
                        select(QueueEvent)
                        .where(
                            QueueEvent.lounge_id == lounge_id,
                            QueueEvent.event_type == "battleResolved",
                        )
                        .order_by(QueueEvent.ts.desc())
                    )
                    existing_events = (await db.execute(existing_evt_stmt)).scalars().all()
                    matching_evt = next(
                        (
                            e
                            for e in existing_events
                            if isinstance(e.payload, dict) and e.payload.get("battleId") == battle.id
                        ),
                        None,
                    )
                    existing_payload = matching_evt.payload if matching_evt else {}
                    return SoundclashResolveResult(
                        battle_id=battle.id,
                        lounge_id=lounge_id,
                        winning_track_id=battle.winning_track_id or "",
                        votes=recorded_votes,
                        tie_broken_by=existing_payload.get("tieBrokenBy"),
                        already_resolved=True,
                        announcement=str(existing_payload.get("announcement") or ""),
                        source_events=list(existing_payload.get("sourceEvents") or []),
                        queue_state=room_state,
                        spliced=bool(existing_payload.get("spliced", True)),
                    )

                # Enforce frozen-mutations guard for mutating resolution of an open battle
                self._assert_lounge_operational(
                    lounge,
                    lounge_id,
                    require_enabled=False,
                    require_not_frozen=True,
                )

                if state.active_battle is None or state.active_battle.battle_id != battle.id:
                    state.active_battle = self._build_active_state_from_db(battle)
                else:
                    # Sync aggregate counts from locked DB rows before final tally
                    for cand in battle.candidates:
                        if cand.track_id in state.active_battle.votes_by_track:
                            state.active_battle.votes_by_track[cand.track_id] = int(cand.vote_count or 0)

                active = state.active_battle
                ordered_track_ids = list(active.candidate_track_ids)
                if not ordered_track_ids:
                    raise AppException(
                        message=f"Soundclash battle '{battle_id}' has no candidates to resolve.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                        code="INVALID_CANDIDATE_COUNT",
                    )

                votes = dict(active.votes_by_track)
                max_votes = max(votes.values())
                top_candidates = [tid for tid in ordered_track_ids if votes[tid] == max_votes]

                # Deterministic winner selection & tie-breaking
                tie_broken_by: Optional[str] = None
                if cleaned_tie_break is not None:
                    if cleaned_tie_break not in top_candidates:
                        raise AppException(
                            message=(
                                f"tieBreakTrackId '{cleaned_tie_break}' must be one of the tied top candidates: "
                                f"{top_candidates}."
                            ),
                            status_code=status.HTTP_400_BAD_REQUEST,
                            code="INVALID_TIE_BREAK_TRACK",
                        )
                    winning_track_id = cleaned_tie_break
                    tie_broken_by = "explicit_host_tiebreak" if len(top_candidates) > 1 else None
                elif len(top_candidates) == 1:
                    winning_track_id = top_candidates[0]
                else:
                    winning_track_id, tie_broken_by = await self._break_tie_deterministically(
                        db=db,
                        lounge=lounge,
                        tied_track_ids=top_candidates,
                        ordered_track_ids=ordered_track_ids,
                    )

                # Load winning track with timeline events for grounded banter
                win_track_stmt = (
                    select(Track)
                    .options(selectinload(Track.timeline_events))
                    .where(Track.id == winning_track_id)
                )
                winning_track = (await db.execute(win_track_stmt)).scalar_one_or_none()
                if winning_track is None:
                    raise AppException(
                        message=f"Winning track '{winning_track_id}' not found in catalog.",
                        status_code=status.HTTP_404_NOT_FOUND,
                        code="TRACK_NOT_FOUND",
                    )

                # Handle edge case where winning candidate became Now Playing mid-battle:
                # close & resolve battle cleanly without duplicating Now Playing into Next Up.
                is_already_playing = bool(
                    lounge.current_track_id and lounge.current_track_id == winning_track_id
                )
                spliced = not is_already_playing

                announcement, source_events = self._build_winner_announcement(
                    winning_track=winning_track,
                    votes=votes,
                    tie_broken_by=tie_broken_by,
                    verbosity=lounge.ai_verbosity,
                    already_playing=is_already_playing,
                )

                now_dt = utc_now()
                created_dt = lounge.created_at
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                ts_seconds = max(0, int((now_dt - created_dt).total_seconds()))

                # Single atomic transaction under BOTH Soundclash lock and RoomState lock
                room_snapshot: Optional[RoomState] = None
                try:
                    battle.status = "resolved"
                    battle.winning_track_id = winning_track_id

                    for tid, count in votes.items():
                        cand_id = active.candidate_ids_by_track.get(tid)
                        if cand_id:
                            await db.execute(
                                update(SoundclashCandidate)
                                .where(SoundclashCandidate.id == cand_id)
                                .values(vote_count=count)
                            )

                    if spliced:
                        room_state, room_snapshot = await room_state_manager.splice_battle_winner_unlocked(
                            db=db,
                            lounge_id=lounge_id,
                            track_id=winning_track_id,
                            user_id=current_user.id,
                            battle_id=battle.id,
                            locked_lounge=lounge,
                            commit=False,
                        )
                    else:
                        room_state, _ = await room_state_manager._get_or_hydrate_room_unlocked(
                            db=db,
                            lounge_id=lounge_id,
                            locked_lounge=lounge,
                        )
                        room_snapshot = room_state.clone()
                        room_state.soundclash_stage = SoundclashStageState()

                    event_payload: Dict[str, Any] = {
                        "battleId": battle.id,
                        "winningTrackId": winning_track_id,
                        "votes": dict(votes),
                        "tieBrokenBy": tie_broken_by,
                        "announcement": announcement,
                        "sourceEvents": list(source_events),
                        "spliced": spliced,
                    }
                    if not spliced:
                        event_payload["spliceSkippedReason"] = "already_playing"

                    db.add(
                        QueueEvent(
                            id=f"qev_{uuid.uuid4().hex[:10]}",
                            lounge_id=lounge_id,
                            user_id=current_user.id,
                            event_type="battleResolved",
                            payload=event_payload,
                            ts=_next_event_ts_ms(),
                            created_at=now_dt,
                        )
                    )
                    db.add(
                        ChatMessage(
                            id=f"msg_{uuid.uuid4().hex[:10]}",
                            lounge_id=lounge_id,
                            user_id=None,
                            msg_type="dj_announcement",
                            body=announcement,
                            source_events=list(source_events),
                            ts_seconds=ts_seconds,
                            created_at=now_dt,
                        )
                    )

                    await db.commit()
                except AppException:
                    await db.rollback()
                    room_state_manager.restore_room_snapshot(lounge_id, room_snapshot)
                    raise
                except Exception as exc:
                    await db.rollback()
                    room_state_manager.restore_room_snapshot(lounge_id, room_snapshot)
                    logger.error(
                        f"Failed to resolve Soundclash battle '{battle_id}' in lounge '{lounge_id}': {exc}",
                        exc_info=exc,
                    )
                    raise AppException(
                        message="Failed to resolve Soundclash battle.",
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        code="PERSISTENCE_FAILED",
                    ) from exc

                # Safe post-commit cleanup of resolved battle state (still holding locks)
                state.active_battle = None
                state.staged_candidates.clear()

                return SoundclashResolveResult(
                    battle_id=battle.id,
                    lounge_id=lounge_id,
                    winning_track_id=winning_track_id,
                    votes=dict(votes),
                    tie_broken_by=tie_broken_by,
                    already_resolved=False,
                    announcement=announcement,
                    source_events=source_events,
                    queue_state=room_state,
                    spliced=spliced,
                )

    async def _break_tie_deterministically(
        self,
        db: AsyncSession,
        lounge: DJLounge,
        tied_track_ids: List[str],
        ordered_track_ids: List[str],
    ) -> Tuple[str, str]:
        """Deterministically break a vote tie using acoustic compatibility + sentiment, then submission order."""
        order_index = {tid: idx for idx, tid in enumerate(ordered_track_ids)}

        if lounge.current_track is not None:
            cand_tracks = (
                await db.execute(select(Track).where(Track.id.in_(tied_track_ids)))
            ).scalars().all()
            tracks_by_id = {t.id: t for t in cand_tracks}

            if len(tracks_by_id) == len(tied_track_ids):
                bpm_tolerance = float(
                    lounge.bpm_tolerance_pct if lounge.bpm_tolerance_pct is not None else 8.0
                )
                current_sentiment = sentiment_engine.get_room_sentiment(lounge.id).rolling_score

                scored: List[Tuple[Tuple[int, float, float, int, str], str, Tuple[int, float, float]]] = []
                for tid in tied_track_ids:
                    ev = evaluate_candidate_segue(
                        current_track=lounge.current_track,
                        candidate_track=tracks_by_id[tid],
                        current_sentiment_score=current_sentiment,
                        bpm_tolerance_pct=bpm_tolerance,
                    )
                    acoustic_key = (
                        -int(ev.is_compatible),
                        -ev.total_score,
                        ev.bpm_delta_pct,
                    )
                    full_key = (*acoustic_key, order_index[tid], tid)
                    scored.append((full_key, tid, acoustic_key))

                scored.sort(key=lambda item: item[0])
                best_tid = scored[0][1]
                # If acoustic ranking strictly separated #1 from #2, report acoustic_compatibility
                if len(scored) > 1 and scored[0][2] != scored[1][2]:
                    return best_tid, "acoustic_compatibility"
                return best_tid, "submission_order"

        # Pure submission-order fallback when no current track is active
        sorted_by_submission = sorted(tied_track_ids, key=lambda tid: (order_index[tid], tid))
        return sorted_by_submission[0], "submission_order"

    # --------------------------------------------------------------------------
    # 5. System Timer Resolution, Startup Recovery & Post-Commit Broadcasts (Phase 2)
    # --------------------------------------------------------------------------

    async def resolve_battle_on_timeout(
        self,
        db: AsyncSession,
        lounge_id: str,
        battle_id: str,
    ) -> Optional[SoundclashResolveResult]:
        """System-only timer-expiry resolution path (REQ-022, REQ-038, REQ-042).

        - Strictly internal: never exposed to user HTTP/WS handlers.
        - Preserves global lock order: Soundclash lock -> RoomState lock -> DB DJLounge FOR UPDATE -> DB SoundclashBattle FOR UPDATE.
        - Resolves an already-open battle even when `mutations_frozen=True` (Host disconnected),
          without weakening user authorization or ordinary queue mutation restrictions.
        - Records system actor as `user_id=None` on `QueueEvent(battleResolved)` and `ChatMessage(dj_announcement)`.
        - Idempotent: returns `already_resolved=True` if already resolved (e.g., manual resolve won race),
          or `None` if the lounge ended or battle/lounge no longer exists.
        """
        async with self._get_lock(lounge_id):
            async with room_state_manager.get_room_lock(lounge_id):
                lounge_stmt = (
                    select(DJLounge)
                    .where(DJLounge.id == lounge_id)
                    .with_for_update()
                    .options(
                        selectinload(DJLounge.current_track),
                        selectinload(DJLounge.queue_entries).selectinload(QueueEntry.track),
                    )
                )
                lounge = (await db.execute(lounge_stmt)).scalar_one_or_none()
                if lounge is None or lounge.status == "ended":
                    self._lounge_states.pop(lounge_id, None)
                    return None

                battle_stmt = (
                    select(SoundclashBattle)
                    .where(
                        SoundclashBattle.id == battle_id,
                        SoundclashBattle.lounge_id == lounge_id,
                    )
                    .with_for_update()
                    .options(selectinload(SoundclashBattle.candidates))
                )
                battle = (await db.execute(battle_stmt)).scalar_one_or_none()
                if battle is None:
                    return None

                state = self._get_state(lounge_id)

                if battle.status == "resolved":
                    if state.active_battle is not None and state.active_battle.battle_id == battle.id:
                        state.active_battle = None
                        room_state_manager.set_soundclash_stage(
                            lounge_id=lounge_id,
                            status_value="idle",
                            candidate_track_ids=[],
                            active_battle_id=None,
                        )
                    room_state, _ = await room_state_manager._get_or_hydrate_room_unlocked(
                        db=db,
                        lounge_id=lounge_id,
                        locked_lounge=lounge,
                    )
                    recorded_votes = {c.track_id: int(c.vote_count or 0) for c in battle.candidates}
                    existing_evt_stmt = (
                        select(QueueEvent)
                        .where(
                            QueueEvent.lounge_id == lounge_id,
                            QueueEvent.event_type == "battleResolved",
                        )
                        .order_by(QueueEvent.ts.desc())
                    )
                    existing_events = (await db.execute(existing_evt_stmt)).scalars().all()
                    matching_evt = next(
                        (
                            e
                            for e in existing_events
                            if isinstance(e.payload, dict) and e.payload.get("battleId") == battle.id
                        ),
                        None,
                    )
                    existing_payload = matching_evt.payload if matching_evt else {}
                    return SoundclashResolveResult(
                        battle_id=battle.id,
                        lounge_id=lounge_id,
                        winning_track_id=battle.winning_track_id or "",
                        votes=recorded_votes,
                        tie_broken_by=existing_payload.get("tieBrokenBy"),
                        already_resolved=True,
                        announcement=str(existing_payload.get("announcement") or ""),
                        source_events=list(existing_payload.get("sourceEvents") or []),
                        queue_state=room_state,
                        spliced=bool(existing_payload.get("spliced", True)),
                    )

                if state.active_battle is None or state.active_battle.battle_id != battle.id:
                    state.active_battle = self._build_active_state_from_db(battle)
                else:
                    for cand in battle.candidates:
                        if cand.track_id in state.active_battle.votes_by_track:
                            state.active_battle.votes_by_track[cand.track_id] = int(cand.vote_count or 0)

                active = state.active_battle
                ordered_track_ids = list(active.candidate_track_ids)
                if not ordered_track_ids:
                    battle.status = "resolved"
                    battle.winning_track_id = None
                    await db.commit()
                    state.active_battle = None
                    return None

                votes = dict(active.votes_by_track)
                max_votes = max(votes.values())
                top_candidates = [tid for tid in ordered_track_ids if votes[tid] == max_votes]

                tie_broken_by: Optional[str] = None
                if len(top_candidates) == 1:
                    winning_track_id = top_candidates[0]
                else:
                    winning_track_id, tie_broken_by = await self._break_tie_deterministically(
                        db=db,
                        lounge=lounge,
                        tied_track_ids=top_candidates,
                        ordered_track_ids=ordered_track_ids,
                    )

                win_track_stmt = (
                    select(Track)
                    .options(selectinload(Track.timeline_events))
                    .where(Track.id == winning_track_id)
                )
                winning_track = (await db.execute(win_track_stmt)).scalar_one_or_none()
                if winning_track is None:
                    logger.error(
                        f"Winning track '{winning_track_id}' missing during timer resolve of battle '{battle_id}'",
                        extra={"loungeId": lounge_id, "battleId": battle_id},
                    )
                    return None

                is_already_playing = bool(
                    lounge.current_track_id and lounge.current_track_id == winning_track_id
                )
                spliced = not is_already_playing

                announcement, source_events = self._build_winner_announcement(
                    winning_track=winning_track,
                    votes=votes,
                    tie_broken_by=tie_broken_by,
                    verbosity=lounge.ai_verbosity,
                    already_playing=is_already_playing,
                )

                # QueueEntry.added_by_user_id is NOT NULL FK -> users.id: attribute new QueueEntry
                # to the winning candidate's submitter (falling back to lounge.host_user_id),
                # while QueueEvent(battleResolved) and ChatMessage record system actor user_id=None.
                winning_candidate_row = next(
                    (c for c in battle.candidates if c.track_id == winning_track_id),
                    None,
                )
                queue_entry_user_id = (
                    winning_candidate_row.submitted_by_user_id
                    if winning_candidate_row is not None
                    else lounge.host_user_id
                )

                now_dt = utc_now()
                created_dt = lounge.created_at
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                ts_seconds = max(0, int((now_dt - created_dt).total_seconds()))

                room_snapshot: Optional[RoomState] = None
                try:
                    battle.status = "resolved"
                    battle.winning_track_id = winning_track_id

                    for tid, count in votes.items():
                        cand_id = active.candidate_ids_by_track.get(tid)
                        if cand_id:
                            await db.execute(
                                update(SoundclashCandidate)
                                .where(SoundclashCandidate.id == cand_id)
                                .values(vote_count=count)
                            )

                    if spliced:
                        room_state, room_snapshot = await room_state_manager.splice_battle_winner_unlocked(
                            db=db,
                            lounge_id=lounge_id,
                            track_id=winning_track_id,
                            user_id=queue_entry_user_id,
                            battle_id=battle.id,
                            locked_lounge=lounge,
                            commit=False,
                        )
                    else:
                        room_state, _ = await room_state_manager._get_or_hydrate_room_unlocked(
                            db=db,
                            lounge_id=lounge_id,
                            locked_lounge=lounge,
                        )
                        room_snapshot = room_state.clone()
                        room_state.soundclash_stage = SoundclashStageState()

                    event_payload: Dict[str, Any] = {
                        "battleId": battle.id,
                        "winningTrackId": winning_track_id,
                        "votes": dict(votes),
                        "tieBrokenBy": tie_broken_by,
                        "announcement": announcement,
                        "sourceEvents": list(source_events),
                        "spliced": spliced,
                        "resolvedBy": "system_timer",
                    }
                    if not spliced:
                        event_payload["spliceSkippedReason"] = "already_playing"

                    db.add(
                        QueueEvent(
                            id=f"qev_{uuid.uuid4().hex[:10]}",
                            lounge_id=lounge_id,
                            user_id=None,
                            event_type="battleResolved",
                            payload=event_payload,
                            ts=_next_event_ts_ms(),
                            created_at=now_dt,
                        )
                    )
                    db.add(
                        ChatMessage(
                            id=f"msg_{uuid.uuid4().hex[:10]}",
                            lounge_id=lounge_id,
                            user_id=None,
                            msg_type="dj_announcement",
                            body=announcement,
                            source_events=list(source_events),
                            ts_seconds=ts_seconds,
                            created_at=now_dt,
                        )
                    )

                    await db.commit()
                except Exception as exc:
                    await db.rollback()
                    room_state_manager.restore_room_snapshot(lounge_id, room_snapshot)
                    logger.error(
                        f"Timer resolution failed for Soundclash battle '{battle_id}' in lounge '{lounge_id}': {exc}",
                        exc_info=exc,
                    )
                    return None

                state.active_battle = None
                state.staged_candidates.clear()
                # Unregister the currently running expiry worker task immediately after DB commit
                # while still holding self._get_lock(lounge_id), BEFORE returning, closing the DB
                # session, or broadcasting. Prevents any concurrent manual resolve or newly opened
                # battle from cancelling this winning worker during session teardown or broadcast.
                self._unregister_current_timer_task(lounge_id)

                return SoundclashResolveResult(
                    battle_id=battle.id,
                    lounge_id=lounge_id,
                    winning_track_id=winning_track_id,
                    votes=dict(votes),
                    tie_broken_by=tie_broken_by,
                    already_resolved=False,
                    announcement=announcement,
                    source_events=source_events,
                    queue_state=room_state,
                    spliced=spliced,
                )

    # --------------------------------------------------------------------------
    # Timer Task Management (Event-Loop-Aware)
    # --------------------------------------------------------------------------

    def _get_loop_timers(self) -> Optional[Dict[str, Tuple[str, asyncio.Task[None]]]]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        loop_timers = self._timers.get(loop)
        if loop_timers is None:
            loop_timers = {}
            self._timers[loop] = loop_timers
        return loop_timers

    def _schedule_battle_timer_unlocked(
        self,
        lounge_id: str,
        battle_id: str,
        closes_at_ms: int,
    ) -> Optional[asyncio.Task[None]]:
        """Schedule an asyncio expiry task for `battle_id` ONLY if it is the current active battle.

        Prevents stale battles or ended lounges from scheduling orphaned timers or cancelling
        a newer battle's valid timer.
        """
        state = self._lounge_states.get(lounge_id)
        if state is None or state.active_battle is None or state.active_battle.battle_id != battle_id:
            return None

        loop_timers = self._get_loop_timers()
        if loop_timers is None:
            return None

        # Cancel any prior timer for this lounge ONLY if it belongs to this same battle (rescheduling)
        # or if no newer active battle owns it (guaranteed by the active_battle.battle_id check above).
        self.cancel_timer(lounge_id)

        delay_seconds = max(0.0, (closes_at_ms / 1000.0) - time.time())
        task = asyncio.create_task(
            self._battle_expiry_worker(lounge_id, battle_id, delay_seconds),
            name=f"soundclash_timer_{lounge_id}_{battle_id}",
        )
        loop_timers[lounge_id] = (battle_id, task)
        return task

    def schedule_battle_timer(
        self,
        lounge_id: str,
        battle_id: str,
        closes_at_ms: int,
    ) -> Optional[asyncio.Task[None]]:
        """Schedule an asyncio expiry task for an active Soundclash battle on the active event loop.

        No-ops safely if `battle_id` is not currently active in `lounge_id`, preventing stale
        callers from cancelling a newer battle's timer or creating orphaned tasks.
        """
        return self._schedule_battle_timer_unlocked(
            lounge_id=lounge_id,
            battle_id=battle_id,
            closes_at_ms=closes_at_ms,
        )

    def _unregister_current_timer_task(self, lounge_id: str) -> None:
        """Remove the currently executing expiry worker task from `_timers` without cancelling it."""
        try:
            loop = asyncio.get_running_loop()
            loop_timers = self._timers.get(loop)
            if loop_timers:
                entry = loop_timers.get(lounge_id)
                if entry is not None and entry[1] is asyncio.current_task():
                    loop_timers.pop(lounge_id, None)
        except RuntimeError:
            pass

    def cancel_timer(self, lounge_id: str, battle_id: Optional[str] = None) -> bool:
        """Cancel and unregister an active battle expiry timer for a lounge on the running loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        loop_timers = self._timers.get(loop)
        if not loop_timers:
            return False

        entry = loop_timers.get(lounge_id)
        if entry is None:
            return False
        existing_battle_id, task = entry
        if battle_id is not None and existing_battle_id != battle_id:
            return False

        loop_timers.pop(lounge_id, None)
        current = asyncio.current_task()
        if not task.done() and task is not current:
            task.cancel()
        return True

    def has_active_timer(self, lounge_id: str, battle_id: Optional[str] = None) -> bool:
        """Return True if an unfinished expiry task is registered for this lounge (and optional battle)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        loop_timers = self._timers.get(loop)
        if not loop_timers:
            return False
        entry = loop_timers.get(lounge_id)
        if entry is None:
            return False
        existing_battle_id, task = entry
        if battle_id is not None and existing_battle_id != battle_id:
            return False
        return not task.done()

    async def shutdown_timers(self) -> None:
        """Cancel and cleanly await all pending Soundclash expiry tasks on the current event loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop_timers = self._timers.pop(loop, None)
        if not loop_timers:
            return

        current = asyncio.current_task()
        tasks_to_await: List[asyncio.Task[None]] = []
        for _lounge_id, (_battle_id, task) in list(loop_timers.items()):
            if not task.done() and task is not current:
                task.cancel()
                tasks_to_await.append(task)

        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)

    async def _battle_expiry_worker(
        self,
        lounge_id: str,
        battle_id: str,
        delay_seconds: float,
    ) -> None:
        """Background countdown coroutine that auto-resolves a Soundclash battle on expiry."""
        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)

            session_maker = get_session_maker()
            async with session_maker() as db:
                result = await self.resolve_battle_on_timeout(
                    db=db,
                    lounge_id=lounge_id,
                    battle_id=battle_id,
                )

            if result is not None and not result.already_resolved:
                # Unregister BEFORE broadcasting so a concurrent manual resolve (which will observe
                # already_resolved=True) can never cancel this task mid-broadcast.
                self._unregister_current_timer_task(lounge_id)
                await self._broadcast_soundclash_resolution(lounge_id=lounge_id, result=result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                f"Unhandled error in Soundclash expiry worker for battle '{battle_id}' in lounge '{lounge_id}': {exc}",
                exc_info=exc,
            )
        finally:
            self._unregister_current_timer_task(lounge_id)

    async def recover_open_battles_on_startup(self) -> Dict[str, int]:
        """Recover persisted open Soundclash battles on application startup.

        - Battles belonging to ended lounges are closed cleanly under lock with a `battleResolved`
          (`reason='lounge_ended'`) audit event, matching `end_lounge`.
        - Already-expired battles (`closes_at <= now`) are immediately resolved idempotently via system timer path.
        - Active battles with remaining time are hydrated into memory, synced into `RoomState.soundclash_stage`,
          and given expiry timer tasks while holding `self._get_lock(lounge_id)`.
        - Each battle is isolated in its own `try/except` so one failure never aborts recovery of other battles.
        """
        stats = {"scheduled": 0, "resolved_expired": 0, "closed_ended": 0, "errors": 0}
        try:
            session_maker = get_session_maker()
            async with session_maker() as db:
                stmt = (
                    select(SoundclashBattle)
                    .where(SoundclashBattle.status == "open")
                    .options(
                        selectinload(SoundclashBattle.candidates),
                        selectinload(SoundclashBattle.lounge),
                    )
                )
                open_battles = (await db.execute(stmt)).scalars().all()
                battle_snapshots = [
                    (
                        b.id,
                        b.lounge_id,
                        b.lounge.status if b.lounge is not None else "ended",
                        b.closes_at.replace(tzinfo=timezone.utc)
                        if b.closes_at.tzinfo is None
                        else b.closes_at,
                        self._build_active_state_from_db(b),
                    )
                    for b in open_battles
                ]
        except Exception as exc:
            logger.warning(
                f"Skipped Soundclash startup recovery (DB may not be initialized yet): {exc}",
                extra={"error": str(exc)},
            )
            return stats

        for b_id, lid, l_status, closes_at, active_state in battle_snapshots:
            try:
                if l_status == "ended":
                    async with self._get_lock(lid):
                        async with room_state_manager.get_room_lock(lid):
                            async with session_maker() as b_db:
                                lounge_row = (
                                    await b_db.execute(
                                        select(DJLounge)
                                        .where(DJLounge.id == lid)
                                        .with_for_update()
                                    )
                                ).scalar_one_or_none()
                                battle_row = (
                                    await b_db.execute(
                                        select(SoundclashBattle)
                                        .where(
                                            SoundclashBattle.id == b_id,
                                            SoundclashBattle.lounge_id == lid,
                                        )
                                        .with_for_update()
                                        .options(selectinload(SoundclashBattle.candidates))
                                    )
                                ).scalar_one_or_none()
                                if battle_row is not None and battle_row.status == "open":
                                    battle_row.status = "resolved"
                                    battle_row.winning_track_id = None
                                    if lounge_row is not None:
                                        b_db.add(
                                            QueueEvent(
                                                id=f"qev_{uuid.uuid4().hex[:10]}",
                                                lounge_id=lid,
                                                user_id=None,
                                                event_type="battleResolved",
                                                payload={
                                                    "battleId": b_id,
                                                    "winningTrackId": None,
                                                    "votes": {
                                                        c.track_id: int(c.vote_count or 0)
                                                        for c in battle_row.candidates
                                                    },
                                                    "tieBrokenBy": None,
                                                    "spliced": False,
                                                    "reason": "lounge_ended",
                                                },
                                                ts=_next_event_ts_ms(),
                                                created_at=utc_now(),
                                            )
                                        )
                                    await b_db.commit()
                                    stats["closed_ended"] += 1
                            self.clear_lounge(lid)
                    continue

                if closes_at <= utc_now():
                    async with session_maker() as b_db:
                        res = await self.resolve_battle_on_timeout(
                            db=b_db,
                            lounge_id=lid,
                            battle_id=b_id,
                        )
                    if res is not None and not res.already_resolved:
                        await self._broadcast_soundclash_resolution(
                            lounge_id=lid,
                            result=res,
                        )
                        stats["resolved_expired"] += 1
                else:
                    async with self._get_lock(lid):
                        async with room_state_manager.get_room_lock(lid):
                            state = self._get_state(lid)
                            if state.active_battle is None or state.active_battle.battle_id == b_id:
                                state.active_battle = active_state
                                if room_state_manager._rooms.get(lid) is None:
                                    async with session_maker() as r_db:
                                        await room_state_manager._get_or_hydrate_room_unlocked(
                                            db=r_db,
                                            lounge_id=lid,
                                        )
                                room_state_manager.set_soundclash_stage(
                                    lounge_id=lid,
                                    status_value="active",
                                    candidate_track_ids=active_state.candidate_track_ids,
                                    active_battle_id=b_id,
                                )
                                # Schedule expiry timer INSIDE self._get_lock(lid)
                                self._schedule_battle_timer_unlocked(
                                    lounge_id=lid,
                                    battle_id=b_id,
                                    closes_at_ms=int(closes_at.timestamp() * 1000),
                                )
                                stats["scheduled"] += 1
            except Exception as exc:
                stats["errors"] += 1
                logger.error(
                    f"Failed recovering Soundclash battle '{b_id}' in lounge '{lid}': {exc}",
                    extra={"loungeId": lid, "battleId": b_id, "error": str(exc)},
                    exc_info=exc,
                )

        return stats

    # --------------------------------------------------------------------------
    # Post-Commit Broadcast Helpers & Orchestration Entry Points (Phase 2)
    # --------------------------------------------------------------------------

    async def _broadcast_soundclash_open(
        self,
        lounge_id: str,
        result: SoundclashOpenResult,
    ) -> None:
        """Broadcast lounge.soundclash.open strictly after DB commit (REQ-065)."""
        try:
            envelope = make_ws_envelope(
                event="lounge.soundclash.open",
                lounge_id=lounge_id,
                payload={
                    "battleId": result.battle_id,
                    "candidateTrackIds": list(result.candidate_track_ids),
                    "closesAt": result.closes_at_ms,
                },
            )
            await connection_manager.broadcast(lounge_id, envelope)
        except Exception as exc:
            logger.warning(
                f"Failed to broadcast lounge.soundclash.open for lounge '{lounge_id}': {exc}",
                extra={"loungeId": lounge_id, "battleId": result.battle_id, "error": str(exc)},
            )

    async def _broadcast_soundclash_tally(
        self,
        lounge_id: str,
        result: SoundclashVoteResult,
    ) -> None:
        """Broadcast live lounge.soundclash.tally strictly after DB commit (API_DESIGN Sec 2.3)."""
        try:
            envelope = make_ws_envelope(
                event="lounge.soundclash.tally",
                lounge_id=lounge_id,
                payload={
                    "battleId": result.battle_id,
                    "votes": dict(result.votes),
                },
            )
            await connection_manager.broadcast(lounge_id, envelope)
        except Exception as exc:
            logger.warning(
                f"Failed to broadcast lounge.soundclash.tally for lounge '{lounge_id}': {exc}",
                extra={"loungeId": lounge_id, "battleId": result.battle_id, "error": str(exc)},
            )

    async def _broadcast_soundclash_resolution(
        self,
        lounge_id: str,
        result: SoundclashResolveResult,
    ) -> None:
        """Broadcast resolved battle, spliced queue update, and AI DJ banter strictly post-commit (REQ-061, REQ-066, REQ-067).

        Each broadcast is independently fault-isolated so a socket failure never rolls back
        committed DB state or blocks the remaining notifications.
        """
        try:
            resolved_envelope = make_ws_envelope(
                event="lounge.soundclash.resolved",
                lounge_id=lounge_id,
                payload={
                    "battleId": result.battle_id,
                    "winningTrackId": result.winning_track_id,
                },
            )
            await connection_manager.broadcast(lounge_id, resolved_envelope)
        except Exception as exc:
            logger.warning(
                f"Failed to broadcast lounge.soundclash.resolved for lounge '{lounge_id}': {exc}",
                extra={"loungeId": lounge_id, "battleId": result.battle_id, "error": str(exc)},
            )

        if result.spliced and result.queue_state is not None:
            await broadcast_queue_update(
                lounge_id=lounge_id,
                room_state=result.queue_state,
                reason="battle",
            )

        try:
            announcement_envelope = make_ws_envelope(
                event="lounge.ai.dj_announcement",
                lounge_id=lounge_id,
                payload={
                    "text": result.announcement,
                    "relatedTrackId": result.winning_track_id,
                    "sourceEvents": list(result.source_events),
                },
            )
            await connection_manager.broadcast(lounge_id, announcement_envelope)
        except Exception as exc:
            logger.warning(
                f"Failed to broadcast Soundclash AI DJ announcement for lounge '{lounge_id}': {exc}",
                extra={"loungeId": lounge_id, "battleId": result.battle_id, "error": str(exc)},
            )

    async def open_battle_and_broadcast(
        self,
        db: AsyncSession,
        lounge_id: str,
        current_user: User,
        candidate_track_ids: Optional[Sequence[str]] = None,
        duration_seconds: int = DEFAULT_BATTLE_DURATION_SECONDS,
    ) -> SoundclashOpenResult:
        """Open a battle (registering its timer atomically under lock) and broadcast lounge.soundclash.open post-commit."""
        result = await self.open_battle(
            db=db,
            lounge_id=lounge_id,
            current_user=current_user,
            candidate_track_ids=candidate_track_ids,
            duration_seconds=duration_seconds,
            schedule_timer=True,
        )
        await self._broadcast_soundclash_open(lounge_id=lounge_id, result=result)
        return result

    async def vote_candidate_and_broadcast(
        self,
        db: AsyncSession,
        lounge_id: str,
        battle_id: str,
        current_user: User,
        track_id: str,
    ) -> SoundclashVoteResult:
        """Cast/switch a Soundclash vote and broadcast lounge.soundclash.tally post-commit if changed."""
        result = await self.vote_candidate(
            db=db,
            lounge_id=lounge_id,
            battle_id=battle_id,
            current_user=current_user,
            track_id=track_id,
        )
        if result.changed:
            await self._broadcast_soundclash_tally(lounge_id=lounge_id, result=result)
        return result

    async def resolve_battle_and_broadcast(
        self,
        db: AsyncSession,
        lounge_id: str,
        battle_id: str,
        current_user: User,
        tie_break_track_id: Optional[str] = None,
    ) -> SoundclashResolveResult:
        """Resolve a battle, cancel its pending timer ONLY if this call won resolution, and broadcast strictly once."""
        result = await self.resolve_battle(
            db=db,
            lounge_id=lounge_id,
            battle_id=battle_id,
            current_user=current_user,
            tie_break_track_id=tie_break_track_id,
        )
        if not result.already_resolved:
            # Only cancel timer when manual resolve won the DB resolution race; never cancel
            # a timer worker that already resolved the battle and may be broadcasting.
            self.cancel_timer(lounge_id=lounge_id, battle_id=battle_id)
            await self._broadcast_soundclash_resolution(lounge_id=lounge_id, result=result)
        return result

    # --------------------------------------------------------------------------
    # Snapshot & Safe Lifecycle Cleanup Helpers
    # --------------------------------------------------------------------------

    async def get_or_hydrate_soundclash_snapshot(
        self,
        db: AsyncSession,
        lounge_id: str,
    ) -> Dict[str, Any]:
        """Return authoritative Soundclash snapshot, hydrating RoomState and expiry timer if uncached."""
        # Strict lock order: Soundclash lock -> RoomState lock -> read-only DB query (no FOR UPDATE)
        async with self._get_lock(lounge_id):
            async with room_state_manager.get_room_lock(lounge_id):
                started_tx = not db.in_transaction()
                try:
                    state = self._lounge_states.get(lounge_id)
                    if state is not None and state.active_battle is not None:
                        active = state.active_battle
                        if room_state_manager._rooms.get(lounge_id) is None:
                            await room_state_manager._get_or_hydrate_room_unlocked(
                                db=db,
                                lounge_id=lounge_id,
                            )
                        room_state_manager.set_soundclash_stage(
                            lounge_id=lounge_id,
                            status_value="active",
                            candidate_track_ids=active.candidate_track_ids,
                            active_battle_id=active.battle_id,
                        )
                        if not self.has_active_timer(lounge_id, active.battle_id):
                            self._schedule_battle_timer_unlocked(
                                lounge_id=lounge_id,
                                battle_id=active.battle_id,
                                closes_at_ms=int(active.closes_at.timestamp() * 1000),
                            )
                        return self.get_soundclash_snapshot(lounge_id)

                    open_db_battle = await self._find_open_battle_in_db(db, lounge_id, for_update=False)
                    if open_db_battle is not None:
                        lounge_status = (
                            await db.execute(select(DJLounge.status).where(DJLounge.id == lounge_id))
                        ).scalar_one_or_none()
                        if lounge_status != "ended":
                            hydrated = self._build_active_state_from_db(open_db_battle)
                            lounge_state = self._get_state(lounge_id)
                            lounge_state.active_battle = hydrated
                            if room_state_manager._rooms.get(lounge_id) is None:
                                await room_state_manager._get_or_hydrate_room_unlocked(
                                    db=db,
                                    lounge_id=lounge_id,
                                )
                            room_state_manager.set_soundclash_stage(
                                lounge_id=lounge_id,
                                status_value="active",
                                candidate_track_ids=hydrated.candidate_track_ids,
                                active_battle_id=hydrated.battle_id,
                            )
                            if not self.has_active_timer(lounge_id, hydrated.battle_id):
                                self._schedule_battle_timer_unlocked(
                                    lounge_id=lounge_id,
                                    battle_id=hydrated.battle_id,
                                    closes_at_ms=int(hydrated.closes_at.timestamp() * 1000),
                                )
                            return self.get_soundclash_snapshot(lounge_id)
                finally:
                    if (
                        started_tx
                        and db.in_transaction()
                        and not db.new
                        and not db.dirty
                        and not db.deleted
                    ):
                        await db.commit()

                return self.get_soundclash_snapshot(lounge_id)

    def get_soundclash_snapshot(self, lounge_id: str) -> Dict[str, Any]:
        """Return PRD-aligned Soundclash snapshot dict for a lounge."""
        state = self._lounge_states.get(lounge_id)
        if state is None:
            return {
                "active": False,
                "battleId": None,
                "candidates": [],
                "votes": {},
                "closesAt": None,
            }
        if state.active_battle is not None:
            active = state.active_battle
            return {
                "active": True,
                "battleId": active.battle_id,
                "candidates": list(active.candidate_track_ids),
                "votes": dict(active.votes_by_track),
                "closesAt": int(active.closes_at.timestamp() * 1000),
            }
        return {
            "active": False,
            "battleId": None,
            "candidates": [c.track_id for c in state.staged_candidates],
            "votes": {},
            "closesAt": None,
        }

    async def clear_lounge_async(self, lounge_id: str) -> None:
        """Purge in-memory Soundclash state and cancel timers for an ended lounge under strict lock hierarchy."""
        async with self._get_lock(lounge_id):
            self.cancel_timer(lounge_id)
            self._lounge_states.pop(lounge_id, None)
            async with room_state_manager.get_room_lock(lounge_id):
                room_state_manager.set_soundclash_stage(
                    lounge_id=lounge_id,
                    status_value="idle",
                    candidate_track_ids=[],
                    active_battle_id=None,
                )

    def clear_lounge(self, lounge_id: str) -> None:
        """Synchronous purge of in-memory Soundclash state and cancellation of any active lounge timer."""
        self.cancel_timer(lounge_id)
        self._lounge_states.pop(lounge_id, None)
        room_state_manager.set_soundclash_stage(
            lounge_id=lounge_id,
            status_value="idle",
            candidate_track_ids=[],
            active_battle_id=None,
        )

    def clear_for_testing(self) -> None:
        """Test helper clearing all in-memory Soundclash state and cancelling any timers on the active loop."""
        try:
            loop = asyncio.get_running_loop()
            loop_timers = self._timers.pop(loop, None)
            if loop_timers:
                current = asyncio.current_task()
                for _lid, (_bid, task) in list(loop_timers.items()):
                    if not task.done() and task is not current:
                        task.cancel()
        except RuntimeError:
            pass
        self._lounge_states.clear()


# Singleton instance shared across Soundclash operations
soundclash_service = SoundclashService()
