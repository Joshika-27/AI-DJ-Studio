"""Module 13 Hybrid Recommendation Engine package (REQ-010, REQ-044, REQ-047)."""

from app.services.recommendation.evaluator import (
    DEFAULT_PRECISION_AT_K_TARGET,
    chronological_train_test_split,
    evaluate_hybrid_recommender,
    is_relevant_interaction,
)
from app.services.recommendation.hybrid_recommender import (
    HYBRID_ALPHA,
    TRACK_COLD_START_PRIOR_SCALE,
    HybridRecommenderModel,
    InteractionRecord,
    ScoredRecommendation,
    TrackRecord,
    UserProfileInput,
    encode_track_vector,
    evaluate_recommendations_from_db,
    get_recommendations_for_user,
    record_interaction,
)

__all__ = [
    "DEFAULT_PRECISION_AT_K_TARGET",
    "HYBRID_ALPHA",
    "TRACK_COLD_START_PRIOR_SCALE",
    "HybridRecommenderModel",
    "InteractionRecord",
    "ScoredRecommendation",
    "TrackRecord",
    "UserProfileInput",
    "chronological_train_test_split",
    "encode_track_vector",
    "evaluate_hybrid_recommender",
    "evaluate_recommendations_from_db",
    "get_recommendations_for_user",
    "is_relevant_interaction",
    "record_interaction",
]
