"""Pydantic request and response schemas for Soundclash Queue Battles REST API (Module 12 Phase 2 — REQ-022, REQ-038, REQ-042, REQ-070)."""

from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.schemas.queue import QueueItemSchema


class SoundclashSubmitRequest(BaseModel):
    """Request payload for POST /api/v1/lounges/{id}/soundclash/submit."""

    model_config = ConfigDict(extra="forbid")

    trackId: str = Field(..., min_length=1, max_length=64, description="Catalog track ID to stage as a challenger")

    @field_validator("trackId")
    @classmethod
    def validate_track_id(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("trackId must be a string.")
        cleaned = value.strip()
        if not cleaned or " " in cleaned or "/" in cleaned:
            raise ValueError("trackId must be a valid non-empty track identifier.")
        return cleaned


class SoundclashSubmitResponse(BaseModel):
    """Response payload for POST /api/v1/lounges/{id}/soundclash/submit (HTTP 201)."""

    model_config = ConfigDict(extra="forbid")

    loungeId: str
    candidateTrackIds: List[str]
    status: str = "staging"


class SoundclashOpenRequest(BaseModel):
    """Request payload for POST /api/v1/lounges/{id}/soundclash/open."""

    model_config = ConfigDict(extra="forbid")

    candidateTrackIds: Optional[List[str]] = Field(
        default=None,
        description="Optional explicit 2–4 candidate track IDs; falls back to staged Soundclash candidates if omitted.",
    )
    durationSeconds: StrictInt = Field(
        default=30,
        ge=5,
        le=300,
        description="Battle countdown window in seconds (5–300, default 30).",
    )

    @field_validator("candidateTrackIds")
    @classmethod
    def validate_candidate_track_ids(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        cleaned: List[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Each candidate track ID must be a string.")
            tid = item.strip()
            if not tid or " " in tid or "/" in tid:
                raise ValueError("Each candidate track ID must be a valid non-empty identifier.")
            cleaned.append(tid)
        return cleaned


class SoundclashOpenResponse(BaseModel):
    """Response payload for POST /api/v1/lounges/{id}/soundclash/open (HTTP 201)."""

    model_config = ConfigDict(extra="forbid")

    battleId: str
    loungeId: str
    candidateTrackIds: List[str]
    openedAt: str
    closesAt: str
    closesAtMs: int
    votes: Dict[str, int]
    status: str = "open"


class SoundclashVoteRequest(BaseModel):
    """Request payload for POST /api/v1/lounges/{id}/soundclash/{battleId}/vote."""

    model_config = ConfigDict(extra="forbid")

    trackId: str = Field(..., min_length=1, max_length=64, description="Candidate track ID to vote for")

    @field_validator("trackId")
    @classmethod
    def validate_track_id(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("trackId must be a string.")
        cleaned = value.strip()
        if not cleaned or " " in cleaned or "/" in cleaned:
            raise ValueError("trackId must be a valid non-empty track identifier.")
        return cleaned


class SoundclashVoteResponse(BaseModel):
    """Response payload for POST /api/v1/lounges/{id}/soundclash/{battleId}/vote (HTTP 200)."""

    model_config = ConfigDict(extra="forbid")

    battleId: str
    loungeId: str
    trackId: str
    votes: Dict[str, int]
    changed: bool
    previousTrackId: Optional[str] = None


class SoundclashResolveRequest(BaseModel):
    """Request payload for POST /api/v1/lounges/{id}/soundclash/{battleId}/resolve."""

    model_config = ConfigDict(extra="forbid")

    tieBreakTrackId: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Optional Host/Co-DJ tie-break track ID (must be among top tied candidates).",
    )

    @field_validator("tieBreakTrackId")
    @classmethod
    def validate_tie_break_track_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("tieBreakTrackId must be a string.")
        cleaned = value.strip()
        if not cleaned:
            return None
        if " " in cleaned or "/" in cleaned:
            raise ValueError("tieBreakTrackId must be a valid track identifier.")
        return cleaned


class SoundclashResolveResponse(BaseModel):
    """Response payload for POST /api/v1/lounges/{id}/soundclash/{battleId}/resolve (HTTP 200)."""

    model_config = ConfigDict(extra="forbid")

    battleId: str
    loungeId: str
    winningTrackId: str
    votes: Dict[str, int]
    tieBrokenBy: Optional[str] = None
    alreadyResolved: bool = False
    spliced: bool = True
    announcement: str
    sourceEvents: List[str] = Field(default_factory=list)
    queue: List[QueueItemSchema] = Field(default_factory=list)
