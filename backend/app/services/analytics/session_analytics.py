"""User Dashboard & Event-Log Reconciled Session Analytics Service (Module 14 — REQ-015, REQ-043, REQ-045, REQ-048).

Implements:
1. `get_lounge_session_analytics(db, lounge_id)` — Computes all 5 session analytics metrics and
   independently reconciles every metric against its authoritative event-log source of truth:
   - Metric 1 (durationSeconds): dj_lounges.ended_at - dj_lounges.created_at vs queue_events lifecycle span.
   - Metric 2 (peakConcurrentParticipants): dj_lounges.peak_participants vs deduplicated presence replay.
   - Metric 3 (soundclashBattlesHeld): soundclash_battles (status='resolved') vs queue_events (battleResolved),
     with consistent completed vs cancelled-on-lounge-end accounting and battleId parity.
   - Metric 4 (aiQuestionsAsked): chat_messages (msg_type='ai_answer') vs queue_events (ai_qa, grounded=True),
     honestly distinguishing public grounded answers from private ungrounded refusals (Module 10).
   - Metric 5 (sentimentTimeline): queue_events (sentimentTick) vs isolated 60s SentimentEngine replay
     over persisted chat_messages (msg_type='chat').
   Sets `reconciliation.verified = True` ONLY when ALL 5 checks pass without discrepancy.

2. `get_user_dashboard(db, current_user)` — Aggregates hostedLounges, attendedLounges,
   activeLounges (quick-rejoin), acousticTasteProfile from interactions, and Module 13 recommendations.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import AppException
from app.db.base import utc_now
from app.models.chat import ChatMessage
from app.models.interaction import Interaction
from app.models.lounge import DJLounge
from app.models.queue import QueueEvent
from app.models.soundclash import SoundclashBattle
from app.models.track import Track
from app.models.user import User
from app.schemas.dashboard import (
    AcousticTasteProfileSchema,
    AnalyticsReconciliationSchema,
    DashboardLoungeItemSchema,
    MetricReconciliationDetailSchema,
    SentimentTimelinePointSchema,
    SessionAnalyticsResponse,
    UserDashboardResponse,
)
from app.schemas.lounge import format_iso_utc
from app.services.recommendation.evaluator import is_relevant_interaction
from app.services.recommendation.hybrid_recommender import (
    InteractionRecord,
    get_recommendations_for_user,
    interaction_profile_weight,
)
from app.services.sentiment_engine import (
    DEFAULT_SENTIMENT_WINDOW_SECONDS,
    SentimentEngine,
)
from app.websocket.batch_persistence import batch_persistence

# Deterministic sub-second boundary tolerance solely for clock-read separation between
# utc_now() (stored on DJLounge.created_at/ended_at) and _next_event_ts_ms() (stored on QueueEvent.ts).
DURATION_CLOCK_BOUNDARY_MS = 1000.0
SENTIMENT_SCORE_EPSILON = 1e-4


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive or aware datetime objects to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _floor_duration_seconds(start_dt: datetime, end_dt: datetime) -> int:
    """Deterministic whole-second duration rounding (floor toward 0, matching end_lounge)."""
    return max(0, int((end_dt - start_dt).total_seconds()))


def _replay_presence_membership(
    presence_events: Sequence[QueueEvent],
    host_user_id: str,
) -> Dict[str, Any]:
    """Replay deduplicated participant membership and running peak occupancy from presence events.

    Matches `_reconstruct_lounge_membership` in `lounge_service.py`:
    - `action == 'joined'` adds participantId to the active set (idempotent per user).
    - `action == 'left'` or `moderationAction == 'remove'` removes participantId from the active set.
    - Tracks running maximum `len(active_users)` across all ordered presence events.
    """
    ordered = sorted(
        presence_events,
        key=lambda e: (int(e.ts), _to_utc(e.created_at) or datetime.min.replace(tzinfo=timezone.utc), e.id),
    )
    active_users: Set[str] = set()
    ever_joined: Set[str] = set()
    removed_users: Set[str] = set()
    roles_by_user: Dict[str, str] = {host_user_id: "host"}
    running_max = 0

    for evt in ordered:
        payload = evt.payload if isinstance(evt.payload, dict) else {}
        action = str(payload.get("action", "")).lower()
        mod_action = str(payload.get("moderationAction", "")).lower()
        pid = str(
            payload.get("participantId")
            or payload.get("targetUserId")
            or evt.user_id
            or ""
        ).strip()

        if action == "joined" and pid:
            active_users.add(pid)
            ever_joined.add(pid)
            removed_users.discard(pid)
            role_in_evt = payload.get("role")
            if isinstance(role_in_evt, str) and role_in_evt:
                roles_by_user.setdefault(pid, role_in_evt)
        elif action == "left" and pid:
            active_users.discard(pid)
            if mod_action == "remove":
                removed_users.add(pid)

        if mod_action == "remove" and pid:
            active_users.discard(pid)
            removed_users.add(pid)
        elif mod_action == "set_role" and pid:
            new_role = payload.get("newRole")
            if isinstance(new_role, str) and new_role:
                roles_by_user[pid] = new_role

        if len(active_users) > running_max:
            running_max = len(active_users)

    # Host is always host in lounge scope
    roles_by_user[host_user_id] = "host"
    removed_users.discard(host_user_id)

    return {
        "activeUsers": active_users,
        "everJoined": ever_joined,
        "removedUsers": removed_users,
        "rolesByUser": roles_by_user,
        "peakConcurrent": running_max,
    }


def _reconcile_duration(
    lounge: DJLounge,
    all_events: Sequence[QueueEvent],
    now_dt: datetime,
) -> Tuple[Optional[int], MetricReconciliationDetailSchema]:
    """Metric 1: Reconcile DJLounge timestamps against queue_events lifecycle timestamps."""
    created_dt = _to_utc(lounge.created_at)
    ended_dt = _to_utc(lounge.ended_at)
    now_utc = _to_utc(now_dt) or utc_now()

    end_events = [e for e in all_events if e.event_type == "lounge_ended"]
    first_ts_ms: Optional[int] = min((int(e.ts) for e in all_events), default=None)

    if created_dt is None:
        return (
            None,
            MetricReconciliationDetailSchema(
                matched=False,
                primaryValue=None,
                eventLogValue=None,
                detail="Lounge record is missing created_at timestamp.",
            ),
        )

    if lounge.status == "ended":
        if ended_dt is None:
            return (
                None,
                MetricReconciliationDetailSchema(
                    matched=False,
                    primaryValue=None,
                    eventLogValue=None,
                    detail="Ended lounge is missing ended_at timestamp on dj_lounges.",
                ),
            )
        if ended_dt < created_dt:
            return (
                None,
                MetricReconciliationDetailSchema(
                    matched=False,
                    primaryValue=int((ended_dt - created_dt).total_seconds()),
                    eventLogValue=None,
                    detail="Primary record ended_at precedes created_at.",
                ),
            )

        primary_ms = (ended_dt - created_dt).total_seconds() * 1000.0
        primary_sec = _floor_duration_seconds(created_dt, ended_dt)

        if first_ts_ms is None or not end_events:
            return (
                primary_sec,
                MetricReconciliationDetailSchema(
                    matched=False,
                    primaryValue=primary_sec,
                    eventLogValue=None,
                    detail="Ended lounge is missing required lifecycle events (start or lounge_ended) in queue_events.",
                ),
            )

        end_ts_ms = max(int(e.ts) for e in end_events)
        if end_ts_ms < first_ts_ms:
            return (
                primary_sec,
                MetricReconciliationDetailSchema(
                    matched=False,
                    primaryValue=primary_sec,
                    eventLogValue=int((end_ts_ms - first_ts_ms) // 1000),
                    detail="Event-log lounge_ended timestamp precedes earliest lifecycle event.",
                ),
            )

        event_ms = float(end_ts_ms - first_ts_ms)
        event_sec = int((end_ts_ms - first_ts_ms) // 1000)
        abs_diff_ms = abs(primary_ms - event_ms)
        matched = abs(primary_sec - event_sec) <= 1 and abs_diff_ms <= DURATION_CLOCK_BOUNDARY_MS
        detail = (
            "Primary (ended_at - created_at) matches queue_events lifecycle span."
            if matched
            else f"Duration mismatch: primary={primary_sec}s ({primary_ms:.0f}ms) vs event_log={event_sec}s ({event_ms:.0f}ms)."
        )
        return (
            primary_sec,
            MetricReconciliationDetailSchema(
                matched=matched,
                primaryValue=primary_sec,
                eventLogValue=event_sec,
                detail=detail,
            ),
        )

    # Non-ended lounge (scheduled or live)
    primary_sec = _floor_duration_seconds(created_dt, now_utc)
    if ended_dt is not None or end_events:
        return (
            primary_sec,
            MetricReconciliationDetailSchema(
                matched=False,
                primaryValue=primary_sec,
                eventLogValue=None,
                detail=f"Non-ended lounge (status='{lounge.status}') unexpectedly has ended_at or lounge_ended event.",
            ),
        )
    if first_ts_ms is None:
        return (
            primary_sec,
            MetricReconciliationDetailSchema(
                matched=False,
                primaryValue=primary_sec,
                eventLogValue=None,
                detail="Active lounge has zero lifecycle/presence events in queue_events.",
            ),
        )

    now_ms = int(now_utc.timestamp() * 1000)
    event_ms = max(0.0, float(now_ms - first_ts_ms))
    event_sec = max(0, int((now_ms - first_ts_ms) // 1000))
    primary_ms = max(0.0, (now_utc - created_dt).total_seconds() * 1000.0)
    abs_diff_ms = abs(primary_ms - event_ms)
    matched = abs(primary_sec - event_sec) <= 1 and abs_diff_ms <= DURATION_CLOCK_BOUNDARY_MS
    detail = (
        "Elapsed live duration matches earliest queue_events lifecycle timestamp."
        if matched
        else f"Live elapsed duration mismatch: primary={primary_sec}s vs event_log={event_sec}s."
    )
    return (
        primary_sec,
        MetricReconciliationDetailSchema(
            matched=matched,
            primaryValue=primary_sec,
            eventLogValue=event_sec,
            detail=detail,
        ),
    )


def _reconcile_peak_participants(
    lounge: DJLounge,
    presence_events: Sequence[QueueEvent],
) -> Tuple[int, MetricReconciliationDetailSchema]:
    """Metric 2: Reconcile dj_lounges.peak_participants against deduplicated presence replay."""
    replay = _replay_presence_membership(presence_events, lounge.host_user_id)
    primary_peak = int(lounge.peak_participants or 0)
    event_peak = int(replay["peakConcurrent"])
    matched = primary_peak == event_peak and event_peak >= 1
    detail = (
        "dj_lounges.peak_participants matches deduplicated presence running maximum."
        if matched
        else f"Peak participants mismatch: primary={primary_peak} vs presence_replay={event_peak}."
    )
    return (
        primary_peak,
        MetricReconciliationDetailSchema(
            matched=matched,
            primaryValue=primary_peak,
            eventLogValue=event_peak,
            detail=detail,
        ),
    )


def _reconcile_soundclash_battles(
    resolved_battles: Sequence[SoundclashBattle],
    battle_resolved_events: Sequence[QueueEvent],
) -> Tuple[int, int, int, MetricReconciliationDetailSchema]:
    """Metric 3: Reconcile soundclash_battles (status='resolved') vs queue_events (battleResolved)."""
    primary_total = len(resolved_battles)
    primary_completed = sum(1 for b in resolved_battles if b.winning_track_id is not None)
    primary_cancelled = sum(1 for b in resolved_battles if b.winning_track_id is None)
    primary_ids = {b.id for b in resolved_battles}

    event_total = len(battle_resolved_events)
    event_cancelled = 0
    event_completed = 0
    event_ids: List[str] = []
    for evt in battle_resolved_events:
        payload = evt.payload if isinstance(evt.payload, dict) else {}
        bid = payload.get("battleId")
        if isinstance(bid, str) and bid.strip():
            event_ids.append(bid.strip())
        if payload.get("reason") == "lounge_ended" or payload.get("winningTrackId") is None:
            event_cancelled += 1
        else:
            event_completed += 1

    unique_event_ids = set(event_ids)
    ids_match = len(event_ids) == event_total and len(unique_event_ids) == event_total and unique_event_ids == primary_ids
    counts_match = (
        primary_total == event_total
        and primary_completed == event_completed
        and primary_cancelled == event_cancelled
    )
    matched = counts_match and ids_match

    detail = (
        f"Resolved Soundclash battles match 100% ({primary_total} total: {primary_completed} completed, {primary_cancelled} cancelled on lounge end)."
        if matched
        else (
            f"Soundclash mismatch: battles_table={primary_total} (completed={primary_completed}, cancelled={primary_cancelled}) "
            f"vs queue_events={event_total} (completed={event_completed}, cancelled={event_cancelled}), ids_match={ids_match}."
        )
    )
    return (
        primary_total,
        primary_completed,
        primary_cancelled,
        MetricReconciliationDetailSchema(
            matched=matched,
            primaryValue=primary_total,
            eventLogValue=event_total,
            detail=detail,
        ),
    )


def _reconcile_ai_questions(
    ai_answer_messages: Sequence[ChatMessage],
    ai_qa_events: Sequence[QueueEvent],
) -> Tuple[int, int, int, MetricReconciliationDetailSchema]:
    """Metric 4: Reconcile chat_messages (msg_type='ai_answer') vs queue_events (event_type='ai_qa').

    Module 10 intentionally persists room-wide `chat_messages` (`ai_answer`) ONLY for grounded answers,
    while private ungrounded refusals are logged strictly in `queue_events` (`ai_qa`, `grounded=False`).
    Reconciliation verifies exact 1:1 parity between `chat_messages(ai_answer)` and `queue_events(ai_qa, grounded=True)`,
    plus validates that every `ai_qa` event records an explicit boolean `grounded` flag.
    """
    chat_grounded_answers = len(ai_answer_messages)
    event_total = len(ai_qa_events)
    event_grounded = 0
    event_ungrounded = 0
    event_missing_flag = 0

    for evt in ai_qa_events:
        payload = evt.payload if isinstance(evt.payload, dict) else {}
        grounded_val = payload.get("grounded")
        if grounded_val is True:
            event_grounded += 1
        elif grounded_val is False:
            event_ungrounded += 1
        else:
            event_missing_flag += 1

    matched = event_missing_flag == 0 and chat_grounded_answers == event_grounded
    detail = (
        f"Grounded AI answers match 100% ({chat_grounded_answers} grounded in chat_messages & queue_events; {event_ungrounded} private ungrounded refusals)."
        if matched
        else (
            f"AI Q&A mismatch: chat_messages(ai_answer)={chat_grounded_answers} vs "
            f"queue_events(ai_qa, grounded=True)={event_grounded} "
            f"(total ai_qa={event_total}, ungrounded={event_ungrounded}, malformed={event_missing_flag})."
        )
    )
    return (
        event_total,
        chat_grounded_answers,
        event_ungrounded,
        MetricReconciliationDetailSchema(
            matched=matched,
            primaryValue=chat_grounded_answers,
            eventLogValue=event_grounded,
            detail=detail,
        ),
    )


def _reconcile_sentiment_timeline(
    lounge: DJLounge,
    sentiment_tick_events: Sequence[QueueEvent],
    chat_messages: Sequence[ChatMessage],
) -> Tuple[List[SentimentTimelinePointSchema], MetricReconciliationDetailSchema]:
    """Metric 5: Extract sentimentTimeline from sentimentTick events and cross-verify via 60s SentimentEngine replay."""
    lounge_created_dt = _to_utc(lounge.created_at) or datetime.min.replace(tzinfo=timezone.utc)

    ordered_ticks = sorted(
        sentiment_tick_events,
        key=lambda e: (int(e.ts), _to_utc(e.created_at) or datetime.min.replace(tzinfo=timezone.utc), e.id),
    )
    ordered_chats = sorted(
        chat_messages,
        key=lambda m: (_to_utc(m.created_at) or datetime.min.replace(tzinfo=timezone.utc), m.id),
    )
    chat_by_id: Dict[str, ChatMessage] = {m.id: m for m in ordered_chats}

    timeline_points: List[SentimentTimelinePointSchema] = []
    tick_meta: List[Tuple[float, int, Optional[str]]] = []
    tick_parse_errors: List[str] = []

    for idx, evt in enumerate(ordered_ticks):
        payload = evt.payload if isinstance(evt.payload, dict) else {}
        raw_score = payload.get("rollingScore")
        raw_sample = payload.get("sampleSize")
        msg_id = payload.get("messageId")
        if not isinstance(raw_score, (int, float)) or not isinstance(raw_sample, int):
            tick_parse_errors.append(f"tick[{idx}] missing numeric rollingScore or integer sampleSize")
            continue

        score_val = round(float(raw_score), 4)
        sample_val = int(raw_sample)
        if score_val < 0.0 or score_val > 1.0 or sample_val < 0:
            tick_parse_errors.append(f"tick[{idx}] out-of-range rollingScore={score_val} or sampleSize={sample_val}")
            continue

        linked_msg = chat_by_id.get(str(msg_id)) if isinstance(msg_id, str) else None
        if linked_msg is not None:
            ts_seconds = max(0, int(linked_msg.ts_seconds or 0))
        else:
            evt_dt = _to_utc(evt.created_at) or lounge_created_dt
            ts_seconds = _floor_duration_seconds(lounge_created_dt, evt_dt)

        timeline_points.append(
            SentimentTimelinePointSchema(
                ts=int(evt.ts),
                tsSeconds=ts_seconds,
                rollingScore=score_val,
                sampleSize=sample_val,
            )
        )
        tick_meta.append((score_val, sample_val, str(msg_id) if isinstance(msg_id, str) else None))

    # Independent replay over persisted chat_messages (msg_type='chat') using fresh 60s SentimentEngine
    replay_engine = SentimentEngine(window_seconds=DEFAULT_SENTIMENT_WINDOW_SECONDS)
    replayed_points: List[Tuple[float, int, str]] = []
    chat_score_mismatches: List[str] = []

    for msg in ordered_chats:
        classified = replay_engine.classify(msg.body)
        if msg.sentiment_score is None or abs(float(msg.sentiment_score) - classified.score) > SENTIMENT_SCORE_EPSILON:
            chat_score_mismatches.append(
                f"chat[{msg.id}] stored sentiment_score={msg.sentiment_score} != classified={classified.score}"
            )
        msg_dt = _to_utc(msg.created_at) or lounge_created_dt
        snap = replay_engine.record_sample(
            lounge_id=lounge.id,
            classification=classified,
            message_id=msg.id,
            now=msg_dt.timestamp(),
        )
        replayed_points.append((snap.rolling_score, snap.sample_size, msg.id))

    point_mismatches: List[str] = list(tick_parse_errors) + list(chat_score_mismatches)
    if len(tick_meta) != len(replayed_points):
        point_mismatches.append(
            f"count mismatch: sentimentTick={len(tick_meta)} vs chat_messages={len(replayed_points)}"
        )
    else:
        for idx, ((t_score, t_size, t_msg_id), (r_score, r_size, r_msg_id)) in enumerate(
            zip(tick_meta, replayed_points)
        ):
            if abs(t_score - r_score) > SENTIMENT_SCORE_EPSILON:
                point_mismatches.append(
                    f"point[{idx}] rollingScore tick={t_score} != replay={r_score}"
                )
            if t_size != r_size:
                point_mismatches.append(
                    f"point[{idx}] sampleSize tick={t_size} != replay={r_size}"
                )
            if t_msg_id is not None and t_msg_id != r_msg_id:
                point_mismatches.append(
                    f"point[{idx}] messageId tick={t_msg_id} != replay={r_msg_id}"
                )

    matched = len(point_mismatches) == 0
    detail = (
        f"All {len(timeline_points)} sentimentTick points reconcile 100% with 60s SentimentEngine replay over chat_messages."
        if matched
        else "Sentiment timeline mismatch: " + "; ".join(point_mismatches[:5])
    )
    return (
        timeline_points,
        MetricReconciliationDetailSchema(
            matched=matched,
            primaryValue=len(timeline_points),
            eventLogValue=len(replayed_points),
            detail=detail,
        ),
    )


async def get_lounge_session_analytics(
    db: AsyncSession,
    lounge_id: str,
) -> SessionAnalyticsResponse:
    """Compute session analytics and 5-metric event-log reconciliation for a DJ Lounge (REQ-045, REQ-048)."""
    clean_id = str(lounge_id).strip()
    lounge = (
        await db.execute(select(DJLounge).where(DJLounge.id == clean_id))
    ).scalar_one_or_none()
    if lounge is None:
        raise AppException(
            message=f"DJ Lounge '{clean_id}' was not found.",
            status_code=status.HTTP_404_NOT_FOUND,
            code="LOUNGE_NOT_FOUND",
        )

    # Flush any buffered WebSocket chat/queue events for this lounge before reading authoritative DB logs
    await batch_persistence.flush_lounge(lounge.id)

    all_events = (
        await db.execute(
            select(QueueEvent)
            .where(QueueEvent.lounge_id == lounge.id)
            .order_by(QueueEvent.ts.asc(), QueueEvent.created_at.asc(), QueueEvent.id.asc())
        )
    ).scalars().all()

    chat_messages = (
        await db.execute(
            select(ChatMessage)
            .where(ChatMessage.lounge_id == lounge.id)
            .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        )
    ).scalars().all()

    resolved_battles = (
        await db.execute(
            select(SoundclashBattle).where(
                SoundclashBattle.lounge_id == lounge.id,
                SoundclashBattle.status == "resolved",
            )
        )
    ).scalars().all()

    presence_events = [e for e in all_events if e.event_type == "presence"]
    battle_resolved_events = [e for e in all_events if e.event_type == "battleResolved"]
    ai_qa_events = [e for e in all_events if e.event_type == "ai_qa"]
    sentiment_tick_events = [e for e in all_events if e.event_type == "sentimentTick"]

    room_chats = [m for m in chat_messages if m.msg_type == "chat"]
    ai_answer_msgs = [m for m in chat_messages if m.msg_type == "ai_answer"]

    now_dt = utc_now()
    duration_sec, duration_check = _reconcile_duration(lounge, all_events, now_dt)
    peak_participants, peak_check = _reconcile_peak_participants(lounge, presence_events)
    (
        battles_total,
        battles_completed,
        battles_cancelled,
        battles_check,
    ) = _reconcile_soundclash_battles(resolved_battles, battle_resolved_events)
    (
        ai_total,
        ai_grounded,
        ai_ungrounded,
        ai_check,
    ) = _reconcile_ai_questions(ai_answer_msgs, ai_qa_events)
    sentiment_timeline, sentiment_check = _reconcile_sentiment_timeline(
        lounge, sentiment_tick_events, room_chats
    )

    checks = [
        ("duration", duration_check),
        ("peakConcurrentParticipants", peak_check),
        ("soundclashBattlesHeld", battles_check),
        ("aiQuestionsAsked", ai_check),
        ("sentimentTimeline", sentiment_check),
    ]
    mismatches = [f"{name}: {chk.detail}" for name, chk in checks if not chk.matched]
    verified = len(mismatches) == 0

    reconciliation = AnalyticsReconciliationSchema(
        verified=verified,
        duration=duration_check,
        peakConcurrentParticipants=peak_check,
        soundclashBattlesHeld=battles_check,
        aiQuestionsAsked=ai_check,
        sentimentTimeline=sentiment_check,
        mismatches=mismatches,
    )

    return SessionAnalyticsResponse(
        loungeId=lounge.id,
        inviteCode=lounge.invite_code,
        vibeProfile=lounge.vibe_profile,
        status=lounge.status,
        createdAt=format_iso_utc(lounge.created_at) or "",
        endedAt=format_iso_utc(lounge.ended_at),
        durationSeconds=duration_sec,
        peakConcurrentParticipants=peak_participants,
        soundclashBattlesHeld=battles_total,
        completedSoundclashBattles=battles_completed,
        cancelledSoundclashBattles=battles_cancelled,
        aiQuestionsAsked=ai_total,
        groundedAiAnswers=ai_grounded,
        ungroundedAiRefusals=ai_ungrounded,
        sentimentTimeline=sentiment_timeline,
        reconciliation=reconciliation,
    )


def _compute_acoustic_taste_profile(
    interactions: Sequence[Interaction],
    tracks_by_id: Dict[str, Track],
) -> AcousticTasteProfileSchema:
    """Aggregate preferred BPM range, top Camelot keys, avg energy & valence from user interactions (REQ-043).

    Uses positive/relevant interactions (`liked` or `>= 80% completed`) so early skips do not pollute
    the user's preferred taste profile. Returns clean empty/None defaults (never NaN or fabricated values)
    when no positive interactions exist.
    """
    total_count = 0
    positive_count = 0
    bpms: List[float] = []
    weighted_bpm_sum = 0.0
    weighted_energy_sum = 0.0
    weighted_valence_sum = 0.0
    total_weight = 0.0
    key_weights: Dict[str, float] = defaultdict(float)

    for inter in interactions:
        tr = tracks_by_id.get(inter.track_id)
        if tr is None:
            continue
        total_count += 1
        rec = InteractionRecord.from_orm(inter)
        if not is_relevant_interaction(rec, int(tr.duration_seconds)):
            continue

        positive_count += 1
        w = interaction_profile_weight(rec, int(tr.duration_seconds))
        bpm_val = float(tr.bpm)
        energy_val = float(tr.energy)
        valence_val = float(tr.valence)
        key_val = str(tr.camelot_key).strip().upper()

        bpms.append(bpm_val)
        weighted_bpm_sum += bpm_val * w
        weighted_energy_sum += energy_val * w
        weighted_valence_sum += valence_val * w
        total_weight += w
        if key_val:
            key_weights[key_val] += w

    if positive_count == 0 or total_weight <= 0.0:
        return AcousticTasteProfileSchema(
            bpmRange=[],
            minBpm=None,
            maxBpm=None,
            avgBpm=None,
            preferredKeys=[],
            avgEnergy=None,
            avgValence=None,
            interactionCount=total_count,
            positiveInteractionCount=0,
        )

    min_bpm = round(min(bpms), 2)
    max_bpm = round(max(bpms), 2)
    avg_bpm = round(weighted_bpm_sum / total_weight, 2)
    avg_energy = round(max(0.0, min(1.0, weighted_energy_sum / total_weight)), 4)
    avg_valence = round(max(0.0, min(1.0, weighted_valence_sum / total_weight)), 4)

    preferred_keys = [
        k for k, _w in sorted(key_weights.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
    ]

    return AcousticTasteProfileSchema(
        bpmRange=[min_bpm, max_bpm, avg_bpm],
        minBpm=min_bpm,
        maxBpm=max_bpm,
        avgBpm=avg_bpm,
        preferredKeys=preferred_keys,
        avgEnergy=avg_energy,
        avgValence=avg_valence,
        interactionCount=total_count,
        positiveInteractionCount=positive_count,
    )


async def get_user_dashboard(
    db: AsyncSession,
    current_user: User,
    *,
    recommendation_limit: int = 5,
    include_recommendations: bool = True,
) -> UserDashboardResponse:
    """Build personal user dashboard: hosted/attended/active lounges, taste profile, and Module 13 recommendations (REQ-043).

    When `include_recommendations` is False (clients that render the standalone RecommendationRail),
    the recommender is not run and `recommendations` is returned empty, avoiding duplicate computation.
    """
    uid = current_user.id

    # 1. Discover all lounges hosted by or attended by current_user
    hosted_ids = set(
        (
            await db.execute(
                select(DJLounge.id).where(DJLounge.host_user_id == uid)
            )
        )
        .scalars()
        .all()
    )

    # Presence events where current_user joined (scoped to user_id — avoids full-table scan)
    user_presence_rows = (
        await db.execute(
            select(QueueEvent.lounge_id, QueueEvent.payload).where(
                QueueEvent.event_type == "presence",
                QueueEvent.user_id == uid,
            )
        )
    ).all()

    attended_ids: Set[str] = set()
    for lid, payload in user_presence_rows:
        if not lid:
            continue
        payload_dict = payload if isinstance(payload, dict) else {}
        action = str(payload_dict.get("action", "")).lower()
        pid = str(payload_dict.get("participantId") or uid).strip()
        if action == "joined" and pid == uid:
            attended_ids.add(lid)

    # Also include lounges where the user posted chats or recorded listening interactions
    chat_lounge_ids = set(
        (
            await db.execute(
                select(ChatMessage.lounge_id)
                .where(ChatMessage.user_id == uid)
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    inter_lounge_ids = set(
        (
            await db.execute(
                select(Interaction.lounge_id)
                .where(Interaction.user_id == uid, Interaction.lounge_id.is_not(None))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    attended_ids |= {lid for lid in (chat_lounge_ids | inter_lounge_ids) if lid}

    relevant_lounge_ids = hosted_ids | attended_ids

    # Load presence events strictly scoped to the user's relevant lounges (uses idx_queue_events_lounge_ts)
    presence_by_lounge: Dict[str, List[QueueEvent]] = defaultdict(list)
    if relevant_lounge_ids:
        scoped_presence = (
            await db.execute(
                select(QueueEvent)
                .where(
                    QueueEvent.event_type == "presence",
                    QueueEvent.lounge_id.in_(list(relevant_lounge_ids)),
                )
                .order_by(QueueEvent.ts.asc(), QueueEvent.created_at.asc(), QueueEvent.id.asc())
            )
        ).scalars().all()
        for evt in scoped_presence:
            presence_by_lounge[evt.lounge_id].append(evt)
    lounges: List[DJLounge] = []
    if relevant_lounge_ids:
        lounges = (
            await db.execute(
                select(DJLounge)
                .where(DJLounge.id.in_(list(relevant_lounge_ids)))
                .options(selectinload(DJLounge.current_track))
                .order_by(DJLounge.created_at.desc(), DJLounge.id.asc())
            )
        ).scalars().all()

    host_user_ids = {lg.host_user_id for lg in lounges}
    hosts_by_id: Dict[str, User] = {}
    if host_user_ids:
        host_rows = (
            await db.execute(select(User).where(User.id.in_(list(host_user_ids))))
        ).scalars().all()
        hosts_by_id = {u.id: u for u in host_rows}

    hosted_items: List[DashboardLoungeItemSchema] = []
    attended_items: List[DashboardLoungeItemSchema] = []
    active_items: List[DashboardLoungeItemSchema] = []

    for lg in lounges:
        replay = _replay_presence_membership(presence_by_lounge.get(lg.id, []), lg.host_user_id)
        active_users: Set[str] = replay["activeUsers"]
        removed_users: Set[str] = replay["removedUsers"]
        roles_by_user: Dict[str, str] = replay["rolesByUser"]

        is_host = lg.host_user_id == uid
        role_in_lounge = "host" if is_host else roles_by_user.get(uid, current_user.role)
        if not is_host and role_in_lounge == "host":
            role_in_lounge = "co_dj"

        created_dt = _to_utc(lg.created_at)
        ended_dt = _to_utc(lg.ended_at)
        duration_sec: Optional[int] = None
        if created_dt is not None and ended_dt is not None and ended_dt >= created_dt:
            duration_sec = _floor_duration_seconds(created_dt, ended_dt)

        is_member = uid in active_users
        # Mirrors POST /api/v1/lounges/join/{inviteCode} (join_lounge_by_invite_code), which Quick Rejoin
        # calls first: lock (403) and capacity (409) apply to non-members; the owning Host is always a member.
        lounge_is_full = (not is_member) and (not is_host) and len(active_users) >= int(lg.max_participants)
        can_rejoin = lg.status in ("live", "scheduled") and (
            is_host
            or (
                uid not in removed_users
                and not lounge_is_full
                and (not bool(lg.is_locked) or is_member or current_user.role == "admin")
            )
        )
        host_obj = hosts_by_id.get(lg.host_user_id)
        host_display = host_obj.display_name if host_obj else f"Host {lg.host_user_id}"
        curr_track = lg.current_track

        item = DashboardLoungeItemSchema(
            loungeId=lg.id,
            inviteCode=lg.invite_code,
            vibeProfile=lg.vibe_profile,
            status=lg.status,
            hostUserId=lg.host_user_id,
            hostDisplayName=host_display,
            roleInLounge=role_in_lounge,
            participantCount=len(active_users),
            peakParticipants=max(1, int(lg.peak_participants or 1)),
            currentTrackId=lg.current_track_id,
            currentTrackTitle=curr_track.title if curr_track else None,
            createdAt=format_iso_utc(lg.created_at) or "",
            endedAt=format_iso_utc(lg.ended_at),
            durationSeconds=duration_sec,
            canRejoin=can_rejoin,
        )

        if is_host:
            hosted_items.append(item)
        else:
            attended_items.append(item)

        if can_rejoin:
            active_items.append(item)

    # Stable sort: 'live' first while preserving newest-first (created_at DESC) order from DB query
    active_items.sort(key=lambda x: 0 if x.status == "live" else 1)

    # 2. Aggregate Acoustic Taste Profile from current_user's listening interactions
    user_interactions = (
        await db.execute(
            select(Interaction)
            .where(Interaction.user_id == uid)
            .order_by(Interaction.created_at.asc(), Interaction.id.asc())
        )
    ).scalars().all()

    inter_track_ids = {i.track_id for i in user_interactions}
    tracks_by_id: Dict[str, Track] = {}
    if inter_track_ids:
        track_rows = (
            await db.execute(select(Track).where(Track.id.in_(list(inter_track_ids))))
        ).scalars().all()
        tracks_by_id = {t.id: t for t in track_rows}

    taste_profile = _compute_acoustic_taste_profile(user_interactions, tracks_by_id)

    # 3. Embed Module 13 personalized recommendations (skipped when the client fetches them itself)
    recommendation_items = []
    if include_recommendations:
        rec_response = await get_recommendations_for_user(
            db=db,
            current_user=current_user,
            limit=recommendation_limit,
        )
        recommendation_items = rec_response.recommendations

    return UserDashboardResponse(
        userId=current_user.id,
        displayName=current_user.display_name,
        role=current_user.role,
        attendedLounges=attended_items,
        hostedLounges=hosted_items,
        activeLounges=active_items,
        acousticTasteProfile=taste_profile,
        recommendations=recommendation_items,
    )
