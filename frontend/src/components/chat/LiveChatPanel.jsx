/**
 * Live Lounge Chat Panel with Per-Message Sentiment Badges (Module 11 Frontend — REQ-008, REQ-023, REQ-063).
 *
 * Renders real-time `lounge.chat.message` traffic from the single War Room `useLoungeWebSocket`
 * connection, displaying calibrated per-message sentiment badges (`positive`, `neutral`, `negative`),
 * typing indicators, quick reactions, reconnect notices, and a validated 500-character composer.
 */

import React, { useMemo, useState } from 'react';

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

export const MAX_CHAT_LENGTH = 500;

export const SENTIMENT_BADGE_CONFIG = Object.freeze({
  positive: {
    bucket: 'positive',
    label: 'Positive',
    icon: '▲',
    color: COLORS.accentGreen,
    bg: 'rgba(30, 215, 96, 0.14)',
    border: 'rgba(30, 215, 96, 0.4)',
  },
  neutral: {
    bucket: 'neutral',
    label: 'Neutral',
    icon: '●',
    color: COLORS.accentAi,
    bg: 'rgba(155, 138, 251, 0.14)',
    border: 'rgba(155, 138, 251, 0.35)',
  },
  negative: {
    bucket: 'negative',
    label: 'Negative',
    icon: '▼',
    color: COLORS.accentDanger,
    bg: 'rgba(239, 68, 68, 0.14)',
    border: 'rgba(239, 68, 68, 0.4)',
  },
});

export function getSentimentBadgeMeta(bucket) {
  if (typeof bucket !== 'string') {
    return SENTIMENT_BADGE_CONFIG.neutral;
  }
  const key = bucket.trim().toLowerCase();
  return SENTIMENT_BADGE_CONFIG[key] || SENTIMENT_BADGE_CONFIG.neutral;
}

