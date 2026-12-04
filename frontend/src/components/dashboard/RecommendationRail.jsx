import React, { useCallback, useEffect, useRef, useState } from 'react';
import httpClient, { resolveAssetUrl } from '../../api/httpClient';
import { useAuth } from '../../context/AuthContext';

export const DEFAULT_RECOMMENDATION_LIMIT = 5;
export const DEFAULT_FALLBACK_DURATION_SECONDS = 180;

export function clampRecommendationLimit(limit) {
  const parsed = Number(limit);
  if (!Number.isFinite(parsed)) {
    return DEFAULT_RECOMMENDATION_LIMIT;
  }
  return Math.max(1, Math.min(50, Math.floor(parsed)));
}

export function formatMatchPercent(score) {
  const num = Number(score);
  if (!Number.isFinite(num)) {
    return 0;
  }
  const clamped = Math.max(0, Math.min(1, num));
  return Math.round(clamped * 100);
}

export function getColdStartMeta(coldStartMode) {
  switch (coldStartMode) {
    case 'user_cold_start':
      return {
        label: 'Cold-Start • Taste & Trends',
        shortLabel: 'User Cold-Start',
        color: 'var(--accent-cyan)',
        bg: 'rgba(0, 229, 255, 0.14)',
        border: 'rgba(0, 229, 255, 0.4)',
        isColdStart: true,
      };
    case 'track_cold_start':
      return {
        label: 'New Release • Acoustic Match',
        shortLabel: 'Track Cold-Start',
        color: '#c4b5fd',
        bg: 'rgba(139, 92, 246, 0.18)',
        border: 'rgba(139, 92, 246, 0.45)',
        isColdStart: true,
      };
    case 'user_and_track_cold_start':
      return {
        label: 'Cold-Start • New Release',
        shortLabel: 'Cold-Start',
        color: '#fbbf24',
        bg: 'rgba(245, 158, 11, 0.16)',
        border: 'rgba(245, 158, 11, 0.45)',
        isColdStart: true,
      };
    default:
      return {
        label: 'Hybrid Match',
        shortLabel: 'Hybrid',
        color: '#4ade80',
        bg: 'rgba(29, 185, 84, 0.15)',
        border: 'rgba(29, 185, 84, 0.4)',
        isColdStart: false,
      };
  }
}

export function normalizeRecommendationItem(raw) {
  if (!raw || typeof raw !== 'object' || !raw.trackId) {
    return null;
  }
  const acoustic = raw.acoustic && typeof raw.acoustic === 'object' ? raw.acoustic : {};
  const score = Number.isFinite(Number(raw.score)) ? Number(raw.score) : 0;
  const contentScore = Number.isFinite(Number(raw.contentScore)) ? Number(raw.contentScore) : 0;
  const collabScore = Number.isFinite(Number(raw.collabScore)) ? Number(raw.collabScore) : 0;

  return {
    trackId: String(raw.trackId).trim(),
    title: String(raw.title || raw.trackId),
    artist: String(raw.artist || 'Unknown Artist'),
    acoustic: {
      bpm: Number.isFinite(Number(acoustic.bpm)) ? Number(acoustic.bpm) : 0,
      camelotKey: String(acoustic.camelotKey || '--'),
      energy: Number.isFinite(Number(acoustic.energy)) ? Number(acoustic.energy) : 0,
      valence: Number.isFinite(Number(acoustic.valence)) ? Number(acoustic.valence) : 0,
    },
    score: Math.max(0, Math.min(1, score)),
    contentScore: Math.max(0, Math.min(1, contentScore)),
    collabScore: Math.max(0, Math.min(1, collabScore)),
    coldStartMode: String(raw.coldStartMode || 'none'),
    reason: String(raw.reason || 'Matched to your listening profile'),
  };
}

export function normalizeRecommendationsResponse(data) {
  const list = Array.isArray(data?.recommendations) ? data.recommendations : [];
  return list.map(normalizeRecommendationItem).filter(Boolean);
}

/**
 * Build a strict InteractionCreateRequest payload for POST /api/v1/interactions.
 * Outside a DJ Lounge, loungeId is omitted and coListenedWith is strictly [].
 */
