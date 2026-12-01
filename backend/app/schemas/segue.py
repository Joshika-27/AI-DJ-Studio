"""Pydantic schemas for AI DJ Segue Matching & Acoustic Compatibility (Module 9 — PRD Sec 7.3.3, REQ-059)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


def format_iso_utc(dt: Optional[datetime] = None) -> str:
    """Format a datetime as an ISO-8601 UTC string ending with 'Z'."""
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class MatchReasonSchema(BaseModel):
    """Acoustic match reason details (PRD Section 7.3.3 contract)."""

    model_config = ConfigDict(extra="ignore")

    bpmDeltaPct: float = Field(..., description="Percentage delta from target tempo")
    camelotRelation: str = Field(..., description="Harmonic relation: identical | adjacent | relative")
    energyFit: float = Field(..., description="Energy curve alignment score in [0.0, 1.0]")
    harmonicCloseness: Optional[float] = Field(default=None, description="Harmonic closeness score in [0.0, 1.0]")
    score: Optional[float] = Field(default=None, description="Total 50/30/20 weighted ranking score")
    tempoMode: Optional[str] = Field(default="standard", description="Tempo alignment: standard | half_time | double_time")


class SegueRequestSchema(BaseModel):
    """Request payload for POST /api/v1/lounges/{id}/ai/segue (PRD Section 7.3.3, REQ-059)."""

    model_config = ConfigDict(extra="forbid")

    currentTrackId: Optional[str] = Field(
        default=None,
        description="ID of the currently playing track (defaults to Lounge's nowPlaying if omitted)",
    )
    currentTs: Optional[int] = Field(
        default=0,
        ge=0,
        description="Current playback timestamp in seconds",
    )
    candidateTrackIds: Optional[List[str]] = Field(
        default=None,
        description="Candidate track IDs to evaluate (defaults to Next Up queue if omitted)",
    )
    currentSentimentScore: Optional[float] = Field(
        default=0.5,
        description="Current rolling room sentiment score between 0.0 and 1.0",
    )
    recentTrackIds: Optional[List[str]] = Field(
        default=None,
        description="List of recently played track IDs for recency deprioritization (REQ-033)",
    )

    @field_validator("candidateTrackIds")
    @classmethod
    def validate_candidate_track_ids(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is not None and len(value) == 0:
            raise ValueError("candidateTrackIds cannot be an empty list. Provide at least one track ID or omit to use Next Up queue.")
        return value

    @field_validator("currentSentimentScore")
    @classmethod
    def validate_sentiment_score(cls, value: Optional[float]) -> float:
        if value is None:
            return 0.5
        fval = float(value)
        if fval < 0.0 or fval > 1.0:
            raise ValueError("currentSentimentScore must be between 0.0 and 1.0.")
        return round(fval, 4)


class SegueResponseSchema(BaseModel):
    """Exact response payload for POST /api/v1/lounges/{id}/ai/segue (PRD Section 7.3.3, REQ-059)."""

    model_config = ConfigDict(extra="forbid")

    selectedTrackId: str = Field(..., description="Track ID selected by the AI DJ as the optimal segue")
    matchReason: MatchReasonSchema = Field(..., description="Deterministic acoustic matching breakdown")
    transitionScript: str = Field(..., description="Grounded spoken transition banter line")
    sourceEvents: List[str] = Field(default_factory=list, description="IDs of ingested timeline metadata events cited")
    generatedAt: str = Field(..., description="ISO 8601 UTC timestamp of generation")
