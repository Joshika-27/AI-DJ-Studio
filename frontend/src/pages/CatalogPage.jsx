import React, { useCallback, useEffect, useRef, useState } from 'react';
import httpClient, { resolveAssetUrl } from '../api/httpClient';
import RecommendationRail, {
  buildRecommendationInteractionPayload,
} from '../components/dashboard/RecommendationRail';
import { useAuth } from '../context/AuthContext';

const CAMELOT_KEYS = [
  '1A', '2A', '3A', '4A', '5A', '6A', '7A', '8A', '9A', '10A', '11A', '12A',
  '1B', '2B', '3B', '4B', '5B', '6B', '7B', '8B', '9B', '10B', '11B', '12B',
];

export default function CatalogPage() {
  const { user } = useAuth();
  const activeUserId = user?.id || null;

  const [tracks, setTracks] = useState([]);
  const [catalogMetaById, setCatalogMetaById] = useState({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const [filterKey, setFilterKey] = useState('');
  const [minBpm, setMinBpm] = useState('');
  const [maxBpm, setMaxBpm] = useState('');

  const [selectedProfile, setSelectedProfile] = useState(null);
  const [profileLoading, setProfileLoading] = useState(false);
  const [profileError, setProfileError] = useState(null);

  const [recRefreshTrigger, setRecRefreshTrigger] = useState(0);
  const [interactionBusyTrackId, setInteractionBusyTrackId] = useState(null);
  const [interactionFeedback, setInteractionFeedback] = useState(null);
  const [interactionError, setInteractionError] = useState(null);
  const [likedTrackIds, setLikedTrackIds] = useState({});

  const isMountedRef = useRef(true);
  const tracksSeqRef = useRef(0);
  const profileSeqRef = useRef(0);
  const inFlightInteractionRef = useRef(null);
  const activeUserIdRef = useRef(activeUserId);
  activeUserIdRef.current = activeUserId;

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      tracksSeqRef.current += 1;
      profileSeqRef.current += 1;
      inFlightInteractionRef.current = null;
    };
  }, []);

  useEffect(() => {
    inFlightInteractionRef.current = null;
    setInteractionBusyTrackId(null);
    setInteractionFeedback(null);
    setInteractionError(null);
    setLikedTrackIds({});
  }, [activeUserId]);

  const fetchTracks = useCallback(async () => {
    const seq = tracksSeqRef.current + 1;
    tracksSeqRef.current = seq;
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams();
      if (filterKey) {
        params.set('camelotKey', filterKey);
      }
      if (minBpm.trim() !== '') {
        params.set('minBpm', minBpm.trim());
      }
      if (maxBpm.trim() !== '') {
        params.set('maxBpm', maxBpm.trim());
      }
      const query = params.toString();
      const path = query ? `/api/v1/tracks?${query}` : '/api/v1/tracks';
      const data = await httpClient.get(path);
      if (!isMountedRef.current || tracksSeqRef.current !== seq) {
        return;
      }
      const loaded = Array.isArray(data?.tracks) ? data.tracks : [];
      setTracks(loaded);
      if (loaded.length > 0) {
        setCatalogMetaById((prev) => {
          const next = { ...prev };
          for (const tr of loaded) {
            if (tr && tr.trackId) {
              next[tr.trackId] = tr;
            }
          }
          return next;
        });
      }
    } catch (err) {
      if (!isMountedRef.current || tracksSeqRef.current !== seq) {
        return;
      }
      setError(err.message || 'Failed to load track catalog.');
      setTracks([]);
    } finally {
      if (isMountedRef.current && tracksSeqRef.current === seq) {
        setLoading(false);
      }
    }
  }, [filterKey, minBpm, maxBpm]);

  useEffect(() => {
    fetchTracks();
  }, [fetchTracks]);

  const handleCatalogInteraction = async (track, action) => {
    if (!track?.trackId || inFlightInteractionRef.current !== null) {
      return;
    }
    const submitUserId = activeUserIdRef.current;
    const actionToken = Symbol(`${submitUserId || 'anon'}:${action}:${track.trackId}`);
    inFlightInteractionRef.current = actionToken;
    setInteractionBusyTrackId(track.trackId);
    setInteractionError(null);
    setInteractionFeedback(null);

    try {
      const payload = buildRecommendationInteractionPayload({
        trackId: track.trackId,
        action,
        durationSeconds: track.durationSeconds,
      });
      await httpClient.post('/api/v1/interactions', payload);
      if (!isMountedRef.current || activeUserIdRef.current !== submitUserId) {
        return;
      }
      if (action === 'like') {
        setLikedTrackIds((prev) => ({ ...prev, [track.trackId]: true }));
        setInteractionFeedback(`Liked "${track.title}" — updating recommendations.`);
      } else {
        setInteractionFeedback(`Completed preview of "${track.title}" — updating recommendations.`);
      }
      setRecRefreshTrigger((c) => c + 1);
    } catch (err) {
      if (!isMountedRef.current || activeUserIdRef.current !== submitUserId) {
        return;
      }
      setInteractionError(err?.message || `Failed to record ${action} interaction.`);
    } finally {
      if (inFlightInteractionRef.current === actionToken) {
        inFlightInteractionRef.current = null;
      }
      if (isMountedRef.current && activeUserIdRef.current === submitUserId) {
        setInteractionBusyTrackId(null);
      }
    }
  };

  const handleRailInteractionRecorded = useCallback(({ action, trackId }) => {
    if (!isMountedRef.current || action !== 'like' || !trackId) {
      return;
    }
    setLikedTrackIds((prev) => (prev[trackId] ? prev : { ...prev, [trackId]: true }));
  }, []);

  const handleOpenAcousticProfile = async (trackId) => {
    const seq = profileSeqRef.current + 1;
    profileSeqRef.current = seq;
    setProfileLoading(true);
    setProfileError(null);
    try {
      const profile = await httpClient.get(`/api/v1/tracks/${trackId}/acoustic-profile`);
      if (!isMountedRef.current || profileSeqRef.current !== seq) {
        return;
      }
      setSelectedProfile(profile);
    } catch (err) {
      if (!isMountedRef.current || profileSeqRef.current !== seq) {
        return;
      }
      setProfileError(err.message || 'Failed to fetch track acoustic profile.');
    } finally {
      if (isMountedRef.current && profileSeqRef.current === seq) {
        setProfileLoading(false);
      }
    }
  };

  return (
    <div>
      <div
        className="card"
        style={{
          marginBottom: '1.35rem',
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'flex-end',
          justifyContent: 'space-between',
          gap: '1rem',
        }}
      >
        <div>
          <h2 style={{ margin: '0 0 0.25rem 0' }}>
            Royalty-Free Track Catalog &amp; Acoustic Vectors
          </h2>
          <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: '0.88rem' }}>
            Browse profiled tracks with BPM, 24-key Camelot wheel codes, energy/valence vectors, WAV previews, and RAG timelines.
          </p>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.75rem', alignItems: 'flex-end' }}>
          <div>
            <label
              htmlFor="catalog-camelot-filter"
              style={{ display: 'block', fontSize: '0.76rem', color: 'var(--text-secondary)' }}
            >
              Camelot Key
            </label>
            <select
              id="catalog-camelot-filter"
              className="form-select"
              value={filterKey}
              onChange={(e) => setFilterKey(e.target.value)}
            >
              <option value="">All 24 Keys</option>
              {CAMELOT_KEYS.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label
              htmlFor="catalog-min-bpm"
              style={{ display: 'block', fontSize: '0.76rem', color: 'var(--text-secondary)' }}
            >
              Min BPM
            </label>
            <input
              id="catalog-min-bpm"
              className="form-input"
              type="number"
              min="1"
              max="400"
              style={{ width: '95px' }}
              value={minBpm}
              onChange={(e) => setMinBpm(e.target.value)}
              placeholder="e.g. 90"
            />
          </div>

          <div>
            <label
              htmlFor="catalog-max-bpm"
              style={{ display: 'block', fontSize: '0.76rem', color: 'var(--text-secondary)' }}
            >
              Max BPM
            </label>
            <input
              id="catalog-max-bpm"
              className="form-input"
              type="number"
              min="1"
              max="400"
              style={{ width: '95px' }}
              value={maxBpm}
              onChange={(e) => setMaxBpm(e.target.value)}
              placeholder="e.g. 132"
            />
          </div>

          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => {
              setFilterKey('');
              setMinBpm('');
              setMaxBpm('');
            }}
          >
            Reset Filters
          </button>
        </div>
      </div>

      <RecommendationRail
        limit={5}
        refreshTrigger={recRefreshTrigger}
        tracksById={catalogMetaById}
        onInspectTrack={handleOpenAcousticProfile}
        onInteractionRecorded={handleRailInteractionRecorded}
      />

      {error && (
        <div className="alert-banner alert-error" role="alert">
          {error}
        </div>
      )}

      {profileError && (
        <div className="alert-banner alert-error" role="alert">
          {profileError}
        </div>
      )}

      {interactionFeedback && (
        <div
          className="alert-banner alert-success"
          role="status"
          data-testid="catalog-interaction-feedback"
        >
          {interactionFeedback}
        </div>
      )}

      {interactionError && (
        <div
          className="alert-banner alert-error"
          role="alert"
          data-testid="catalog-interaction-error"
        >
          {interactionError}
        </div>
      )}

      {loading ? (
        <div className="card" style={{ textAlign: 'center', padding: '2.5rem' }}>
          Loading track catalog...
        </div>
      ) : tracks.length === 0 ? (
        <div className="card" style={{ textAlign: 'center', padding: '2.5rem' }}>
          No tracks matched your current filter criteria.
        </div>
      ) : (
        <div className="card-grid">
          {tracks.map((track) => {
            const energyPct = Math.round((track.acoustic?.energy || 0) * 100);
            const valencePct = Math.round((track.acoustic?.valence || 0) * 100);
            const audioUrl = resolveAssetUrl(track.audioAssetUrl);

            return (
              <div key={track.trackId} className="card">
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'flex-start',
                    gap: '0.5rem',
                  }}
                >
                  <div>
                    <div
                      style={{
                        fontSize: '0.74rem',
                        color: 'var(--text-secondary)',
                        fontFamily: 'monospace',
                      }}
                    >
                      {track.trackId} • {track.durationSeconds}s
                    </div>
                    <h3 style={{ margin: '0.15rem 0', fontSize: '1.08rem' }}>
                      {track.title}
                    </h3>
                    <div style={{ color: 'var(--text-secondary)', fontSize: '0.88rem' }}>
                      {track.artist}
                    </div>
                  </div>

                  <div style={{ display: 'flex', gap: '0.4rem' }}>
                    <span className="pill" style={{ color: 'var(--accent-emerald)' }}>
                      {track.acoustic?.bpm} BPM
                    </span>
                    <span className="pill" style={{ color: 'var(--accent-cyan)' }}>
                      Key {track.acoustic?.camelotKey}
                    </span>
                  </div>
                </div>

                <div style={{ marginTop: '0.9rem' }}>
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      fontSize: '0.78rem',
                      marginBottom: '0.2rem',
                    }}
                  >
                    <span>Energy</span>
                    <span>{track.acoustic?.energy}</span>
                  </div>
                  <div className="metric-bar-track">
                    <div
                      className="metric-bar-fill"
                      style={{
                        width: `${energyPct}%`,
                        background: 'var(--accent-emerald)',
                      }}
                    />
                  </div>
                </div>

                <div style={{ marginTop: '0.6rem' }}>
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      fontSize: '0.78rem',
                      marginBottom: '0.2rem',
                    }}
                  >
                    <span>Valence (Positivity)</span>
                    <span>{track.acoustic?.valence}</span>
                  </div>
                  <div className="metric-bar-track">
                    <div
                      className="metric-bar-fill"
                      style={{
                        width: `${valencePct}%`,
                        background: 'var(--accent-cyan)',
                      }}
                    />
                  </div>
                </div>

                <div style={{ marginTop: '0.95rem' }}>
                  <audio
                    controls
                    preload="none"
                    src={audioUrl}
                    onEnded={() => handleCatalogInteraction(track, 'play')}
                    style={{ width: '100%', height: '34px' }}
                  >
                    Your browser does not support HTML5 audio preview.
                  </audio>
                </div>

                <div
                  style={{
                    marginTop: '0.9rem',
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    gap: '0.5rem',
                    flexWrap: 'wrap',
                  }}
                >
                  <span style={{ fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                    {Array.isArray(track.timeline) ? track.timeline.length : 0} RAG timeline event(s)
                  </span>
                  <div style={{ display: 'flex', gap: '0.45rem', alignItems: 'center' }}>
                    <button
                      type="button"
                      className={`btn ${likedTrackIds[track.trackId] ? 'btn-primary' : 'btn-secondary'}`}
                      data-testid={`catalog-like-${track.trackId}`}
                      style={{ fontSize: '0.8rem', padding: '0.4rem 0.7rem' }}
                      onClick={() => handleCatalogInteraction(track, 'like')}
                      disabled={Boolean(interactionBusyTrackId)}
                    >
                      {interactionBusyTrackId === track.trackId
                        ? 'Saving...'
                        : likedTrackIds[track.trackId]
                          ? 'Liked'
                          : 'Like'}
                    </button>
                    <button
                      type="button"
                      className="btn btn-secondary"
                      style={{ fontSize: '0.8rem', padding: '0.4rem 0.75rem' }}
                      onClick={() => handleOpenAcousticProfile(track.trackId)}
                      disabled={profileLoading}
                    >
                      Inspect RAG Timeline
                    </button>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {selectedProfile && (
        <div
          className="modal-backdrop"
          onClick={() => setSelectedProfile(null)}
          role="dialog"
          aria-modal="true"
        >
          <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'flex-start',
                marginBottom: '1rem',
              }}
            >
              <div>
                <div
                  style={{
                    fontSize: '0.78rem',
                    color: 'var(--accent-cyan)',
                    fontFamily: 'monospace',
                  }}
                >
                  PRD Section 7.3.2 Acoustic Profile • {selectedProfile.trackId}
                </div>
                <h3 style={{ margin: '0.2rem 0' }}>
                  {selectedProfile.title} — {selectedProfile.artist}
                </h3>
              </div>
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => setSelectedProfile(null)}
              >
                Close
              </button>
            </div>

            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(4, 1fr)',
                gap: '0.65rem',
                marginBottom: '1.25rem',
              }}
            >
              <div className="card" style={{ padding: '0.75rem', textAlign: 'center' }}>
                <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>BPM</div>
                <div style={{ fontSize: '1.15rem', fontWeight: 700 }}>
                  {selectedProfile.acoustic?.bpm}
                </div>
              </div>
              <div className="card" style={{ padding: '0.75rem', textAlign: 'center' }}>
                <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>
                  Camelot Key
                </div>
                <div style={{ fontSize: '1.15rem', fontWeight: 700 }}>
                  {selectedProfile.acoustic?.camelotKey}
                </div>
              </div>
              <div className="card" style={{ padding: '0.75rem', textAlign: 'center' }}>
                <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>Energy</div>
                <div style={{ fontSize: '1.15rem', fontWeight: 700 }}>
                  {selectedProfile.acoustic?.energy}
                </div>
              </div>
              <div className="card" style={{ padding: '0.75rem', textAlign: 'center' }}>
                <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>Valence</div>
                <div style={{ fontSize: '1.15rem', fontWeight: 700 }}>
                  {selectedProfile.acoustic?.valence}
                </div>
              </div>
            </div>

            <h4 style={{ marginBottom: '0.6rem' }}>
              RAG Metadata Timeline ({selectedProfile.timeline?.length || 0} events)
            </h4>
            {Array.isArray(selectedProfile.timeline) && selectedProfile.timeline.length > 0 ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.65rem' }}>
                {selectedProfile.timeline.map((evt, idx) => (
                  <div
                    key={`${evt.ts}-${evt.type}-${idx}`}
                    style={{
                      padding: '0.75rem',
                      borderRadius: '8px',
                      background: 'var(--bg-secondary)',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        marginBottom: '0.3rem',
                      }}
                    >
                      <span className="pill" style={{ color: 'var(--accent-emerald)' }}>
                        {evt.type}
                      </span>
                      <span style={{ fontSize: '0.8rem', color: 'var(--text-secondary)' }}>
                        Timestamp: {evt.ts}s
                      </span>
                    </div>
                    <div style={{ fontSize: '0.9rem' }}>{evt.text}</div>
                  </div>
                ))}
              </div>
            ) : (
              <div style={{ color: 'var(--text-secondary)' }}>
                No timeline events recorded for this track.
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
