import React, { useCallback, useEffect, useRef, useState } from 'react';
import httpClient from '../api/httpClient';
import { useAuth } from '../context/AuthContext';
import PastLoungesTable from '../components/dashboard/PastLoungesTable';
import RecommendationRail from '../components/dashboard/RecommendationRail';
import SessionAnalyticsModal from '../components/dashboard/SessionAnalyticsModal';
import TasteProfileCard, { normalizeTasteProfile } from '../components/dashboard/TasteProfileCard';

function normalizeLounge(raw) {
  if (!raw || typeof raw !== 'object' || !raw.loungeId) {
    return null;
  }
  return {
    loungeId: String(raw.loungeId),
    inviteCode: String(raw.inviteCode || ''),
    vibeProfile: String(raw.vibeProfile || 'DJ Lounge'),
    status: String(raw.status || 'ended'),
    hostUserId: String(raw.hostUserId || ''),
    hostDisplayName: String(raw.hostDisplayName || 'Unknown'),
    roleInLounge: String(raw.roleInLounge || 'listener'),
    participantCount: Number.isFinite(Number(raw.participantCount)) ? Number(raw.participantCount) : 0,
    peakParticipants: Number.isFinite(Number(raw.peakParticipants)) ? Number(raw.peakParticipants) : 1,
    currentTrackId: raw.currentTrackId || null,
    currentTrackTitle: raw.currentTrackTitle || null,
    createdAt: raw.createdAt || null,
    endedAt: raw.endedAt || null,
    durationSeconds:
      raw.durationSeconds === null || raw.durationSeconds === undefined
        ? null
        : Number.isFinite(Number(raw.durationSeconds))
          ? Number(raw.durationSeconds)
          : null,
    // Permission comes strictly from the backend; anything but boolean true is denied.
    canRejoin: raw.canRejoin === true,
  };
}

function normalizeLounges(list) {
  return Array.isArray(list) ? list.map(normalizeLounge).filter(Boolean) : [];
}

export function normalizeDashboardResponse(data) {
  if (!data || typeof data !== 'object' || !data.userId) {
    return null;
  }
  return {
    userId: String(data.userId),
    displayName: String(data.displayName || ''),
    role: String(data.role || ''),
    attendedLounges: normalizeLounges(data.attendedLounges),
    hostedLounges: normalizeLounges(data.hostedLounges),
    activeLounges: normalizeLounges(data.activeLounges),
    acousticTasteProfile: normalizeTasteProfile(data.acousticTasteProfile),
  };
}

