"""Hybrid Recommendation Engine & Interaction Ingestion REST API (Module 13 — REQ-010, REQ-044, REQ-047, API_DESIGN Sec 1.2)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.db.session import get_db
from app.models.user import User
from app.schemas.recommendation import (
    InteractionCreateRequest,
    InteractionCreateResponse,
    RecommendationEvaluationResponse,
    RecommendationListResponse,
)
from app.services.recommendation.hybrid_recommender import (
    evaluate_recommendations_from_db,
    get_recommendations_for_user,
    record_interaction,
)

router = APIRouter(tags=["Hybrid Recommendation Engine"])


@router.post(
    "/interactions",
    response_model=InteractionCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record a user playback or co-listening interaction (REQ-044, REQ-047)",
)
async def create_interaction(
    payload: InteractionCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InteractionCreateResponse:
    """Persist a validated listening/co-listening interaction for the authenticated user."""
    return await record_interaction(db=db, current_user=current_user, payload=payload)


@router.get(
    "/recommendations",
    response_model=RecommendationListResponse,
    status_code=status.HTTP_200_OK,
    summary="Fetch personalized Hybrid 'Recommended for You' track rail (REQ-044, REQ-047)",
)
async def get_recommendations(
    limit: int = Query(default=5, ge=1, le=50, description="Maximum number of recommendations to return"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RecommendationListResponse:
    """Compute real-time hybrid content + collaborative recommendations for the authenticated user."""
    return await get_recommendations_for_user(db=db, current_user=current_user, limit=limit)


@router.get(
    "/recommendations/evaluate",
    response_model=RecommendationEvaluationResponse,
    status_code=status.HTTP_200_OK,
    summary="Run chronological 70/30 offline Precision@5 evaluation (Host/Admin only, REQ-010)",
)
async def evaluate_recommendations(
    _authorized_user: User = Depends(require_roles("admin", "host")),
    db: AsyncSession = Depends(get_db),
) -> RecommendationEvaluationResponse:
    """Evaluate the hybrid recommender on real persisted interactions with strict chronological 70/30 split."""
    return await evaluate_recommendations_from_db(db=db, k=5, train_ratio=0.70, target=0.60)
