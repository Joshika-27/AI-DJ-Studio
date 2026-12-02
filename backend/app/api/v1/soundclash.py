"""Soundclash Queue Battles REST endpoints (Module 12 Backend Phase 2 — REQ-022, REQ-038, REQ-042, REQ-065, REQ-066, REQ-070, REQ-091)."""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Path, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.soundclash import (
    SoundclashOpenRequest,
    SoundclashOpenResponse,
    SoundclashResolveRequest,
    SoundclashResolveResponse,
    SoundclashSubmitRequest,
    SoundclashSubmitResponse,
    SoundclashVoteRequest,
    SoundclashVoteResponse,
)
from app.services.soundclash_service import soundclash_service

router = APIRouter(tags=["Soundclash Queue Battles"])


@router.post(
    "/lounges/{id}/soundclash/submit",
    response_model=SoundclashSubmitResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a candidate track to the Soundclash Stage (REQ-022)",
)
async def submit_soundclash_candidate(
    payload: SoundclashSubmitRequest,
    id: str = Path(..., min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SoundclashSubmitResponse:
    """Stage a challenger track (max 4 unique non-playing catalog tracks) for the next Soundclash battle."""
    result = await soundclash_service.submit_candidate(
        db=db,
        lounge_id=id.strip(),
        current_user=current_user,
        track_id=payload.trackId,
    )
    return SoundclashSubmitResponse(
        loungeId=result.lounge_id,
        candidateTrackIds=list(result.candidate_track_ids),
        status=result.status,
    )


@router.post(
    "/lounges/{id}/soundclash/open",
    response_model=SoundclashOpenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Open a timed Soundclash battle for 2–4 candidates (Host/Co-DJ/Admin only, REQ-038, REQ-065)",
)
async def open_soundclash_battle(
    payload: SoundclashOpenRequest = Body(default_factory=SoundclashOpenRequest),
    id: str = Path(..., min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SoundclashOpenResponse:
    """Open a timed Soundclash battle, schedule expiry auto-resolution, and broadcast lounge.soundclash.open."""
    result = await soundclash_service.open_battle_and_broadcast(
        db=db,
        lounge_id=id.strip(),
        current_user=current_user,
        candidate_track_ids=payload.candidateTrackIds,
        duration_seconds=payload.durationSeconds,
    )
    return SoundclashOpenResponse(
        battleId=result.battle_id,
        loungeId=result.lounge_id,
        candidateTrackIds=list(result.candidate_track_ids),
        openedAt=result.opened_at,
        closesAt=result.closes_at,
        closesAtMs=result.closes_at_ms,
        votes=dict(result.votes),
        status=result.status,
    )


@router.post(
    "/lounges/{id}/soundclash/{battleId}/vote",
    response_model=SoundclashVoteResponse,
    status_code=status.HTTP_200_OK,
    summary="Cast or switch a listener vote in an open Soundclash battle (REQ-022, REQ-038)",
)
async def vote_soundclash_candidate(
    payload: SoundclashVoteRequest,
    id: str = Path(..., min_length=1, max_length=64),
    battleId: str = Path(..., min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SoundclashVoteResponse:
    """Record a deduplicated per-user vote and broadcast lounge.soundclash.tally if tally changed."""
    result = await soundclash_service.vote_candidate_and_broadcast(
        db=db,
        lounge_id=id.strip(),
        battle_id=battleId.strip(),
        current_user=current_user,
        track_id=payload.trackId,
    )
    return SoundclashVoteResponse(
        battleId=result.battle_id,
        loungeId=result.lounge_id,
        trackId=result.track_id,
        votes=dict(result.votes),
        changed=result.changed,
        previousTrackId=result.previous_track_id,
    )


@router.post(
    "/lounges/{id}/soundclash/{battleId}/resolve",
    response_model=SoundclashResolveResponse,
    status_code=status.HTTP_200_OK,
    summary="Resolve a Soundclash battle and splice winner into Next Up slot 1 (Host/Co-DJ/Admin only, REQ-038, REQ-042, REQ-066)",
)
async def resolve_soundclash_battle(
    payload: SoundclashResolveRequest = Body(default_factory=SoundclashResolveRequest),
    id: str = Path(..., min_length=1, max_length=64),
    battleId: str = Path(..., min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SoundclashResolveResponse:
    """Resolve an open battle deterministically (or idempotently if already resolved), cancel timer, and broadcast."""
    result = await soundclash_service.resolve_battle_and_broadcast(
        db=db,
        lounge_id=id.strip(),
        battle_id=battleId.strip(),
        current_user=current_user,
        tie_break_track_id=payload.tieBreakTrackId,
    )
    queue_items = (
        [entry.to_schema() for entry in result.queue_state.next_up]
        if result.queue_state is not None
        else []
    )
    return SoundclashResolveResponse(
        battleId=result.battle_id,
        loungeId=result.lounge_id,
        winningTrackId=result.winning_track_id,
        votes=dict(result.votes),
        tieBrokenBy=result.tie_broken_by,
        alreadyResolved=result.already_resolved,
        spliced=result.spliced,
        announcement=result.announcement,
        sourceEvents=list(result.source_events),
        queue=queue_items,
    )
