/**
 * Live Room Sentiment Meter (Module 11 Frontend — REQ-008, REQ-035, REQ-041, REQ-064).
 *
 * Consumes the authoritative `sentiment` state from the single War Room `useLoungeWebSocket`
 * connection (`lounge.state.snapshot` and `lounge.sentiment.score`) without creating
 * duplicate WebSocket connections or listeners.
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

export const POSITIVE_SENTIMENT_THRESHOLD = 0.58;
export const NEGATIVE_SENTIMENT_THRESHOLD = 0.42;

/**
 * Maps rolling sentiment score and sample size to a calibrated mood descriptor
 * matching backend thresholds (POSITIVE >= 0.58, NEGATIVE <= 0.42).
 */
export function classifyRoomSentiment(rollingScore, sampleSize = 0) {
  const numericScore = Number(rollingScore);
  const score = Number.isFinite(numericScore)
    ? Math.max(0, Math.min(1, numericScore))
    : 0.5;
  const count = Number.isFinite(Number(sampleSize)) ? Math.max(0, Math.round(Number(sampleSize))) : 0;

  if (count === 0 && Math.abs(score - 0.5) < 0.005) {
    return {
      bucket: 'neutral',
      label: 'Awaiting Signal',
      toneColor: COLORS.textSecondary,
      badgeBg: 'rgba(148, 163, 184, 0.12)',
      badgeBorder: 'rgba(148, 163, 184, 0.3)',
      barGradient: 'linear-gradient(90deg, #64748B 0%, #94A3B8 100%)',
      energyHint: 'No live chat samples in the current window yet — AI DJ is holding a balanced baseline.',
    };
  }

  if (score >= POSITIVE_SENTIMENT_THRESHOLD) {
    return {
      bucket: 'positive',
      label: 'High Energy',
      toneColor: COLORS.accentGreen,
      badgeBg: 'rgba(30, 215, 96, 0.14)',
      badgeBorder: 'rgba(30, 215, 96, 0.4)',
      barGradient: 'linear-gradient(90deg, #16A34A 0%, #1ED760 100%)',
      energyHint: 'Crowd energy is surging — AI DJ favors high-energy harmonic segues.',
    };
  }

  if (score <= NEGATIVE_SENTIMENT_THRESHOLD) {
    return {
      bucket: 'negative',
      label: 'Energy Dip',
      toneColor: COLORS.accentDanger,
      badgeBg: 'rgba(239, 68, 68, 0.14)',
      badgeBorder: 'rgba(239, 68, 68, 0.4)',
      barGradient: 'linear-gradient(90deg, #DC2626 0%, #F97316 100%)',
      energyHint: 'Chat signals fatigue — AI DJ favors a smoother energy pullback.',
    };
  }

  return {
    bucket: 'neutral',
    label: 'Balanced Vibe',
    toneColor: COLORS.accentAi,
    badgeBg: 'rgba(155, 138, 251, 0.14)',
    badgeBorder: 'rgba(155, 138, 251, 0.38)',
    barGradient: 'linear-gradient(90deg, #7C3AED 0%, #9B8AFB 100%)',
    energyHint: 'Room mood is steady — AI DJ balances harmonic closeness and groove.',
  };
}

/**
 * Formats trend direction and percentage delta for the sentiment trend pill.
 */
export function formatTrendBadge(trend, rollingScore, previousScore, sampleSize = 0) {
  const safeCount = Number.isFinite(Number(sampleSize)) ? Math.max(0, Math.round(Number(sampleSize))) : 0;
  const hasPrev =
    safeCount > 0 &&
    previousScore !== null &&
    previousScore !== undefined &&
    Number.isFinite(Number(previousScore));

  const deltaPct = hasPrev
    ? Math.round((Number(rollingScore) - Number(previousScore)) * 100)
    : 0;
  const deltaText =
    hasPrev && deltaPct !== 0
      ? ` (${deltaPct > 0 ? `+${deltaPct}%` : `${deltaPct}%`})`
      : '';

  if (trend === 'rising') {
    return {
      direction: 'rising',
      icon: '↗',
      label: `Rising${deltaText}`,
      color: COLORS.accentGreen,
      bg: 'rgba(30, 215, 96, 0.12)',
      border: 'rgba(30, 215, 96, 0.35)',
    };
  }

  if (trend === 'falling') {
    return {
      direction: 'falling',
      icon: '↘',
      label: `Falling${deltaText}`,
      color: COLORS.accentDanger,
      bg: 'rgba(239, 68, 68, 0.12)',
      border: 'rgba(239, 68, 68, 0.35)',
    };
  }

  return {
    direction: 'steady',
    icon: '→',
    label: 'Steady',
    color: COLORS.textSecondary,
    bg: 'rgba(148, 163, 184, 0.1)',
    border: COLORS.borderSubtle,
  };
}

