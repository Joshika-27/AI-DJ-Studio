"""Strict, Zero-Leakage Offline Precision@5 Evaluator for Hybrid Recommendation Engine (Module 13 — REQ-010).

Evaluation Methodology (docs/MODULE_ROADMAP.md, Module 13):
1. Ground-Truth Relevance Definition:
   - rel(u, t) = 1 iff liked == True OR (completed == True AND played_seconds >= 0.80 * track.duration_seconds).
   - Early skips (completed == False and liked == False) are strictly Non-Relevant (rel(u, t) = 0).
2. Chronological Train/Test Split (Zero Data Leakage):
   - Per user u, sort interactions chronologically by (created_at, id).
   - Assign earliest 70% to D_train(u) and latest 30% to D_test(u).
   - Fit HybridRecommenderModel EXCLUSIVELY on D_train across all users.
   - Exclude all tracks appearing in D_train(u) from user u's candidate pool during ranking
     and ground-truth evaluation so only unseen track discovery is measured.
3. Transparent Reporting (Never Fabricated):
   - Precision@k(u) = |Top_k(u) ∩ Relevant_unseen_D_test(u)| / k  (strict denominator k=5).
   - Reports Mean Precision@5 alongside Content-Only and Collaborative-Only baselines
     and per-user diagnostics. If no users have eligible unseen held-out interactions,
     honestly returns meanPrecisionAt5=0.0 and passed=False.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timezone
import math
from typing import Dict, List, Optional, Sequence, Set, Tuple

from app.schemas.recommendation import (
    EvaluatedUserDiagnosticSchema,
    RecommendationEvaluationResponse,
)
from app.services.recommendation.hybrid_recommender import (
    HYBRID_ALPHA,
    HybridRecommenderModel,
    InteractionRecord,
    RELEVANCE_COMPLETION_RATIO,
    TrackRecord,
    UserProfileInput,
)

DEFAULT_PRECISION_AT_K_TARGET = 0.60


def is_relevant_interaction(
    interaction: InteractionRecord,
    track_duration_seconds: int,
) -> bool:
    """Ground-truth relevance label rel(u, t) in {False, True} per Module 13 specification."""
    if interaction.liked:
        return True
    if interaction.completed:
        threshold_sec = RELEVANCE_COMPLETION_RATIO * float(max(0, track_duration_seconds))
        return float(interaction.played_seconds) >= threshold_sec
    return False


def _utc_sort_key(inter: InteractionRecord) -> Tuple[float, str]:
    dt = inter.created_at
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt.timestamp(), inter.id)


def chronological_train_test_split(
    interactions: Sequence[InteractionRecord],
    *,
    train_ratio: float = 0.70,
) -> Tuple[List[InteractionRecord], Dict[str, List[InteractionRecord]]]:
    """Split each user's chronological interaction history 70/30 into D_train and D_test with zero leakage.

    Users with fewer than 2 interactions stay entirely in D_train (contributing to catalog/peer
    statistics without leaking into D_test).
    """
    by_user: Dict[str, List[InteractionRecord]] = defaultdict(list)
    for inter in interactions:
        by_user[inter.user_id].append(inter)

    train_all: List[InteractionRecord] = []
    test_by_user: Dict[str, List[InteractionRecord]] = {}

    for user_id in sorted(by_user.keys()):
        user_events = sorted(by_user[user_id], key=_utc_sort_key)
        n = len(user_events)
        if n < 2:
            train_all.extend(user_events)
            continue

        split_idx = int(math.floor(n * train_ratio))
        split_idx = max(1, min(n - 1, split_idx))
        train_all.extend(user_events[:split_idx])
        test_by_user[user_id] = user_events[split_idx:]

    train_all.sort(key=_utc_sort_key)
    return train_all, test_by_user


def evaluate_hybrid_recommender(
    tracks: Sequence[TrackRecord],
    interactions: Sequence[InteractionRecord],
    *,
    user_profiles: Optional[Dict[str, UserProfileInput]] = None,
    k: int = 5,
    train_ratio: float = 0.70,
    target: float = DEFAULT_PRECISION_AT_K_TARGET,
    alpha: float = HYBRID_ALPHA,
) -> RecommendationEvaluationResponse:
    """Execute strict chronological 70/30 offline Precision@k evaluation across Hybrid, Content-Only, and Collab-Only."""
    if int(k) < 1:
        raise ValueError("k must be an integer >= 1.")
    if not (0.0 < float(train_ratio) < 1.0):
        raise ValueError("train_ratio must be strictly between 0.0 and 1.0.")
    k = int(k)

    tracks_by_id = {t.id: t for t in tracks}
    valid_interactions = [i for i in interactions if i.track_id in tracks_by_id]

    train_interactions, test_by_user = chronological_train_test_split(
        valid_interactions,
        train_ratio=train_ratio,
    )

    # Fit model EXCLUSIVELY on D_train
    model = HybridRecommenderModel(alpha=alpha).fit(tracks, train_interactions)

    train_counts_by_user: Dict[str, int] = defaultdict(int)
    for inter in train_interactions:
        train_counts_by_user[inter.user_id] += 1

    evaluated_diagnostics: List[EvaluatedUserDiagnosticSchema] = []
    hybrid_scores: List[float] = []
    content_scores: List[float] = []
    collab_scores: List[float] = []

    total_test_count = sum(len(evts) for evts in test_by_user.values())

    for user_id in sorted(test_by_user.keys()):
        train_seen_tracks: Set[str] = model.get_user_seen_tracks(user_id)
        test_events = test_by_user[user_id]

        # Enforce track-level zero leakage: ignore any test interaction for a track already seen in D_train(u)
        unseen_test_events = [e for e in test_events if e.track_id not in train_seen_tracks]
        if not unseen_test_events:
            continue

        relevant_tracks: Set[str] = set()
        for evt in unseen_test_events:
            tr = tracks_by_id[evt.track_id]
            if is_relevant_interaction(evt, tr.duration_seconds):
                relevant_tracks.add(evt.track_id)

        if not relevant_tracks:
            continue

        u_input = (
            user_profiles[user_id]
            if (user_profiles and user_id in user_profiles)
            else UserProfileInput(user_id=user_id)
        )

        hybrid_recs = model.recommend(
            u_input,
            limit=k,
            exclude_track_ids=train_seen_tracks,
            mode="hybrid",
        )
        content_recs = model.recommend(
            u_input,
            limit=k,
            exclude_track_ids=train_seen_tracks,
            mode="content_only",
        )
        collab_recs = model.recommend(
            u_input,
            limit=k,
            exclude_track_ids=train_seen_tracks,
            mode="collab_only",
        )

        top_hybrid_ids = [r.track.id for r in hybrid_recs]
        top_content_ids = [r.track.id for r in content_recs]
        top_collab_ids = [r.track.id for r in collab_recs]

        hits_hybrid = len(set(top_hybrid_ids) & relevant_tracks)
        hits_content = len(set(top_content_ids) & relevant_tracks)
        hits_collab = len(set(top_collab_ids) & relevant_tracks)

        p_hybrid = hits_hybrid / float(k)
        p_content = hits_content / float(k)
        p_collab = hits_collab / float(k)

        hybrid_scores.append(p_hybrid)
        content_scores.append(p_content)
        collab_scores.append(p_collab)

        evaluated_diagnostics.append(
            EvaluatedUserDiagnosticSchema(
                userId=user_id,
                trainCount=train_counts_by_user.get(user_id, 0),
                testCount=len(unseen_test_events),
                relevantTestCount=len(relevant_tracks),
                hitsAt5=hits_hybrid,
                precisionAt5=round(p_hybrid, 4),
                contentOnlyPrecisionAt5=round(p_content, 4),
                collabOnlyPrecisionAt5=round(p_collab, 4),
                top5TrackIds=top_hybrid_ids,
                relevantTrackIds=sorted(relevant_tracks),
            )
        )

    evaluated_count = len(evaluated_diagnostics)
    if evaluated_count > 0:
        mean_p5 = round(sum(hybrid_scores) / evaluated_count, 4)
        mean_content_p5 = round(sum(content_scores) / evaluated_count, 4)
        mean_collab_p5 = round(sum(collab_scores) / evaluated_count, 4)
        passed = mean_p5 >= target
    else:
        mean_p5 = 0.0
        mean_content_p5 = 0.0
        mean_collab_p5 = 0.0
        passed = False

    return RecommendationEvaluationResponse(
        meanPrecisionAt5=mean_p5,
        target=round(float(target), 4),
        passed=passed,
        contentOnlyPrecisionAt5=mean_content_p5,
        collabOnlyPrecisionAt5=mean_collab_p5,
        totalInteractions=len(valid_interactions),
        trainInteractions=len(train_interactions),
        testInteractions=total_test_count,
        evaluatedUserCount=evaluated_count,
        evaluatedUsers=evaluated_diagnostics,
    )
