import React, { useCallback, useEffect, useRef, useState } from 'react';
import httpClient from '../../api/httpClient';
import { formatDuration } from './PastLoungesTable';

export const TIMELINE_WIDTH = 560;
export const TIMELINE_HEIGHT = 190;
const TIMELINE_PAD = 28;

const RECONCILIATION_CHECKS = [
  ['duration', 'Duration'],
  ['peakConcurrentParticipants', 'Peak concurrent participants'],
  ['soundclashBattlesHeld', 'Soundclash battles'],
  ['aiQuestionsAsked', 'AI Q&A'],
  ['sentimentTimeline', 'Sentiment timeline'],
];

function toCount(value) {
  const num = Number(value);
  return Number.isFinite(num) && num >= 0 ? Math.trunc(num) : 0;
}

/**
 * Analytics may only be displayed as verified when the API says `verified: true`,
 * reports zero mismatches, AND every one of the five per-metric checks matched.
 * Anything missing or malformed is treated as NOT verified.
 */
export function isReconciliationVerified(reconciliation) {
  if (!reconciliation || typeof reconciliation !== 'object') {
    return false;
  }
  if (reconciliation.verified !== true) {
    return false;
  }
  if (!Array.isArray(reconciliation.mismatches) || reconciliation.mismatches.length > 0) {
    return false;
  }
  return RECONCILIATION_CHECKS.every(([key]) => {
    const check = reconciliation[key];
    return Boolean(check) && check.matched === true;
  });
}

export function normalizeAnalytics(raw) {
  if (!raw || typeof raw !== 'object' || !raw.loungeId) {
    return null;
  }
  const timeline = Array.isArray(raw.sentimentTimeline)
    ? raw.sentimentTimeline
        .map((p) => ({
          ts: Number(p?.ts),
          tsSeconds: Number(p?.tsSeconds),
          rollingScore: Number(p?.rollingScore),
          sampleSize: toCount(p?.sampleSize),
        }))
        .filter(
          (p) =>
            Number.isFinite(p.tsSeconds) &&
            p.tsSeconds >= 0 &&
            Number.isFinite(p.rollingScore) &&
            p.rollingScore >= 0 &&
            p.rollingScore <= 1
        )
    : [];
  const rec = raw.reconciliation && typeof raw.reconciliation === 'object' ? raw.reconciliation : null;
  return {
    loungeId: String(raw.loungeId),
    inviteCode: String(raw.inviteCode || ''),
    vibeProfile: String(raw.vibeProfile || ''),
    status: String(raw.status || ''),
    createdAt: raw.createdAt || null,
    endedAt: raw.endedAt || null,
    durationSeconds:
      raw.durationSeconds === null || raw.durationSeconds === undefined
        ? null
        : Number.isFinite(Number(raw.durationSeconds))
          ? Number(raw.durationSeconds)
          : null,
    peakConcurrentParticipants: toCount(raw.peakConcurrentParticipants),
    soundclashBattlesHeld: toCount(raw.soundclashBattlesHeld),
    completedSoundclashBattles: toCount(raw.completedSoundclashBattles),
    cancelledSoundclashBattles: toCount(raw.cancelledSoundclashBattles),
    aiQuestionsAsked: toCount(raw.aiQuestionsAsked),
    groundedAiAnswers: toCount(raw.groundedAiAnswers),
    ungroundedAiRefusals: toCount(raw.ungroundedAiRefusals),
    sentimentTimeline: timeline,
    reconciliation: rec,
    verified: isReconciliationVerified(rec),
  };
}

/** Map timeline points to SVG coordinates (pure, deterministic, NaN-free). */
export function buildTimelinePoints(
  timeline,
  width = TIMELINE_WIDTH,
  height = TIMELINE_HEIGHT,
  pad = TIMELINE_PAD
) {
  if (!Array.isArray(timeline) || timeline.length === 0) {
    return [];
  }
  const innerW = width - pad * 2;
  const innerH = height - pad * 2;
  const minTs = Math.min(...timeline.map((p) => p.tsSeconds));
  const maxTs = Math.max(...timeline.map((p) => p.tsSeconds));
  const span = maxTs - minTs;
  return timeline.map((p) => ({
    ...p,
    x: span === 0 ? pad + innerW / 2 : pad + ((p.tsSeconds - minTs) / span) * innerW,
    y: pad + (1 - p.rollingScore) * innerH,
  }));
}

