"""Deterministic Acoustic Compatibility & Segue Matching Service (Module 9 — PRD Sec 6.2, 7.3.3, REQ-009, REQ-031..033, REQ-036, REQ-039).

This service implements:
1. BPM Compatibility Rule (REQ-031):
   - Standard tempo (1x) within ±8% tolerance window (or lounge configured bpmTolerancePct).
   - Clean half-time (0.5x) or double-time (2.0x) multiples within the same ±8% tolerance.
2. Harmonic Key Compatibility (Camelot Wheel) (REQ-032):
   - Identical key (e.g. 8A -> 8A).
   - Adjacent number on same letter with circular wrap 1 ↔ 12 (e.g. 8A -> 7A / 9A; 1A -> 12A / 2A).
   - Relative major/minor (same number, opposite letter: 8A -> 8B).
   - 100% hard constraint enforcement (REQ-009).
3. Weighted Multi-Candidate Ranking Formula (REQ-033):
   Score = 0.50 * HarmonicCloseness + 0.30 * EnergyCurveFit + 0.20 * RecencyScore
4. Grounded Transition Script & Citation Generator (REQ-036, REQ-040).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Dict, List, Optional, Tuple

from app.models.track import VALID_CAMELOT_KEYS

CAMELOT_REGEX = re.compile(r"^([1-9]|1[0-2])([AB])$")


def parse_camelot_key(key_str: str) -> Tuple[int, str]:
    """Parse and validate a 24-key Camelot wheel string into (number, letter).

    Raises ValueError if key_str is not a valid Camelot code.
    """
    if not isinstance(key_str, str):
        raise ValueError(f"Camelot key must be a string, got {type(key_str).__name__}")
    normalized = key_str.strip().upper()
    match = CAMELOT_REGEX.match(normalized)
    if not match:
        raise ValueError(
            f"Invalid Camelot key '{key_str}'. Must be one of {list(VALID_CAMELOT_KEYS)}"
        )
    return int(match.group(1)), match.group(2)


def check_camelot_compatibility(key_a: str, key_b: str) -> Tuple[bool, str]:
    """Check harmonic key compatibility on the 24-key Camelot wheel (REQ-032).

    Rules:
    - Identical key: e.g. 8A -> 8A (relation: 'identical')
    - Adjacent number on same letter (with circular wrap 1 ↔ 12): e.g. 8A -> 7A or 9A; 1A -> 12A or 2A (relation: 'adjacent')
    - Same number with opposite letter (relative major/minor): e.g. 8A -> 8B (relation: 'relative')
    - Any other relation is a harmonic clash ('clash') and strictly incompatible.

    Returns:
        (is_compatible, relation)
    """
    num_a, letter_a = parse_camelot_key(key_a)
    num_b, letter_b = parse_camelot_key(key_b)

    # 1. Identical key
    if num_a == num_b and letter_a == letter_b:
        return True, "identical"

    # 2. Same number, opposite letter (relative major/minor)
    if num_a == num_b and letter_a != letter_b:
        return True, "relative"

    # 3. Adjacent number on same letter (with circular clock wrap 1 ↔ 12)
    if letter_a == letter_b:
        prev_num = 12 if num_a == 1 else num_a - 1
        next_num = 1 if num_a == 12 else num_a + 1
        if num_b in (prev_num, next_num):
            return True, "adjacent"

    return False, "clash"


def check_bpm_compatibility(
    bpm_current: float,
    bpm_candidate: float,
    tolerance_pct: float = 8.0,
) -> Tuple[bool, float, str]:
    """Check BPM compatibility according to REQ-031.

    A candidate track is compatible if its BPM falls within ±tolerance_pct of:
    - Standard tempo (1.0x): current BPM
    - Half-time (0.5x): 0.5 * current BPM
    - Double-time (2.0x): 2.0 * current BPM

    Returns:
        (is_compatible, best_delta_pct, tempo_mode)
    """
    if bpm_current <= 0 or bpm_candidate <= 0:
        return False, float("inf"), "invalid"

    # 1. Standard tempo (1x)
    std_delta_pct = abs(bpm_candidate - bpm_current) / bpm_current * 100.0

    # 2. Half-time (0.5x)
    ht_target = 0.5 * bpm_current
    ht_delta_pct = abs(bpm_candidate - ht_target) / ht_target * 100.0

    # 3. Double-time (2x)
    dt_target = 2.0 * bpm_current
    dt_delta_pct = abs(bpm_candidate - dt_target) / dt_target * 100.0

    candidates = [
        (std_delta_pct, "standard"),
        (ht_delta_pct, "half_time"),
        (dt_delta_pct, "double_time"),
    ]
    # Pick lowest delta
    candidates.sort(key=lambda x: x[0])
    best_delta, best_mode = candidates[0]

    # Use small epsilon (1e-6) for floating point boundary equality (e.g. 129.6 vs 120 is exactly 8.0%)
    is_compatible = best_delta <= (tolerance_pct + 1e-6)
    return is_compatible, round(best_delta, 2), best_mode


def calculate_harmonic_closeness(
    camelot_relation: str,
    bpm_delta_pct: float,
    tolerance_pct: float = 8.0,
) -> float:
    """Compute HarmonicCloseness component in [0.0, 1.0] for REQ-033.

    Harmonic proximity score:
    - 'identical': 1.0
    - 'relative': 0.85
    - 'adjacent': 0.80
    - 'clash': 0.0

    BPM factor:
    - 1.0 at 0% delta, decreasing linearly down to 0.0 at tolerance_pct.
    """
    key_weights = {
        "identical": 1.0,
        "relative": 0.85,
        "adjacent": 0.80,
    }
    key_score = key_weights.get(camelot_relation, 0.0)
    if key_score <= 0.0:
        return 0.0
    effective_tolerance = max(0.01, tolerance_pct)
    bpm_factor = max(0.0, min(1.0, 1.0 - (bpm_delta_pct / effective_tolerance)))

    # 70% key closeness + 30% BPM alignment
    return round(0.70 * key_score + 0.30 * bpm_factor, 4)


def calculate_energy_curve_fit(
    candidate_energy: float,
    current_sentiment_score: float = 0.5,
) -> float:
    """Compute EnergyCurveFit component in [0.0, 1.0] for REQ-033.

    Aligns candidate energy with the current room sentiment score.
    Higher room sentiment (e.g. 0.8) rewards higher energy candidate tracks.
    """
    target = max(0.0, min(1.0, float(current_sentiment_score)))
    cand = max(0.0, min(1.0, float(candidate_energy)))
    delta = abs(cand - target)
    return round(max(0.0, min(1.0, 1.0 - delta)), 4)


def calculate_recency_score(
    track_id: str,
    recent_track_ids: Optional[List[str]] = None,
    history_window: int = 5,
) -> float:
    """Compute RecencyScore component in [0.0, 1.0] for REQ-033.

    Deprioritizes tracks played in the last N tracks.
    Tracks not recently played receive 1.0.
    """
    if not recent_track_ids or track_id not in recent_track_ids:
        return 1.0

    try:
        # Distance from the most recent play (0 = played just now, 1 = played 2 songs ago, etc.)
        distance_from_now = recent_track_ids[::-1].index(track_id)
        if distance_from_now >= history_window:
            return 1.0
        # Scale smoothly from 0.2 (just played) up to 1.0 (past history_window)
        return round(0.20 + 0.80 * (distance_from_now / max(1, history_window)), 4)
    except ValueError:
        return 1.0


@dataclass
class SegueMatchEvaluation:
    """Detailed evaluation result for a candidate track against current track."""

    track_id: str
    is_compatible: bool
    bpm_delta_pct: float
    tempo_mode: str
    camelot_relation: str
    harmonic_closeness: float
    energy_fit: float
    recency_score: float
    total_score: float
    metadata: Dict[str, Any] = field(default_factory=dict)


def evaluate_candidate_segue(
    current_track: Any,
    candidate_track: Any,
    current_sentiment_score: float = 0.5,
    bpm_tolerance_pct: float = 8.0,
    recent_track_ids: Optional[List[str]] = None,
) -> SegueMatchEvaluation:
    """Evaluate full compatibility and compute multi-candidate score (REQ-009, REQ-031, REQ-032, REQ-033)."""
    # Extract track properties safely whether dict or ORM object
    def _get(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    current_id = str(_get(current_track, "id") or _get(current_track, "trackId", ""))
    current_bpm = float(_get(current_track, "bpm", 0.0))
    current_key = str(_get(current_track, "camelot_key", ""))
    candidate_id = str(_get(candidate_track, "id") or _get(candidate_track, "trackId", ""))
    cand_bpm = float(_get(candidate_track, "bpm", 0.0))
    cand_key = str(_get(candidate_track, "camelot_key", ""))
    cand_energy = float(_get(candidate_track, "energy", 0.5))

    # 1. Rule 1: BPM compatibility (REQ-031)
    bpm_ok, bpm_delta, tempo_mode = check_bpm_compatibility(
        current_bpm, cand_bpm, tolerance_pct=bpm_tolerance_pct
    )

    # 2. Rule 2: Camelot key compatibility (REQ-032)
    key_ok, camelot_rel = check_camelot_compatibility(current_key, cand_key)

    is_self_segue = bool(current_id and candidate_id and current_id == candidate_id)
    is_compatible = bpm_ok and key_ok and not is_self_segue

    # 3. Multi-candidate scoring (REQ-033)
    if is_compatible:
        harmonic_closeness = calculate_harmonic_closeness(
            camelot_rel, bpm_delta, tolerance_pct=bpm_tolerance_pct
        )
        energy_fit = calculate_energy_curve_fit(
            cand_energy, current_sentiment_score=current_sentiment_score
        )
        recency = calculate_recency_score(
            candidate_id, recent_track_ids=recent_track_ids
        )
        # 50% Harmonic + 30% Energy Fit + 20% Recency
        total_score = round(
            0.50 * harmonic_closeness + 0.30 * energy_fit + 0.20 * recency, 4
        )
    else:
        harmonic_closeness = 0.0
        energy_fit = 0.0
        recency = 0.0
        total_score = 0.0

    return SegueMatchEvaluation(
        track_id=candidate_id,
        is_compatible=is_compatible,
        bpm_delta_pct=bpm_delta,
        tempo_mode=tempo_mode,
        camelot_relation=camelot_rel,
        harmonic_closeness=harmonic_closeness,
        energy_fit=energy_fit,
        recency_score=recency,
        total_score=total_score,
        metadata={
            "bpm": cand_bpm,
            "camelotKey": cand_key,
            "energy": cand_energy,
        },
    )


def select_best_segue(
    current_track: Any,
    candidate_tracks: List[Any],
    current_sentiment_score: float = 0.5,
    bpm_tolerance_pct: float = 8.0,
    recent_track_ids: Optional[List[str]] = None,
) -> Tuple[Optional[SegueMatchEvaluation], List[SegueMatchEvaluation]]:
    """Filter all candidates by hard constraints (REQ-031, REQ-032), rank valid ones (REQ-033), and pick the best.

    Returns:
        (best_match, all_evaluations)
    """
    evaluations: List[SegueMatchEvaluation] = []
    for cand in candidate_tracks:
        ev = evaluate_candidate_segue(
            current_track=current_track,
            candidate_track=cand,
            current_sentiment_score=current_sentiment_score,
            bpm_tolerance_pct=bpm_tolerance_pct,
            recent_track_ids=recent_track_ids,
        )
        evaluations.append(ev)

    # Filter to compatible only
    compatible = [e for e in evaluations if e.is_compatible]
    if not compatible:
        return None, evaluations

    # Sort descending by total_score, breaking ties deterministically by lowest bpm_delta_pct, then track_id
    compatible.sort(
        key=lambda e: (-e.total_score, e.bpm_delta_pct, e.track_id)
    )
    return compatible[0], evaluations


def generate_transition_script(
    current_track: Any,
    selected_track: Any,
    match_reason: Dict[str, Any],
    sentiment_score: float = 0.5,
) -> Tuple[str, List[str]]:
    """Generate grounded transition script and cite source timeline events (REQ-036, REQ-040).

    Verifies ground truth against track timeline events and acoustic properties without hallucination.
    """
    def _get(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    current_title = _get(current_track, "title", "Current Track")
    selected_title = _get(selected_track, "title", "Next Track")
    selected_artist = _get(selected_track, "artist", "Unknown Artist")
    selected_key = _get(selected_track, "camelot_key", "")
    bpm_delta = match_reason.get("bpmDeltaPct", 0.0)
    camelot_rel = match_reason.get("camelotRelation", "compatible")
    tempo_mode = match_reason.get("tempoMode", "standard")

    # Extract timeline events for RAG citation (prioritizing sample_credit > trivia > other)
    def _pick_best_event(track_obj: Any) -> Optional[Tuple[str, str, str]]:
        events = _get(track_obj, "timeline_events", []) or []
        if not events and isinstance(track_obj, dict):
            events = track_obj.get("timeline", []) or []
        valid_events: List[Tuple[int, int, str, str, str]] = []
        priority_map = {"sample_credit": 0, "trivia": 1}
        for idx, evt in enumerate(events):
            evt_id = _get(evt, "id", "")
            evt_type = str(_get(evt, "event_type", "") or _get(evt, "type", "")).strip().lower()
            evt_text = str(_get(evt, "text_body", "") or _get(evt, "text", "")).strip()
            if evt_id and evt_text:
                valid_events.append((priority_map.get(evt_type, 2), idx, str(evt_id), evt_type, evt_text))
        if not valid_events:
            return None
        valid_events.sort(key=lambda item: (item[0], item[1]))
        _, _, best_id, best_type, best_text = valid_events[0]
        return best_id, best_type, best_text

    source_events: List[str] = []
    metadata_snippet = ""

    selected_best = _pick_best_event(selected_track)
    if selected_best is not None:
        evt_id, evt_type, evt_text = selected_best
        source_events.append(evt_id)
        if evt_type == "sample_credit":
            metadata_snippet = f"featuring {evt_text}"
        else:
            metadata_snippet = f"notably {evt_text}"
    else:
        curr_best = _pick_best_event(current_track)
        if curr_best is not None:
            evt_id, evt_type, evt_text = curr_best
            source_events.append(evt_id)
            if evt_type == "sample_credit":
                metadata_snippet = f"following {current_title}'s sample of {evt_text}"
            else:
                metadata_snippet = f"following {current_title} ({evt_text})"


    # Build grounded transition script
    tempo_phrase = (
        "sliding into half-time"
        if tempo_mode == "half_time"
        else "kicking into double-time"
        if tempo_mode == "double_time"
        else f"at a near-identical tempo ({bpm_delta}% delta)"
        if bpm_delta < 2.0
        else f"holding steady within {bpm_delta}% tempo"
    )

    relation_phrase = (
        f"locking in {selected_key}"
        if camelot_rel == "identical"
        else f"stepping harmonic wheel into {selected_key}"
        if camelot_rel == "adjacent"
        else f"switching mood into relative key {selected_key}"
    )

    energy_phrase = (
        "Keeping the energy up"
        if sentiment_score >= 0.6
        else "Cooling the room down with deep resonance"
        if sentiment_score <= 0.4
        else "Flowing naturally with the crowd"
    )

    if metadata_snippet:
        script = f"{energy_phrase} — {relation_phrase} on '{selected_title}' by {selected_artist} ({metadata_snippet}), {tempo_phrase}."
    else:
        script = f"{energy_phrase} — {relation_phrase} on '{selected_title}' by {selected_artist}, {tempo_phrase}."


    return script, source_events
