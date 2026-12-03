/**
 * Soundclash Queue Battle Arena Panel (Module 12 Phase 3 — REQ-022, REQ-038, REQ-042, REQ-065, REQ-066, REQ-070).
 *
 * Consumes authoritative Soundclash state from the single shared War Room `useLoungeWebSocket`
 * connection and coordinates battle opening, staging, voting, and resolution with Module 12
 * backend REST & WebSocket endpoints while enforcing lounge-scoped RBAC.
 */

import React, { useEffect, useMemo, useRef, useState } from 'react';
import httpClient from '../../api/httpClient';

const EMPTY_SOUNDCLASH_STATE = Object.freeze({
  active: false,
  battleId: null,
  candidates: [],
  votes: {},
  closesAt: null,
});

const COLORS = {
  bgDeep: '#080D0B',
  bgCard: '#111916',
  bgElevated: '#17231E',
  borderSubtle: '#26332D',
  accentGreen: '#1ED760',
  accentAi: '#9B8AFB',
  accentCyan: '#00E5FF',
  accentAmber: '#F59E0B',
  accentOrange: '#F97316',
  accentDanger: '#EF4444',
  textPrimary: '#F8FAFC',
  textSecondary: '#94A3B8',
};

export const MIN_CANDIDATES = 2;
export const MAX_CANDIDATES = 4;
export const MIN_DURATION_SECONDS = 5;
export const MAX_DURATION_SECONDS = 300;
export const DEFAULT_DURATION_SECONDS = 30;
const DURATION_PRESETS = [15, 30, 60];

export const SOUNDCLASH_VOTE_ERROR_CODES = new Set([
  'BATTLE_CLOSED',
  'BATTLE_NOT_FOUND',
  'INVALID_CANDIDATE',
  'MUTATIONS_FROZEN',
  'LOUNGE_ENDED',
  'SOUNDCLASH_DISABLED',
  'USER_REMOVED',
  'NOT_LOUNGE_MEMBER',
  'PERSISTENCE_FAILED',
  'INTERNAL_ERROR',
  'INVALID_PAYLOAD',
  'FORBIDDEN',
  'SEND_FAILED',
]);

/**
 * Removes the currently playing track (plus duplicates/blanks) from a candidate selection list.
 */
export function pruneSelectedCandidates(candidateIds = [], currentTrackId = null) {
  if (!Array.isArray(candidateIds)) {
    return [];
  }
  const seen = new Set();
  const pruned = [];
  candidateIds.forEach((id) => {
    if (typeof id !== 'string') {
      return;
    }
    const tid = id.trim();
    if (!tid || seen.has(tid)) {
      return;
    }
    if (currentTrackId && tid === currentTrackId) {
      return;
    }
    seen.add(tid);
    pruned.push(tid);
  });
  return pruned.slice(0, MAX_CANDIDATES);
}

/**
 * Returns true when a WebSocket `lounge.error` payload indicates a Soundclash vote rejection
 * that should roll back an optimistic local vote highlight.
 */
export function shouldRevertOptimisticVote(wsError) {
  if (!wsError || typeof wsError !== 'object') {
    return false;
  }
  if (typeof wsError.code === 'string' && SOUNDCLASH_VOTE_ERROR_CODES.has(wsError.code)) {
    return true;
  }
  return Boolean(wsError.message);
}

/**
 * Computes accurate winner banner & feedback copy respecting `spliced === false`
 * (when the winning track entered Now Playing mid-battle and was not duplicated into Next Up).
 */
export function getResolvedWinnerBannerCopy(resolvedBattle) {
  if (resolvedBattle && resolvedBattle.spliced === false) {
    return {
      heading: '🏆 Soundclash Winner (Already Playing)',
      feedback:
        'Soundclash resolved — winner is already playing in Now Playing (not duplicated into Next Up).',
    };
  }
  return {
    heading: '🏆 Soundclash Winner Locked Into Next Up #1',
    feedback: 'Soundclash resolved — winner locked into Next Up #1!',
  };
}

/**
 * Strictly lounge-scoped Soundclash controller check matching backend `_assert_battle_controller`.
 * Grants open/resolve control ONLY to global Admin, lounge Host, or lounge-scoped Co-DJ
 * (never grants control solely from a user's global `co_dj` role in an unrelated lounge).
 */
export function canUserControlSoundclash(lounge, currentUser) {
  if (!lounge || !currentUser || !currentUser.id) {
    return false;
  }
  if (currentUser.role === 'admin') {
    return true;
  }
  if (lounge.hostUserId && lounge.hostUserId === currentUser.id) {
    return true;
  }
  if (lounge.moderationState?.hostUserId && lounge.moderationState.hostUserId === currentUser.id) {
    return true;
  }
  const participantRoles = lounge.moderationState?.participantRoles;
  if (participantRoles && typeof participantRoles === 'object') {
    const scopedRole = participantRoles[currentUser.id];
    if (scopedRole === 'host' || scopedRole === 'co_dj') {
      return true;
    }
    if (scopedRole) {
      return false;
    }
  }
  const participant = (lounge.participants || []).find((p) => p.userId === currentUser.id);
  return Boolean(participant && (participant.role === 'host' || participant.role === 'co_dj'));
}

/**
 * Filters catalog tracks to unique eligible challenger candidates (excluding currently playing track).
 */
export function getEligibleCatalogTracks(catalogTracks = [], currentTrackId = null) {
  const seen = new Set();
  const eligible = [];
  (Array.isArray(catalogTracks) ? catalogTracks : []).forEach((track) => {
    if (!track || !track.trackId) {
      return;
    }
    const tid = String(track.trackId).trim();
    if (!tid || seen.has(tid)) {
      return;
    }
    if (currentTrackId && tid === currentTrackId) {
      return;
    }
    seen.add(tid);
    eligible.push(track);
  });
  return eligible;
}

