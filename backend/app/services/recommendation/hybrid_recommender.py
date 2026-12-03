"""Pure-Python Hybrid Recommendation Engine (Module 13 — REQ-010, REQ-044, REQ-047).

Combines:
1. Content-Based Acoustic Filtering (S_content):
   - Encodes every track as a 5D normalized acoustic vector:
       v_t = [BPM_norm, sin(2*pi*k/12), cos(2*pi*k/12), energy, valence]
     where k in {1..12} is the Camelot wheel key number.
   - Builds each user's Acoustic Taste Profile Vector p_u as the interaction-weighted mean
     of their listening history (liked=2.0, completed=1.5, skipped early=0.2).
   - Scores candidate tracks via cosine similarity mapped into [0.0, 1.0].

2. Collaborative Filtering (S_collab):
   - Builds a user-user affinity matrix W_{u,v} from shared DJ Lounge co-listening
     (`co_listened_with`) and overlapping positive track engagements.
   - Predicts candidate track affinity from peer positive engagement signals weighted by W_{u,v}.

3. Hybrid Blending & Cold-Start Handling:
   - Standard user & track: Score(u, t) = 0.55 * S_content + 0.45 * S_collab (alpha = 0.55).
   - Track Cold-Start (0 training interactions on track): alpha = 1.0 (pure Content-Based).
   - User Cold-Start (0 training interactions for user): acoustic centroid derived from
     `preferences.genreAffinity` (or active Lounge `vibeProfile`) blended with global
     catalog completion/like rate.
   - Dynamic Updates (REQ-047): online DB-backed scoring so every POST /api/v1/interactions
     immediately reflects in the next GET /api/v1/recommendations call without redeploy.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
import uuid

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException
from app.core.logging import get_logger
from app.db.base import utc_now
from app.models.interaction import Interaction
from app.models.lounge import DJLounge
from app.models.track import Track
from app.models.user import User
from app.schemas.lounge import format_iso_utc
from app.schemas.recommendation import (
    InteractionCreateRequest,
    InteractionCreateResponse,
    RecommendationItemSchema,
    RecommendationListResponse,
)
from app.schemas.track import AcousticProfileSchema
from app.services.acoustic_matcher import parse_camelot_key
from app.websocket.connection_manager import connection_manager

logger = get_logger("services.recommendation")

# ==============================================================================
# Constants & Genre/Vibe Acoustic Centroids
# ==============================================================================

HYBRID_ALPHA = 0.55
USER_COLD_START_CONTENT_WEIGHT = 0.70
# Confidence calibration for 0-interaction cold tracks (pure content-based ranking with alpha=1.0,
# calibrated so warm positively-endorsed tracks of equal acoustic similarity are never inverted).
TRACK_COLD_START_PRIOR_SCALE = 0.85
POPULARITY_PRIOR_MEAN = 0.50
POPULARITY_PRIOR_STRENGTH = 1.0

WEIGHT_LIKED = 2.0
WEIGHT_COMPLETED = 1.5
WEIGHT_SKIPPED = 0.2

RELEVANCE_COMPLETION_RATIO = 0.80
BPM_NORM_MIN = 60.0
BPM_NORM_SPAN = 120.0  # Maps 60..180 BPM into [0.0, 1.0]

# Representative (bpm, camelot_key, energy, valence) centroids for genre affinities / lounge vibes
_GENRE_VIBE_CENTROIDS: Dict[str, Tuple[float, str, float, float]] = {
    "high-energy edm": (128.0, "9A", 0.88, 0.75),
    "edm": (128.0, "9A", 0.88, 0.75),
    "festival house": (128.0, "9A", 0.90, 0.76),
    "progressive house": (125.0, "8A", 0.80, 0.68),
    "house": (124.0, "8A", 0.78, 0.68),
    "synthwave": (122.0, "8B", 0.74, 0.66),
    "melodic techno": (125.0, "7A", 0.82, 0.58),
    "techno": (130.0, "10A", 0.89, 0.62),
    "lo-fi chill": (92.0, "3A", 0.36, 0.45),
    "lo-fi": (92.0, "3A", 0.36, 0.45),
    "chill": (95.0, "3B", 0.42, 0.46),
    "chillout": (95.0, "3B", 0.42, 0.46),
    "ambient": (84.0, "2A", 0.28, 0.42),
    "deep house": (120.0, "6A", 0.68, 0.58),
    "drum & bass": (172.0, "10A", 0.92, 0.70),
    "dnb": (172.0, "10A", 0.92, 0.70),
    "nu-disco": (118.0, "11B", 0.76, 0.82),
    "disco": (118.0, "11B", 0.76, 0.82),
    "funk": (114.0, "12B", 0.74, 0.80),
    "hip-hop": (94.0, "4A", 0.60, 0.54),
}


# ==============================================================================
# Pure Domain Data Structures (ORM-Independent for Zero-Leakage Offline Eval)
# ==============================================================================

FeatureVector = Tuple[float, float, float, float, float]


@dataclass(frozen=True)
class TrackRecord:
    """Immutable catalog track representation for pure-Python scoring."""

    id: str
    title: str
    artist: str
    duration_seconds: int
    bpm: float
    camelot_key: str
    energy: float
    valence: float

    @classmethod
    def from_orm(cls, track: Track) -> "TrackRecord":
        return cls(
            id=track.id,
            title=track.title,
            artist=track.artist,
            duration_seconds=int(track.duration_seconds),
            bpm=float(track.bpm),
            camelot_key=str(track.camelot_key).strip().upper(),
            energy=float(track.energy),
            valence=float(track.valence),
        )


@dataclass(frozen=True)
class InteractionRecord:
    """Immutable user-track playback & co-listening interaction record."""

    id: str
    user_id: str
    track_id: str
    lounge_id: Optional[str]
    played_seconds: int
    completed: bool
    liked: bool
    co_listened_with: Tuple[str, ...]
    created_at: datetime

    @classmethod
    def from_orm(cls, inter: Interaction) -> "InteractionRecord":
        created = inter.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        peers = tuple(
            str(uid).strip()
            for uid in (inter.co_listened_with or [])
            if isinstance(uid, str) and uid.strip() and uid.strip() != inter.user_id
        )
        return cls(
            id=inter.id,
            user_id=inter.user_id,
            track_id=inter.track_id,
            lounge_id=inter.lounge_id,
            played_seconds=int(inter.played_seconds or 0),
            completed=bool(inter.completed),
            liked=bool(inter.liked),
            co_listened_with=peers,
            created_at=created,
        )


@dataclass(frozen=True)
class UserProfileInput:
    """User context passed to recommendation scoring (supports cold-start preferences)."""

    user_id: str
    genre_affinity: Tuple[str, ...] = field(default_factory=tuple)
    active_vibe_profile: Optional[str] = None

    @classmethod
    def from_orm(
        cls,
        user: User,
        active_vibe_profile: Optional[str] = None,
    ) -> "UserProfileInput":
        prefs = user.preferences if isinstance(user.preferences, dict) else {}
        raw_genres = prefs.get("genreAffinity") or []
        genres = tuple(
            str(g).strip()
            for g in raw_genres
            if isinstance(g, str) and g.strip()
        )
        return cls(
            user_id=user.id,
            genre_affinity=genres,
            active_vibe_profile=active_vibe_profile,
        )


@dataclass(frozen=True)
class ScoredRecommendation:
    """Ranked hybrid recommendation result with component score diagnostics."""

    track: TrackRecord
    score: float
    content_score: float
    collab_score: float
    cold_start_mode: str
    reason: str


# ==============================================================================
# Pure-Python Vector Math & Acoustic Encoding
# ==============================================================================


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def encode_acoustic_values(
    bpm: float,
    camelot_key: str,
    energy: float,
    valence: float,
) -> FeatureVector:
    """Encode acoustic attributes into the 5D normalized feature vector (MODULE_ROADMAP Sec 2, M13).

    v_t = [BPM_norm, sin(2*pi*k/12), cos(2*pi*k/12), energy, valence]
    """
    bpm_norm = _clamp01((float(bpm) - BPM_NORM_MIN) / BPM_NORM_SPAN)
    key_num, _letter = parse_camelot_key(camelot_key)
    angle = 2.0 * math.pi * (key_num / 12.0)
    return (
        bpm_norm,
        math.sin(angle),
        math.cos(angle),
        _clamp01(float(energy)),
        _clamp01(float(valence)),
    )


def encode_track_vector(track: TrackRecord) -> FeatureVector:
    """Encode a TrackRecord into its 5D normalized acoustic feature vector."""
    return encode_acoustic_values(
        bpm=track.bpm,
        camelot_key=track.camelot_key,
        energy=track.energy,
        valence=track.valence,
    )


def cosine_similarity_unit(vec_a: FeatureVector, vec_b: FeatureVector) -> float:
    """Compute non-negative cosine similarity in [0.0, 1.0] preserving full angular separation."""
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    raw_cos = max(-1.0, min(1.0, dot / (norm_a * norm_b)))
    return _clamp01(raw_cos)


def _weighted_mean_vectors(weighted_vecs: Sequence[Tuple[FeatureVector, float]]) -> Optional[FeatureVector]:
    total_w = sum(w for _, w in weighted_vecs if w > 0.0)
    if total_w <= 1e-12:
        return None
    acc = [0.0, 0.0, 0.0, 0.0, 0.0]
    for vec, w in weighted_vecs:
        if w <= 0.0:
            continue
        for i in range(5):
            acc[i] += vec[i] * w
    return (
        acc[0] / total_w,
        acc[1] / total_w,
        acc[2] / total_w,
        acc[3] / total_w,
        acc[4] / total_w,
    )


def interaction_profile_weight(inter: InteractionRecord, track_duration_seconds: int = 0) -> float:
    """Interaction weight for building user acoustic taste profiles (liked=2.0, >=80% completed=1.5, skipped=0.2)."""
    if inter.liked:
        return WEIGHT_LIKED
    if inter.completed:
        ratio = (
            inter.played_seconds / float(track_duration_seconds)
            if track_duration_seconds > 0
            else 1.0
        )
        if ratio >= RELEVANCE_COMPLETION_RATIO:
            return WEIGHT_COMPLETED
    return WEIGHT_SKIPPED


def interaction_positive_signal(inter: InteractionRecord, track_duration_seconds: int) -> float:
    """Positive preference signal in [0.0, 1.0] aligned with the 80% completion relevance threshold."""
    if inter.liked:
        return 1.0
    if inter.completed:
        ratio = (
            inter.played_seconds / float(track_duration_seconds)
            if track_duration_seconds > 0
            else 1.0
        )
        return 0.95 if ratio >= RELEVANCE_COMPLETION_RATIO else 0.0
    return 0.0


def _resolve_genre_centroid(label: str) -> Optional[Tuple[FeatureVector, str]]:
    normalized = label.strip().lower()
    if not normalized:
        return None
    if normalized in _GENRE_VIBE_CENTROIDS:
        bpm, key, energy, valence = _GENRE_VIBE_CENTROIDS[normalized]
        _, letter = parse_camelot_key(key)
        return encode_acoustic_values(bpm, key, energy, valence), letter
    for keyword, params in _GENRE_VIBE_CENTROIDS.items():
        if keyword in normalized or normalized in keyword:
            bpm, key, energy, valence = params
            _, letter = parse_camelot_key(key)
            return encode_acoustic_values(bpm, key, energy, valence), letter
    return None


def _profile_summary_hint(profile_vec: FeatureVector, camelot_mode: str = "A") -> str:
    """Produce a concise human-readable BPM & Camelot key approximation from a 5D profile vector."""
    est_bpm = int(round(BPM_NORM_MIN + profile_vec[0] * BPM_NORM_SPAN))
    angle = math.atan2(profile_vec[1], profile_vec[2])
    if angle < 0:
        angle += 2.0 * math.pi
    est_key_num = int(round((angle / (2.0 * math.pi)) * 12.0)) % 12
    if est_key_num == 0:
        est_key_num = 12
    mode_letter = "B" if str(camelot_mode).upper() == "B" else "A"
    return f"{est_key_num}{mode_letter} / ~{est_bpm} BPM"


# ==============================================================================
# Pure-Python Hybrid Recommender Model
# ==============================================================================


class HybridRecommenderModel:
    """In-memory hybrid recommendation engine fit strictly on a provided training interaction set."""

    def __init__(self, alpha: float = HYBRID_ALPHA) -> None:
        self.alpha = float(alpha)
        self._tracks: Dict[str, TrackRecord] = {}
        self._track_vectors: Dict[str, FeatureVector] = {}
        self._catalog_centroid: FeatureVector = (0.5, 0.0, 1.0, 0.65, 0.60)

        # Training-set derived state
        self._user_profile_vecs: Dict[str, FeatureVector] = {}
        self._user_camelot_mode: Dict[str, str] = {}
        self._user_interaction_counts: Dict[str, int] = defaultdict(int)
        self._user_seen_tracks: Dict[str, Set[str]] = defaultdict(set)
        self._user_track_signal: Dict[str, Dict[str, float]] = defaultdict(dict)
        self._track_users: Dict[str, Set[str]] = defaultdict(set)
        self._track_interaction_counts: Dict[str, int] = defaultdict(int)
        self._track_global_popularity: Dict[str, float] = {}
        self._directed_co_listen_counts: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._user_affinity: Dict[str, Dict[str, float]] = defaultdict(dict)

    def fit(
        self,
        tracks: Sequence[TrackRecord],
        interactions: Sequence[InteractionRecord],
    ) -> "HybridRecommenderModel":
        """Fit acoustic profiles, collaborative user affinity, and popularity exclusively on `interactions`."""
        self._tracks = {t.id: t for t in tracks}
        self._track_vectors = {t.id: encode_track_vector(t) for t in tracks}
        track_camelot_modes = {t.id: parse_camelot_key(t.camelot_key)[1] for t in tracks}

        if self._track_vectors:
            centroid = _weighted_mean_vectors([(vec, 1.0) for vec in self._track_vectors.values()])
            if centroid is not None:
                self._catalog_centroid = centroid

        self._user_profile_vecs = {}
        self._user_camelot_mode = {}
        self._user_interaction_counts = defaultdict(int)
        self._user_seen_tracks = defaultdict(set)
        self._user_track_signal = defaultdict(dict)
        self._track_users = defaultdict(set)
        self._track_interaction_counts = defaultdict(int)
        self._track_global_popularity = {}
        self._directed_co_listen_counts = defaultdict(lambda: defaultdict(int))
        self._user_affinity = defaultdict(dict)

        user_weighted_vecs: Dict[str, List[Tuple[FeatureVector, float]]] = defaultdict(list)
        user_mode_weights: Dict[str, Dict[str, float]] = defaultdict(lambda: {"A": 0.0, "B": 0.0})
        user_has_positive: Dict[str, bool] = defaultdict(bool)
        track_pos_sum: Dict[str, float] = defaultdict(float)

        # Sort chronologically so latest/strongest interactions accumulate deterministically
        ordered = sorted(interactions, key=lambda r: (r.created_at, r.id))
        for inter in ordered:
            track = self._tracks.get(inter.track_id)
            if track is None:
                continue

            u = inter.user_id
            t = inter.track_id
            self._user_interaction_counts[u] += 1
            self._user_seen_tracks[u].add(t)
            self._track_interaction_counts[t] += 1
            self._track_users[t].add(u)

            w = interaction_profile_weight(inter, track.duration_seconds)
            user_weighted_vecs[u].append((self._track_vectors[t], w))
            user_mode_weights[u][track_camelot_modes[t]] += w

            sig = interaction_positive_signal(inter, track.duration_seconds)
            if sig > 0.0:
                user_has_positive[u] = True
            prev_sig = self._user_track_signal[u].get(t)
            # Keep strongest positive signal if user engaged multiple times, preserving 0.0 for pure skips
            self._user_track_signal[u][t] = sig if prev_sig is None else max(prev_sig, sig)
            track_pos_sum[t] += sig

            # Directed co-listening: only user u's own records can establish u's co-listening trust toward peers
            # (prevents another user from poisoning u's collaborative affinity matrix).
            for peer_id in inter.co_listened_with:
                if peer_id and peer_id != u:
                    self._directed_co_listen_counts[u][peer_id] += 1

        # 1. Finalize per-user acoustic taste profile vectors p_u (skip-only users stay in cold-start fallback)
        for u, vec_weights in user_weighted_vecs.items():
            if not user_has_positive.get(u, False):
                continue
            mean_vec = _weighted_mean_vectors(vec_weights)
            if mean_vec is not None:
                self._user_profile_vecs[u] = mean_vec
                mode_w = user_mode_weights[u]
                self._user_camelot_mode[u] = "B" if mode_w["B"] > mode_w["A"] else "A"

        # 2. Finalize neutral-prior Bayesian global positive rate per track
        prior_num = POPULARITY_PRIOR_MEAN * POPULARITY_PRIOR_STRENGTH
        for t_id in self._tracks:
            cnt = self._track_interaction_counts.get(t_id, 0)
            if cnt > 0:
                self._track_global_popularity[t_id] = _clamp01(
                    (track_pos_sum.get(t_id, 0.0) + prior_num) / (cnt + POPULARITY_PRIOR_STRENGTH)
                )
            else:
                self._track_global_popularity[t_id] = 0.0

        # 3. Build directed user-user affinity matrix W_{u->v} from u's co-listening + positive track overlap
        all_users: List[str] = sorted(
            set(self._user_track_signal.keys()) | set(self._directed_co_listen_counts.keys())
        )
        user_pos_norms: Dict[str, float] = {}
        for u in all_users:
            sq_sum = sum(val * val for val in self._user_track_signal.get(u, {}).values() if val > 0.0)
            user_pos_norms[u] = math.sqrt(sq_sum)

        # Precompute symmetric positive-track overlap w_overlap(u, v)
        overlap_cache: Dict[Tuple[str, str], float] = {}
        for i, u in enumerate(all_users):
            u_sigs = self._user_track_signal.get(u, {})
            u_norm = user_pos_norms[u]
            if u_norm <= 1e-12:
                continue
            for v in all_users[i + 1 :]:
                v_norm = user_pos_norms[v]
                if v_norm <= 1e-12:
                    continue
                v_sigs = self._user_track_signal.get(v, {})
                if len(u_sigs) <= len(v_sigs):
                    dot = sum(val * v_sigs.get(tid, 0.0) for tid, val in u_sigs.items() if val > 0.0)
                else:
                    dot = sum(val * u_sigs.get(tid, 0.0) for tid, val in v_sigs.items() if val > 0.0)
                if dot > 0.0:
                    w_ov = _clamp01(dot / (u_norm * v_norm))
                    overlap_cache[(u, v)] = w_ov
                    overlap_cache[(v, u)] = w_ov

        for u in all_users:
            u_co = self._directed_co_listen_counts.get(u, {})
            candidate_peers: Set[str] = set(u_co.keys())
            for v in all_users:
                if v != u and (u, v) in overlap_cache:
                    candidate_peers.add(v)

            for v in sorted(candidate_peers):
                if v == u:
                    continue
                co_cnt = u_co.get(v, 0)
                w_co = (co_cnt / (co_cnt + 2.0)) if co_cnt > 0 else 0.0
                w_overlap = overlap_cache.get((u, v), 0.0)

                if w_co > 0.0 and w_overlap > 0.0:
                    affinity = 0.50 * w_co + 0.50 * w_overlap
                else:
                    affinity = max(w_co, w_overlap)

                if affinity > 1e-9:
                    self._user_affinity[u][v] = affinity

        return self

    def get_user_seen_tracks(self, user_id: str) -> Set[str]:
        return set(self._user_seen_tracks.get(user_id, set()))

    def _build_user_cold_start_vector(
        self,
        user_input: UserProfileInput,
    ) -> Tuple[FeatureVector, str, str]:
        """Compute acoustic centroid for a 0-positive-interaction user from genreAffinity (or active vibeProfile)."""
        # Prefer declared genreAffinity; fall back to active lounge vibeProfile when no genreAffinity matches
        for source_labels in (
            list(user_input.genre_affinity),
            [user_input.active_vibe_profile] if user_input.active_vibe_profile else [],
        ):
            matched_vecs: List[Tuple[FeatureVector, float]] = []
            matched_labels: List[str] = []
            mode_counts = {"A": 0, "B": 0}
            for lbl in source_labels:
                resolved = _resolve_genre_centroid(lbl)
                if resolved is not None:
                    vec, letter = resolved
                    matched_vecs.append((vec, 1.0))
                    matched_labels.append(lbl)
                    mode_counts[letter] += 1

            if matched_vecs:
                centroid = _weighted_mean_vectors(matched_vecs)
                if centroid is not None:
                    dom_mode = "B" if mode_counts["B"] > mode_counts["A"] else "A"
                    return centroid, matched_labels[0], dom_mode

        return self._catalog_centroid, "catalog vibe", "A"

    def _predict_collab_score(self, user_id: str, track_id: str) -> Tuple[Optional[float], bool]:
        """Predict collaborative score S_collab(u, t) in [0.0, 1.0] and whether peers contributed."""
        if self._track_interaction_counts.get(track_id, 0) == 0:
            return None, False

        peers_with_track = self._track_users.get(track_id, set())
        affinities = self._user_affinity.get(user_id, {})

        weighted_sum = 0.0
        weight_total = 0.0
        for peer_id in peers_with_track:
            if peer_id == user_id:
                continue
            w = affinities.get(peer_id, 0.0)
            if w > 0.0:
                peer_sig = self._user_track_signal[peer_id].get(track_id, 0.0)
                weighted_sum += w * peer_sig
                weight_total += w

        if weight_total > 1e-12:
            return _clamp01(weighted_sum / weight_total), True

        # Fallback when track has training interactions but no directly linked peers yet
        return self._track_global_popularity.get(track_id, 0.0), False

    def recommend(
        self,
        user_input: UserProfileInput,
        *,
        limit: int = 5,
        exclude_track_ids: Optional[Iterable[str]] = None,
        mode: str = "hybrid",
    ) -> List[ScoredRecommendation]:
        """Rank candidate tracks for `user_input` under mode in {'hybrid', 'content_only', 'collab_only'}."""
        excluded: Set[str] = set(exclude_track_ids or ())
        user_id = user_input.user_id

        is_user_cold = user_id not in self._user_profile_vecs
        if is_user_cold:
            profile_vec, cold_label, camelot_mode = self._build_user_cold_start_vector(user_input)
        else:
            profile_vec = self._user_profile_vecs[user_id]
            camelot_mode = self._user_camelot_mode.get(user_id, "A")
            cold_label = ""
        profile_hint = _profile_summary_hint(profile_vec, camelot_mode)

        scored: List[ScoredRecommendation] = []
        for track_id, track in self._tracks.items():
            if track_id in excluded:
                continue

            track_vec = self._track_vectors[track_id]
            content_score = cosine_similarity_unit(profile_vec, track_vec)
            track_has_interactions = self._track_interaction_counts.get(track_id, 0) > 0

            if is_user_cold:
                pop_score = self._track_global_popularity.get(track_id, 0.0)
                if not track_has_interactions:
                    cold_start_mode = "user_and_track_cold_start"
                    collab_score = 0.0
                    hybrid_score = TRACK_COLD_START_PRIOR_SCALE * content_score
                    reason = (
                        f"New catalog track aligned with your {cold_label} preferences "
                        f"({track.camelot_key} / {int(round(track.bpm))} BPM)"
                    )
                else:
                    cold_start_mode = "user_cold_start"
                    collab_score = pop_score
                    hybrid_score = (
                        USER_COLD_START_CONTENT_WEIGHT * content_score
                        + (1.0 - USER_COLD_START_CONTENT_WEIGHT) * pop_score
                    )
                    reason = (
                        f"Matched to your {cold_label} preferences & community favorites "
                        f"({track.camelot_key} / {int(round(track.bpm))} BPM)"
                    )
            elif not track_has_interactions:
                # Track Cold-Start: pure content-based (alpha = 1.0, collab = 0.0) with cold-start
                # confidence prior so warm positively-endorsed tracks of equal acoustic fit are preserved.
                cold_start_mode = "track_cold_start"
                collab_score = 0.0
                hybrid_score = TRACK_COLD_START_PRIOR_SCALE * content_score
                reason = (
                    f"New track matching your {profile_hint} acoustic profile "
                    f"({track.camelot_key} / {int(round(track.bpm))} BPM)"
                )
            else:
                cold_start_mode = "none"
                pred_collab, had_peers = self._predict_collab_score(user_id, track_id)
                collab_score = pred_collab if pred_collab is not None else 0.0
                hybrid_score = self.alpha * content_score + (1.0 - self.alpha) * collab_score
                if had_peers:
                    reason = f"Matches your {profile_hint} taste & co-listeners"
                else:
                    reason = f"Matches your {profile_hint} taste & listener trends"

            if mode == "content_only":
                final_score = content_score
            elif mode == "collab_only":
                final_score = collab_score
            else:
                final_score = hybrid_score

            scored.append(
                ScoredRecommendation(
                    track=track,
                    score=round(_clamp01(final_score), 4),
                    content_score=round(_clamp01(content_score), 4),
                    collab_score=round(_clamp01(collab_score), 4),
                    cold_start_mode=cold_start_mode,
                    reason=reason,
                )
            )

        # Deterministic ranking: highest score -> highest contentScore -> lexicographical track_id
        scored.sort(key=lambda item: (-item.score, -item.content_score, item.track.id))
        return scored[: max(0, int(limit))]


# ==============================================================================
# Async Database-Backed Service Functions (REST API Layer)
# ==============================================================================


async def record_interaction(
    db: AsyncSession,
    current_user: User,
    payload: InteractionCreateRequest,
) -> InteractionCreateResponse:
    """Validate and persist a listening/co-listening interaction for `current_user` (REQ-044, REQ-047)."""
    track = (
        await db.execute(select(Track).where(Track.id == payload.trackId))
    ).scalar_one_or_none()
    if track is None:
        raise AppException(
            message=f"Track '{payload.trackId}' was not found in catalog.",
            status_code=status.HTTP_404_NOT_FOUND,
            code="TRACK_NOT_FOUND",
        )

    lounge_id = payload.loungeId
    if lounge_id is not None:
        lounge = (
            await db.execute(select(DJLounge).where(DJLounge.id == lounge_id))
        ).scalar_one_or_none()
        if lounge is None:
            raise AppException(
                message=f"DJ Lounge '{lounge_id}' was not found.",
                status_code=status.HTTP_404_NOT_FOUND,
                code="LOUNGE_NOT_FOUND",
            )

    # Validate coListenedWith: co-listening requires a loungeId and real user accounts
    requested_peers: List[str] = [uid for uid in payload.coListenedWith if uid != current_user.id]
    if requested_peers and lounge_id is None:
        raise AppException(
            message="coListenedWith requires a valid loungeId.",
            status_code=status.HTTP_400_BAD_REQUEST,
            code="CO_LISTENING_REQUIRES_LOUNGE",
        )

    if requested_peers:
        existing_peer_ids = set(
            (await db.execute(select(User.id).where(User.id.in_(requested_peers)))).scalars().all()
        )
        missing_peers = sorted(set(requested_peers) - existing_peer_ids)
        if missing_peers:
            raise AppException(
                message=f"Unknown coListenedWith user IDs: {', '.join(missing_peers)}.",
                status_code=status.HTTP_400_BAD_REQUEST,
                code="INVALID_CO_LISTENERS",
            )

    co_peers: List[str] = list(requested_peers)
    if lounge_id is not None:
        live_peers: Set[str] = connection_manager.get_active_user_ids(lounge_id) - {current_user.id}
        if not co_peers:
            # Opportunistically enrich from live connected/grace-window peers in the same lounge
            co_peers = sorted(live_peers)
        elif live_peers:
            # When the lounge has live presence, reject spoofed peers not actually present in the room
            not_in_room = sorted(set(co_peers) - live_peers)
            if not_in_room:
                raise AppException(
                    message=f"coListenedWith users not present in lounge '{lounge_id}': {', '.join(not_in_room)}.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="CO_LISTENER_NOT_IN_LOUNGE",
                )

    now_dt = utc_now()
    interaction = Interaction(
        id=f"int_{uuid.uuid4().hex[:10]}",
        user_id=current_user.id,
        track_id=track.id,
        lounge_id=lounge_id,
        played_seconds=int(payload.playedSeconds),
        completed=bool(payload.completed),
        liked=bool(payload.liked),
        co_listened_with=co_peers,
        created_at=now_dt,
    )

    try:
        db.add(interaction)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.error(
            f"Failed to persist interaction for user '{current_user.id}' track '{track.id}': {exc}",
            exc_info=exc,
        )
        raise AppException(
            message="Failed to record listening interaction.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="PERSISTENCE_FAILED",
        ) from exc

    return InteractionCreateResponse(
        interactionId=interaction.id,
        recordedAt=format_iso_utc(now_dt) or "",
        trackId=interaction.track_id,
        loungeId=interaction.lounge_id,
        playedSeconds=interaction.played_seconds,
        completed=interaction.completed,
        liked=interaction.liked,
        coListenedWith=list(co_peers),
    )


async def get_recommendations_for_user(
    db: AsyncSession,
    current_user: User,
    *,
    limit: int = 5,
) -> RecommendationListResponse:
    """Compute live online hybrid recommendations directly from current DB tracks and interactions (REQ-044, REQ-047)."""
    tracks_orm = (await db.execute(select(Track))).scalars().all()
    interactions_orm = (
        await db.execute(select(Interaction).order_by(Interaction.created_at.asc(), Interaction.id.asc()))
    ).scalars().all()

    track_records = [TrackRecord.from_orm(t) for t in tracks_orm]
    interaction_records = [InteractionRecord.from_orm(i) for i in interactions_orm]

    # Look up active live lounge vibeProfile for any connected participant (listener, co_dj, host, admin),
    # falling back to most recent active (live/scheduled) hosted lounge — never an ended lounge.
    active_vibe: Optional[str] = None
    live_lounges = (
        await db.execute(
            select(DJLounge.id, DJLounge.vibe_profile)
            .where(DJLounge.status == "live")
            .order_by(DJLounge.created_at.desc())
        )
    ).all()
    for lg_id, lg_vibe in live_lounges:
        if current_user.id in connection_manager.get_active_user_ids(lg_id):
            active_vibe = str(lg_vibe)
            break

    if active_vibe is None:
        recent_hosted = (
            await db.execute(
                select(DJLounge.vibe_profile)
                .where(
                    DJLounge.host_user_id == current_user.id,
                    DJLounge.status.in_(("live", "scheduled")),
                )
                .order_by(DJLounge.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if recent_hosted:
            active_vibe = str(recent_hosted)

    model = HybridRecommenderModel(alpha=HYBRID_ALPHA).fit(track_records, interaction_records)
    user_input = UserProfileInput.from_orm(current_user, active_vibe_profile=active_vibe)

    # Prioritize unseen tracks first; if fewer than `limit` unseen tracks exist in a small catalog,
    # backfill cleanly with remaining catalog tracks so the rail stays populated.
    seen_tracks = model.get_user_seen_tracks(current_user.id)
    unseen_recs = model.recommend(
        user_input,
        limit=limit,
        exclude_track_ids=seen_tracks,
        mode="hybrid",
    )
    if len(unseen_recs) < limit:
        already_picked = {r.track.id for r in unseen_recs}
        backfill = model.recommend(
            user_input,
            limit=limit - len(unseen_recs),
            exclude_track_ids=already_picked,
            mode="hybrid",
        )
        ranked = unseen_recs + backfill
    else:
        ranked = unseen_recs

    items = [
        RecommendationItemSchema(
            trackId=rec.track.id,
            title=rec.track.title,
            artist=rec.track.artist,
            acoustic=AcousticProfileSchema(
                bpm=rec.track.bpm,
                camelotKey=rec.track.camelot_key,
                energy=rec.track.energy,
                valence=rec.track.valence,
            ),
            score=rec.score,
            contentScore=rec.content_score,
            collabScore=rec.collab_score,
            coldStartMode=rec.cold_start_mode,
            reason=rec.reason,
        )
        for rec in ranked
    ]
    return RecommendationListResponse(recommendations=items)


async def evaluate_recommendations_from_db(
    db: AsyncSession,
    *,
    k: int = 5,
    train_ratio: float = 0.70,
    target: float = 0.60,
):
    """Run strict chronological 70/30 offline Precision@5 evaluation on real persisted DB interactions."""
    from app.services.recommendation.evaluator import evaluate_hybrid_recommender

    tracks_orm = (await db.execute(select(Track))).scalars().all()
    interactions_orm = (
        await db.execute(select(Interaction).order_by(Interaction.created_at.asc(), Interaction.id.asc()))
    ).scalars().all()
    users_orm = (await db.execute(select(User))).scalars().all()

    track_records = [TrackRecord.from_orm(t) for t in tracks_orm]
    interaction_records = [InteractionRecord.from_orm(i) for i in interactions_orm]
    user_profiles = {u.id: UserProfileInput.from_orm(u) for u in users_orm}

    return evaluate_hybrid_recommender(
        tracks=track_records,
        interactions=interaction_records,
        user_profiles=user_profiles,
        k=k,
        train_ratio=train_ratio,
        target=target,
    )
