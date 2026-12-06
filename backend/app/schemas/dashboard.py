"""Pydantic response schemas for Module 14 User Dashboard & Event-Log Reconciled Session Analytics (REQ-015, REQ-043, REQ-045, REQ-048, API_DESIGN Sec 1.2)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.recommendation import RecommendationItemSchema


# ==============================================================================
# Session Analytics & Reconciliation Schemas (GET /api/v1/lounges/{id}/analytics)
# ==============================================================================


class SentimentTimelinePointSchema(BaseModel):
    """Single time-ordered rolling-window sentiment observation in a session timeline."""

    model_config = ConfigDict(extra="forbid")

    ts: int = Field(..., ge=0, description="Authoritative event epoch timestamp in milliseconds")
    tsSeconds: int = Field(..., ge=0, description="Elapsed session seconds from lounge creation")
    rollingScore: float = Field(..., ge=0.0, le=1.0, description="60s rolling-window sentiment score")
    sampleSize: int = Field(..., ge=0, description="Number of chat samples inside the 60s window")


class MetricReconciliationDetailSchema(BaseModel):
    """Audit comparison between a primary record metric and its event-log source of truth."""

    model_config = ConfigDict(extra="forbid")

    matched: bool
    primaryValue: Any
    eventLogValue: Any
    detail: str


class AnalyticsReconciliationSchema(BaseModel):
    """Aggregate 100% reconciliation report across all 5 authoritative session metrics (REQ-048)."""

    model_config = ConfigDict(extra="forbid")

    verified: bool
    duration: MetricReconciliationDetailSchema
    peakConcurrentParticipants: MetricReconciliationDetailSchema
    soundclashBattlesHeld: MetricReconciliationDetailSchema
    aiQuestionsAsked: MetricReconciliationDetailSchema
    sentimentTimeline: MetricReconciliationDetailSchema
    mismatches: List[str] = Field(default_factory=list)


class SessionAnalyticsResponse(BaseModel):
    """Response payload for GET /api/v1/lounges/{id}/analytics (HTTP 200, REQ-045, REQ-048)."""

    model_config = ConfigDict(extra="forbid")

    loungeId: str
    inviteCode: str
    vibeProfile: str
    status: str
    createdAt: str
    endedAt: Optional[str] = None
    durationSeconds: Optional[int] = Field(default=None, ge=0)
    peakConcurrentParticipants: int = Field(..., ge=0)
    soundclashBattlesHeld: int = Field(..., ge=0)
    completedSoundclashBattles: int = Field(..., ge=0)
    cancelledSoundclashBattles: int = Field(..., ge=0)
    aiQuestionsAsked: int = Field(..., ge=0)
    groundedAiAnswers: int = Field(..., ge=0)
    ungroundedAiRefusals: int = Field(..., ge=0)
    sentimentTimeline: List[SentimentTimelinePointSchema] = Field(default_factory=list)
    reconciliation: AnalyticsReconciliationSchema


# ==============================================================================
# Personal User Dashboard Schemas (GET /api/v1/users/me/dashboard)
# ==============================================================================


class DashboardLoungeItemSchema(BaseModel):
    """Summary row for hosted, attended, and active (quick-rejoin) lounges on the user dashboard."""

    model_config = ConfigDict(extra="forbid")

    loungeId: str
    inviteCode: str
    vibeProfile: str
    status: str
    hostUserId: str
    hostDisplayName: str
    roleInLounge: str
    participantCount: int = Field(..., ge=0)
    peakParticipants: int = Field(..., ge=1)
    currentTrackId: Optional[str] = None
    currentTrackTitle: Optional[str] = None
    createdAt: str
    endedAt: Optional[str] = None
    durationSeconds: Optional[int] = Field(default=None, ge=0)
    canRejoin: bool = False


class AcousticTasteProfileSchema(BaseModel):
    """Aggregated user acoustic taste profile computed from listening interactions (REQ-043)."""

    model_config = ConfigDict(extra="forbid")

    bpmRange: List[float] = Field(
        default_factory=list,
        description="[minBpm, maxBpm, avgBpm] when positive interactions exist; empty list otherwise",
    )
    minBpm: Optional[float] = None
    maxBpm: Optional[float] = None
    avgBpm: Optional[float] = None
    preferredKeys: List[str] = Field(default_factory=list)
    avgEnergy: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    avgValence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    interactionCount: int = Field(default=0, ge=0)
    positiveInteractionCount: int = Field(default=0, ge=0)


class UserDashboardResponse(BaseModel):
    """Response payload for GET /api/v1/users/me/dashboard (HTTP 200, REQ-043)."""

    model_config = ConfigDict(extra="forbid")

    userId: str
    displayName: str
    role: str
    attendedLounges: List[DashboardLoungeItemSchema] = Field(default_factory=list)
    hostedLounges: List[DashboardLoungeItemSchema] = Field(default_factory=list)
    activeLounges: List[DashboardLoungeItemSchema] = Field(default_factory=list)
    acousticTasteProfile: AcousticTasteProfileSchema
    recommendations: List[RecommendationItemSchema] = Field(default_factory=list)