/**
 * Validates a 2–4 candidate selection before opening a Soundclash battle.
 */
export function validateCandidateSelection(candidateIds = [], currentTrackId = null) {
  const cleaned = [];
  const seen = new Set();

  (Array.isArray(candidateIds) ? candidateIds : []).forEach((id) => {
    if (typeof id === 'string') {
      const tid = id.trim();
      if (tid && !seen.has(tid)) {
        seen.add(tid);
        cleaned.push(tid);
      }
    }
  });

  if (currentTrackId && cleaned.includes(currentTrackId)) {
    return {
      valid: false,
      error: 'The currently playing track cannot be entered into a Soundclash battle.',
      cleaned,
    };
  }

  if (cleaned.length < MIN_CANDIDATES) {
    return {
      valid: false,
      error: `Select at least ${MIN_CANDIDATES} challenger tracks to launch a battle.`,
      cleaned,
    };
  }

  if (cleaned.length > MAX_CANDIDATES) {
    return {
      valid: false,
      error: `A Soundclash battle allows at most ${MAX_CANDIDATES} challenger tracks.`,
      cleaned,
    };
  }

  return { valid: true, error: null, cleaned };
}

/**
 * Formats remaining milliseconds as MM:SS (clamped at 00:00).
 */
export function formatCountdown(remainingMs) {
  const numeric = Number(remainingMs);
  if (!Number.isFinite(numeric) || numeric <= 0) {
    return '00:00';
  }
  const totalSeconds = Math.ceil(numeric / 1000);
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

/**
 * Computes normalized tally rows, vote percentages, leader badges, and tie status.
 */
export function computeSoundclashTally(candidates = [], votes = {}) {
  const safeCandidates = Array.isArray(candidates) ? candidates : [];
  const safeVotes = votes && typeof votes === 'object' ? votes : {};

  let totalVotes = 0;
  let maxVotes = 0;
  const counts = safeCandidates.map((trackId) => {
    const raw = Number(safeVotes[trackId]);
    const count = Number.isFinite(raw) && raw >= 0 ? Math.round(raw) : 0;
    totalVotes += count;
    if (count > maxVotes) {
      maxVotes = count;
    }
    return { trackId, votes: count };
  });

  const topTrackIds =
    counts.length > 0 ? counts.filter((c) => c.votes === maxVotes).map((c) => c.trackId) : [];
  const isTied = topTrackIds.length > 1;

  const rows = counts.map((item) => {
    const percentage = totalVotes > 0 ? Math.round((item.votes / totalVotes) * 100) : 0;
    const isLeader = totalVotes > 0 && item.votes === maxVotes;
    return {
      trackId: item.trackId,
      votes: item.votes,
      percentage,
      isLeader,
    };
  });

  return {
    totalVotes,
    maxVotes,
    topTrackIds,
    isTied,
    rows,
  };
}

export default function SoundclashArenaPanel({
  loungeId,
  lounge,
  currentUser = null,
  soundclash = EMPTY_SOUNDCLASH_STATE,
  lastResolvedBattle = null,
  nowPlaying = null,
  catalogTracks = [],
  trackLookup = {},
  connectionStatus = 'idle',
  isMutationsFrozen = false,
  wsError = null,
  onVoteSoundclash = null,
  onBattleActionComplete = null,
  onReconnect = null,
  nowMs = null,
}) {
  const effectiveSoundclash = soundclash || EMPTY_SOUNDCLASH_STATE;
  const isActive = Boolean(effectiveSoundclash.active && effectiveSoundclash.battleId);
  const isEnabled = lounge?.settings?.soundclashEnabled !== false;
  const isEnded = lounge?.status === 'ended';
  const canControl = canUserControlSoundclash(lounge, currentUser);
  const currentTrackId = nowPlaying?.trackId || lounge?.currentTrackId || null;

  const [selectedCandidates, setSelectedCandidates] = useState(() =>
    !isActive && Array.isArray(effectiveSoundclash.candidates)
      ? pruneSelectedCandidates(effectiveSoundclash.candidates, currentTrackId)
      : []
  );
  const [durationSeconds, setDurationSeconds] = useState(DEFAULT_DURATION_SECONDS);
  const [searchTerm, setSearchTerm] = useState('');
  const [stageTrackId, setStageTrackId] = useState('');
  const [tieBreakTrackId, setTieBreakTrackId] = useState('');
  const [myVoteTrackId, setMyVoteTrackId] = useState(null);
  const [localResolved, setLocalResolved] = useState(null);
  const [localStagedCandidates, setLocalStagedCandidates] = useState([]);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState(null);
  const [actionFeedback, setActionFeedback] = useState(null);
  const [tickNowMs, setTickNowMs] = useState(() =>
    typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now()
  );
  const pendingVoteRef = useRef(null);
  const prevLoungeIdRef = useRef(loungeId);

  // Reset all panel-local state when switching between lounges
  useEffect(() => {
    if (prevLoungeIdRef.current === loungeId) {
      return;
    }
    prevLoungeIdRef.current = loungeId;
    setSelectedCandidates([]);
    setDurationSeconds(DEFAULT_DURATION_SECONDS);
    setSearchTerm('');
    setStageTrackId('');
    setTieBreakTrackId('');
    setMyVoteTrackId(null);
    setLocalResolved(null);
    setLocalStagedCandidates([]);
    setBusy(false);
    setActionError(null);
    setActionFeedback(null);
    pendingVoteRef.current = null;
  }, [loungeId]);

  // Reset per-battle local selections when active battle changes
  useEffect(() => {
    setMyVoteTrackId(null);
    setTieBreakTrackId('');
    setActionError(null);
    pendingVoteRef.current = null;
    if (isActive) {
      setLocalResolved(null);
      setLocalStagedCandidates([]);
    }
  }, [effectiveSoundclash.battleId, isActive]);

  // Prune currentTrackId from selected candidates whenever Now Playing advances
  useEffect(() => {
    if (!currentTrackId) {
      return;
    }
    setSelectedCandidates((prev) => pruneSelectedCandidates(prev, currentTrackId));
    setStageTrackId((prev) => (prev === currentTrackId ? '' : prev));
  }, [currentTrackId]);

  // Clear pending optimistic vote marker only when actual tally values change for the active battle
  const votesSignature = JSON.stringify(effectiveSoundclash.votes || {});
  useEffect(() => {
    if (
      pendingVoteRef.current &&
      isActive &&
      pendingVoteRef.current.battleId === effectiveSoundclash.battleId &&
      pendingVoteRef.current.votesSignature !== votesSignature
    ) {
      pendingVoteRef.current = null;
    }
  }, [votesSignature, effectiveSoundclash.battleId, isActive]);

  // Revert optimistic WS vote highlight and surface backend error if server rejects the vote
  useEffect(() => {
    if (!wsError || !pendingVoteRef.current) {
      return;
    }
    if (shouldRevertOptimisticVote(wsError)) {
      const previousVote = pendingVoteRef.current.previousTrackId ?? null;
      pendingVoteRef.current = null;
      setMyVoteTrackId(previousVote);
      setActionError(wsError.message || wsError.code || 'Soundclash vote was rejected.');
    }
  }, [wsError]);

  // Pre-populate opener selection with staged candidates when idle
  useEffect(() => {
    if (!isActive && Array.isArray(effectiveSoundclash.candidates) && effectiveSoundclash.candidates.length > 0) {
      const staged = pruneSelectedCandidates(effectiveSoundclash.candidates, currentTrackId);
      setSelectedCandidates((prev) => (prev.length === 0 ? staged : prev));
    }
  }, [isActive, effectiveSoundclash.candidates, currentTrackId]);

  // Smooth countdown timer while a battle is active
  useEffect(() => {
    if (!isActive || !effectiveSoundclash.closesAt || typeof nowMs === 'number') {
      return undefined;
    }
    setTickNowMs(Date.now());
    const interval = setInterval(() => {
      setTickNowMs(Date.now());
    }, 250);
    return () => clearInterval(interval);
  }, [isActive, effectiveSoundclash.closesAt, nowMs]);

  const referenceNowMs =
    typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : tickNowMs;
  const remainingMs =
    isActive && effectiveSoundclash.closesAt
      ? Math.max(0, effectiveSoundclash.closesAt - referenceNowMs)
      : 0;
  const isUrgentCountdown = isActive && remainingMs > 0 && remainingMs <= 10000;
  const isResolvingAtZero = isActive && effectiveSoundclash.closesAt !== null && remainingMs === 0;

  const eligibleCatalog = useMemo(
    () => getEligibleCatalogTracks(catalogTracks, currentTrackId),
    [catalogTracks, currentTrackId]
  );

  const filteredCatalog = useMemo(() => {
    const q = searchTerm.trim().toLowerCase();
    if (!q) {
      return eligibleCatalog;
    }
    return eligibleCatalog.filter((t) => {
      const hay = `${t.title || ''} ${t.artist || ''} ${t.camelotKey || ''} ${t.trackId || ''}`.toLowerCase();
      return hay.includes(q);
    });
  }, [eligibleCatalog, searchTerm]);

  const stagedList = useMemo(() => {
    if (isActive) {
      return [];
    }
    if (localStagedCandidates.length > 0) {
      return localStagedCandidates;
    }
    return Array.isArray(effectiveSoundclash.candidates) ? effectiveSoundclash.candidates : [];
  }, [isActive, localStagedCandidates, effectiveSoundclash.candidates]);

  const tally = useMemo(
    () => computeSoundclashTally(effectiveSoundclash.candidates, effectiveSoundclash.votes),
    [effectiveSoundclash.candidates, effectiveSoundclash.votes]
  );

  const effectiveResolved = !isActive ? lastResolvedBattle || localResolved : null;
  const isConnected = connectionStatus === 'connected';
  const isReconnecting = connectionStatus === 'reconnecting';
  const isDisconnected = connectionStatus === 'disconnected' || connectionStatus === 'error';

  const isVoteDisabled =
    !isActive ||
    !isEnabled ||
    isEnded ||
    isMutationsFrozen ||
    !isConnected ||
    busy ||
    isResolvingAtZero;

  const candidateValidation = validateCandidateSelection(selectedCandidates, currentTrackId);

  const resolveTrackLabel = (trackId) => {
    const meta = trackLookup?.[trackId] || eligibleCatalog.find((t) => t.trackId === trackId);
    if (!meta) {
      return {
        title: trackId,
        artist: 'Catalog Challenger',
        metaLine: trackId,
      };
    }
    const parts = [];
    if (meta.artist) parts.push(meta.artist);
    if (meta.bpm !== undefined && meta.bpm !== null) parts.push(`${meta.bpm} BPM`);
    if (meta.camelotKey) parts.push(`Key ${meta.camelotKey}`);
    return {
      title: meta.title || trackId,
      artist: meta.artist || '',
      metaLine: parts.join(' • ') || trackId,
    };
  };

  const toggleCandidate = (trackId) => {
    setActionError(null);
    setActionFeedback(null);
    setSelectedCandidates((prev) => {
      if (prev.includes(trackId)) {
        return prev.filter((id) => id !== trackId);
      }
      if (prev.length >= MAX_CANDIDATES) {
        return prev;
      }
      return [...prev, trackId];
    });
  };

  const handleOpenBattle = async () => {
    setActionError(null);
    setActionFeedback(null);
    const check = validateCandidateSelection(selectedCandidates, currentTrackId);
    if (!check.valid) {
      setActionError(check.error);
      return;
    }
    const parsedDuration = Math.round(Number(durationSeconds));
    if (
      !Number.isFinite(parsedDuration) ||
      parsedDuration < MIN_DURATION_SECONDS ||
      parsedDuration > MAX_DURATION_SECONDS
    ) {
      setActionError(
        `Duration must be between ${MIN_DURATION_SECONDS} and ${MAX_DURATION_SECONDS} seconds.`
      );
      return;
    }

    setBusy(true);
    try {
      await httpClient.post(`/api/v1/lounges/${loungeId}/soundclash/open`, {
        candidateTrackIds: check.cleaned,
        durationSeconds: parsedDuration,
      });
      setActionFeedback('Soundclash battle launched — crowd voting is LIVE!');
      setSelectedCandidates([]);
      setLocalStagedCandidates([]);
      if (onBattleActionComplete) {
        await onBattleActionComplete();
      }
    } catch (err) {
      setActionError(err.message || 'Failed to open Soundclash battle.');
    } finally {
      setBusy(false);
    }
  };

  const handleStageCandidate = async () => {
    if (!stageTrackId) {
      return;
    }
    setBusy(true);
    setActionError(null);
    setActionFeedback(null);
    try {
      const res = await httpClient.post(`/api/v1/lounges/${loungeId}/soundclash/submit`, {
        trackId: stageTrackId,
      });
      if (Array.isArray(res?.candidateTrackIds)) {
        setLocalStagedCandidates(res.candidateTrackIds);
      }
      setStageTrackId('');
      setActionFeedback('Challenger staged for the next Soundclash battle.');
      if (onBattleActionComplete) {
        await onBattleActionComplete();
      }
    } catch (err) {
      setActionError(err.message || 'Failed to submit Soundclash challenger.');
    } finally {
      setBusy(false);
    }
  };

  const handleVote = async (trackId) => {
    if (!isActive || !effectiveSoundclash.battleId) {
      return;
    }
    setActionError(null);
    setActionFeedback(null);
    const previousVote = myVoteTrackId;

    if (typeof onVoteSoundclash === 'function' && isConnected) {
      const sent = onVoteSoundclash(effectiveSoundclash.battleId, trackId);
      if (sent) {
        pendingVoteRef.current = {
          previousTrackId: previousVote,
          attemptedTrackId: trackId,
          battleId: effectiveSoundclash.battleId,
          votesSignature,
        };
        setMyVoteTrackId(trackId);
        return;
      }
      // If mutations are frozen, let the WS guard error surface without attempting a doomed REST call
      if (isMutationsFrozen) {
        return;
      }
    }

    setBusy(true);
    try {
      const res = await httpClient.post(
        `/api/v1/lounges/${loungeId}/soundclash/${effectiveSoundclash.battleId}/vote`,
        { trackId }
      );
      pendingVoteRef.current = null;
      setMyVoteTrackId(res?.trackId || trackId);
    } catch (err) {
      pendingVoteRef.current = null;
      setMyVoteTrackId(previousVote);
      setActionError(err.message || 'Failed to submit Soundclash vote.');
    } finally {
      setBusy(false);
    }
  };

  const handleResolveBattle = async () => {
    if (!isActive || !effectiveSoundclash.battleId) {
      return;
    }
    setBusy(true);
    setActionError(null);
    setActionFeedback(null);
    try {
      const payload = tieBreakTrackId ? { tieBreakTrackId } : {};
      const res = await httpClient.post(
        `/api/v1/lounges/${loungeId}/soundclash/${effectiveSoundclash.battleId}/resolve`,
        payload
      );
      const resolvedRecord = {
        battleId: res?.battleId || effectiveSoundclash.battleId,
        winningTrackId: res?.winningTrackId || null,
        votes: res?.votes || {},
        tieBrokenBy: res?.tieBrokenBy || null,
        spliced: res?.spliced !== false,
        announcement: res?.announcement || null,
        resolvedAt: Date.now(),
      };
      setLocalResolved(resolvedRecord);
      setActionFeedback(getResolvedWinnerBannerCopy(resolvedRecord).feedback);
      if (onBattleActionComplete) {
        await onBattleActionComplete();
      }
    } catch (err) {
      setActionError(err.message || 'Failed to resolve Soundclash battle.');
    } finally {
      setBusy(false);
    }
  };

  const renderStatusPill = () => {
    if (isEnded) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.accentDanger,
            background: 'rgba(239, 68, 68, 0.12)',
            borderColor: 'rgba(239, 68, 68, 0.35)',
            fontSize: '0.72rem',
          }}
          data-testid="soundclash-status-pill"
        >
          ● SESSION ENDED
        </span>
      );
    }
    if (!isEnabled) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.textSecondary,
            borderColor: COLORS.borderSubtle,
            fontSize: '0.72rem',
          }}
          data-testid="soundclash-status-pill"
        >
          ● DISABLED
        </span>
      );
    }
    if (isActive) {
      return (
        <span
          className="pill"
          style={{
            color: isUrgentCountdown ? COLORS.accentAmber : COLORS.accentGreen,
            background: isUrgentCountdown
              ? 'rgba(245, 158, 11, 0.14)'
              : 'rgba(30, 215, 96, 0.14)',
            borderColor: isUrgentCountdown
              ? 'rgba(245, 158, 11, 0.45)'
              : 'rgba(30, 215, 96, 0.4)',
            fontSize: '0.72rem',
          }}
          data-testid="soundclash-status-pill"
        >
          ● BATTLE LIVE
        </span>
      );
    }
    if (stagedList.length > 0) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.accentAi,
            background: 'rgba(155, 138, 251, 0.14)',
            borderColor: 'rgba(155, 138, 251, 0.4)',
            fontSize: '0.72rem',
          }}
          data-testid="soundclash-status-pill"
        >
          ● STAGING ({stagedList.length}/{MAX_CANDIDATES})
        </span>
      );
    }
    if (effectiveResolved?.winningTrackId) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.accentGreen,
            background: 'rgba(30, 215, 96, 0.12)',
            borderColor: 'rgba(30, 215, 96, 0.35)',
            fontSize: '0.72rem',
          }}
          data-testid="soundclash-status-pill"
        >
          ● WINNER LOCKED
        </span>
      );
    }
    return (
      <span
        className="pill"
        style={{
          color: COLORS.textSecondary,
          borderColor: COLORS.borderSubtle,
          fontSize: '0.72rem',
        }}
        data-testid="soundclash-status-pill"
      >
        ● STANDBY
      </span>
    );
  };

  return (
    <section
      className="card"
      aria-label="Soundclash Queue Battle Arena"
      style={{
        background: COLORS.bgCard,
        border: `1px solid ${isActive ? 'rgba(30, 215, 96, 0.45)' : COLORS.borderSubtle}`,
        borderRadius: '12px',
        display: 'flex',
        flexDirection: 'column',
        gap: '0.85rem',
      }}
      data-testid="soundclash-arena-panel"
    >
      {/* Header Row */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '0.5rem',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.55rem' }}>
          <span
            aria-hidden="true"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              width: '28px',
              height: '28px',
              borderRadius: '8px',
              background: isActive
                ? 'rgba(30, 215, 96, 0.18)'
                : 'rgba(155, 138, 251, 0.16)',
              border: `1px solid ${
                isActive ? 'rgba(30, 215, 96, 0.45)' : 'rgba(155, 138, 251, 0.45)'
              }`,
              color: isActive ? COLORS.accentGreen : COLORS.accentAi,
              fontSize: '0.78rem',
              fontWeight: 800,
            }}
          >
            VS
          </span>
          <div>
            <h3 style={{ margin: 0, color: COLORS.textPrimary, fontSize: '1.05rem' }}>
              Soundclash Arena
            </h3>
            <div style={{ fontSize: '0.74rem', color: COLORS.textSecondary }}>
              Crowd battle for Next Up Slot #1
            </div>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
          {isActive && (
            <span
              className="pill"
              style={{
                fontFamily: 'monospace',
                fontSize: '0.82rem',
                color: isResolvingAtZero
                  ? COLORS.accentAi
                  : isUrgentCountdown
                  ? COLORS.accentAmber
                  : COLORS.accentCyan,
                borderColor: isUrgentCountdown
                  ? 'rgba(245, 158, 11, 0.5)'
                  : 'rgba(0, 229, 255, 0.4)',
                background: COLORS.bgDeep,
              }}
              data-testid="soundclash-countdown"
            >
              ⏱ {isResolvingAtZero ? 'Resolving...' : formatCountdown(remainingMs)}
            </span>
          )}
          {renderStatusPill()}
        </div>
      </div>

      {/* Reconnect / Disconnected Notice */}
      {isReconnecting && (
        <div
          role="status"
          style={{
            padding: '0.55rem 0.75rem',
            borderRadius: '8px',
            background: 'rgba(249, 115, 22, 0.1)',
            border: '1px solid rgba(249, 115, 22, 0.35)',
            color: '#FDBA74',
            fontSize: '0.8rem',
          }}
          data-testid="soundclash-connection-notice"
        >
          Reconnecting to live Soundclash vote stream (15s grace)...
        </div>
      )}

      {isDisconnected && (
        <div
          role="status"
          style={{
            padding: '0.55rem 0.75rem',
            borderRadius: '8px',
            background: 'rgba(239, 68, 68, 0.1)',
            border: '1px solid rgba(239, 68, 68, 0.35)',
            color: '#FCA5A5',
            fontSize: '0.8rem',
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            gap: '0.5rem',
            flexWrap: 'wrap',
          }}
          data-testid="soundclash-connection-notice"
        >
          <span>Soundclash live voting paused while disconnected.</span>
          {typeof onReconnect === 'function' && (
            <button
              type="button"
              className="btn btn-secondary"
              style={{ padding: '0.25rem 0.6rem', fontSize: '0.75rem' }}
              onClick={onReconnect}
            >
              Reconnect
            </button>
          )}
        </div>
      )}

      {/* Frozen Mutations Notice */}
      {isMutationsFrozen && isEnabled && !isEnded && (
        <div
          role="status"
          style={{
            padding: '0.55rem 0.75rem',
            borderRadius: '8px',
            background: 'rgba(245, 158, 11, 0.12)',
            border: '1px solid rgba(245, 158, 11, 0.4)',
            color: '#FCD34D',
            fontSize: '0.78rem',
          }}
          data-testid="soundclash-frozen-notice"
        >
          🔒 Host disconnected — user voting and battle controls are frozen.
          {isActive ? ' Active countdown will still auto-resolve on expiry.' : ''}
        </div>
      )}

      {/* Error / Feedback Alerts */}
      {actionError && (
        <div className="alert-banner alert-error" role="alert" style={{ marginBottom: 0 }}>
          {actionError}
        </div>
      )}
      {actionFeedback && (
        <div className="alert-banner alert-success" role="status" style={{ marginBottom: 0 }}>
          {actionFeedback}
        </div>
      )}

      {/* Disabled / Ended Guard */}
      {!isEnabled ? (
        <div
          style={{
            padding: '0.9rem',
            borderRadius: '8px',
            background: COLORS.bgDeep,
            border: `1px solid ${COLORS.borderSubtle}`,
            color: COLORS.textSecondary,
            fontSize: '0.84rem',
          }}
          data-testid="soundclash-disabled-msg"
        >
          Soundclash Queue Battles are disabled for this DJ Lounge.
        </div>
      ) : isEnded ? (
        <div
          style={{
            padding: '0.9rem',
            borderRadius: '8px',
            background: COLORS.bgDeep,
            border: `1px solid ${COLORS.borderSubtle}`,
            color: COLORS.textSecondary,
            fontSize: '0.84rem',
          }}
          data-testid="soundclash-ended-msg"
        >
          This DJ Lounge session has ended. Soundclash Queue Battles are closed.
        </div>
      ) : isActive ? (
        /* ==================================================================
         * ACTIVE BATTLE ARENA (Live Tally, Countdown & Deduplicated Voting)
         * ================================================================== */
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
          <div
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              fontSize: '0.78rem',
              color: COLORS.textSecondary,
            }}
          >
            <span>
              Battle <code style={{ color: COLORS.textPrimary }}>{effectiveSoundclash.battleId}</code>
            </span>
            <span data-testid="soundclash-total-votes">
              {tally.totalVotes} {tally.totalVotes === 1 ? 'vote' : 'votes'} cast • 1 vote per listener
            </span>
          </div>

          <div
            style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem' }}
            data-testid="soundclash-candidates-list"
          >
            {tally.rows.map((row, idx) => {
              const label = resolveTrackLabel(row.trackId);
              const isSelected = myVoteTrackId === row.trackId;
              const barColor = row.isLeader
                ? 'linear-gradient(90deg, #16A34A 0%, #1ED760 100%)'
                : 'linear-gradient(90deg, #6366F1 0%, #9B8AFB 100%)';

              return (
                <div
                  key={row.trackId}
                  style={{
                    padding: '0.75rem 0.85rem',
                    borderRadius: '10px',
                    background: isSelected ? 'rgba(30, 215, 96, 0.08)' : COLORS.bgDeep,
                    border: `1px solid ${
                      isSelected
                        ? 'rgba(30, 215, 96, 0.55)'
                        : row.isLeader
                        ? 'rgba(30, 215, 96, 0.35)'
                        : COLORS.borderSubtle
                    }`,
                    display: 'flex',
                    flexDirection: 'column',
                    gap: '0.45rem',
                  }}
                  data-testid={`soundclash-candidate-${row.trackId}`}
                >
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      gap: '0.6rem',
                    }}
                  >
                    <div style={{ minWidth: 0, flex: 1 }}>
                      <div
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          gap: '0.4rem',
                          flexWrap: 'wrap',
                        }}
                      >
                        <span
                          style={{
                            fontFamily: 'monospace',
                            fontSize: '0.74rem',
                            color: COLORS.textSecondary,
                          }}
                        >
                          C{idx + 1}
                        </span>
                        <strong
                          style={{
                            fontSize: '0.9rem',
                            color: COLORS.textPrimary,
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                          }}
                        >
                          {label.title}
                        </strong>
                        {row.isLeader && (
                          <span
                            className="pill"
                            style={{
                              fontSize: '0.68rem',
                              padding: '0.1rem 0.45rem',
                              color: COLORS.accentGreen,
                              borderColor: 'rgba(30, 215, 96, 0.45)',
                              background: 'rgba(30, 215, 96, 0.12)',
                            }}
                          >
                            {tally.isTied ? 'TIED #1' : 'LEADING'}
                          </span>
                        )}
                        {isSelected && (
                          <span
                            className="pill"
                            style={{
                              fontSize: '0.68rem',
                              padding: '0.1rem 0.45rem',
                              color: COLORS.accentCyan,
                              borderColor: 'rgba(0, 229, 255, 0.45)',
                              background: 'rgba(0, 229, 255, 0.1)',
                            }}
                          >
                            YOUR VOTE
                          </span>
                        )}
                      </div>
                      <div
                        style={{
                          fontSize: '0.76rem',
                          color: COLORS.textSecondary,
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {label.metaLine}
                      </div>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
                      <span
                        className="pill"
                        style={{
                          fontFamily: 'monospace',
                          fontSize: '0.78rem',
                          color: row.votes > 0 ? COLORS.accentGreen : COLORS.textSecondary,
                          background: COLORS.bgElevated,
                        }}
                        data-testid={`soundclash-votes-${row.trackId}`}
                      >
                        {row.votes} ({row.percentage}%)
                      </span>

                      <button
                        type="button"
                        className={isSelected ? 'btn btn-primary' : 'btn btn-secondary'}
                        disabled={isVoteDisabled}
                        onClick={() => handleVote(row.trackId)}
                        style={{ padding: '0.32rem 0.7rem', fontSize: '0.78rem' }}
                        title={
                          isMutationsFrozen
                            ? 'Soundclash voting is frozen while Host is disconnected'
                            : !isConnected
                            ? 'Waiting for realtime connection...'
                            : isSelected
                            ? 'Your current Soundclash vote'
                            : myVoteTrackId
                            ? 'Switch your vote to this challenger'
                            : 'Vote for this challenger'
                        }
                        data-testid={`btn-soundclash-vote-${row.trackId}`}
                      >
                        {isSelected ? '✓ Voted' : myVoteTrackId ? 'Switch' : '⚡ Vote'}
                      </button>
                    </div>
                  </div>

                  {/* Vote Share Bar */}
                  <div className="metric-bar-track" style={{ background: COLORS.bgElevated }}>
                    <div
                      className="metric-bar-fill"
                      style={{
                        width: `${row.percentage}%`,
                        background: barColor,
                        transition: 'width 0.2s ease',
                      }}
                    />
                  </div>
                </div>
              );
            })}
          </div>

          {/* Host / Co-DJ / Admin Manual Resolution & Tie-Break Controls */}
          {canControl && (
            <div
              style={{
                paddingTop: '0.7rem',
                borderTop: `1px solid ${COLORS.borderSubtle}`,
                display: 'flex',
                flexWrap: 'wrap',
                justifyContent: 'space-between',
                alignItems: 'center',
                gap: '0.55rem',
              }}
              data-testid="soundclash-controller-resolve-bar"
            >
              {tally.isTied && tally.topTrackIds.length > 1 ? (
                <select
                  className="form-select"
                  value={tieBreakTrackId}
                  onChange={(e) => setTieBreakTrackId(e.target.value)}
                  disabled={busy || isMutationsFrozen}
                  aria-label="Optional Host tie-break track"
                  style={{ fontSize: '0.8rem', padding: '0.4rem 0.6rem', flex: '1 1 180px' }}
                  data-testid="soundclash-tiebreak-select"
                >
                  <option value="">Auto Acoustic Tie-Break</option>
                  {tally.topTrackIds.map((tid) => (
                    <option key={tid} value={tid}>
                      Tie-Break: {resolveTrackLabel(tid).title}
                    </option>
                  ))}
                </select>
              ) : (
                <span style={{ fontSize: '0.76rem', color: COLORS.textSecondary }}>
                  Host / Co-DJ control: close early or let countdown resolve automatically.
                </span>
              )}

              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || isMutationsFrozen}
                onClick={handleResolveBattle}
                style={{ padding: '0.4rem 0.8rem', fontSize: '0.8rem' }}
                data-testid="btn-soundclash-resolve"
              >
                {busy ? 'Resolving...' : 'Resolve Battle Now'}
              </button>
            </div>
          )}
        </div>
      ) : (
        /* ==================================================================
         * IDLE / RESOLVED BANNER + BATTLE OPENER (2–4 Candidates)
         * ================================================================== */
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.8rem' }}>
          {/* Latest Resolved Winner Banner */}
          {effectiveResolved?.winningTrackId && (
            <div
              style={{
                padding: '0.8rem 0.9rem',
                borderRadius: '10px',
                background: 'rgba(30, 215, 96, 0.1)',
                border: '1px solid rgba(30, 215, 96, 0.4)',
                display: 'flex',
                flexDirection: 'column',
                gap: '0.3rem',
              }}
              data-testid="soundclash-winner-banner"
            >
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  flexWrap: 'wrap',
                  gap: '0.4rem',
                }}
              >
                <span
                  style={{
                    fontSize: '0.74rem',
                    fontWeight: 700,
                    color: COLORS.accentGreen,
                    letterSpacing: '0.04em',
                    textTransform: 'uppercase',
                  }}
                >
                  {getResolvedWinnerBannerCopy(effectiveResolved).heading}
                </span>
                <span
                  style={{
                    fontFamily: 'monospace',
                    fontSize: '0.72rem',
                    color: COLORS.textSecondary,
                  }}
                >
                  {effectiveResolved.battleId}
                </span>
              </div>
              <strong style={{ fontSize: '0.94rem', color: COLORS.textPrimary }}>
                {resolveTrackLabel(effectiveResolved.winningTrackId).title}
              </strong>
              <div style={{ fontSize: '0.78rem', color: COLORS.textSecondary }}>
                {resolveTrackLabel(effectiveResolved.winningTrackId).metaLine}
                {effectiveResolved.votes &&
                effectiveResolved.votes[effectiveResolved.winningTrackId] !== undefined
                  ? ` • ${effectiveResolved.votes[effectiveResolved.winningTrackId]} winning vote(s)`
                  : ''}
              </div>
            </div>
          )}

          {/* Staged Challengers Chips (if any) */}
          {stagedList.length > 0 && (
            <div
              style={{
                padding: '0.65rem 0.75rem',
                borderRadius: '8px',
                background: COLORS.bgDeep,
                border: `1px solid ${COLORS.borderSubtle}`,
              }}
              data-testid="soundclash-staged-list"
            >
              <div style={{ fontSize: '0.74rem', color: COLORS.textSecondary, marginBottom: '0.4rem' }}>
                Staged Challengers ({stagedList.length}/{MAX_CANDIDATES}):
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem' }}>
                {stagedList.map((tid) => (
                  <span
                    key={tid}
                    className="pill"
                    style={{
                      fontSize: '0.75rem',
                      color: COLORS.accentAi,
                      borderColor: 'rgba(155, 138, 251, 0.4)',
                    }}
                  >
                    {resolveTrackLabel(tid).title}
                  </span>
                ))}
              </div>
            </div>
          )}

          {canControl ? (
            /* Host / Lounge Co-DJ / Admin 2–4 Candidate Battle Opener */
            <div
              style={{ display: 'flex', flexDirection: 'column', gap: '0.65rem' }}
              data-testid="soundclash-opener-form"
            >
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  flexWrap: 'wrap',
                  gap: '0.4rem',
                }}
              >
                <span style={{ fontSize: '0.82rem', fontWeight: 600, color: COLORS.textPrimary }}>
                  Select 2–4 Challenger Tracks
                </span>
                <span
                  className="pill"
                  style={{
                    fontSize: '0.74rem',
                    color: candidateValidation.valid ? COLORS.accentGreen : COLORS.textSecondary,
                    borderColor: candidateValidation.valid
                      ? 'rgba(30, 215, 96, 0.4)'
                      : COLORS.borderSubtle,
                  }}
                  data-testid="soundclash-selected-count"
                >
                  Selected: {selectedCandidates.length} / {MAX_CANDIDATES}
                </span>
              </div>

              <input
                type="text"
                className="form-input"
                value={searchTerm}
                onChange={(e) => setSearchTerm(e.target.value)}
                placeholder="Filter catalog tracks by title, artist, or key..."
                aria-label="Filter Soundclash candidate tracks"
                style={{ fontSize: '0.82rem', padding: '0.45rem 0.7rem' }}
              />

              {filteredCatalog.length === 0 ? (
                <div
                  style={{
                    padding: '0.75rem',
                    borderRadius: '8px',
                    background: COLORS.bgDeep,
                    border: `1px solid ${COLORS.borderSubtle}`,
                    fontSize: '0.8rem',
                    color: COLORS.textSecondary,
                  }}
                >
                  No eligible catalog tracks available to stage (currently playing track is excluded).
                </div>
              ) : (
                <div
                  style={{
                    maxHeight: '175px',
                    overflowY: 'auto',
                    display: 'flex',
                    flexDirection: 'column',
                    gap: '0.35rem',
                    padding: '0.4rem',
                    borderRadius: '8px',
                    background: COLORS.bgDeep,
                    border: `1px solid ${COLORS.borderSubtle}`,
                  }}
                  data-testid="soundclash-catalog-picker"
                >
                  {filteredCatalog.map((track) => {
                    const isPicked = selectedCandidates.includes(track.trackId);
                    const atCap = !isPicked && selectedCandidates.length >= MAX_CANDIDATES;
                    return (
                      <button
                        key={track.trackId}
                        type="button"
                        disabled={busy || isMutationsFrozen || atCap}
                        onClick={() => toggleCandidate(track.trackId)}
                        style={{
                          display: 'flex',
                          justifyContent: 'space-between',
                          alignItems: 'center',
                          gap: '0.5rem',
                          textAlign: 'left',
                          padding: '0.45rem 0.6rem',
                          borderRadius: '6px',
                          cursor: busy || isMutationsFrozen || atCap ? 'not-allowed' : 'pointer',
                          background: isPicked ? 'rgba(30, 215, 96, 0.14)' : COLORS.bgCard,
                          border: `1px solid ${
                            isPicked ? 'rgba(30, 215, 96, 0.5)' : COLORS.borderSubtle
                          }`,
                          color: COLORS.textPrimary,
                          opacity: atCap ? 0.45 : 1,
                        }}
                        data-testid={`btn-pick-candidate-${track.trackId}`}
                      >
                        <div style={{ minWidth: 0, flex: 1 }}>
                          <div
                            style={{
                              fontSize: '0.82rem',
                              fontWeight: 600,
                              whiteSpace: 'nowrap',
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                            }}
                          >
                            {isPicked ? '✓ ' : '+ '}
                            {track.title}
                          </div>
                          <div
                            style={{
                              fontSize: '0.72rem',
                              color: COLORS.textSecondary,
                              whiteSpace: 'nowrap',
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                            }}
                          >
                            {track.artist} • {track.bpm} BPM • Key {track.camelotKey}
                          </div>
                        </div>
                        <span
                          style={{
                            fontSize: '0.72rem',
                            fontFamily: 'monospace',
                            color: isPicked ? COLORS.accentGreen : COLORS.textSecondary,
                          }}
                        >
                          {isPicked ? 'PICKED' : 'ADD'}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}

              {/* Duration & Launch Row */}
              <div
                style={{
                  display: 'flex',
                  flexWrap: 'wrap',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  gap: '0.6rem',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: '0.35rem', flexWrap: 'wrap' }}>
                  <span style={{ fontSize: '0.76rem', color: COLORS.textSecondary }}>Timer:</span>
                  {DURATION_PRESETS.map((sec) => (
                    <button
                      key={sec}
                      type="button"
                      className={
                        Number(durationSeconds) === sec ? 'btn btn-primary' : 'btn btn-secondary'
                      }
                      style={{ padding: '0.25rem 0.5rem', fontSize: '0.74rem' }}
                      disabled={busy || isMutationsFrozen}
                      onClick={() => setDurationSeconds(sec)}
                    >
                      {sec}s
                    </button>
                  ))}
                  <input
                    type="number"
                    className="form-input"
                    min={MIN_DURATION_SECONDS}
                    max={MAX_DURATION_SECONDS}
                    value={durationSeconds}
                    onChange={(e) => setDurationSeconds(e.target.value)}
                    aria-label="Battle duration in seconds"
                    style={{ width: '68px', padding: '0.28rem 0.45rem', fontSize: '0.78rem' }}
                    data-testid="soundclash-duration-input"
                  />
                </div>

                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={busy || isMutationsFrozen || !candidateValidation.valid}
                  onClick={handleOpenBattle}
                  style={{ padding: '0.42rem 0.9rem', fontSize: '0.82rem' }}
                  data-testid="btn-soundclash-open"
                >
                  {busy ? 'Launching...' : '⚔ Launch Battle'}
                </button>
              </div>
            </div>
          ) : (
            /* Listener Idle Standby + Optional Challenger Submission */
            <div
              style={{
                padding: '0.85rem',
                borderRadius: '8px',
                background: COLORS.bgDeep,
                border: `1px solid ${COLORS.borderSubtle}`,
                display: 'flex',
                flexDirection: 'column',
                gap: '0.6rem',
              }}
              data-testid="soundclash-listener-standby"
            >
              <div style={{ fontSize: '0.82rem', color: COLORS.textSecondary }}>
                Waiting for the Host or Co-DJ to launch the next Soundclash Queue Battle. When a
                battle opens, vote here to crown Next Up #1.
              </div>

              {eligibleCatalog.length > 0 && stagedList.length < MAX_CANDIDATES && (
                <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
                  <select
                    className="form-select"
                    value={stageTrackId}
                    onChange={(e) => setStageTrackId(e.target.value)}
                    disabled={busy || isMutationsFrozen}
                    aria-label="Submit a Soundclash challenger track"
                    style={{ flex: '1 1 180px', fontSize: '0.8rem', padding: '0.4rem 0.6rem' }}
                    data-testid="soundclash-stage-select"
                  >
                    <option value="">Suggest a challenger track...</option>
                    {eligibleCatalog
                      .filter((t) => !stagedList.includes(t.trackId))
                      .map((t) => (
                        <option key={t.trackId} value={t.trackId}>
                          {t.title} — {t.artist} ({t.bpm} BPM)
                        </option>
                      ))}
                  </select>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    disabled={busy || isMutationsFrozen || !stageTrackId}
                    onClick={handleStageCandidate}
                    style={{ padding: '0.4rem 0.75rem', fontSize: '0.78rem' }}
                    data-testid="btn-soundclash-stage"
                  >
                    Stage Track
                  </button>
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