function sentimentColor(score) {
  if (score >= 0.58) return '#4ade80';
  if (score <= 0.42) return '#f87171';
  return '#fbbf24';
}

function SentimentTimelineChart({ timeline, activeIndex, onActivate }) {
  const points = buildTimelinePoints(timeline);
  if (points.length === 0) {
    return (
      <div
        data-testid="analytics-timeline-empty"
        style={{
          padding: '1.2rem',
          textAlign: 'center',
          color: 'var(--text-secondary)',
          fontSize: '0.86rem',
          background: 'var(--bg-secondary)',
          borderRadius: '8px',
          border: '1px dashed var(--border-subtle)',
        }}
      >
        No chat sentiment was recorded for this session.
      </div>
    );
  }

  const polyline = points.map((p) => `${p.x},${p.y}`).join(' ');
  const active = activeIndex !== null && points[activeIndex] ? points[activeIndex] : null;
  const midY = TIMELINE_PAD + (TIMELINE_HEIGHT - TIMELINE_PAD * 2) / 2;

  return (
    <div data-testid="analytics-timeline">
      <svg
        viewBox={`0 0 ${TIMELINE_WIDTH} ${TIMELINE_HEIGHT}`}
        role="img"
        aria-label="Sentiment timeline"
        style={{
          width: '100%',
          height: 'auto',
          background: 'var(--bg-secondary)',
          borderRadius: '8px',
          border: '1px solid var(--border-subtle)',
        }}
      >
        <line
          x1={TIMELINE_PAD}
          x2={TIMELINE_WIDTH - TIMELINE_PAD}
          y1={midY}
          y2={midY}
          stroke="#293548"
          strokeDasharray="4 4"
        />
        <text x={4} y={TIMELINE_PAD + 4} fill="#94a3b8" fontSize="10">
          1.0
        </text>
        <text x={4} y={midY + 4} fill="#94a3b8" fontSize="10">
          0.5
        </text>
        <text x={4} y={TIMELINE_HEIGHT - TIMELINE_PAD + 4} fill="#94a3b8" fontSize="10">
          0.0
        </text>
        {points.length > 1 && (
          <polyline
            data-testid="analytics-timeline-line"
            points={polyline}
            fill="none"
            stroke="#00e5ff"
            strokeWidth="2"
          />
        )}
        {points.map((p, idx) => (
          <circle
            key={`${p.ts}-${idx}`}
            data-testid={`timeline-point-${idx}`}
            cx={p.x}
            cy={p.y}
            r={activeIndex === idx ? 7 : 5}
            fill={sentimentColor(p.rollingScore)}
            stroke="#0a0e14"
            strokeWidth="2"
            tabIndex={0}
            role="img"
            aria-label={`At ${p.tsSeconds} seconds, rolling sentiment ${p.rollingScore.toFixed(2)} from ${p.sampleSize} samples`}
            onMouseEnter={() => onActivate(idx)}
            onFocus={() => onActivate(idx)}
            onMouseLeave={() => onActivate(null)}
            onBlur={() => onActivate(null)}
            style={{ cursor: 'pointer' }}
          />
        ))}
      </svg>
      <div
        data-testid="analytics-timeline-tooltip"
        style={{
          minHeight: '1.4rem',
          marginTop: '0.4rem',
          fontSize: '0.8rem',
          color: 'var(--text-secondary)',
        }}
      >
        {active
          ? `t = ${active.tsSeconds}s • rolling score ${active.rollingScore.toFixed(2)} • ${active.sampleSize} sample(s) in 60s window`
          : `${points.length} sentiment point(s) — hover or focus a point for details`}
      </div>
    </div>
  );
}

