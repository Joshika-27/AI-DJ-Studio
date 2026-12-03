"""Pydantic request and response schemas for Module 13 Hybrid Recommendation Engine (REQ-010, REQ-044, REQ-047, API_DESIGN Sec 1.2)."""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.schemas.track import AcousticProfileSchema

ColdStartMode = Literal[
    "none",
    "user_cold_start",
    "track_cold_start",
    "user_and_track_cold_start",
]


def _validate_clean_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    cleaned = value.strip()
    if not cleaned or " " in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"{field_name} must be a valid non-empty identifier.")
    return cleaned


class InteractionCreateRequest(BaseModel):
    """Request payload for POST /api/v1/interactions (REQ-044, REQ-047)."""

    model_config = ConfigDict(extra="forbid")

    trackId: str = Field(..., min_length=1, max_length=64, description="Catalog track ID")
    loungeId: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Optional DJ Lounge ID where playback occurred",
    )
    playedSeconds: StrictInt = Field(
        default=0,
        ge=0,
        le=86400,
        description="Number of seconds played (>= 0)",
    )
    completed: StrictBool = Field(
        default=False,
        description="Whether playback completed",
    )
    liked: StrictBool = Field(
        default=False,
        description="Whether the user explicitly liked the track",
    )
    coListenedWith: List[str] = Field(
        default_factory=list,
        max_length=100,
        description="Optional list of peer user IDs co-listening in the same lounge",
    )

    @field_validator("trackId")
    @classmethod
    def validate_track_id(cls, value: str) -> str:
        return _validate_clean_identifier(value, "trackId")

    @field_validator("loungeId")
    @classmethod
    def validate_lounge_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("loungeId must be a string.")
        cleaned = value.strip()
        if not cleaned:
            return None
        return _validate_clean_identifier(cleaned, "loungeId")

    @field_validator("coListenedWith")
    @classmethod
    def validate_co_listened_with(cls, value: List[str]) -> List[str]:
        if not isinstance(value, list):
            raise ValueError("coListenedWith must be a list of user IDs.")
        cleaned_list: List[str] = []
        seen: set[str] = set()
        for item in value:
            peer_id = _validate_clean_identifier(item, "coListenedWith entry")
            if peer_id not in seen:
                seen.add(peer_id)
                cleaned_list.append(peer_id)
        return cleaned_list


class InteractionCreateResponse(BaseModel):
    """Response payload for POST /api/v1/interactions (HTTP 201)."""

    model_config = ConfigDict(extra="forbid")

    interactionId: str
    recordedAt: str
    trackId: str
    loungeId: Optional[str] = None
    playedSeconds: int
    completed: bool
    liked: bool
    coListenedWith: List[str] = Field(default_factory=list)


class RecommendationItemSchema(BaseModel):
    """Single ranked recommendation item returned by GET /api/v1/recommendations."""

    model_config = ConfigDict(extra="forbid")

    trackId: str
    title: str
    artist: str
    acoustic: AcousticProfileSchema
    score: float = Field(..., ge=0.0, le=1.0)
    contentScore: float = Field(..., ge=0.0, le=1.0)
    collabScore: float = Field(..., ge=0.0, le=1.0)
    coldStartMode: ColdStartMode
    reason: str


class RecommendationListResponse(BaseModel):
    """Response payload for GET /api/v1/recommendations (HTTP 200)."""

    model_config = ConfigDict(extra="forbid")

    recommendations: List[RecommendationItemSchema] = Field(default_factory=list)


class EvaluatedUserDiagnosticSchema(BaseModel):
    """Per-user diagnostic breakdown for transparent offline Precision@5 evaluation."""

    model_config = ConfigDict(extra="forbid")

    userId: str
    trainCount: int
    testCount: int
    relevantTestCount: int
    hitsAt5: int
    precisionAt5: float
    contentOnlyPrecisionAt5: float
    collabOnlyPrecisionAt5: float
    top5TrackIds: List[str] = Field(default_factory=list)
    relevantTrackIds: List[str] = Field(default_factory=list)


class RecommendationEvaluationResponse(BaseModel):
    """Response payload for GET /api/v1/recommendations/evaluate (HTTP 200, REQ-010)."""

    model_config = ConfigDict(extra="forbid")

    meanPrecisionAt5: float
    target: float = 0.6
    passed: bool
    contentOnlyPrecisionAt5: float
    collabOnlyPrecisionAt5: float
    totalInteractions: int
    trainInteractions: int
    testInteractions: int
    evaluatedUserCount: int
    evaluatedUsers: List[EvaluatedUserDiagnosticSchema] = Field(default_factory=list)
