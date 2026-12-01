"""RAG-Grounded AI DJ Banter & Conversational Track Lore Q&A Service (Module 10 — REQ-006, REQ-036, REQ-037, REQ-040).

Implements:
- Deterministic, metadata-grounded transition banter respecting lounge `ai_verbosity` ('low' | 'normal' | 'high').
- Conversational RAG Q&A over ingested `track_timeline_events` (`sample_credit`, `trivia`, `glossary`) and verified
  track acoustic metadata without fabricating facts.
- Strict machine-readable `sourceEvents` citations containing ONLY timeline event IDs actually cited in output.
- Async execution wrapper with a 1.8s timeout budget and deterministic fallback (`REQ-006`: < 3s P95).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from app.core.security import sanitize_text_input

LLMCallable = Callable[[str, Dict[str, Any]], Awaitable[Optional[str]]]

DEFAULT_LLM_TIMEOUT_SECONDS = 1.8
MAX_QA_ANSWER_LENGTH = 600

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOPWORDS: Set[str] = {
    "a", "about", "album", "albums", "an", "and", "any", "are", "as", "at",
    "audio", "be", "beat", "beats", "been", "being", "by", "can", "could",
    "cut", "did", "dj", "do", "does", "for", "from", "get", "give", "has",
    "have", "here", "how", "i", "in", "into", "is", "it", "its", "know",
    "like", "me", "more", "music", "now", "number", "of", "on", "one", "or",
    "piece", "playing", "please", "really", "record", "records", "right",
    "say", "single", "singles", "so", "some", "song", "songs", "sound",
    "sounds", "tell", "that", "the", "their", "them", "there", "these",
    "they", "this", "to", "track", "tracks", "tune", "us", "use", "used",
    "uses", "using", "was", "we", "were", "what", "whats", "when", "where",
    "wheres", "which", "who", "whos", "why", "will", "with", "would", "you",
    "your",
}

_SAMPLE_INTENT_KEYWORDS: Set[str] = {
    "sample", "sampled", "samples", "sampling", "chop", "chops",
    "interpolation", "interpolated", "sampledfrom",
}

_TRIVIA_INTENT_KEYWORDS: Set[str] = {
    "trivia", "lore", "backstory", "fact", "facts", "recorded", "produced", "session",
}

_GLOSSARY_INTENT_KEYWORDS: Set[str] = {
    "glossary", "technique", "production", "effect", "compression", "sidechain",
    "synth", "mixing",
}

_ACOUSTIC_BPM_KEYWORDS: Set[str] = {"bpm", "tempo", "speed", "fast", "slow", "pace"}
_ACOUSTIC_KEY_KEYWORDS: Set[str] = {"key", "camelot", "harmonic", "scale", "pitch"}
_ACOUSTIC_ENERGY_KEYWORDS: Set[str] = {"energy", "valence", "mood", "vibe", "intensity"}
_ACOUSTIC_ARTIST_KEYWORDS: Set[str] = {"artist", "creator", "producer", "maker", "sings", "made"}
_ACOUSTIC_DURATION_KEYWORDS: Set[str] = {"duration", "length", "long", "seconds", "minutes"}

# Specific unindexed/out-of-scope topic terms that indicate a factual query which must NOT be
# answered unless the queried topic token itself is directly supported by an ingested timeline event.
_SPECIFIC_FACT_SIGNALS: Set[str] = {
    "grammy", "grammys", "award", "awards", "nominated", "win", "won", "winning",
    "billboard", "chart", "charts", "breakfast", "lunch", "dinner", "food",
    "eat", "ate", "movie", "film", "soundtrack", "tour", "concert", "lyrics",
    "lyric", "school", "college", "university", "born", "birthday", "age",
    "wife", "husband", "net", "worth", "label", "recordlabel", "sales", "sell",
    "sold", "copies", "streams", "views", "platinum", "gold", "cost", "costs",
    "price", "budget", "spend", "spent", "paid", "pay", "money", "own", "owns",
    "owner", "owned", "guitar", "guitarist", "drummer", "bassist", "pianist",
    "remix", "remixed", "feature", "featuring", "released", "release", "year",
}


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize_stem(token: str) -> str:
    """Lightweight suffix normalization for deterministic token overlap."""
    if len(token) > 5 and token.endswith("ing"):
        return token[:-3]
    if len(token) > 4 and token.endswith("ed"):
        return token[:-2]
    if len(token) > 4 and token.endswith("es"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _extract_content_tokens(text: str) -> Set[str]:
    raw_tokens = _TOKEN_RE.findall(text.lower())
    result: Set[str] = set()
    for tok in raw_tokens:
        if tok in _STOPWORDS:
            continue
        result.add(tok)
        result.add(_normalize_stem(tok))
    return result


def _extract_canonical_tokens(text: str) -> Set[str]:
    """Extract one canonical stem per non-stopword token so inflected words never double-count."""
    raw_tokens = _TOKEN_RE.findall(text.lower())
    return {
        _normalize_stem(tok)
        for tok in raw_tokens
        if tok not in _STOPWORDS
    }


def _extract_timeline_events(track_obj: Any) -> List[Tuple[str, str, str, int]]:
    """Extract valid (id, event_type, text_body, ts_seconds) tuples from a track ORM object or dict."""
    events = _get_field(track_obj, "timeline_events", []) or []
    if not events and isinstance(track_obj, dict):
        events = track_obj.get("timeline", []) or []

    parsed: List[Tuple[str, str, str, int]] = []
    for evt in events:
        evt_id = str(_get_field(evt, "id", "") or "").strip()
        evt_type = str(_get_field(evt, "event_type", "") or _get_field(evt, "type", "")).strip().lower()
        evt_text = str(_get_field(evt, "text_body", "") or _get_field(evt, "text", "")).strip()
        evt_ts = int(_get_field(evt, "ts_seconds", 0) or _get_field(evt, "ts", 0) or 0)
        if evt_id and evt_text:
            parsed.append((evt_id, evt_type, evt_text, evt_ts))
    return parsed


def _pick_priority_event(track_obj: Any) -> Optional[Tuple[str, str, str]]:
    """Select the single highest-priority event (sample_credit > trivia > other), preserving order on ties."""
    events = _extract_timeline_events(track_obj)
    if not events:
        return None
    priority_map = {"sample_credit": 0, "trivia": 1}
    ranked = [
        (priority_map.get(evt_type, 2), idx, evt_id, evt_type, evt_text)
        for idx, (evt_id, evt_type, evt_text, _) in enumerate(events)
    ]
    ranked.sort(key=lambda item: (item[0], item[1]))
    _, _, best_id, best_type, best_text = ranked[0]
    return best_id, best_type, best_text


def generate_grounded_banter(
    current_track: Any,
    selected_track: Any,
    match_reason: Dict[str, Any],
    sentiment_score: float = 0.5,
    verbosity: str = "normal",
) -> Tuple[str, List[str]]:
    """Generate grounded AI DJ transition banter citing ONLY used timeline event IDs (REQ-036, REQ-040)."""
    norm_verbosity = (verbosity or "normal").strip().lower()
    if norm_verbosity not in ("low", "normal", "high"):
        norm_verbosity = "normal"

    current_title = str(_get_field(current_track, "title", "Current Track"))
    selected_title = str(_get_field(selected_track, "title", "Next Track"))
    selected_artist = str(_get_field(selected_track, "artist", "Unknown Artist"))
    selected_key = str(_get_field(selected_track, "camelot_key", ""))
    selected_bpm = _get_field(selected_track, "bpm", None)

    bpm_delta = match_reason.get("bpmDeltaPct", 0.0)
    camelot_rel = match_reason.get("camelotRelation", "compatible")
    tempo_mode = match_reason.get("tempoMode", "standard")

    source_events: List[str] = []
    metadata_snippet = ""

    selected_best = _pick_priority_event(selected_track)
    if selected_best is not None:
        evt_id, evt_type, evt_text = selected_best
        source_events.append(evt_id)
        metadata_snippet = (
            f"featuring {evt_text}" if evt_type == "sample_credit" else f"notably {evt_text}"
        )
    else:
        curr_best = _pick_priority_event(current_track)
        if curr_best is not None:
            evt_id, evt_type, evt_text = curr_best
            source_events.append(evt_id)
            metadata_snippet = (
                f"following {current_title}'s sample of {evt_text}"
                if evt_type == "sample_credit"
                else f"following {current_title} ({evt_text})"
            )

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

    if norm_verbosity == "low":
        if metadata_snippet:
            script = f"Next up: '{selected_title}' by {selected_artist} in {selected_key} ({metadata_snippet})."
        else:
            script = f"Next up: '{selected_title}' by {selected_artist} in {selected_key} ({bpm_delta}% tempo delta)."
        return script, source_events

    if norm_verbosity == "high":
        bpm_note = f" at {int(round(float(selected_bpm)))} BPM" if selected_bpm else ""
        if metadata_snippet:
            script = (
                f"{energy_phrase}! Mixing cleanly out of '{current_title}' — {relation_phrase} "
                f"into '{selected_title}' by {selected_artist}{bpm_note} ({metadata_snippet}), {tempo_phrase}!"
            )
        else:
            script = (
                f"{energy_phrase}! Mixing cleanly out of '{current_title}' — {relation_phrase} "
                f"into '{selected_title}' by {selected_artist}{bpm_note}, {tempo_phrase}!"
            )
        return script, source_events

    # Default 'normal' verbosity (consistent with Module 9 contract)
    if metadata_snippet:
        script = f"{energy_phrase} — {relation_phrase} on '{selected_title}' by {selected_artist} ({metadata_snippet}), {tempo_phrase}."
    else:
        script = f"{energy_phrase} — {relation_phrase} on '{selected_title}' by {selected_artist}, {tempo_phrase}."

    return script, source_events


@dataclass
class RagQaResult:
    """Grounded RAG Q&A response payload."""

    answer: str
    track_id: str
    source_events: List[str] = field(default_factory=list)
    grounded: bool = False
    verified_values: List[str] = field(default_factory=list)


class RAGStoryteller:
    """RAG-grounded AI DJ storyteller and listener Q&A engine (REQ-006, REQ-036, REQ-037, REQ-040)."""

    def __init__(
        self,
        llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
        llm_callable: Optional[LLMCallable] = None,
    ) -> None:
        self.llm_timeout_seconds = max(0.05, float(llm_timeout_seconds))
        self._llm_callable = llm_callable

    def generate_transition_banter(
        self,
        current_track: Any,
        selected_track: Any,
        match_reason: Dict[str, Any],
        sentiment_score: float = 0.5,
        verbosity: str = "normal",
    ) -> Tuple[str, List[str]]:
        """Generate deterministic grounded transition banter."""
        return generate_grounded_banter(
            current_track=current_track,
            selected_track=selected_track,
            match_reason=match_reason,
            sentiment_score=sentiment_score,
            verbosity=verbosity,
        )

    def answer_question(
        self,
        question: str,
        track: Any,
        verbosity: str = "normal",
    ) -> RagQaResult:
        """Answer a listener question grounded strictly in track timeline events & acoustic profile.

        Never fabricates facts absent from ingested metadata (REQ-037, REQ-040).
        """
        track_id = str(_get_field(track, "id", "") or _get_field(track, "trackId", ""))
        title = str(_get_field(track, "title", "this track"))
        artist = str(_get_field(track, "artist", "Unknown Artist"))
        bpm = _get_field(track, "bpm", None)
        camelot_key = _get_field(track, "camelot_key", None)
        energy = _get_field(track, "energy", None)
        valence = _get_field(track, "valence", None)
        duration_seconds = _get_field(track, "duration_seconds", None)

        raw_words = set(_TOKEN_RE.findall(question.lower()))
        q_tokens = _extract_content_tokens(question)

        sample_intent = bool(raw_words & _SAMPLE_INTENT_KEYWORDS)
        trivia_intent = bool(raw_words & _TRIVIA_INTENT_KEYWORDS)
        glossary_intent = bool(raw_words & _GLOSSARY_INTENT_KEYWORDS)
        matched_unindexed = raw_words & _SPECIFIC_FACT_SIGNALS
        unindexed_stems = {
            tok for w in matched_unindexed for tok in (w, _normalize_stem(w))
        }

        events = _extract_timeline_events(track)

        # 1. Score each ingested timeline event strictly against question intent and content overlap
        scored_events: List[Tuple[float, int, str, str, str]] = []
        for idx, (evt_id, evt_type, evt_text, _) in enumerate(events):
            evt_tokens = _extract_content_tokens(evt_text)
            overlap = q_tokens & evt_tokens

            # If the question asks about a specific unindexed topic (e.g. Grammy, cost, release year, sales),
            # the event MUST directly mention that queried topic token itself — incidental overlap never qualifies.
            if unindexed_stems and not (evt_tokens & unindexed_stems):
                continue

            score = 0.0
            if overlap:
                score += 3.0 * len(overlap)

            # Intent-based matching only when no contradictory unindexed topic signal exists
            if not unindexed_stems:
                if sample_intent and evt_type == "sample_credit":
                    score += 5.0
                elif glossary_intent and evt_type == "glossary":
                    score += 4.5
                elif trivia_intent and evt_type == "trivia":
                    score += 4.0

            if score > 0.0:
                scored_events.append((score, idx, evt_id, evt_type, evt_text))

        if scored_events:
            scored_events.sort(key=lambda item: (-item[0], item[1]))
            top_score = scored_events[0][0]
            # Cite only events that are clearly relevant (top match plus any tied/strong secondary matches up to 2)
            cited = [
                item for item in scored_events
                if item[0] >= max(3.0, top_score - 1.0)
            ][:2]

            source_ids = [item[2] for item in cited]
            fact_texts = [item[4] for item in cited]
            combined_facts = " ".join(fact_texts)

            norm_v = (verbosity or "normal").strip().lower()
            if norm_v == "low":
                answer = f"'{title}': {combined_facts}"
            elif norm_v == "high":
                answer = f"Great question about '{title}' by {artist}! From our track notes: {combined_facts}"
            else:
                answer = f"For '{title}' by {artist}: {combined_facts}"

            return RagQaResult(
                answer=answer,
                track_id=track_id,
                source_events=source_ids,
                grounded=True,
            )

        # 2. Check verified acoustic & track metadata profile only when not asking an unindexed factual question
        if not unindexed_stems:
            profile_facts: List[str] = []
            verified_values: List[str] = []
            if raw_words & _ACOUSTIC_BPM_KEYWORDS and bpm is not None:
                bpm_val = f"{round(float(bpm), 1):g}"
                profile_facts.append(f"its tempo is {bpm_val} BPM")
                verified_values.append(bpm_val)
            if raw_words & _ACOUSTIC_KEY_KEYWORDS and camelot_key:
                key_val = str(camelot_key).strip()
                profile_facts.append(f"its Camelot key is {key_val}")
                verified_values.append(key_val.lower())
            if raw_words & _ACOUSTIC_ENERGY_KEYWORDS and energy is not None:
                energy_val = f"{round(float(energy), 2)}"
                energy_str = f"energy is {energy_val}"
                verified_values.append(energy_val)
                if valence is not None:
                    valence_val = f"{round(float(valence), 2)}"
                    energy_str += f" and valence is {valence_val}"
                    verified_values.append(valence_val)
                profile_facts.append(energy_str)
            if raw_words & _ACOUSTIC_ARTIST_KEYWORDS:
                profile_facts.append(f"it is by {artist}")
                verified_values.append(artist.lower())
            if raw_words & _ACOUSTIC_DURATION_KEYWORDS and duration_seconds is not None:
                mins, secs = divmod(int(duration_seconds), 60)
                dur_str = f"{mins}:{secs:02d}"
                profile_facts.append(f"its duration is {dur_str} ({int(duration_seconds)}s)")
                verified_values.append(dur_str)

            if profile_facts:
                joined = "; ".join(profile_facts)
                answer = f"For '{title}' by {artist}: {joined}."
                return RagQaResult(
                    answer=answer,
                    track_id=track_id,
                    source_events=[],
                    grounded=True,
                    verified_values=verified_values,
                )

        # 3. Graceful refusal / hedging when no ingested metadata supports an answer (REQ-040)
        return RagQaResult(
            answer=(
                f"I don't have ingested metadata for '{title}' by {artist} that answers that question, "
                "so I won't guess."
            ),
            track_id=track_id,
            source_events=[],
            grounded=False,
        )

    @staticmethod
    def _validate_llm_answer(
        raw_answer: Any,
        deterministic: RagQaResult,
        track: Any,
    ) -> Optional[str]:
        """Sanitize, length-bound, and verify grounding of an LLM-generated answer before returning it."""
        if not isinstance(raw_answer, str):
            return None
        cleaned = sanitize_text_input(raw_answer)
        cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
        if not cleaned or len(cleaned) > MAX_QA_ANSWER_LENGTH:
            return None

        answer_tokens = _extract_canonical_tokens(cleaned)
        if not answer_tokens:
            return None

        if deterministic.source_events:
            events_by_id = {
                evt_id: evt_text
                for evt_id, _, evt_text, _ in _extract_timeline_events(track)
            }
            # Every cited timeline event ID must have grounded canonical tokens represented in the LLM output
            for evt_id in deterministic.source_events:
                evt_text = events_by_id.get(evt_id, "")
                evt_tokens = _extract_canonical_tokens(evt_text)
                if not evt_tokens:
                    return None
                required_overlap = min(2, len(evt_tokens))
                if len(answer_tokens & evt_tokens) < required_overlap:
                    return None
        else:
            # Profile-grounded answer: verify concrete factual values appear and no contradictory numbers/keys are introduced
            lower_cleaned = cleaned.lower()
            if not deterministic.verified_values:
                return None
            for val in deterministic.verified_values:
                val_lower = val.lower()
                if not re.search(rf"(?<![a-z0-9]){re.escape(val_lower)}(?![a-z0-9])", lower_cleaned):
                    return None

            # Reject any numeric value not present in the deterministic grounded answer
            allowed_numbers = set(re.findall(r"\b\d+(?:\.\d+)?\b", deterministic.answer))
            candidate_numbers = set(re.findall(r"\b\d+(?:\.\d+)?\b", cleaned))
            if not candidate_numbers.issubset(allowed_numbers):
                return None

            # Reject any Camelot key code that contradicts the track's verified Camelot key
            verified_key = str(_get_field(track, "camelot_key", "") or "").strip().lower()
            mentioned_keys = {
                k.lower()
                for k in re.findall(r"\b(?:1[0-2]|[1-9])[ab]\b", cleaned, flags=re.IGNORECASE)
            }
            if mentioned_keys and (not verified_key or mentioned_keys != {verified_key}):
                return None

        return cleaned

    async def answer_question_async(
        self,
        question: str,
        track: Any,
        verbosity: str = "normal",
    ) -> RagQaResult:
        """Run optional LLM-assisted phrasing with a strict 1.8s timeout, validating grounding and falling back deterministically."""
        deterministic = self.answer_question(question=question, track=track, verbosity=verbosity)
        if self._llm_callable is None or not deterministic.grounded:
            return deterministic

        context = {
            "question": question,
            "trackId": deterministic.track_id,
            "sourceEvents": list(deterministic.source_events),
            "deterministicAnswer": deterministic.answer,
            "verbosity": verbosity,
        }
        try:
            phrased = await asyncio.wait_for(
                self._llm_callable(question, context),
                timeout=self.llm_timeout_seconds,
            )
            verified = self._validate_llm_answer(phrased, deterministic, track)
            if verified is not None:
                return RagQaResult(
                    answer=verified,
                    track_id=deterministic.track_id,
                    source_events=deterministic.source_events,
                    grounded=deterministic.grounded,
                )
        except (asyncio.TimeoutError, Exception):
            # Strict fallback to deterministic metadata-grounded answer (REQ-006, REQ-040)
            pass
        return deterministic


rag_storyteller = RAGStoryteller()
