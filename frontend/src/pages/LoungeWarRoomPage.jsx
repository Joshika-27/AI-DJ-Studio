import React, { useCallback, useEffect, useState } from 'react';
import httpClient, { resolveAssetUrl } from '../api/httpClient';
import RagQaDrawer from '../components/aidj/RagQaDrawer';
import TransitionBanterFeed from '../components/aidj/TransitionBanterFeed';
import LiveChatPanel from '../components/chat/LiveChatPanel';
import SentimentMeter from '../components/chat/SentimentMeter';
import HostModerationBar from '../components/lounge/HostModerationBar';
import SoundclashArenaPanel from '../components/soundclash/SoundclashArenaPanel';
import { useAuth } from '../context/AuthContext';
import {
  DEFAULT_SOUNDCLASH_STATE,
  normalizeSoundclashPayload,
  useLoungeWebSocket,
} from '../hooks/useLoungeWebSocket';

export default function LoungeWarRoomPage({ loungeId, onBackToLobby, initialLounge = null }) {
  const { user } = useAuth();
  const [lounge, setLounge] = useState(initialLounge);
  const [catalogTracks, setCatalogTracks] = useState([]);
  const [loading, setLoading] = useState(!initialLounge);
  const [error, setError] = useState(null);

  // Real-time WebSocket connection hook (Module 8.6B, 10, 11, 12 — single shared connection)
  const {
    connectionStatus,
    latencyMs,
    lastError: wsError,
    nowPlaying: wsNowPlaying,
    queue: wsQueue,
    queueVersion,
    chatMessages = [],
    aiAnnouncements = [],
    typingUsers = [],
    soundclash: wsSoundclash = null,
    soundclashSynced = false,
    lastResolvedBattle = null,
    lastQueueReason = null,
    sentiment,
    hostStatus,
    voteTrack,
    voteSoundclash = null,
    sendChatMessage,
    sendTyping,
    sendReaction,
    connect: reconnectWebSocket,
  } = useLoungeWebSocket(loungeId);

  // Initial and manual REST fetch for authoritative room metadata & settings
  const fetchLoungeDetail = useCallback(async () => {
    if (!loungeId) {
      return;
    }
    if (!initialLounge) {
      setLoading(true);
    }
    setError(null);
    try {
      const detail = await httpClient.get(`/api/v1/lounges/${loungeId}`);
      setLounge(detail);
    } catch (err) {
      setError(err.message || 'Failed to load DJ Lounge details.');
    } finally {
      setLoading(false);
    }
  }, [loungeId, initialLounge]);

  useEffect(() => {
    fetchLoungeDetail();
  }, [fetchLoungeDetail]);

  // Non-blocking catalog track load so Soundclash candidate picker & battle banter resolve metadata
  useEffect(() => {
    if (!loungeId) {
      return undefined;
    }
    let cancelled = false;
    (async () => {
      try {
        const data = await httpClient.get('/api/v1/tracks');
        if (!cancelled && Array.isArray(data?.tracks)) {
          setCatalogTracks(data.tracks);
        }
      } catch {
        // Keep War Room functional with queue/nowPlaying metadata if catalog fetch fails
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [loungeId]);

  if (!loungeId) {
    return (
      <div className="card">
        <p>Select or join a DJ Lounge from the Lobby first.</p>
        <button type="button" className="btn btn-secondary" onClick={onBackToLobby}>
          Back to Lobby
        </button>
      </div>
    );
  }

  if (loading && !lounge) {
    return (
      <div className="card" style={{ textAlign: 'center', padding: '2.5rem' }}>
        Loading DJ Lounge War Room...
      </div>
    );
  }

  // Authoritative real-time state derived from WebSocket with REST fallback
  const effectiveNowPlaying = wsNowPlaying !== null ? wsNowPlaying : lounge?.nowPlaying;
  const effectiveQueue = wsQueue.length > 0 || queueVersion > 0 ? wsQueue : lounge?.nextUp || [];
  const effectiveSoundclash = (() => {
    // Once WebSocket has synchronized Soundclash state (snapshot or live event), WS is strictly
    // authoritative so stale REST detail responses can never resurrect an expired/resolved battle.
    if (soundclashSynced) {
      return wsSoundclash
        ? normalizeSoundclashPayload(wsSoundclash)
        : { ...DEFAULT_SOUNDCLASH_STATE };
    }
    if (wsSoundclash && wsSoundclash.active) {
      return normalizeSoundclashPayload(wsSoundclash);
    }
    if (wsSoundclash && Array.isArray(wsSoundclash.candidates) && wsSoundclash.candidates.length > 0) {
      return normalizeSoundclashPayload(wsSoundclash);
    }
    if (lounge?.soundclash) {
      const restSc = normalizeSoundclashPayload(lounge.soundclash);
      if (
        lastResolvedBattle &&
        restSc.battleId &&
        restSc.battleId === lastResolvedBattle.battleId
      ) {
        return { ...DEFAULT_SOUNDCLASH_STATE };
      }
      return restSc;
    }
    return wsSoundclash ? normalizeSoundclashPayload(wsSoundclash) : { ...DEFAULT_SOUNDCLASH_STATE };
  })();
  const isMutationsFrozen = hostStatus?.mutationsFrozen || hostStatus?.status === 'host_disconnected';
  const isVotingDisabled = isMutationsFrozen || connectionStatus !== 'connected';
  const isCurrentUserMuted = Boolean(
    user?.id &&
      (lounge?.moderationState?.mutedUserIds?.includes(user.id) ||
        (lounge?.participants || []).some((p) => p.userId === user.id && p.isMuted))
  );

  // Lightweight track lookup map and ordered track list (preferring live WS state, enriched with catalog)
  const trackLookup = {};
  const availableTracks = [];
  [
    effectiveNowPlaying,
    ...effectiveQueue,
    lounge?.nowPlaying,
    ...(lounge?.nextUp || []),
    ...catalogTracks,
  ].forEach((track) => {
    if (track && track.trackId && !trackLookup[track.trackId]) {
      trackLookup[track.trackId] = track;
      availableTracks.push(track);
    }
  });

  return (
    <div>
      {/* Top Header Card */}
      <div
        className="card"
        style={{
          marginBottom: '1.25rem',
          display: 'flex',
          flexWrap: 'wrap',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '1rem',
        }}
      >
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
            <button
              type="button"
              className="btn btn-secondary"
              style={{ padding: '0.3rem 0.65rem', fontSize: '0.8rem' }}
              onClick={onBackToLobby}
            >
              ← Lobby
            </button>
            <span
              style={{
                fontFamily: 'monospace',
                fontSize: '0.8rem',
                color: 'var(--text-secondary)',
              }}
            >
              {lounge?.loungeId}
            </span>
            <span className="pill" style={{ color: 'var(--accent-emerald)' }}>
              {lounge?.status?.toUpperCase()}
            </span>
            {lounge?.isLocked && (
              <span className="pill" style={{ color: 'var(--accent-amber)' }}>
                🔒 LOCKED
              </span>
            )}

            {/* WebSocket Connection Status Pill */}
            {connectionStatus === 'connected' && (
              <span
                className="pill"
                style={{ color: '#1ED760', borderColor: 'rgba(30, 215, 96, 0.4)' }}
                data-testid="connection-status-pill"
              >
                🟢 LIVE {latencyMs !== null ? `(${latencyMs}ms)` : ''}
              </span>
            )}
            {connectionStatus === 'connecting' && (
              <span
                className="pill"
                style={{ color: 'var(--accent-amber)' }}
                data-testid="connection-status-pill"
              >
                🟡 CONNECTING...
              </span>
            )}
            {connectionStatus === 'reconnecting' && (
              <span
                className="pill"
                style={{ color: '#f97316' }}
                data-testid="connection-status-pill"
              >
                🟠 RECONNECTING (15s GRACE)...
              </span>
            )}
            {(connectionStatus === 'disconnected' || connectionStatus === 'error') && (
              <span
                className="pill"
                style={{ color: 'var(--accent-danger)' }}
                data-testid="connection-status-pill"
              >
                🔴 DISCONNECTED
                {reconnectWebSocket && (
                  <button
                    type="button"
                    onClick={reconnectWebSocket}
                    style={{
                      background: 'transparent',
                      border: 'none',
                      color: '#1ED760',
                      cursor: 'pointer',
                      fontSize: '0.75rem',
                      padding: '0 0.3rem',
                      textDecoration: 'underline',
                    }}
                    data-testid="btn-ws-reconnect"
                  >
                    Reconnect
                  </button>
                )}
              </span>
            )}
          </div>
          <h2 style={{ margin: '0.35rem 0 0.15rem 0' }}>{lounge?.vibeProfile}</h2>
          <div style={{ fontSize: '0.85rem', color: 'var(--text-secondary)' }}>
            Host: <strong>{lounge?.hostDisplayName}</strong> ({lounge?.hostUserId}) • Invite Code:{' '}
            <strong style={{ color: 'var(--accent-cyan)', fontFamily: 'monospace' }}>
              {lounge?.inviteCode}
            </strong>
          </div>
        </div>

        <div style={{ display: 'flex', gap: '0.75rem', alignItems: 'center' }}>
          <div className="pill">
            Participants: {lounge?.participantCount} / {lounge?.maxParticipants} (Peak: {lounge?.peakParticipants})
          </div>
          <button
            type="button"
            className="btn btn-secondary"
            onClick={fetchLoungeDetail}
            data-testid="btn-refresh-state"
          >
            Refresh State
          </button>
        </div>
      </div>

      {/* Host Disconnected Mutation Frozen Banner (REQ-029) */}
      {isMutationsFrozen && (
        <div
          className="alert-banner"
          style={{
            background: 'rgba(245, 158, 11, 0.15)',
            border: '1px solid var(--accent-amber)',
            color: '#fcd34d',
            marginBottom: '1.25rem',
          }}
          role="alert"
          data-testid="host-frozen-banner"
        >
          ⚠️ <strong>Host Disconnected:</strong> Queue mutations and voting are frozen during the
          host recovery window (REQ-029).
        </div>
      )}

      {/* REST Error Banner */}
      {error && (
        <div className="alert-banner alert-error" role="alert">
          {error}
        </div>
      )}

      {/* WebSocket Error Banner */}
      {wsError && (
        <div className="alert-banner alert-error" role="alert">
          WebSocket: {wsError.message || wsError.code || 'Realtime error'}
        </div>
      )}

      {lounge && (
        <>
          <HostModerationBar
            lounge={lounge}
            currentUser={user}
            onLoungeUpdated={fetchLoungeDetail}
          />

          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fit, minmax(340px, 1fr))',
              gap: '1.25rem',
            }}
          >
            {/* Card 1: Now Playing Deck */}
            <div className="card" data-testid="now-playing-deck">
              <h3 style={{ marginTop: 0 }}>Now Playing Deck</h3>
              {effectiveNowPlaying ? (
                <div>
                  <div
                    style={{
                      fontSize: '0.76rem',
                      color: 'var(--text-secondary)',
                      fontFamily: 'monospace',
                    }}
                  >
                    {effectiveNowPlaying.trackId} • {effectiveNowPlaying.durationSeconds}s
                  </div>
                  <h4 style={{ margin: '0.2rem 0' }}>
                    {effectiveNowPlaying.title} — {effectiveNowPlaying.artist}
                  </h4>
                  <div style={{ display: 'flex', gap: '0.5rem', margin: '0.6rem 0', flexWrap: 'wrap' }}>
                    <span className="pill" style={{ color: 'var(--accent-emerald)' }}>
                      {effectiveNowPlaying.bpm} BPM
                    </span>
                    <span className="pill" style={{ color: 'var(--accent-cyan)' }}>
                      Key {effectiveNowPlaying.camelotKey}
                    </span>
                    <span className="pill">Energy {effectiveNowPlaying.energy}</span>
                    <span className="pill">Valence {effectiveNowPlaying.valence}</span>
                  </div>
                  {effectiveNowPlaying.audioAssetUrl && (
                    <audio
                      controls
                      preload="none"
                      src={resolveAssetUrl(effectiveNowPlaying.audioAssetUrl)}
                      style={{ width: '100%', marginTop: '0.5rem' }}
                      data-testid="now-playing-audio"
                    />
                  )}
                </div>
              ) : (
                <p style={{ color: 'var(--text-secondary)' }}>
                  No track currently assigned to Now Playing.
                </p>
              )}

              <div
                style={{
                  marginTop: '1.15rem',
                  paddingTop: '0.85rem',
                  borderTop: '1px solid var(--border-subtle)',
                  fontSize: '0.84rem',
                  color: 'var(--text-secondary)',
                }}
              >
                <div>BPM Tolerance Window: ±{lounge.settings?.bpmTolerancePct}%</div>
                <div>AI DJ Banter Verbosity: {lounge.settings?.aiVerbosity}</div>
                <div>
                  Soundclash Queue Battles:{' '}
                  {lounge.settings?.soundclashEnabled ? 'Enabled' : 'Disabled'}
                </div>
              </div>
            </div>

            {/* Card 2: Next Up Queue (Realtime Queue Updates & Connected Voting) */}
            <div className="card" data-testid="next-up-queue-card">
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  marginBottom: '0.85rem',
                  flexWrap: 'wrap',
                  gap: '0.5rem',
                }}
              >
                <h3 style={{ margin: 0 }}>
                  Next Up Queue ({effectiveQueue.length})
                </h3>
                <div style={{ display: 'flex', gap: '0.4rem', alignItems: 'center' }}>
                  {isMutationsFrozen && (
                    <span
                      className="pill"
                      style={{
                        color: 'var(--accent-amber)',
                        borderColor: 'rgba(245, 158, 11, 0.4)',
                      }}
                      data-testid="queue-frozen-pill"
                    >
                      🔒 FROZEN
                    </span>
                  )}
                  <span className="pill" style={{ fontSize: '0.75rem' }} data-testid="queue-version-pill">
                    v{queueVersion}
                  </span>
                </div>
              </div>

              {effectiveQueue.length === 0 ? (
                <p style={{ color: 'var(--text-secondary)' }} data-testid="queue-empty-msg">
                  No tracks currently in Next Up queue.
                </p>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem' }} data-testid="queue-items-list">
                  {effectiveQueue.map((track, idx) => {
                    const trackId = track.trackId || track.queueEntryId;
                    const isSoundclashWinnerSlot =
                      idx === 0 &&
                      Boolean(
                        (lastResolvedBattle?.winningTrackId &&
                          track.trackId === lastResolvedBattle.winningTrackId) ||
                          lastQueueReason === 'battle'
                      );
                    return (
                      <div
                        key={track.queueEntryId || trackId}
                        style={{
                          display: 'flex',
                          justifyContent: 'space-between',
                          alignItems: 'center',
                          padding: '0.6rem 0.85rem',
                          borderRadius: '8px',
                          background: isSoundclashWinnerSlot
                            ? 'rgba(30, 215, 96, 0.08)'
                            : 'var(--bg-secondary)',
                          border: isSoundclashWinnerSlot
                            ? '1px solid rgba(30, 215, 96, 0.55)'
                            : '1px solid var(--border-subtle)',
                          gap: '0.5rem',
                        }}
                        data-testid={`queue-item-${trackId}`}
                      >
                        <div style={{ minWidth: 0, flex: 1 }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
                            <span
                              style={{
                                fontFamily: 'monospace',
                                fontSize: '0.8rem',
                                color: isSoundclashWinnerSlot ? '#1ED760' : 'var(--text-secondary)',
                                fontWeight: isSoundclashWinnerSlot ? 700 : 400,
                              }}
                            >
                              #{idx + 1}
                            </span>
                            <strong
                              style={{
                                fontSize: '0.88rem',
                                whiteSpace: 'nowrap',
                                overflow: 'hidden',
                                textOverflow: 'ellipsis',
                              }}
                            >
                              {track.title}
                            </strong>
                            {isSoundclashWinnerSlot && (
                              <span
                                className="pill"
                                style={{
                                  fontSize: '0.68rem',
                                  padding: '0.1rem 0.45rem',
                                  color: '#1ED760',
                                  background: 'rgba(30, 215, 96, 0.14)',
                                  borderColor: 'rgba(30, 215, 96, 0.45)',
                                }}
                                data-testid="queue-soundclash-winner-badge"
                              >
                                🏆 SOUNDCLASH WINNER
                              </span>
                            )}
                          </div>
                          <div
                            style={{
                              fontSize: '0.78rem',
                              color: 'var(--text-secondary)',
                              whiteSpace: 'nowrap',
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                            }}
                          >
                            {track.artist} • {track.bpm} BPM • Key {track.camelotKey} • Energy {track.energy}
                          </div>
                        </div>

                        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
                          <span
                            className="pill"
                            style={{
                              fontFamily: 'monospace',
                              fontWeight: 700,
                              color: track.voteCount > 0 ? 'var(--accent-emerald)' : 'var(--text-secondary)',
                            }}
                            data-testid={`vote-count-${trackId}`}
                          >
                            ▲ {track.voteCount ?? 0}
                          </span>

                          <button
                            type="button"
                            className="btn btn-secondary"
                            disabled={isVotingDisabled}
                            onClick={() => voteTrack && voteTrack(track.trackId)}
                            style={{ padding: '0.3rem 0.65rem', fontSize: '0.8rem' }}
                            title={
                              isMutationsFrozen
                                ? 'Queue mutations are currently frozen'
                                : connectionStatus !== 'connected'
                                ? 'Connecting to realtime session...'
                                : 'Vote for track'
                            }
                            data-testid={`btn-vote-${trackId}`}
                          >
                            ▲ Vote
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Card 3: Soundclash Queue Battle Arena (Module 12 Frontend Phase 3) */}
            <SoundclashArenaPanel
              loungeId={lounge.loungeId || loungeId}
              lounge={lounge}
              currentUser={user}
              soundclash={effectiveSoundclash}
              lastResolvedBattle={lastResolvedBattle}
              nowPlaying={effectiveNowPlaying}
              catalogTracks={availableTracks}
              trackLookup={trackLookup}
              connectionStatus={connectionStatus}
              isMutationsFrozen={isMutationsFrozen}
              wsError={wsError}
              onVoteSoundclash={voteSoundclash}
              onBattleActionComplete={fetchLoungeDetail}
              onReconnect={reconnectWebSocket}
            />

            {/* Card 4: AI DJ Transition Banter Feed (Module 10 Frontend Slice A) */}
            <TransitionBanterFeed
              announcements={aiAnnouncements}
              connectionStatus={connectionStatus}
              loading={loading}
              aiVerbosity={lounge.settings?.aiVerbosity}
              trackLookup={trackLookup}
              onReconnect={reconnectWebSocket}
            />

            {/* Card 4: Live Room Sentiment Meter (Module 11 Frontend) */}
            <SentimentMeter
              sentiment={sentiment}
              fallbackScore={lounge.sentimentScore}
              connectionStatus={connectionStatus}
              onReconnect={reconnectWebSocket}
            />

            {/* Card 5: Live Lounge Chat with Per-Message Sentiment Badges (Module 11 Frontend) */}
            <LiveChatPanel
              messages={chatMessages}
              typingUsers={typingUsers}
              connectionStatus={connectionStatus}
              loungeStatus={lounge.status}
              currentUserId={user?.id || null}
              isCurrentUserMuted={isCurrentUserMuted}
              onSendMessage={sendChatMessage}
              onTyping={sendTyping}
              onReaction={sendReaction}
              onReconnect={reconnectWebSocket}
            />

            {/* Card 6: Room Participants (Existing REST Presence) */}
            <div className="card">
              <h3 style={{ marginTop: 0 }}>
                Room Participants ({lounge.participants?.length || 0})
              </h3>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem' }}>
                {(lounge.participants || []).map((p) => (
                  <div
                    key={p.userId}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      padding: '0.6rem 0.85rem',
                      borderRadius: '8px',
                      background: 'var(--bg-secondary)',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
                    <div>
                      <strong>{p.displayName}</strong>{' '}
                      <span
                        style={{
                          fontSize: '0.78rem',
                          color: 'var(--text-secondary)',
                          fontFamily: 'monospace',
                        }}
                      >
                        ({p.userId})
                      </span>
                      {p.isMuted && (
                        <span
                          className="pill"
                          style={{
                            marginLeft: '0.5rem',
                            color: 'var(--accent-danger)',
                          }}
                        >
                          MUTED
                        </span>
                      )}
                    </div>
                    <span className={`role-badge role-${p.role}`}>{p.role}</span>
                  </div>
                ))}
              </div>
            </div>
          </div>

          {/* AI DJ RAG Q&A Drawer (Module 10 Frontend Slice B) */}
          <RagQaDrawer
            loungeId={lounge.loungeId || loungeId}
            currentTrackId={effectiveNowPlaying?.trackId || null}
            availableTracks={availableTracks}
            trackLookup={trackLookup}
            loungeStatus={lounge.status}
          />
        </>
      )}
    </div>
  );
}
