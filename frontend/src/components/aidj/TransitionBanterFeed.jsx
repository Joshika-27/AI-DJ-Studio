/**
 * AI DJ Transition Banter Feed (Module 10 Frontend Slice A — REQ-036, REQ-040, REQ-067).
 *
 * Displays live AI DJ transition/segue announcements received over the existing
 * WebSocket `lounge.ai.dj_announcement` stream without creating duplicate connections.
 */

import React from 'react';

const COLORS = {
  bgDeep: '#080D0B',
  bgCard: '#111916',
  borderSubtle: '#26332D',
  accentGreen: '#1ED760',
  accentAi: '#9B8AFB',
  accentAmber: '#F59E0B',
  accentOrange: '#F97316',
  accentDanger: '#EF4444',
  textPrimary: '#F8FAFC',
  textSecondary: '#94A3B8',
};

/**
 * Formats an epoch millisecond timestamp or ISO-8601 string into a concise HH:MM:SS UTC label.
 * Falls back cleanly to null for invalid or missing inputs.
 */
export function formatBanterTimestamp(value) {
  if (value === null || value === undefined || value === '') {
    return null;
  }
  const date = typeof value === 'number' ? new Date(value) : new Date(String(value));
  if (Number.isNaN(date.getTime())) {
    return null;
  }
  const hh = String(date.getUTCHours()).padStart(2, '0');
  const mm = String(date.getUTCMinutes()).padStart(2, '0');
  const ss = String(date.getUTCSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss} UTC`;
}

export default function TransitionBanterFeed({
  announcements = [],
  connectionStatus = 'idle',
  loading = false,
  aiVerbosity = 'normal',
  trackLookup = {},
  onReconnect = null,
}) {
  const safeAnnouncements = Array.isArray(announcements) ? announcements : [];
  // Render newest announcement first so live segue banter is immediately visible
  const orderedAnnouncements = [...safeAnnouncements].reverse();

  const isConnected = connectionStatus === 'connected';
  const isConnecting = connectionStatus === 'connecting';
  const isReconnecting = connectionStatus === 'reconnecting';
  const isDisconnected = connectionStatus === 'disconnected' || connectionStatus === 'error';

  const renderStatusPill = () => {
    if (isConnected) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.accentGreen,
            background: 'rgba(30, 215, 96, 0.1)',
            borderColor: 'rgba(30, 215, 96, 0.35)',
            fontSize: '0.72rem',
            fontWeight: 700,
          }}
          data-testid="banter-status-pill"
        >
          ● LIVE FEED
        </span>
      );
    }
    if (isConnecting) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.accentAmber,
            background: 'rgba(245, 158, 11, 0.12)',
            borderColor: 'rgba(245, 158, 11, 0.35)',
            fontSize: '0.72rem',
            fontWeight: 700,
          }}
          data-testid="banter-status-pill"
        >
          ● CONNECTING
        </span>
      );
    }
    if (isReconnecting) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.accentOrange,
            background: 'rgba(249, 115, 22, 0.12)',
            borderColor: 'rgba(249, 115, 22, 0.35)',
            fontSize: '0.72rem',
            fontWeight: 700,
          }}
          data-testid="banter-status-pill"
        >
          ● RECONNECTING
        </span>
      );
    }
    if (isDisconnected) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.accentDanger,
            background: 'rgba(239, 68, 68, 0.12)',
            borderColor: 'rgba(239, 68, 68, 0.35)',
            fontSize: '0.72rem',
            fontWeight: 700,
          }}
          data-testid="banter-status-pill"
        >
          ● PAUSED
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
          fontWeight: 600,
        }}
        data-testid="banter-status-pill"
      >
        ● STANDBY
      </span>
    );
  };

  return (
    <section
      className="card"
      aria-label="AI DJ Transition Banter Feed"
      style={{
        background: COLORS.bgCard,
        border: `1px solid ${COLORS.borderSubtle}`,
        borderRadius: '12px',
        display: 'flex',
        flexDirection: 'column',
        gap: '0.85rem',
      }}
      data-testid="transition-banter-feed"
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
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.55rem', flexWrap: 'wrap' }}>
          <span
            aria-hidden="true"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              width: '26px',
              height: '26px',
              borderRadius: '8px',
              background: 'rgba(155, 138, 251, 0.16)',
              border: '1px solid rgba(155, 138, 251, 0.45)',
              color: COLORS.accentAi,
              fontSize: '0.78rem',
              fontWeight: 800,
            }}
          >
            AI
          </span>
          <h3 style={{ margin: 0, color: COLORS.textPrimary, fontSize: '1.05rem' }}>
            AI DJ Banter Feed ({orderedAnnouncements.length})
          </h3>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
          {aiVerbosity && (
            <span
              className="pill"
              style={{
                color: COLORS.accentAi,
                background: 'rgba(155, 138, 251, 0.1)',
                borderColor: 'rgba(155, 138, 251, 0.32)',
                fontSize: '0.72rem',
                textTransform: 'uppercase',
              }}
              data-testid="banter-verbosity-pill"
            >
              Verbosity: {aiVerbosity}
            </span>
          )}
          {renderStatusPill()}
        </div>
      </div>

      {/* Connection Interruption Notice */}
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
          data-testid="banter-connection-notice"
        >
          Connection interrupted — reconnecting to live AI DJ announcements (15s grace). Previous
          banter remains visible.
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
            flexWrap: 'wrap',
            gap: '0.5rem',
          }}
          data-testid="banter-connection-notice"
        >
          <span>Live AI DJ banter feed paused while disconnected.</span>
          {typeof onReconnect === 'function' && (
            <button
              type="button"
              onClick={onReconnect}
              style={{
                background: 'transparent',
                border: `1px solid ${COLORS.accentGreen}`,
                borderRadius: '6px',
                color: COLORS.accentGreen,
                cursor: 'pointer',
                fontSize: '0.75rem',
                fontWeight: 700,
                padding: '0.2rem 0.55rem',
              }}
              data-testid="banter-btn-reconnect"
            >
              Reconnect
            </button>
          )}
        </div>
      )}

      {/* Body: Loading / Empty / Live Feed */}
      {loading && orderedAnnouncements.length === 0 ? (
        <div
          style={{
            padding: '1.25rem',
            borderRadius: '10px',
            background: COLORS.bgDeep,
            border: `1px solid ${COLORS.borderSubtle}`,
            color: COLORS.textSecondary,
            fontSize: '0.86rem',
            textAlign: 'center',
          }}
          data-testid="banter-loading"
        >
          Syncing AI DJ banter feed...
        </div>
      ) : orderedAnnouncements.length === 0 ? (
        <div
          style={{
            padding: '1.25rem',
            borderRadius: '10px',
            background: COLORS.bgDeep,
            border: `1px dashed ${COLORS.borderSubtle}`,
            color: COLORS.textSecondary,
            fontSize: '0.86rem',
          }}
          data-testid="banter-empty"
        >
          {isConnecting
            ? 'Connecting to the lounge stream — AI DJ announcements will appear once live.'
            : isDisconnected
            ? 'Reconnect to start receiving live AI DJ transition announcements.'
            : 'AI DJ is listening — transition banter and segue announcements will appear here live.'}
        </div>
      ) : (
        <div
          role="log"
          aria-live="polite"
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: '0.65rem',
            maxHeight: '360px',
            overflowY: 'auto',
            paddingRight: '0.15rem',
          }}
          data-testid="banter-list"
        >
          {orderedAnnouncements.map((item, idx) => {
            const isLatest = idx === 0;
            const formattedTime = formatBanterTimestamp(item.ts ?? item.createdAt);
            const trackMeta = item.relatedTrackId ? trackLookup?.[item.relatedTrackId] : null;
            const trackLabel = trackMeta
              ? `${trackMeta.title}${trackMeta.artist ? ` — ${trackMeta.artist}` : ''}`
              : item.relatedTrackId;
            const sourceEvents = Array.isArray(item.sourceEvents) ? item.sourceEvents : [];

            return (
              <article
                key={item.id || `banter_${idx}`}
                style={{
                  padding: '0.8rem 0.95rem',
                  borderRadius: '10px',
                  background: COLORS.bgDeep,
                  border: isLatest
                    ? '1px solid rgba(155, 138, 251, 0.5)'
                    : `1px solid ${COLORS.borderSubtle}`,
                  boxShadow: isLatest ? '0 0 0 1px rgba(155, 138, 251, 0.15)' : 'none',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: '0.5rem',
                }}
                data-testid={`banter-item-${idx}`}
              >
                {/* Announcement Meta Header */}
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    flexWrap: 'wrap',
                    gap: '0.4rem',
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
                    <span
                      style={{
                        fontSize: '0.72rem',
                        fontWeight: 700,
                        letterSpacing: '0.04em',
                        textTransform: 'uppercase',
                        color: COLORS.accentAi,
                      }}
                    >
                      AI DJ
                    </span>
                    {isLatest && (
                      <span
                        className="pill"
                        style={{
                          padding: '0.08rem 0.45rem',
                          fontSize: '0.68rem',
                          fontWeight: 700,
                          color: COLORS.accentGreen,
                          background: 'rgba(30, 215, 96, 0.12)',
                          borderColor: 'rgba(30, 215, 96, 0.35)',
                        }}
                        data-testid="banter-latest-badge"
                      >
                        LATEST
                      </span>
                    )}
                  </div>

                  {formattedTime && (
                    <time
                      dateTime={item.createdAt || undefined}
                      style={{
                        fontFamily: 'monospace',
                        fontSize: '0.74rem',
                        color: COLORS.textSecondary,
                      }}
                      data-testid={`banter-time-${idx}`}
                    >
                      {formattedTime}
                    </time>
                  )}
                </div>

                {/* Grounded Banter Copy */}
                <p
                  style={{
                    margin: 0,
                    color: COLORS.textPrimary,
                    fontSize: '0.9rem',
                    lineHeight: 1.5,
                    wordBreak: 'break-word',
                  }}
                  data-testid={`banter-text-${idx}`}
                >
                  {item.text}
                </p>

                {/* Related Track & Source Event Citations */}
                {(trackLabel || sourceEvents.length > 0) && (
                  <div
                    style={{
                      display: 'flex',
                      flexWrap: 'wrap',
                      alignItems: 'center',
                      gap: '0.4rem',
                      paddingTop: '0.2rem',
                    }}
                  >
                    {trackLabel && (
                      <span
                        className="pill"
                        style={{
                          fontSize: '0.72rem',
                          color: COLORS.textSecondary,
                          background: 'rgba(255, 255, 255, 0.03)',
                          borderColor: COLORS.borderSubtle,
                        }}
                        data-testid={`banter-track-${idx}`}
                      >
                        ♪ {trackLabel}
                      </span>
                    )}
                    {sourceEvents.map((evtId) => (
                      <span
                        key={evtId}
                        className="pill"
                        style={{
                          fontFamily: 'monospace',
                          fontSize: '0.7rem',
                          color: COLORS.accentAi,
                          background: 'rgba(155, 138, 251, 0.14)',
                          borderColor: 'rgba(155, 138, 251, 0.35)',
                        }}
                        title={`Grounded timeline metadata citation: ${evtId}`}
                        data-testid={`banter-source-event-${evtId}`}
                      >
                        {evtId}
                      </span>
                    ))}
                  </div>
                )}
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