function MetricCard({ label, value, sub, testId }) {
  return (
    <div className="card" style={{ padding: '0.8rem', textAlign: 'center' }}>
      <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)' }}>{label}</div>
      <div data-testid={testId} style={{ fontSize: '1.4rem', fontWeight: 700 }}>
        {value}
      </div>
      {sub && <div style={{ fontSize: '0.72rem', color: 'var(--text-secondary)' }}>{sub}</div>}
    </div>
  );
}

export default function SessionAnalyticsModal({ loungeId, onClose }) {
  const [analytics, setAnalytics] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [activeIndex, setActiveIndex] = useState(null);

  const requestSeqRef = useRef(0);
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      requestSeqRef.current += 1;
    };
  }, []);

  const fetchAnalytics = useCallback(async () => {
    const seq = requestSeqRef.current + 1;
    requestSeqRef.current = seq;
    setLoading(true);
    setError(null);
    try {
      const data = await httpClient.get(
        `/api/v1/lounges/${encodeURIComponent(loungeId)}/analytics`
      );
      if (!isMountedRef.current || requestSeqRef.current !== seq) {
        return;
      }
      const normalized = normalizeAnalytics(data);
      if (!normalized) {
        setAnalytics(null);
        setError('The analytics response was malformed.');
        return;
      }
      setAnalytics(normalized);
    } catch (err) {
      if (!isMountedRef.current || requestSeqRef.current !== seq) {
        return;
      }
      setAnalytics(null);
      setError(err?.message || 'Failed to load session analytics.');
    } finally {
      if (isMountedRef.current && requestSeqRef.current === seq) {
        setLoading(false);
      }
    }
  }, [loungeId]);

  useEffect(() => {
    setAnalytics(null);
    setActiveIndex(null);
    fetchAnalytics();
  }, [fetchAnalytics]);

  const rec = analytics ? analytics.reconciliation : null;
  const verified = analytics ? analytics.verified : false;

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="Session analytics"
      data-testid="session-analytics-modal"
      onClick={() => {
        if (typeof onClose === 'function') onClose();
      }}
    >
      <div
        className="modal-panel"
        style={{ maxWidth: '780px' }}
        onClick={(e) => e.stopPropagation()}
      >
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'flex-start',
            gap: '0.75rem',
            marginBottom: '1rem',
          }}
        >
          <div>
            <div style={{ fontSize: '0.76rem', color: 'var(--accent-cyan)', fontFamily: 'monospace' }}>
              Session Analytics • {loungeId}
            </div>
            <h3 style={{ margin: '0.2rem 0' }}>
              {analytics ? analytics.vibeProfile || 'DJ Lounge' : 'DJ Lounge'}
            </h3>
          </div>
          <button
            type="button"
            className="btn btn-secondary"
            data-testid="analytics-close"
            onClick={() => {
              if (typeof onClose === 'function') onClose();
            }}
          >
            Close
          </button>
        </div>

        {loading ? (
          <div
            data-testid="analytics-loading"
            style={{ padding: '2rem', textAlign: 'center', color: 'var(--text-secondary)' }}
          >
            Loading session analytics...
          </div>
        ) : error ? (
          <div
            className="alert-banner alert-error"
            role="alert"
            data-testid="analytics-error"
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              gap: '0.75rem',
              flexWrap: 'wrap',
            }}
          >
            <span>{error}</span>
            <button
              type="button"
              className="btn btn-secondary"
              data-testid="analytics-retry"
              onClick={() => fetchAnalytics()}
              style={{ fontSize: '0.8rem', padding: '0.35rem 0.75rem' }}
            >
              Retry
            </button>
          </div>
        ) : analytics ? (
          <div>
            <div
              data-testid="analytics-reconciliation-badge"
              data-verified={verified ? 'true' : 'false'}
              style={{
                display: 'inline-block',
                padding: '0.3rem 0.75rem',
                borderRadius: '999px',
                fontWeight: 700,
                fontSize: '0.8rem',
                marginBottom: '0.9rem',
                color: verified ? '#4ade80' : '#fca5a5',
                background: verified ? 'rgba(29, 185, 84, 0.16)' : 'rgba(239, 68, 68, 0.16)',
                border: `1px solid ${verified ? 'rgba(29, 185, 84, 0.45)' : 'rgba(239, 68, 68, 0.45)'}`,
              }}
            >
              {verified ? 'Verified • 100% reconciled' : 'Mismatch • Not verified'}
            </div>

            {!verified && (
              <div
                className="alert-banner alert-error"
                role="alert"
                data-testid="analytics-mismatches"
              >
                <div style={{ fontWeight: 700, marginBottom: '0.3rem' }}>
                  These figures do not reconcile with the event log and must not be trusted:
                </div>
                <ul style={{ margin: 0, paddingLeft: '1.1rem' }}>
                  {rec && Array.isArray(rec.mismatches) && rec.mismatches.length > 0 ? (
                    rec.mismatches.map((m, idx) => <li key={`${idx}-${m}`}>{m}</li>)
                  ) : (
                    <li>Reconciliation data was missing or incomplete.</li>
                  )}
                </ul>
              </div>
            )}

            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fit, minmax(130px, 1fr))',
                gap: '0.65rem',
                marginBottom: '1.1rem',
              }}
            >
              <MetricCard
                label="Session duration"
                value={formatDuration(analytics.durationSeconds)}
                sub={analytics.status}
                testId="metric-duration"
              />
              <MetricCard
                label="Peak concurrent *"
                value={analytics.peakConcurrentParticipants}
                sub="participants"
                testId="metric-peak"
              />
              <MetricCard
                label="Soundclash battles"
                value={analytics.soundclashBattlesHeld}
                sub={`${analytics.completedSoundclashBattles} completed • ${analytics.cancelledSoundclashBattles} cancelled`}
                testId="metric-soundclash"
              />
              <MetricCard
                label="AI DJ questions"
                value={analytics.aiQuestionsAsked}
                sub={`${analytics.groundedAiAnswers} grounded • ${analytics.ungroundedAiRefusals} refused`}
                testId="metric-ai"
              />
              <MetricCard
                label="Sentiment points"
                value={analytics.sentimentTimeline.length}
                sub="60s rolling window"
                testId="metric-sentiment"
              />
            </div>

            <p
              data-testid="analytics-presence-disclosure"
              style={{
                margin: '-0.55rem 0 1rem 0',
                fontSize: '0.76rem',
                color: 'var(--text-secondary)',
              }}
            >
              * Peak concurrent participants are reconstructed from persisted presence events and
              may include users whose WebSocket disconnect grace period expired without a persisted
              leave event.
            </p>

            <h4 style={{ margin: '0 0 0.5rem 0' }}>Sentiment timeline</h4>
            <SentimentTimelineChart
              timeline={analytics.sentimentTimeline}
              activeIndex={activeIndex}
              onActivate={setActiveIndex}
            />

            <h4 style={{ margin: '1.1rem 0 0.5rem 0' }}>Per-metric reconciliation</h4>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
              {RECONCILIATION_CHECKS.map(([key, label]) => {
                const check = rec ? rec[key] : null;
                const matched = Boolean(check) && check.matched === true;
                return (
                  <div
                    key={key}
                    data-testid={`reconcile-${key}`}
                    data-matched={matched ? 'true' : 'false'}
                    style={{
                      padding: '0.5rem 0.65rem',
                      borderRadius: '6px',
                      background: 'var(--bg-secondary)',
                      border: `1px solid ${matched ? 'rgba(29, 185, 84, 0.35)' : 'rgba(239, 68, 68, 0.45)'}`,
                      fontSize: '0.8rem',
                    }}
                  >
                    <strong style={{ color: matched ? '#4ade80' : '#fca5a5' }}>
                      {matched ? '✓' : '✗'} {label}
                    </strong>
                    <div style={{ color: 'var(--text-secondary)' }}>
                      {check ? check.detail : 'No reconciliation result was returned.'}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