export function formatChatTimestamp(value) {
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

export default function LiveChatPanel({
  messages = [],
  typingUsers = [],
  connectionStatus = 'idle',
  loungeStatus = 'live',
  currentUserId = null,
  isCurrentUserMuted = false,
  onSendMessage = null,
  onTyping = null,
  onReaction = null,
  onReconnect = null,
}) {
  const [draft, setDraft] = useState('');
  const [validationError, setValidationError] = useState(null);

  const safeMessages = Array.isArray(messages) ? messages : [];
  const safeTyping = Array.isArray(typingUsers)
    ? typingUsers.filter((u) => u && u.userId && u.userId !== currentUserId)
    : [];

  const isConnected = connectionStatus === 'connected';
  const isConnecting = connectionStatus === 'connecting';
  const isReconnecting = connectionStatus === 'reconnecting';
  const isDisconnected = connectionStatus === 'disconnected' || connectionStatus === 'error';
  const isEnded = loungeStatus === 'ended';

  const isInputDisabled = !isConnected || isEnded || isCurrentUserMuted;

  const bucketCounts = useMemo(() => {
    const counts = { positive: 0, neutral: 0, negative: 0 };
    safeMessages.forEach((msg) => {
      const meta = getSentimentBadgeMeta(msg?.sentimentBucket);
      counts[meta.bucket] += 1;
    });
    return counts;
  }, [safeMessages]);

  const handleDraftChange = (e) => {
    const nextVal = e.target.value;
    setDraft(nextVal);
    if (validationError) {
      setValidationError(null);
    }
    if (typeof onTyping === 'function' && isConnected && !isEnded && !isCurrentUserMuted) {
      onTyping(nextVal.trim().length > 0);
    }
  };

  const handleSubmit = (e) => {
    if (e && typeof e.preventDefault === 'function') {
      e.preventDefault();
    }
    if (isInputDisabled) {
      return;
    }
    const trimmed = draft.trim();
    if (!trimmed) {
      setValidationError('Enter a message before sending.');
      return;
    }
    if (trimmed.length > MAX_CHAT_LENGTH) {
      setValidationError(`Messages must be ${MAX_CHAT_LENGTH} characters or fewer.`);
      return;
    }
    if (typeof onSendMessage === 'function') {
      const sent = onSendMessage(trimmed);
      if (sent !== false) {
        setDraft('');
        setValidationError(null);
        if (typeof onTyping === 'function') {
          onTyping(false);
        }
      } else {
        setValidationError('Unable to send message while reconnecting.');
      }
    }
  };

  const renderStatusPill = () => {
    if (isEnded) {
      return (
        <span
          className="pill"
          style={{
            color: COLORS.textSecondary,
            borderColor: COLORS.borderSubtle,
            fontSize: '0.72rem',
            fontWeight: 700,
          }}
          data-testid="chat-status-pill"
        >
          ● ENDED
        </span>
      );
    }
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
          data-testid="chat-status-pill"
        >
          ● LIVE CHAT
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
          data-testid="chat-status-pill"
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
          data-testid="chat-status-pill"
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
          data-testid="chat-status-pill"
        >
          ● OFFLINE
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
        data-testid="chat-status-pill"
      >
        ● STANDBY
      </span>
    );
  };

  return (
    <section
      className="card"
      aria-label="Live Lounge Chat"
      style={{
        background: COLORS.bgCard,
        border: `1px solid ${COLORS.borderSubtle}`,
        borderRadius: '12px',
        display: 'flex',
        flexDirection: 'column',
        gap: '0.85rem',
      }}
      data-testid="live-chat-panel"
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
              width: '26px',
              height: '26px',
              borderRadius: '8px',
              background: 'rgba(155, 138, 251, 0.16)',
              border: '1px solid rgba(155, 138, 251, 0.4)',
              color: COLORS.accentAi,
              fontSize: '0.82rem',
              fontWeight: 800,
            }}
          >
            💬
          </span>
          <h3 style={{ margin: 0, color: COLORS.textPrimary, fontSize: '1.05rem' }}>
            Live Lounge Chat ({safeMessages.length})
          </h3>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', flexWrap: 'wrap' }}>
          {safeMessages.length > 0 && (
            <div
              style={{ display: 'flex', gap: '0.3rem', alignItems: 'center' }}
              data-testid="chat-sentiment-summary"
            >
              <span
                className="pill"
                style={{
                  fontSize: '0.7rem',
                  color: SENTIMENT_BADGE_CONFIG.positive.color,
                  background: SENTIMENT_BADGE_CONFIG.positive.bg,
                  borderColor: SENTIMENT_BADGE_CONFIG.positive.border,
                }}
              >
                ▲ {bucketCounts.positive}
              </span>
              <span
                className="pill"
                style={{
                  fontSize: '0.7rem',
                  color: SENTIMENT_BADGE_CONFIG.neutral.color,
                  background: SENTIMENT_BADGE_CONFIG.neutral.bg,
                  borderColor: SENTIMENT_BADGE_CONFIG.neutral.border,
                }}
              >
                ● {bucketCounts.neutral}
              </span>
              <span
                className="pill"
                style={{
                  fontSize: '0.7rem',
                  color: SENTIMENT_BADGE_CONFIG.negative.color,
                  background: SENTIMENT_BADGE_CONFIG.negative.bg,
                  borderColor: SENTIMENT_BADGE_CONFIG.negative.border,
                }}
              >
                ▼ {bucketCounts.negative}
              </span>
            </div>
          )}
          {renderStatusPill()}
        </div>
      </div>

      {/* Reconnect / Disconnected / Ended / Muted Banners */}
      {isReconnecting && !isEnded && (
        <div
          role="status"
          style={{
            padding: '0.5rem 0.75rem',
            borderRadius: '8px',
            background: 'rgba(249, 115, 22, 0.1)',
            border: '1px solid rgba(249, 115, 22, 0.35)',
            color: '#FDBA74',
            fontSize: '0.8rem',
          }}
          data-testid="chat-connection-notice"
        >
          Reconnecting to live chat (15s grace). Previous messages remain visible.
        </div>
      )}

      {isDisconnected && !isEnded && (
        <div
          role="status"
          style={{
            padding: '0.5rem 0.75rem',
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
          data-testid="chat-connection-notice"
        >
          <span>Chat disconnected — sending paused until reconnected.</span>
          {typeof onReconnect === 'function' && (
            <button
              type="button"
              className="btn btn-secondary"
              onClick={onReconnect}
              style={{
                padding: '0.22rem 0.6rem',
                fontSize: '0.75rem',
                borderColor: COLORS.borderSubtle,
                color: COLORS.accentGreen,
              }}
              data-testid="chat-reconnect-btn"
            >
              Reconnect
            </button>
          )}
        </div>
      )}

      {isEnded && (
        <div
          role="status"
          style={{
            padding: '0.5rem 0.75rem',
            borderRadius: '8px',
            background: 'rgba(148, 163, 184, 0.1)',
            border: `1px solid ${COLORS.borderSubtle}`,
            color: COLORS.textSecondary,
            fontSize: '0.8rem',
          }}
          data-testid="chat-ended-notice"
        >
          This lounge has ended — chat is read-only.
        </div>
      )}

      {isCurrentUserMuted && !isEnded && (
        <div
          role="alert"
          style={{
            padding: '0.5rem 0.75rem',
            borderRadius: '8px',
            background: 'rgba(239, 68, 68, 0.12)',
            border: '1px solid rgba(239, 68, 68, 0.35)',
            color: '#FCA5A5',
            fontSize: '0.8rem',
          }}
          data-testid="chat-muted-notice"
        >
          You are muted by the Host and cannot send chat messages.
        </div>
      )}

      {/* Message Feed */}
      <div
        role="log"
        aria-live="polite"
        aria-relevant="additions text"
        style={{
          background: COLORS.bgDeep,
          border: `1px solid ${COLORS.borderSubtle}`,
          borderRadius: '10px',
          padding: '0.75rem',
          minHeight: '160px',
          maxHeight: '300px',
          overflowY: 'auto',
          display: 'flex',
          flexDirection: 'column',
          gap: '0.55rem',
        }}
        data-testid="chat-messages-list"
      >
        {safeMessages.length === 0 ? (
          <div
            style={{
              margin: 'auto',
              textAlign: 'center',
              color: COLORS.textSecondary,
              fontSize: '0.84rem',
              padding: '1.25rem 0.5rem',
            }}
            data-testid="chat-empty-state"
          >
            {isEnded
              ? 'No chat messages were recorded in this session.'
              : isConnecting
              ? 'Connecting to live lounge chat...'
              : 'No messages yet. Say hello or react to the track to kick off the sentiment meter.'}
          </div>
        ) : (
          safeMessages.map((msg, idx) => {
            const msgId = msg.messageId || msg.id || `msg_${idx}`;
            const badge = getSentimentBadgeMeta(msg.sentimentBucket);
            const timestamp = formatChatTimestamp(msg.createdAt);
            const isOwnMessage = Boolean(currentUserId && msg.userId === currentUserId);
            const reactionEntries = msg.reactions ? Object.entries(msg.reactions) : [];

            return (
              <article
                key={msgId}
                style={{
                  padding: '0.6rem 0.75rem',
                  borderRadius: '8px',
                  background: COLORS.bgCard,
                  border: `1px solid ${COLORS.borderSubtle}`,
                  borderLeft: isOwnMessage
                    ? `3px solid ${COLORS.accentGreen}`
                    : `3px solid ${badge.color}`,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: '0.35rem',
                }}
                data-testid={`chat-message-${msgId}`}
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
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
                    <strong style={{ fontSize: '0.83rem', color: COLORS.textPrimary }}>
                      {msg.displayName || msg.userId || 'Listener'}
                    </strong>
                    <span
                      className="pill"
                      style={{
                        color: badge.color,
                        background: badge.bg,
                        borderColor: badge.border,
                        fontSize: '0.68rem',
                        fontWeight: 700,
                        padding: '0.1rem 0.45rem',
                      }}
                      data-testid={`chat-sentiment-badge-${msgId}`}
                      data-sentiment={badge.bucket}
                      aria-label={`Sentiment: ${badge.label}`}
                    >
                      <span aria-hidden="true">{badge.icon}</span> {badge.label}
                    </span>
                  </div>

                  {timestamp && (
                    <time
                      dateTime={typeof msg.createdAt === 'string' ? msg.createdAt : undefined}
                      style={{
                        fontSize: '0.72rem',
                        color: COLORS.textSecondary,
                        fontFamily: 'monospace',
                      }}
                    >
                      {timestamp}
                    </time>
                  )}
                </div>

                <p
                  style={{
                    margin: 0,
                    fontSize: '0.88rem',
                    color: COLORS.textPrimary,
                    wordBreak: 'break-word',
                  }}
                >
                  {msg.body}
                </p>

                {(reactionEntries.length > 0 || (typeof onReaction === 'function' && !isInputDisabled)) && (
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: '0.35rem',
                      flexWrap: 'wrap',
                      marginTop: '0.15rem',
                    }}
                  >
                    {reactionEntries.map(([emoji, users]) => (
                      <button
                        key={emoji}
                        type="button"
                        disabled={isInputDisabled || typeof onReaction !== 'function'}
                        onClick={() => onReaction && onReaction(msgId, emoji, 'toggle')}
                        style={{
                          background: 'rgba(155, 138, 251, 0.12)',
                          border: `1px solid ${COLORS.borderSubtle}`,
                          borderRadius: '999px',
                          color: COLORS.textPrimary,
                          fontSize: '0.72rem',
                          padding: '0.12rem 0.45rem',
                          cursor: isInputDisabled ? 'not-allowed' : 'pointer',
                        }}
                        aria-label={`React with ${emoji}`}
                      >
                        {emoji} {Array.isArray(users) ? users.length : 1}
                      </button>
                    ))}
                    {typeof onReaction === 'function' && !isInputDisabled && (
                      <button
                        type="button"
                        onClick={() => onReaction(msgId, '🔥', 'toggle')}
                        style={{
                          background: 'transparent',
                          border: `1px solid ${COLORS.borderSubtle}`,
                          borderRadius: '999px',
                          color: COLORS.textSecondary,
                          fontSize: '0.7rem',
                          padding: '0.1rem 0.4rem',
                          cursor: 'pointer',
                        }}
                        title="React with fire"
                        aria-label={`React with fire to message from ${msg.displayName || msg.userId || 'Listener'}`}
                        data-testid={`chat-quick-react-${msgId}`}
                      >
                        +🔥
                      </button>
                    )}
                  </div>
                )}
              </article>
            );
          })
        )}
      </div>

      {/* Typing Indicator */}
      {safeTyping.length > 0 && (
        <div
          style={{
            fontSize: '0.76rem',
            color: COLORS.accentAi,
            fontStyle: 'italic',
          }}
          data-testid="chat-typing-indicator"
        >
          {safeTyping.map((u) => u.displayName || u.userId).join(', ')}{' '}
          {safeTyping.length === 1 ? 'is typing...' : 'are typing...'}
        </div>
      )}

      {/* Composer Form */}
      <form
        onSubmit={handleSubmit}
        style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}
        data-testid="chat-composer-form"
      >
        <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
          <input
            type="text"
            className="form-input"
            value={draft}
            onChange={handleDraftChange}
            disabled={isInputDisabled}
            maxLength={MAX_CHAT_LENGTH}
            placeholder={
              isEnded
                ? 'Lounge has ended'
                : isCurrentUserMuted
                ? 'You are muted in this lounge'
                : isConnected
                ? 'Drop a vibe check or reaction...'
                : 'Waiting for live connection...'
            }
            aria-label="Send a live chat message"
            style={{
              flex: 1,
              background: COLORS.bgDeep,
              borderColor: COLORS.borderSubtle,
              color: COLORS.textPrimary,
            }}
            data-testid="chat-input"
          />
          <button
            type="submit"
            className="btn btn-primary"
            disabled={isInputDisabled || !draft.trim()}
            style={{
              background: COLORS.accentGreen,
              color: '#061018',
              padding: '0.55rem 0.95rem',
            }}
            data-testid="chat-send-btn"
          >
            Send
          </button>
        </div>

        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            fontSize: '0.74rem',
            color: validationError ? COLORS.accentDanger : COLORS.textSecondary,
          }}
        >
          <span role={validationError ? 'alert' : undefined}>
            {validationError || 'Messages are scored live into positive, neutral, or negative energy.'}
          </span>
          <span style={{ fontFamily: 'monospace' }}>
            {draft.length}/{MAX_CHAT_LENGTH}
          </span>
        </div>
      </form>
    </section>
  );
}
