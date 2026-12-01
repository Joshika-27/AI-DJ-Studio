"""Live Chat Sentiment Analysis & Rolling-Window Aggregator (Module 11 — REQ-008, REQ-035, REQ-041, REQ-064, REQ-092).

Provides:
1. Deterministic, low-latency DJ lounge chat & emoji sentiment classifier (`positive`, `neutral`, `negative`)
   with calibrated normalized scores in `[0.0, 1.0]`.
2. Thread-safe per-lounge 60-second rolling-window aggregator (`rollingScore`, `windowSeconds`, `sampleSize`)
   that reacts immediately within one aggregation window to shifts in chat tone and feeds into AI DJ
   segue/queue curation.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import re
import threading
import time
from typing import Any, Deque, Dict, List, Literal, Optional, Sequence, Tuple

SentimentBucket = Literal["positive", "neutral", "negative"]

DEFAULT_SENTIMENT_WINDOW_SECONDS = 60
DEFAULT_NEUTRAL_SCORE = 0.5
POSITIVE_BUCKET_THRESHOLD = 0.58
NEGATIVE_BUCKET_THRESHOLD = 0.42
POLARITY_SCALE = 2.0

# Variation selector / zero-width joiner cleanup for emoji matching
_EMOJI_VARIATION_RE = re.compile(r"[\ufe0e\ufe0f]")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9']+")
_REPEATED_CHAR_RE = re.compile(r"(.)\1{2,}")

# ==============================================================================
# DJ Lounge Domain Lexicons (Text, Multi-Word Phrases, Emojis)
# ==============================================================================

POSITIVE_EMOJIS: Dict[str, float] = {
    "🔥": 1.6,
    "💯": 1.5,
    "🙌": 1.4,
    "🎉": 1.4,
    "🥳": 1.5,
    "🚀": 1.4,
    "⚡": 1.2,
    "🤩": 1.6,
    "😍": 1.6,
    "🥰": 1.5,
    "❤️": 1.4,
    "❤": 1.4,
    "💜": 1.3,
    "💚": 1.3,
    "💙": 1.2,
    "🧡": 1.2,
    "💛": 1.2,
    "💖": 1.4,
    "🫶": 1.4,
    "👏": 1.3,
    "💃": 1.4,
    "🕺": 1.4,
    "🤘": 1.4,
    "👑": 1.3,
    "✨": 1.1,
    "🌟": 1.1,
    "💥": 1.2,
    "🤯": 1.4,
    "😎": 1.2,
    "😁": 1.2,
    "😄": 1.2,
    "😃": 1.2,
    "😀": 1.0,
    "👍": 1.2,
    "🎶": 0.9,
    "🎵": 0.8,
    "🎧": 0.8,
    "🔊": 1.0,
}

NEGATIVE_EMOJIS: Dict[str, float] = {
    "😴": -1.6,
    "💤": -1.5,
    "🥱": -1.6,
    "👎": -1.6,
    "🤮": -1.8,
    "🤢": -1.7,
    "💩": -1.7,
    "😡": -1.7,
    "🤬": -1.8,
    "😠": -1.5,
    "😒": -1.3,
    "🙄": -1.3,
    "😞": -1.3,
    "😔": -1.2,
    "😫": -1.4,
    "😩": -1.4,
    "😢": -1.2,
    "😭": -1.0,
    "💔": -1.4,
    "😑": -1.2,
    "😬": -1.0,
    "😤": -1.2,
    "☹": -1.3,
    "🙁": -1.3,
    "😖": -1.3,
    "😣": -1.3,
    "🛑": -1.2,
    "❌": -1.2,
    "😵": -1.2,
    "🫠": -1.1,
}

# Multi-word phrases checked before single-token scoring (longer/more specific first)
PHRASE_WEIGHTS: Tuple[Tuple[str, float], ...] = (
    # Strong positive DJ lounge expressions
    ("can't stop dancing", 2.0),
    ("cant stop dancing", 2.0),
    ("cannot stop dancing", 2.0),
    ("losing my mind", 1.8),
    ("lose my mind", 1.8),
    ("hands in the air", 1.7),
    ("hands up", 1.4),
    ("turn it up", 1.6),
    ("crank it up", 1.6),
    ("keep it going", 1.5),
    ("keep it up", 1.4),
    ("keep this energy", 1.7),
    ("bring it back", 1.3),
    ("run it back", 1.5),
    ("let's go", 1.6),
    ("lets go", 1.6),
    ("going off", 1.7),
    ("on fire", 1.8),
    ("killing it", 1.8),
    ("crushing it", 1.8),
    ("nailing it", 1.6),
    ("no skips", 1.6),
    ("not bad", 1.0),
    ("so good", 1.8),
    ("too good", 1.8),
    ("pure magic", 1.9),
    ("pure gold", 1.8),
    ("pure fire", 2.0),
    ("absolute banger", 2.1),
    ("certified banger", 2.0),
    ("what a drop", 1.9),
    ("insane drop", 2.0),
    ("sick drop", 1.9),
    ("filthy drop", 1.8),
    ("filthy bass", 1.7),
    ("dirty bass", 1.6),
    ("smooth transition", 1.8),
    ("clean transition", 1.8),
    ("clean segue", 1.7),
    ("smooth segue", 1.7),
    ("seamless transition", 1.9),
    ("seamless mix", 1.8),
    ("love this", 1.7),
    ("loving this", 1.7),
    ("this slaps", 1.9),
    ("this bangs", 1.9),
    ("this hits", 1.6),
    ("hits different", 1.6),
    ("chef's kiss", 1.8),
    ("chefs kiss", 1.8),
    ("best set", 1.9),
    ("best track", 1.8),
    ("top tier", 1.7),
    ("next level", 1.7),
    ("unreal energy", 1.9),
    ("great vibe", 1.7),
    ("good vibe", 1.5),
    ("good vibes", 1.6),
    ("immaculate vibes", 1.9),
    ("feel the energy", 1.5),
    # Strong negative / fatigue DJ lounge expressions
    ("falling asleep", -2.0),
    ("put me to sleep", -2.0),
    ("putting me to sleep", -2.0),
    ("wake me up", -1.6),
    ("killing the vibe", -2.0),
    ("killed the vibe", -2.0),
    ("vibe killer", -2.0),
    ("ruined the vibe", -2.0),
    ("dead crowd", -1.8),
    ("room is dead", -1.9),
    ("zero energy", -1.9),
    ("no energy", -1.8),
    ("losing energy", -1.7),
    ("energy dropped", -1.6),
    ("hurts my ears", -2.0),
    ("my ears hurt", -2.0),
    ("too loud", -1.4),
    ("too slow", -1.6),
    ("way too slow", -1.9),
    ("too repetitive", -1.7),
    ("way too repetitive", -2.0),
    ("too boring", -1.9),
    ("so boring", -1.9),
    ("super boring", -1.9),
    ("not feeling", -1.6),
    ("not my vibe", -1.6),
    ("not working", -1.5),
    ("skip this", -1.8),
    ("skip please", -1.8),
    ("please skip", -1.8),
    ("next song please", -1.6),
    ("next track please", -1.6),
    ("change it", -1.5),
    ("change the track", -1.6),
    ("change the song", -1.6),
    ("switch it up", -1.2),
    ("turn it down", -1.4),
    ("this sucks", -2.0),
    ("this drags", -1.7),
    ("this is awful", -2.1),
    ("this is terrible", -2.1),
    ("this is trash", -2.1),
    ("this is boring", -2.0),
    ("hate this", -2.0),
    ("sounds off", -1.5),
    ("off beat", -1.6),
    ("out of key", -1.7),
    ("bad transition", -1.8),
    ("rough transition", -1.6),
    ("clashing hard", -1.8),
    ("hard pass", -1.7),
    ("over it", -1.4),
    ("getting tired", -1.5),
    ("need a break", -1.3),
    ("slow it down", -1.1),
)

POSITIVE_WORDS: Dict[str, float] = {
    "fire": 1.5,
    "banger": 1.7,
    "bangers": 1.7,
    "slaps": 1.6,
    "slap": 1.4,
    "bangs": 1.5,
    "lit": 1.5,
    "hype": 1.5,
    "hyped": 1.5,
    "amazing": 1.6,
    "awesome": 1.5,
    "incredible": 1.7,
    "insane": 1.5,
    "unbelievable": 1.6,
    "sick": 1.3,
    "dope": 1.4,
    "epic": 1.5,
    "legendary": 1.6,
    "brilliant": 1.5,
    "fantastic": 1.6,
    "fabulous": 1.5,
    "wonderful": 1.5,
    "great": 1.3,
    "good": 1.0,
    "nice": 0.9,
    "love": 1.5,
    "loved": 1.4,
    "loving": 1.5,
    "adore": 1.5,
    "obsessed": 1.4,
    "vibing": 1.4,
    "vibin": 1.4,
    "groovy": 1.3,
    "smooth": 1.2,
    "clean": 1.1,
    "crisp": 1.1,
    "fresh": 1.2,
    "heater": 1.5,
    "heat": 1.3,
    "gem": 1.4,
    "classic": 1.2,
    "goosebumps": 1.5,
    "chills": 1.4,
    "euphoric": 1.6,
    "euphoria": 1.6,
    "heaven": 1.5,
    "heavenly": 1.5,
    "perfect": 1.6,
    "perfection": 1.7,
    "flawless": 1.6,
    "masterpiece": 1.8,
    "unreal": 1.5,
    "wild": 1.2,
    "crazy": 1.1,
    "electric": 1.4,
    "energetic": 1.4,
    "pumped": 1.5,
    "stoked": 1.5,
    "dancing": 1.3,
    "party": 1.2,
    "encore": 1.4,
    "reload": 1.3,
    "yes": 0.9,
    "yess": 1.2,
    "woo": 1.3,
    "woohoo": 1.5,
    "boom": 1.2,
    "peak": 1.3,
    "elite": 1.5,
    "goat": 1.5,
    "iconic": 1.5,
    "beautiful": 1.4,
    "gorgeous": 1.4,
    "mint": 1.2,
    "solid": 1.1,
    "tight": 1.1,
    "bouncy": 1.2,
    "funky": 1.2,
    "uplifting": 1.4,
    "bliss": 1.5,
    "magical": 1.5,
    "magic": 1.3,
    "best": 1.5,
    "favorite": 1.4,
    "favourite": 1.4,
    "crushed": 1.3,
    "nailed": 1.4,
    "slayed": 1.5,
    "immaculate": 1.6,
    "phenomenal": 1.7,
    "sublime": 1.6,
    "stellar": 1.5,
    "bravo": 1.5,
    "cheers": 1.1,
    "happy": 1.2,
    "joy": 1.3,
    "wow": 1.2,
    "whoa": 1.0,
    "certified": 0.9,
    "superb": 1.6,
    "genius": 1.5,
}

NEGATIVE_WORDS: Dict[str, float] = {
    "boring": -1.6,
    "bored": -1.5,
    "sleepy": -1.5,
    "asleep": -1.6,
    "snore": -1.6,
    "snoring": -1.6,
    "tired": -1.3,
    "fatigue": -1.5,
    "fatigued": -1.5,
    "exhausted": -1.4,
    "exhausting": -1.4,
    "dull": -1.4,
    "bland": -1.4,
    "flat": -1.3,
    "stale": -1.4,
    "generic": -1.2,
    "repetitive": -1.4,
    "monotonous": -1.5,
    "dragging": -1.4,
    "drags": -1.4,
    "drag": -1.2,
    "sluggish": -1.4,
    "skip": -1.5,
    "meh": -1.3,
    "mid": -1.3,
    "weak": -1.4,
    "lame": -1.5,
    "corny": -1.4,
    "cheesy": -1.3,
    "cringe": -1.5,
    "awful": -1.8,
    "terrible": -1.8,
    "horrible": -1.8,
    "horrendous": -1.9,
    "worst": -1.8,
    "bad": -1.4,
    "sucks": -1.7,
    "suck": -1.6,
    "trash": -1.8,
    "garbage": -1.8,
    "rubbish": -1.7,
    "junk": -1.5,
    "hate": -1.7,
    "hated": -1.6,
    "hating": -1.6,
    "dislike": -1.4,
    "annoying": -1.5,
    "annoyed": -1.4,
    "irritating": -1.5,
    "harsh": -1.3,
    "grating": -1.5,
    "shrill": -1.4,
    "noisy": -1.2,
    "clashing": -1.5,
    "clash": -1.4,
    "clashes": -1.5,
    "jarring": -1.5,
    "awkward": -1.3,
    "clunky": -1.4,
    "messy": -1.3,
    "sloppy": -1.4,
    "rough": -1.2,
    "offbeat": -1.5,
    "trainwreck": -1.9,
    "ruined": -1.7,
    "ruins": -1.7,
    "dead": -1.4,
    "lifeless": -1.6,
    "nope": -1.2,
    "ugh": -1.4,
    "yawn": -1.6,
    "yawning": -1.6,
    "boo": -1.6,
    "booo": -1.7,
    "painful": -1.6,
    "headache": -1.5,
    "unbearable": -1.8,
    "unlistenable": -1.9,
    "disappointing": -1.5,
    "disappointed": -1.5,
    "underwhelming": -1.5,
    "overplayed": -1.3,
    "muddy": -1.3,
    "distorted": -1.3,
    "broken": -1.4,
    "terribly": -1.6,
    "poor": -1.3,
    "sad": -1.1,
    "bleak": -1.2,
    "slow": -0.9,
    "noo": -1.1,
}

NEGATION_WORDS = frozenset({
    "not",
    "no",
    "never",
    "dont",
    "don't",
    "doesnt",
    "doesn't",
    "didnt",
    "didn't",
    "cant",
    "can't",
    "cannot",
    "isnt",
    "isn't",
    "arent",
    "aren't",
    "wasnt",
    "wasn't",
    "werent",
    "weren't",
    "hardly",
    "barely",
    "without",
    "aint",
    "ain't",
    "zero",
})

INTENSIFIER_WORDS: Dict[str, float] = {
    "very": 1.3,
    "so": 1.3,
    "super": 1.4,
    "really": 1.3,
    "totally": 1.35,
    "absolutely": 1.45,
    "extremely": 1.45,
    "insanely": 1.4,
    "way": 1.3,
    "too": 1.25,
    "seriously": 1.3,
    "pure": 1.3,
    "straight": 1.25,
    "mega": 1.35,
    "ultra": 1.35,
    "hella": 1.35,
    "mad": 1.25,
    "truly": 1.3,
    "completely": 1.35,
    "utterly": 1.4,
}


# ==============================================================================
# Data Structures
# ==============================================================================

@dataclass(frozen=True)
class SentimentClassification:
    """Result of classifying a single chat message."""

    score: float
    bucket: SentimentBucket
    raw_polarity: float
    matched_signals: Tuple[str, ...] = ()


@dataclass(frozen=True)
class SentimentSample:
    """Single timestamped sentiment observation inside a lounge rolling window."""

    ts: float
    score: float
    bucket: SentimentBucket
    message_id: Optional[str] = None


@dataclass(frozen=True)
class SentimentWindowSnapshot:
    """Rolling-window room sentiment snapshot (PRD Sec 7.3.4, REQ-064)."""

    rolling_score: float
    window_seconds: int
    sample_size: int

    def to_ws_payload(self) -> Dict[str, Any]:
        return {
            "rollingScore": self.rolling_score,
            "windowSeconds": self.window_seconds,
            "sampleSize": self.sample_size,
        }


# ==============================================================================
# Sentiment Engine
# ==============================================================================

class SentimentEngine:
    """DJ Lounge chat sentiment classifier and per-lounge 60-second rolling-window aggregator."""

    def __init__(self, window_seconds: int = DEFAULT_SENTIMENT_WINDOW_SECONDS) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be a positive integer.")
        self.window_seconds = int(window_seconds)
        self._lock = threading.Lock()
        self._room_windows: Dict[str, Deque[SentimentSample]] = {}

    # --------------------------------------------------------------------------
    # Text & Emoji Classification (REQ-008)
    # --------------------------------------------------------------------------

    @staticmethod
    def _normalize_token(raw_token: str) -> str:
        lowered = raw_token.lower().strip("'")
        if lowered in POSITIVE_WORDS or lowered in NEGATIVE_WORDS or lowered in NEGATION_WORDS:
            return lowered
        # Collapse 3+ repeated characters (e.g., "yesssss" -> "yess", "booooo" -> "boo")
        collapsed_two = _REPEATED_CHAR_RE.sub(r"\1\1", lowered)
        if collapsed_two in POSITIVE_WORDS or collapsed_two in NEGATIVE_WORDS:
            return collapsed_two
        # Collapse to single repeated character (e.g., "fireeee" -> "fire", "loooove" -> "love")
        collapsed_one = _REPEATED_CHAR_RE.sub(r"\1", lowered)
        if collapsed_one in POSITIVE_WORDS or collapsed_one in NEGATIVE_WORDS:
            return collapsed_one
        return lowered

    @classmethod
    def classify(cls, text: str) -> SentimentClassification:
        """Classify a DJ lounge chat message (text and/or emojis) into positive/neutral/negative."""
        if not isinstance(text, str) or not text.strip():
            return SentimentClassification(
                score=DEFAULT_NEUTRAL_SCORE,
                bucket="neutral",
                raw_polarity=0.0,
                matched_signals=(),
            )

        cleaned = text.strip()
        normalized_emoji_text = _EMOJI_VARIATION_RE.sub("", cleaned)

        polarity = 0.0
        signals: List[str] = []

        # 1. Score emojis with gentle diminishing returns for repeated emoji bursts
        emoji_counts: Dict[str, int] = {}
        for emoji, weight in POSITIVE_EMOJIS.items():
            norm_emoji = _EMOJI_VARIATION_RE.sub("", emoji)
            if not norm_emoji:
                continue
            count = normalized_emoji_text.count(norm_emoji)
            if count > 0 and norm_emoji not in emoji_counts:
                emoji_counts[norm_emoji] = count
                # First occurrence full weight; repeats contribute diminishingly up to 3x
                effective = weight * (1.0 + 0.35 * min(count - 1, 3))
                polarity += effective
                signals.append(f"emoji:{norm_emoji}x{count}")

        for emoji, weight in NEGATIVE_EMOJIS.items():
            norm_emoji = _EMOJI_VARIATION_RE.sub("", emoji)
            if not norm_emoji:
                continue
            count = normalized_emoji_text.count(norm_emoji)
            if count > 0 and norm_emoji not in emoji_counts:
                emoji_counts[norm_emoji] = count
                effective = weight * (1.0 + 0.35 * min(count - 1, 3))
                polarity += effective
                signals.append(f"emoji:{norm_emoji}x{count}")

        # 2. Match multi-word domain phrases first and mask matched spans from single-word scoring
        lowered_for_phrases = re.sub(r"\s+", " ", cleaned.lower())
        masked_text = lowered_for_phrases
        for phrase, weight in PHRASE_WEIGHTS:
            pattern = r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])"
            if re.search(pattern, masked_text):
                polarity += weight
                signals.append(f"phrase:{phrase}")
                masked_text = re.sub(pattern, " ", masked_text)

        # 3. Tokenize remaining text and score with negation + intensifier + emphasis handling
        raw_tokens = _WORD_TOKEN_RE.findall(masked_text)
        orig_tokens_upper = {
            tok.lower()
            for tok in _WORD_TOKEN_RE.findall(cleaned)
            if len(tok) >= 3 and tok.isupper()
        }

        negation_window = 0
        pending_intensifier = 1.0

        for raw_tok in raw_tokens:
            norm_tok = cls._normalize_token(raw_tok)
            if not norm_tok:
                continue

            if norm_tok in NEGATION_WORDS:
                negation_window = 2
                continue

            if norm_tok in INTENSIFIER_WORDS:
                pending_intensifier = max(pending_intensifier, INTENSIFIER_WORDS[norm_tok])
                continue

            token_weight = POSITIVE_WORDS.get(norm_tok)
            if token_weight is None:
                token_weight = NEGATIVE_WORDS.get(norm_tok)

            if token_weight is not None:
                # Apply negation inversion when preceded by negation within 2 tokens
                if negation_window > 0:
                    if token_weight > 0:
                        token_weight = -abs(token_weight) * 0.9
                    else:
                        # Negating a negative (e.g. "not boring", "never dull") -> mild positive
                        token_weight = abs(token_weight) * 0.6
                    negation_window = 0
                    signals.append(f"neg:{norm_tok}")
                else:
                    signals.append(f"word:{norm_tok}")

                # Apply intensifier and ALL-CAPS emphasis
                if pending_intensifier > 1.0:
                    token_weight *= pending_intensifier
                    pending_intensifier = 1.0

                if raw_tok in orig_tokens_upper:
                    token_weight *= 1.15

                polarity += token_weight
            else:
                # Non-sentiment token decays negation/intensifier windows
                if negation_window > 0:
                    negation_window -= 1
                pending_intensifier = 1.0

        # 4. Exclamation punctuation amplifies existing non-zero sentiment slightly
        excl_count = cleaned.count("!")
        if excl_count > 0 and polarity != 0.0:
            polarity *= 1.0 + min(excl_count, 3) * 0.05

        # 5. Map signed polarity smoothly into [0.0, 1.0]
        score = round(0.5 + 0.5 * math.tanh(polarity / POLARITY_SCALE), 4)
        score = max(0.0, min(1.0, score))

        if score >= POSITIVE_BUCKET_THRESHOLD:
            bucket: SentimentBucket = "positive"
        elif score <= NEGATIVE_BUCKET_THRESHOLD:
            bucket = "negative"
        else:
            bucket = "neutral"

        return SentimentClassification(
            score=score,
            bucket=bucket,
            raw_polarity=round(polarity, 4),
            matched_signals=tuple(signals),
        )

    # --------------------------------------------------------------------------
    # Rolling 60-Second Window Aggregation (REQ-035, REQ-041, REQ-064)
    # --------------------------------------------------------------------------

    def _prune_unlocked(self, samples: Deque[SentimentSample], cutoff_ts: float) -> None:
        while samples and samples[0].ts < cutoff_ts:
            samples.popleft()

    def _compute_snapshot(self, samples: Sequence[SentimentSample]) -> SentimentWindowSnapshot:
        count = len(samples)
        if count == 0:
            return SentimentWindowSnapshot(
                rolling_score=DEFAULT_NEUTRAL_SCORE,
                window_seconds=self.window_seconds,
                sample_size=0,
            )
        mean_score = sum(s.score for s in samples) / count
        clamped = round(max(0.0, min(1.0, mean_score)), 4)
        return SentimentWindowSnapshot(
            rolling_score=clamped,
            window_seconds=self.window_seconds,
            sample_size=count,
        )

    def preview_with_sample(
        self,
        lounge_id: str,
        classification: SentimentClassification,
        now: Optional[float] = None,
    ) -> SentimentWindowSnapshot:
        """Compute what the rolling snapshot will be if `classification` is added, without mutating state."""
        current_ts = time.time() if now is None else float(now)
        cutoff_ts = current_ts - self.window_seconds
        with self._lock:
            existing = self._room_windows.get(lounge_id)
            active_samples = [s for s in existing if s.ts >= cutoff_ts] if existing else []
            active_samples.append(
                SentimentSample(
                    ts=current_ts,
                    score=classification.score,
                    bucket=classification.bucket,
                )
            )
            return self._compute_snapshot(active_samples)

    def record_sample(
        self,
        lounge_id: str,
        classification: SentimentClassification,
        message_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> SentimentWindowSnapshot:
        """Append a classified chat observation into the lounge's rolling window and return updated snapshot."""
        current_ts = time.time() if now is None else float(now)
        cutoff_ts = current_ts - self.window_seconds
        sample = SentimentSample(
            ts=current_ts,
            score=classification.score,
            bucket=classification.bucket,
            message_id=message_id,
        )
        with self._lock:
            samples = self._room_windows.get(lounge_id)
            if samples is None:
                samples = deque()
                self._room_windows[lounge_id] = samples
            self._prune_unlocked(samples, cutoff_ts)
            samples.append(sample)
            return self._compute_snapshot(samples)

    def ingest_chat_message(
        self,
        lounge_id: str,
        text: str,
        message_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Tuple[SentimentClassification, SentimentWindowSnapshot]:
        """Classify text and record it into the lounge rolling window in one call."""
        classification = self.classify(text)
        snapshot = self.record_sample(
            lounge_id=lounge_id,
            classification=classification,
            message_id=message_id,
            now=now,
        )
        return classification, snapshot

    def get_room_sentiment(
        self,
        lounge_id: str,
        now: Optional[float] = None,
    ) -> SentimentWindowSnapshot:
        """Return the current rolling-window sentiment snapshot for a lounge (pruning expired entries)."""
        current_ts = time.time() if now is None else float(now)
        cutoff_ts = current_ts - self.window_seconds
        with self._lock:
            samples = self._room_windows.get(lounge_id)
            if not samples:
                return SentimentWindowSnapshot(
                    rolling_score=DEFAULT_NEUTRAL_SCORE,
                    window_seconds=self.window_seconds,
                    sample_size=0,
                )
            self._prune_unlocked(samples, cutoff_ts)
            if not samples:
                self._room_windows.pop(lounge_id, None)
                return SentimentWindowSnapshot(
                    rolling_score=DEFAULT_NEUTRAL_SCORE,
                    window_seconds=self.window_seconds,
                    sample_size=0,
                )
            return self._compute_snapshot(samples)

    def clear_lounge(self, lounge_id: str) -> None:
        """Purge in-memory rolling sentiment state for an ended lounge."""
        with self._lock:
            self._room_windows.pop(lounge_id, None)

    def clear_for_testing(self) -> None:
        """Test helper clearing all per-lounge rolling sentiment windows."""
        with self._lock:
            self._room_windows.clear()


# Singleton instance shared across WebSocket chat pipeline and AI DJ segue engine
sentiment_engine = SentimentEngine(window_seconds=DEFAULT_SENTIMENT_WINDOW_SECONDS)


def score_sentiment(text: str) -> SentimentClassification:
    """Module-level convenience wrapper for scoring a chat message (PRD Section 8)."""
    return sentiment_engine.classify(text)
