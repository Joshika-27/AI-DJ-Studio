"""Pydantic schemas for AI DJ Segue Matching, Banter & RAG Q&A (Modules 9 & 10 — PRD Sec 7.3.3, REQ-037, REQ-040, REQ-059)."""

from __future__ import annotations

import re
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.security import sanitize_text_input

MAX_QA_QUESTION_LENGTH = 500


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
        default=None,
        description="Optional explicit rolling room sentiment score in [0.0, 1.0] (defaults to live lounge sentiment when omitted)",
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
    def validate_sentiment_score(cls, value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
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


class RagQaRequestSchema(BaseModel):
    """Request payload for POST /api/v1/lounges/{id}/ai/qa (Module 10 — API_DESIGN, REQ-037, REQ-040)."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(..., description="Natural-language listener question about a track")
    trackId: Optional[str] = Field(
        default=None,
        description="Optional track ID to ask about (defaults to Lounge's currently playing track)",
    )

    @field_validator("question")
    @classmethod
    def validate_and_sanitize_question(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("question must be a string.")
        cleaned = sanitize_text_input(value)
        cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
        if not cleaned:
            raise ValueError("question cannot be empty or contain solely whitespace/tags.")
        if len(cleaned) > MAX_QA_QUESTION_LENGTH:
            raise ValueError(
                f"question cannot exceed {MAX_QA_QUESTION_LENGTH} characters."
            )
        return cleaned

    @field_validator("trackId")
    @classmethod
    def validate_track_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("trackId cannot be empty or whitespace.")
        return cleaned


class RagQaResponseSchema(BaseModel):
    """Exact response payload for POST /api/v1/lounges/{id}/ai/qa (Module 10 — API_DESIGN, REQ-037, REQ-040)."""

    model_config = ConfigDict(extra="forbid")

    answer: str = Field(..., description="Grounded AI DJ answer or graceful refusal when metadata is absent")
    trackId: str = Field(..., description="ID of the track the question was answered against")
    sourceEvents: List[str] = Field(
        default_factory=list,
        description="IDs of ingested track_timeline_events actually cited in the answer",
    )
    grounded: bool = Field(..., description="True when backed by ingested metadata/profile; False on refusal")
    generatedAt: str = Field(..., description="ISO 8601 UTC timestamp of generation")