export function buildRecommendationInteractionPayload({
  trackId,
  action,
  durationSeconds = DEFAULT_FALLBACK_DURATION_SECONDS,
}) {
  const cleanTrackId = String(trackId || '').trim();
  if (!cleanTrackId) {
    throw new Error('trackId is required to log an interaction.');
  }

  if (action === 'like') {
    return {
      trackId: cleanTrackId,
      playedSeconds: 0,
      completed: false,
      liked: true,
      coListenedWith: [],
    };
  }

  // 'play' logs a >= 80% completed listen (90% of track duration, strict integer >= 1)
  const rawDur = Number(durationSeconds);
  const safeDuration =
    Number.isFinite(rawDur) && rawDur > 0
      ? rawDur
      : DEFAULT_FALLBACK_DURATION_SECONDS;
  const playedSeconds = Math.max(1, Math.min(86400, Math.round(safeDuration * 0.9)));

  return {
    trackId: cleanTrackId,
    playedSeconds,
    completed: true,
    liked: false,
    coListenedWith: [],
  };
}

export default function RecommendationRail({
  limit = DEFAULT_RECOMMENDATION_LIMIT,
  refreshTrigger = 0,
  tracksById = null,
  onInspectTrack = null,
  onInteractionRecorded = null,
  userId = undefined,
}) {
  const auth = useAuth();
  const effectiveUserId = userId !== undefined ? userId : auth?.user?.id || null;
  const safeLimit = clampRecommendationLimit(limit);

  const [recommendations, setRecommendations] = useState([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState(null);
  const [actionError, setActionError] = useState(null);
  const [feedback, setFeedback] = useState(null);
  const [submittingKey, setSubmittingKey] = useState(null);
  const [previewTrack, setPreviewTrack] = useState(null);

  const requestSeqRef = useRef(0);
  const isMountedRef = useRef(true);
  const inFlightActionRef = useRef(null);
  const activeUserIdRef = useRef(effectiveUserId);
  activeUserIdRef.current = effectiveUserId;
  const lastFetchContextRef = useRef({ userId: null, limit: null, loadedOnce: false });

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      requestSeqRef.current += 1;
      inFlightActionRef.current = null;
    };
  }, []);

  // Reset all user-scoped state immediately when switching accounts so stale items never leak
  useEffect(() => {
    requestSeqRef.current += 1;
    inFlightActionRef.current = null;
    setRecommendations([]);
    setError(null);
    setActionError(null);
    setFeedback(null);
    setSubmittingKey(null);
    setPreviewTrack(null);
  }, [effectiveUserId]);

  const fetchRecommendations = useCallback(
    async ({ silent = false } = {}) => {
      const seq = requestSeqRef.current + 1;
      requestSeqRef.current = seq;
      const targetUserId = activeUserIdRef.current;

      if (!targetUserId) {
        setRecommendations([]);
        setLoading(false);
        setRefreshing(false);
        setError(null);
        return false;
      }

      if (silent) {
        setRefreshing(true);
      } else {
        setLoading(true);
      }
      setError(null);

      try {
        const data = await httpClient.get(`/api/v1/recommendations?limit=${safeLimit}`);
        if (!isMountedRef.current || requestSeqRef.current !== seq) {
          return false;
        }
        setRecommendations(normalizeRecommendationsResponse(data));
        return true;
      } catch (err) {
        if (!isMountedRef.current || requestSeqRef.current !== seq) {
          return false;
        }
        setError(err?.message || 'Failed to load personalized recommendations.');
        return false;
      } finally {
        if (isMountedRef.current && requestSeqRef.current === seq) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [safeLimit]
  );

  useEffect(() => {
    const prev = lastFetchContextRef.current;
    const isTriggerOnlyRefresh =
      prev.loadedOnce && prev.userId === effectiveUserId && prev.limit === safeLimit;
    lastFetchContextRef.current = {
      userId: effectiveUserId,
      limit: safeLimit,
      loadedOnce: true,
    };
    fetchRecommendations({ silent: isTriggerOnlyRefresh });
  }, [fetchRecommendations, effectiveUserId, safeLimit, refreshTrigger]);

  const handleInteraction = async (item, action) => {
    const key = `${action}:${item.trackId}`;
    if (inFlightActionRef.current !== null) {
      return;
    }

    const submitUserId = activeUserIdRef.current;
    const actionToken = Symbol(`${submitUserId || 'anon'}:${key}`);
    inFlightActionRef.current = actionToken;
    setSubmittingKey(key);
    setActionError(null);
    setFeedback(null);

    const catalogMeta = tracksById && tracksById[item.trackId] ? tracksById[item.trackId] : null;
    const durationSeconds = catalogMeta?.durationSeconds ?? DEFAULT_FALLBACK_DURATION_SECONDS;

    if (action === 'play' && catalogMeta?.audioAssetUrl) {
      setPreviewTrack({
        trackId: item.trackId,
        title: item.title,
        artist: item.artist,
        audioUrl: resolveAssetUrl(catalogMeta.audioAssetUrl),
      });
    }

    try {
      const payload = buildRecommendationInteractionPayload({
        trackId: item.trackId,
        action,
        durationSeconds,
      });
      const response = await httpClient.post('/api/v1/interactions', payload);

      if (!isMountedRef.current || activeUserIdRef.current !== submitUserId) {
        return;
      }

      if (typeof onInteractionRecorded === 'function') {
        onInteractionRecorded({ action, trackId: item.trackId, response });
      }

      const refreshed = await fetchRecommendations({ silent: true });
      if (!isMountedRef.current || activeUserIdRef.current !== submitUserId) {
        return;
      }

      if (refreshed) {
        setFeedback(
          action === 'like'
            ? `Liked "${item.title}" — recommendations updated.`
            : `Logged play for "${item.title}" — recommendations updated.`
        );
      } else {
        setFeedback(null);
      }
    } catch (err) {
      if (!isMountedRef.current || activeUserIdRef.current !== submitUserId) {
        return;
      }
      setActionError(err?.message || `Failed to record ${action} interaction.`);
    } finally {
      if (inFlightActionRef.current === actionToken) {
        inFlightActionRef.current = null;
      }
      if (isMountedRef.current && activeUserIdRef.current === submitUserId) {
        setSubmittingKey(null);
      }
    }
  };

  return (
    <section
      className="card"
      aria-label="Recommended for You"
      data-testid="recommendation-rail"
      style={{
        marginBottom: '1.35rem',
        background:
          'linear-gradient(160deg, rgba(24, 33, 50, 0.98) 0%, rgba(18, 24, 36, 0.98) 100%)',
        borderColor: 'rgba(0, 229, 255, 0.25)',
      }}
    >
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '0.75rem',
          marginBottom: '0.9rem',
        }}
      >
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
            <h2 style={{ margin: 0, fontSize: '1.15rem' }}>Recommended for You</h2>
            <span
              className="pill"
              style={{
                fontSize: '0.72rem',
                color: 'var(--accent-cyan)',
                borderColor: 'rgba(0, 229, 255, 0.35)',
                background: 'rgba(0, 229, 255, 0.1)',
              }}
            >
              Hybrid AI Engine
            </span>
          </div>
          <p style={{ margin: '0.2rem 0 0 0', color: 'var(--text-secondary)', fontSize: '0.84rem' }}>
            Ranked from 5D acoustic similarity &amp; live lounge co-listening signals. Like or play tracks to adapt immediately.
          </p>
        </div>

        <button
          type="button"
          className="btn btn-secondary"
          data-testid="recommendation-rail-refresh"
          onClick={() => fetchRecommendations({ silent: recommendations.length > 0 })}
          disabled={loading || refreshing || Boolean(submittingKey)}
          style={{ fontSize: '0.8rem', padding: '0.4rem 0.85rem' }}
        >
          {refreshing ? 'Refreshing...' : 'Refresh Rail'}
        </button>
      </div>

      {previewTrack && (
        <div
          data-testid="recommendation-rail-preview"
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '0.75rem',
            padding: '0.65rem 0.85rem',
            marginBottom: '0.85rem',
            borderRadius: '8px',
            background: 'var(--bg-secondary)',
            border: '1px solid rgba(29, 185, 84, 0.35)',
          }}
        >
          <div style={{ fontSize: '0.84rem' }}>
            <span style={{ color: 'var(--accent-emerald)', fontWeight: 700 }}>Now Previewing:</span>{' '}
            <strong>{previewTrack.title}</strong> —{' '}
            <span style={{ color: 'var(--text-secondary)' }}>{previewTrack.artist}</span>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flex: '1 1 240px', maxWidth: '380px' }}>
            <audio
              key={previewTrack.trackId}
              controls
              autoPlay
              src={previewTrack.audioUrl}
              style={{ width: '100%', height: '30px' }}
            >
              Your browser does not support HTML5 audio preview.
            </audio>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => setPreviewTrack(null)}
              style={{ fontSize: '0.74rem', padding: '0.28rem 0.55rem' }}
            >
              Close
            </button>
          </div>
        </div>
      )}

      {feedback && (
        <div
          className="alert-banner alert-success"
          role="status"
          data-testid="recommendation-rail-feedback"
          style={{ marginBottom: '0.85rem' }}
        >
          {feedback}
        </div>
      )}

      {actionError && (
        <div
          className="alert-banner alert-error"
          role="alert"
          data-testid="recommendation-rail-action-error"
          style={{ marginBottom: '0.85rem' }}
        >
          {actionError}
        </div>
      )}

      {error ? (
        <div
          className="alert-banner alert-error"
          role="alert"
          data-testid="recommendation-rail-error"
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '0.75rem',
            marginBottom: 0,
          }}
        >
          <span>{error}</span>
          <button
            type="button"
            className="btn btn-secondary"
            data-testid="recommendation-rail-retry"
            onClick={() => fetchRecommendations({ silent: false })}
            style={{ fontSize: '0.8rem', padding: '0.35rem 0.75rem' }}
          >
            Retry
          </button>
        </div>
      ) : loading ? (
        <div
          data-testid="recommendation-rail-loading"
          style={{
            padding: '1.5rem',
            textAlign: 'center',
            color: 'var(--text-secondary)',
            fontSize: '0.9rem',
            background: 'var(--bg-secondary)',
            borderRadius: '8px',
            border: '1px dashed var(--border-subtle)',
          }}
        >
          Computing personalized hybrid recommendations...
        </div>
      ) : recommendations.length === 0 ? (
        <div
          data-testid="recommendation-rail-empty"
          style={{
            padding: '1.5rem',
            textAlign: 'center',
            color: 'var(--text-secondary)',
            fontSize: '0.9rem',
            background: 'var(--bg-secondary)',
            borderRadius: '8px',
            border: '1px dashed var(--border-subtle)',
          }}
        >
          No recommendations available yet. Play or like tracks in the catalog to train your acoustic taste profile.
        </div>
      ) : (
        <div
          data-testid="recommendation-rail-list"
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))',
            gap: '0.9rem',
          }}
        >
          {recommendations.map((item, idx) => {
            const matchPct = formatMatchPercent(item.score);
            const contentPct = formatMatchPercent(item.contentScore);
            const collabPct = formatMatchPercent(item.collabScore);
            const coldMeta = getColdStartMeta(item.coldStartMode);
            const isPlayBusy = submittingKey === `play:${item.trackId}`;
            const isLikeBusy = submittingKey === `like:${item.trackId}`;
            const isAnyBusy = Boolean(submittingKey);

            return (
              <article
                key={item.trackId}
                data-testid={`recommendation-card-${item.trackId}`}
                style={{
                  background: 'var(--bg-secondary)',
                  border: '1px solid var(--border-subtle)',
                  borderRadius: '10px',
                  padding: '0.95rem',
                  display: 'flex',
                  flexDirection: 'column',
                  justifyContent: 'space-between',
                  gap: '0.7rem',
                }}
              >
                <div>
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      gap: '0.4rem',
                      marginBottom: '0.45rem',
                    }}
                  >
                    <span
                      style={{
                        fontSize: '0.74rem',
                        fontWeight: 700,
                        color: 'var(--text-secondary)',
                        fontFamily: 'monospace',
                      }}
                    >
                      #{idx + 1} • {item.trackId}
                    </span>
                    <span
                      data-testid={`rec-match-${item.trackId}`}
                      className="pill"
                      style={{
                        color: '#061018',
                        background: 'var(--accent-emerald)',
                        borderColor: 'var(--accent-emerald)',
                        fontSize: '0.75rem',
                      }}
                    >
                      {matchPct}% Match
                    </span>
                  </div>

                  <h3 style={{ margin: '0 0 0.15rem 0', fontSize: '0.98rem', lineHeight: 1.3 }}>
                    {item.title}
                  </h3>
                  <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                    {item.artist}
                  </div>

                  <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap', marginTop: '0.55rem' }}>
                    <span className="pill" style={{ color: 'var(--accent-emerald)', fontSize: '0.73rem' }}>
                      {item.acoustic.bpm} BPM
                    </span>
                    <span className="pill" style={{ color: 'var(--accent-cyan)', fontSize: '0.73rem' }}>
                      Key {item.acoustic.camelotKey}
                    </span>
                    <span
                      data-testid={`rec-coldstart-${item.trackId}`}
                      className="pill"
                      style={{
                        color: coldMeta.color,
                        background: coldMeta.bg,
                        borderColor: coldMeta.border,
                        fontSize: '0.7rem',
                      }}
                    >
                      {coldMeta.label}
                    </span>
                  </div>

                  <div style={{ marginTop: '0.6rem' }}>
                    <div className="metric-bar-track">
                      <div
                        className="metric-bar-fill"
                        style={{
                          width: `${matchPct}%`,
                          background: 'linear-gradient(90deg, var(--accent-emerald), var(--accent-cyan))',
                        }}
                      />
                    </div>
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        fontSize: '0.7rem',
                        color: 'var(--text-secondary)',
                        marginTop: '0.25rem',
                      }}
                    >
                      <span>Acoustic {contentPct}%</span>
                      <span>Collab {collabPct}%</span>
                    </div>
                  </div>

                  <div
                    data-testid={`rec-reason-${item.trackId}`}
                    style={{
                      marginTop: '0.55rem',
                      padding: '0.45rem 0.55rem',
                      borderRadius: '6px',
                      background: 'rgba(32, 44, 66, 0.7)',
                      border: '1px solid var(--border-subtle)',
                      fontSize: '0.76rem',
                      color: 'var(--text-primary)',
                      lineHeight: 1.35,
                    }}
                  >
                    {item.reason}
                  </div>
                </div>

                <div style={{ display: 'flex', gap: '0.45rem', flexWrap: 'wrap', marginTop: '0.2rem' }}>
                  <button
                    type="button"
                    className="btn btn-primary"
                    data-testid={`rec-play-${item.trackId}`}
                    disabled={isAnyBusy}
                    onClick={() => handleInteraction(item, 'play')}
                    style={{ flex: 1, fontSize: '0.78rem', padding: '0.38rem 0.6rem' }}
                  >
                    {isPlayBusy ? 'Logging...' : 'Play'}
                  </button>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    data-testid={`rec-like-${item.trackId}`}
                    disabled={isAnyBusy}
                    onClick={() => handleInteraction(item, 'like')}
                    style={{
                      flex: 1,
                      fontSize: '0.78rem',
                      padding: '0.38rem 0.6rem',
                      borderColor: 'rgba(0, 229, 255, 0.35)',
                    }}
                  >
                    {isLikeBusy ? 'Saving...' : 'Like'}
                  </button>
                  {typeof onInspectTrack === 'function' && (
                    <button
                      type="button"
                      className="btn btn-secondary"
                      data-testid={`rec-inspect-${item.trackId}`}
                      onClick={() => onInspectTrack(item.trackId)}
                      style={{ fontSize: '0.75rem', padding: '0.38rem 0.55rem' }}
                      title="Inspect RAG Timeline"
                    >
                      RAG
                    </button>
                  )}
                </div>
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
