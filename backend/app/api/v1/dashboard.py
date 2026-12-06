"""User Dashboard & Event-Log Reconciled Session Analytics REST API (Module 14 — REQ-015, REQ-043, REQ-045, REQ-048, API_DESIGN Sec 1.2)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.dashboard import (
    SessionAnalyticsResponse,
    UserDashboardResponse,
)
from app.services.analytics.session_analytics import (
    get_lounge_session_analytics,
    get_user_dashboard,
)

router = APIRouter(tags=["User Dashboard & Session Analytics"])


@router.get(
    "/users/me/dashboard",
    response_model=UserDashboardResponse,
    status_code=status.HTTP_200_OK,
    summary="Fetch personal user dashboard: lounge history, taste profile, active quick-rejoin, and recommendations (REQ-043)",
)
async def get_my_dashboard(
    recommendation_limit: int = Query(
        default=5,
        ge=1,
        le=20,
        alias="recommendationLimit",
        description="Maximum number of Module 13 recommendations to embed",
    ),
    include_recommendations: bool = Query(
        default=True,
        alias="includeRecommendations",
        description="Set false when the client fetches GET /api/v1/recommendations itself (skips duplicate computation)",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserDashboardResponse:
    """Return authenticated user's hosted/attended/active lounges, aggregated acoustic taste profile, and recommendations."""
    return await get_user_dashboard(
        db=db,
        current_user=current_user,
        recommendation_limit=recommendation_limit,
        include_recommendations=include_recommendations,
    )


@router.get(
    "/lounges/{id}/analytics",
    response_model=SessionAnalyticsResponse,
    status_code=status.HTTP_200_OK,
    summary="Fetch session analytics & sentiment timeline reconciled 100% with event logs (REQ-045, REQ-048)",
)
async def get_lounge_analytics(
    id: str = Path(..., min_length=1, max_length=64),
    _current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SessionAnalyticsResponse:
    """Compute and independently reconcile all 5 session analytics metrics and sentiment timeline for a DJ Lounge."""
    return await get_lounge_session_analytics(db=db, lounge_id=id.strip())