export default function DashboardPage({ onEnterLounge = null }) {
  const { user } = useAuth();
  const userId = user?.id || null;

  const [dashboard, setDashboard] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null); // { userId, message } | null
  const [selectedAnalytics, setSelectedAnalytics] = useState(null); // { userId, loungeId } | null
  const [rejoining, setRejoining] = useState(null); // { userId, loungeId } | null
  const [rejoinError, setRejoinError] = useState(null); // { userId, message } | null
  const [tracksById, setTracksById] = useState({});

  const requestSeqRef = useRef(0);
  const tracksSeqRef = useRef(0);
  const inFlightRejoinRef = useRef(null);
  const isMountedRef = useRef(true);
  const activeUserIdRef = useRef(userId);
  activeUserIdRef.current = userId;

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      requestSeqRef.current += 1;
      tracksSeqRef.current += 1;
      inFlightRejoinRef.current = null;
    };
  }, []);

  // M3: Fetch the track catalog using the existing /api/v1/tracks pattern so
  // RecommendationRail receives real track durations (e.g. 220s -> 198s on Play).
  useEffect(() => {
    if (!userId) {
      return;
    }
    const seq = tracksSeqRef.current + 1;
    tracksSeqRef.current = seq;
    (async () => {
      try {
        const data = await httpClient.get('/api/v1/tracks');
        if (!isMountedRef.current || tracksSeqRef.current !== seq) {
          return;
        }
        const list = Array.isArray(data?.tracks) ? data.tracks : [];
        const map = {};
        for (const t of list) {
          if (t && t.trackId) {
            map[t.trackId] = t;
          }
        }
        setTracksById(map);
      } catch {
        // Non-blocking: RecommendationRail safely falls back if catalog is unavailable.
      }
    })();
  }, [userId]);

  const fetchDashboard = useCallback(async ({ silent = false } = {}) => {
    const seq = requestSeqRef.current + 1;
    requestSeqRef.current = seq;
    const targetUserId = activeUserIdRef.current;

    if (!targetUserId) {
      setDashboard(null);
      setError(null);
      setLoading(false);
      return;
    }

    if (!silent) {
      setLoading(true);
      setError(null);
    }
    try {
      // L3: Skip redundant recommendation computation here because RecommendationRail
      // owns /api/v1/recommendations fetching and interactive feedback.
      const data = await httpClient.get(
        '/api/v1/users/me/dashboard?includeRecommendations=false'
      );
      if (
        !isMountedRef.current ||
        requestSeqRef.current !== seq ||
        activeUserIdRef.current !== targetUserId
      ) {
        return;
      }
      const normalized = normalizeDashboardResponse(data);
      if (!normalized || normalized.userId !== targetUserId) {
        if (!silent) {
          setDashboard(null);
          setError({ userId: targetUserId, message: 'The dashboard response was malformed.' });
        }
        return;
      }
      setDashboard(normalized);
      setError(null);
    } catch (err) {
      if (
        !isMountedRef.current ||
        requestSeqRef.current !== seq ||
        activeUserIdRef.current !== targetUserId
      ) {
        return;
      }
      if (!silent) {
        setDashboard(null);
        setError({
          userId: targetUserId,
          message: err?.message || 'Failed to load your dashboard.',
        });
      }
    } finally {
      if (!silent && isMountedRef.current && requestSeqRef.current === seq) {
        setLoading(false);
      }
    }
  }, []);

  // Drop all account-scoped data the moment the authenticated user changes, then refetch.
  useEffect(() => {
    requestSeqRef.current += 1;
    inFlightRejoinRef.current = null;
    setDashboard(null);
    setError(null);
    setSelectedAnalytics(null);
    setRejoining(null);
    setRejoinError(null);
    fetchDashboard();
  }, [userId, fetchDashboard]);

  // M1: Call POST /api/v1/lounges/join/{inviteCode} before entering the War Room.
  const handleQuickRejoin = useCallback(
    async (lounge) => {
      if (!lounge || lounge.canRejoin !== true || lounge.status === 'ended') {
        return;
      }
      const inviteCode = String(lounge.inviteCode || '').trim();
      const submitUserId = activeUserIdRef.current;
      if (!inviteCode || !submitUserId) {
        return;
      }
      if (inFlightRejoinRef.current !== null) {
        return;
      }

      const token = Symbol('quick-rejoin');
      inFlightRejoinRef.current = token;
      setRejoining({ userId: submitUserId, loungeId: lounge.loungeId });
      setRejoinError(null);

      try {
        const joined = await httpClient.post(
          `/api/v1/lounges/join/${encodeURIComponent(inviteCode)}`
        );
        if (
          !isMountedRef.current ||
          inFlightRejoinRef.current !== token ||
          activeUserIdRef.current !== submitUserId
        ) {
          return;
        }
        if (typeof onEnterLounge === 'function') {
          onEnterLounge(joined?.loungeId || lounge.loungeId);
        }
      } catch (err) {
        if (
          !isMountedRef.current ||
          inFlightRejoinRef.current !== token ||
          activeUserIdRef.current !== submitUserId
        ) {
          return;
        }
        setRejoinError({
          userId: submitUserId,
          message: err?.message || 'Unable to rejoin this lounge.',
        });
      } finally {
        if (inFlightRejoinRef.current === token) {
          inFlightRejoinRef.current = null;
          if (isMountedRef.current && activeUserIdRef.current === submitUserId) {
            setRejoining(null);
          }
        }
      }
    },
    [onEnterLounge]
  );

  const handleInspectAnalytics = useCallback(
    (loungeId) => {
      if (!userId || !loungeId) {
        return;
      }
      setSelectedAnalytics({ userId, loungeId });
    },
    [userId]
  );

  const handleRailInteractionRecorded = useCallback(() => {
    fetchDashboard({ silent: true });
  }, [fetchDashboard]);

  // M2: Gate ALL account-scoped state by current userId during render so switching
  // accounts can never expose the previous user's data or modal on the first render.
  const visibleDashboard =
    userId && dashboard && dashboard.userId === userId ? dashboard : null;
  const visibleError = userId && error && error.userId === userId ? error.message : null;
  const visibleRejoinError =
    userId && rejoinError && rejoinError.userId === userId ? rejoinError.message : null;
  const visibleRejoiningLoungeId =
    userId && rejoining && rejoining.userId === userId ? rejoining.loungeId : null;
  const visibleAnalyticsLoungeId =
    userId && selectedAnalytics && selectedAnalytics.userId === userId
      ? selectedAnalytics.loungeId
      : null;

  const hasAnyLounge =
    visibleDashboard !== null &&
    visibleDashboard.activeLounges.length +
      visibleDashboard.hostedLounges.length +
      visibleDashboard.attendedLounges.length >
      0;

  return (
    <div data-testid="dashboard-page">
      <div
        className="card"
        style={{
          marginBottom: '1.35rem',
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'flex-end',
          flexWrap: 'wrap',
          gap: '1rem',
        }}
      >
        <div>
          <h2 style={{ margin: '0 0 0.25rem 0' }}>
            {visibleDashboard && visibleDashboard.displayName
              ? `${visibleDashboard.displayName}'s Dashboard`
              : 'Your Dashboard'}
          </h2>
          <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: '0.88rem' }}>
            Lounge history, your acoustic taste profile, quick rejoin for live rooms, and per-session
            analytics reconciled with the event log.
          </p>
        </div>
        <button
          type="button"
          className="btn btn-secondary"
          data-testid="dashboard-refresh"
          onClick={() => fetchDashboard()}
          disabled={loading}
        >
          {loading ? 'Loading...' : 'Refresh'}
        </button>
      </div>

      {visibleRejoinError && (
        <div
          className="alert-banner alert-error"
          role="alert"
          data-testid="dashboard-rejoin-error"
          style={{ marginBottom: '1rem' }}
        >
          {visibleRejoinError}
        </div>
      )}

      {visibleError ? (
        <div
          className="alert-banner alert-error"
          role="alert"
          data-testid="dashboard-error"
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            gap: '0.75rem',
            flexWrap: 'wrap',
          }}
        >
          <span>{visibleError}</span>
          <button
            type="button"
            className="btn btn-secondary"
            data-testid="dashboard-retry"
            onClick={() => fetchDashboard()}
            style={{ fontSize: '0.8rem', padding: '0.35rem 0.75rem' }}
          >
            Retry
          </button>
        </div>
      ) : loading || !visibleDashboard ? (
        <div
          className="card"
          data-testid="dashboard-loading"
          style={{ textAlign: 'center', padding: '2.5rem', color: 'var(--text-secondary)' }}
        >
          Loading your dashboard...
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
          {!hasAnyLounge && (
            <div
              className="card"
              data-testid="dashboard-empty"
              style={{ textAlign: 'center', padding: '1.5rem', color: 'var(--text-secondary)' }}
            >
              You have not hosted or joined any DJ Lounges yet. Create or join one from the DJ Lounge
              Lobby and it will appear here.
            </div>
          )}

          <TasteProfileCard profile={visibleDashboard.acousticTasteProfile} />

          <PastLoungesTable
            title="Active Lounges — Quick Rejoin"
            testId="dashboard-active-lounges"
            lounges={visibleDashboard.activeLounges}
            emptyMessage="No active lounges to rejoin right now."
            onQuickRejoin={handleQuickRejoin}
            onInspectAnalytics={handleInspectAnalytics}
            rejoiningLoungeId={visibleRejoiningLoungeId}
          />

          <PastLoungesTable
            title="Hosted Lounges"
            testId="dashboard-hosted-lounges"
            lounges={visibleDashboard.hostedLounges}
            emptyMessage="You have not hosted any lounges yet."
            onQuickRejoin={handleQuickRejoin}
            onInspectAnalytics={handleInspectAnalytics}
            rejoiningLoungeId={visibleRejoiningLoungeId}
          />

          <PastLoungesTable
            title="Attended Lounges"
            testId="dashboard-attended-lounges"
            lounges={visibleDashboard.attendedLounges}
            emptyMessage="You have not attended any lounges yet."
            onQuickRejoin={handleQuickRejoin}
            onInspectAnalytics={handleInspectAnalytics}
            rejoiningLoungeId={visibleRejoiningLoungeId}
          />

          <RecommendationRail
            key={`rail-${visibleDashboard.userId}`}
            limit={5}
            userId={visibleDashboard.userId}
            tracksById={tracksById}
            onInteractionRecorded={handleRailInteractionRecorded}
          />
        </div>
      )}

      {visibleAnalyticsLoungeId && userId && (
        <SessionAnalyticsModal
          key={`${userId}:${visibleAnalyticsLoungeId}`}
          loungeId={visibleAnalyticsLoungeId}
          onClose={() => setSelectedAnalytics(null)}
        />
      )}
    </div>
  );
}