export default function SentimentMeter({
  sentiment = null,
  fallbackScore = null,
  connectionStatus = 'idle',
  onReconnect = null,
}) {
  const hasLiveSnapshot = Boolean(
    sentiment && (sentiment.updatedAt !== null || (sentiment.sampleSize ?? 0) > 0)
  );
  const rawScore = hasLiveSnapshot
    ? sentiment.rollingScore
    : fallbackScore !== null && fallbackScore !== undefined && Number.isFinite(Number(fallbackScore))
    ? Number(fallbackScore)
    : sentiment?.rollingScore ?? 0.5;

  const rollingScore = Math.max(0, Math.min(1, Number.isFinite(Number(rawScore)) ? Number(rawScore) : 0.5));
  const scorePct = Math.round(rollingScore * 100);
  const windowSeconds =
    Number.isFinite(Number(sentiment?.windowSeconds)) && Number(sentiment.windowSeconds) > 0
      ? Math.round(Number(sentiment.windowSeconds))
      : 60;
  const sampleSize =
    Number.isFinite(Number(sentiment?.sampleSize)) && Number(sentiment.sampleSize) >= 0
      ? Math.round(Number(sentiment.sampleSize))
      : 0;

  const mood = classifyRoomSentiment(rollingScore, sampleSize);
  const trendMeta = formatTrendBadge(
    sentiment?.trend || 'steady',
    rollingScore,
    sentiment?.previousScore ?? null,
    sampleSize
  );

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
          data-testid="sentiment-status-pill"
        >
          ● LIVE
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
          data-testid="sentiment-status-pill"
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
          data-testid="sentiment-status-pill"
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
          data-testid="sentiment-status-pill"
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
        data-testid="sentiment-status-pill"
      >
        ● STANDBY
      </span>
    );
  };

  return (
    <section
      className="card"
      aria-label="Live Room Sentiment Meter"
      style={{
        background: COLORS.bgCard,
        border: `1px solid ${COLORS.borderSubtle}`,
        borderRadius: '12px',
        display: 'flex',
        flexDirection: 'column',
        gap: '0.85rem',
      }}
      data-testid="sentiment-meter"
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
              background: 'rgba(30, 215, 96, 0.14)',
              border: '1px solid rgba(30, 215, 96, 0.4)',
              color: COLORS.accentGreen,
              fontSize: '0.82rem',
              fontWeight: 800,
            }}
          >
            ⚡
          </span>
          <h3 style={{ margin: 0, color: COLORS.textPrimary, fontSize: '1.05rem' }}>
            Room Energy &amp; Sentiment
          </h3>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
          <span
            className="pill"
            style={{
              color: COLORS.accentAi,
              background: 'rgba(155, 138, 251, 0.1)',
              borderColor: 'rgba(155, 138, 251, 0.32)',
              fontSize: '0.72rem',
              fontFamily: 'monospace',
            }}
            data-testid="sentiment-window-pill"
          >
            {windowSeconds}s Window
          </span>
          {renderStatusPill()}
        </div>
      </div>

      {/* Reconnecting / Disconnected Notices (preserve last known gauge value) */}
      {isReconnecting && (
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
          data-testid="sentiment-connection-notice"
        >
          Reconnecting to live sentiment stream (15s grace). Showing last recorded room energy.
        </div>
      )}

      {isDisconnected && (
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
          data-testid="sentiment-connection-notice"
        >
          <span>Live sentiment updates paused while disconnected.</span>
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
              data-testid="sentiment-reconnect-btn"
            >
              Reconnect
            </button>
          )}
        </div>
      )}

      {/* Primary Readout & Trend */}
      <div
        style={{
          padding: '0.9rem 1rem',
          borderRadius: '10px',
          background: COLORS.bgDeep,
          border: `1px solid ${COLORS.borderSubtle}`,
          display: 'flex',
          flexDirection: 'column',
          gap: '0.75rem',
        }}
      >
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'baseline',
            flexWrap: 'wrap',
            gap: '0.6rem',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'baseline', gap: '0.55rem' }}>
            <span
              style={{
                fontSize: '1.9rem',
                fontWeight: 800,
                lineHeight: 1.1,
                color: mood.toneColor,
                fontFamily: 'monospace',
              }}
              data-testid="sentiment-score-percent"
            >
              {scorePct}%
            </span>
            <span
              style={{
                fontSize: '0.8rem',
                color: COLORS.textSecondary,
                fontFamily: 'monospace',
              }}
              data-testid="sentiment-score-raw"
            >
              ({rollingScore.toFixed(2)} / 1.00)
            </span>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
            <span
              className="pill"
              style={{
                color: mood.toneColor,
                background: mood.badgeBg,
                borderColor: mood.badgeBorder,
                fontSize: '0.75rem',
                fontWeight: 700,
              }}
              data-testid="sentiment-mood-badge"
            >
              {mood.label}
            </span>
            <span
              className="pill"
              style={{
                color: trendMeta.color,
                background: trendMeta.bg,
                borderColor: trendMeta.border,
                fontSize: '0.74rem',
                fontWeight: 700,
              }}
              data-testid="sentiment-trend-pill"
              aria-label={`Sentiment trend: ${trendMeta.label}`}
            >
              <span aria-hidden="true">{trendMeta.icon}</span> {trendMeta.label}
            </span>
          </div>
        </div>

        {/* Animated Live Energy Gauge Bar */}
        <div>
          <div
            role="meter"
            aria-label="Room rolling sentiment score"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={scorePct}
            aria-valuetext={`${scorePct}% — ${mood.label}`}
            style={{
              position: 'relative',
              width: '100%',
              height: '12px',
              borderRadius: '999px',
              background: '#16211C',
              border: `1px solid ${COLORS.borderSubtle}`,
              overflow: 'hidden',
            }}
            data-testid="sentiment-gauge-track"
          >
            <div
              style={{
                width: `${scorePct}%`,
                height: '100%',
                borderRadius: '999px',
                background: mood.barGradient,
                transition: 'width 320ms ease, background 280ms ease',
              }}
              data-testid="sentiment-gauge-fill"
            />
            {/* Threshold marker ticks at 42% (Negative) and 58% (Positive) */}
            <span
              aria-hidden="true"
              style={{
                position: 'absolute',
                left: '42%',
                top: 0,
                bottom: 0,
                width: '1px',
                background: 'rgba(248, 250, 252, 0.22)',
              }}
            />
            <span
              aria-hidden="true"
              style={{
                position: 'absolute',
                left: '58%',
                top: 0,
                bottom: 0,
                width: '1px',
                background: 'rgba(248, 250, 252, 0.22)',
              }}
            />
          </div>

          <div
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              marginTop: '0.35rem',
              fontSize: '0.72rem',
              color: COLORS.textSecondary,
            }}
          >
            <span>Fatigued (0%)</span>
            <span>Balanced (50%)</span>
            <span>Hyped (100%)</span>
          </div>
        </div>
      </div>

      {/* Footer Metadata & Empty-State / Curation Hint */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '0.5rem',
          fontSize: '0.8rem',
          color: COLORS.textSecondary,
        }}
      >
        <span data-testid="sentiment-curation-hint">{mood.energyHint}</span>
        <span
          className="pill"
          style={{
            fontFamily: 'monospace',
            fontSize: '0.74rem',
            color: sampleSize > 0 ? COLORS.textPrimary : COLORS.textSecondary,
            borderColor: COLORS.borderSubtle,
          }}
          data-testid="sentiment-sample-size"
        >
          {sampleSize === 1 ? '1 msg sampled' : `${sampleSize} msgs sampled`}
        </span>
      </div>

      {sampleSize === 0 && (
        <div
          style={{
            padding: '0.6rem 0.75rem',
            borderRadius: '8px',
            background: COLORS.bgDeep,
            border: `1px dashed ${COLORS.borderSubtle}`,
            fontSize: '0.78rem',
            color: COLORS.textSecondary,
          }}
          data-testid="sentiment-empty-state"
        >
          {isConnecting
            ? 'Connecting to live sentiment telemetry...'
            : 'No messages scored in the last 60 seconds. Drop a chat message to move the energy meter.'}
        </div>
      )}
    </section>
  );
}
