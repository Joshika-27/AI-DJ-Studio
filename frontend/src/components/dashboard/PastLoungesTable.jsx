import React from 'react';

export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) {
    return '—';
  }
  const total = Number(seconds);
  if (!Number.isFinite(total) || total < 0) {
    return '—';
  }
  const whole = Math.floor(total);
  const h = Math.floor(whole / 3600);
  const m = Math.floor((whole % 3600) / 60);
  const s = whole % 60;
  if (h > 0) {
    return `${h}h ${m}m ${s}s`;
  }
  if (m > 0) {
    return `${m}m ${s}s`;
  }
  return `${s}s`;
}

export function formatDateTime(iso) {
  if (!iso) {
    return '—';
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return '—';
  }
  return date.toISOString().replace('T', ' ').slice(0, 16) + ' UTC';
}

const STATUS_COLORS = {
  live: { color: '#4ade80', bg: 'rgba(29, 185, 84, 0.16)', border: 'rgba(29, 185, 84, 0.45)' },
  scheduled: {
    color: '#fbbf24',
    bg: 'rgba(245, 158, 11, 0.16)',
    border: 'rgba(245, 158, 11, 0.45)',
  },
  ended: { color: '#94a3b8', bg: 'rgba(148, 163, 184, 0.12)', border: 'rgba(148, 163, 184, 0.35)' },
};

/**
 * Quick-rejoin eligibility follows the backend `canRejoin` permission strictly.
 * The UI additionally refuses ended lounges so a stale flag can never reopen them.
 */
export function isQuickRejoinAllowed(lounge) {
  return Boolean(lounge) && lounge.canRejoin === true && lounge.status !== 'ended';
}

export default function PastLoungesTable({
  title,
  testId,
  lounges,
  emptyMessage = 'No lounges to show.',
  onQuickRejoin = null,
  onInspectAnalytics = null,
  rejoiningLoungeId = null,
}) {
  const rows = Array.isArray(lounges) ? lounges : [];

  return (
    <section className="card" aria-label={title} data-testid={testId}>
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          marginBottom: '0.75rem',
          gap: '0.5rem',
        }}
      >
        <h2 style={{ margin: 0, fontSize: '1.05rem' }}>{title}</h2>
        <span className="pill" style={{ fontSize: '0.72rem' }}>
          {rows.length}
        </span>
      </div>

      {rows.length === 0 ? (
        <div
          data-testid={`${testId}-empty`}
          style={{
            padding: '1.1rem',
            textAlign: 'center',
            color: 'var(--text-secondary)',
            fontSize: '0.86rem',
            background: 'var(--bg-secondary)',
            borderRadius: '8px',
            border: '1px dashed var(--border-subtle)',
          }}
        >
          {emptyMessage}
        </div>
      ) : (
        <div>
          <div style={{ overflowX: 'auto' }}>
            <table
              style={{
                width: '100%',
                borderCollapse: 'collapse',
                fontSize: '0.84rem',
              }}
            >
              <thead>
                <tr style={{ textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.4rem 0.5rem' }}>Lounge</th>
                  <th style={{ padding: '0.4rem 0.5rem' }}>Status</th>
                  <th style={{ padding: '0.4rem 0.5rem' }}>Role</th>
                  <th style={{ padding: '0.4rem 0.5rem' }}>Now / Peak *</th>
                  <th style={{ padding: '0.4rem 0.5rem' }}>Duration</th>
                  <th style={{ padding: '0.4rem 0.5rem' }}>Created</th>
                  <th style={{ padding: '0.4rem 0.5rem' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((lounge) => {
                  const palette = STATUS_COLORS[lounge.status] || STATUS_COLORS.ended;
                  const canRejoin = isQuickRejoinAllowed(lounge);
                  const isThisRejoining = rejoiningLoungeId === lounge.loungeId;
                  const isAnyRejoining = Boolean(rejoiningLoungeId);
                  return (
                    <tr
                      key={lounge.loungeId}
                      data-testid={`${testId}-row-${lounge.loungeId}`}
                      style={{ borderTop: '1px solid var(--border-subtle)' }}
                    >
                      <td style={{ padding: '0.55rem 0.5rem' }}>
                        <div style={{ fontWeight: 600 }}>{lounge.vibeProfile}</div>
                        <div
                          style={{
                            fontSize: '0.72rem',
                            color: 'var(--text-secondary)',
                            fontFamily: 'monospace',
                          }}
                        >
                          {lounge.loungeId} • {lounge.inviteCode} • Host {lounge.hostDisplayName}
                        </div>
                        {lounge.currentTrackTitle && (
                          <div style={{ fontSize: '0.72rem', color: 'var(--text-secondary)' }}>
                            Track: {lounge.currentTrackTitle}
                          </div>
                        )}
                      </td>
                      <td style={{ padding: '0.55rem 0.5rem' }}>
                        <span
                          className="pill"
                          style={{
                            color: palette.color,
                            background: palette.bg,
                            borderColor: palette.border,
                            fontSize: '0.72rem',
                          }}
                        >
                          {lounge.status}
                        </span>
                      </td>
                      <td style={{ padding: '0.55rem 0.5rem' }}>{lounge.roleInLounge}</td>
                      <td style={{ padding: '0.55rem 0.5rem' }}>
                        {lounge.participantCount} / {lounge.peakParticipants}
                      </td>
                      <td style={{ padding: '0.55rem 0.5rem' }}>
                        {formatDuration(lounge.durationSeconds)}
                      </td>
                      <td style={{ padding: '0.55rem 0.5rem' }}>
                        {formatDateTime(lounge.createdAt)}
                      </td>
                      <td style={{ padding: '0.55rem 0.5rem' }}>
                        <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap' }}>
                          <button
                            type="button"
                            className="btn btn-primary"
                            data-testid={`${testId}-rejoin-${lounge.loungeId}`}
                            disabled={!canRejoin || isAnyRejoining}
                            title={
                              canRejoin
                                ? 'Rejoin this lounge'
                                : 'Rejoin is not available for this lounge'
                            }
                            onClick={() => {
                              if (canRejoin && !isAnyRejoining && typeof onQuickRejoin === 'function') {
                                onQuickRejoin(lounge);
                              }
                            }}
                            style={{ fontSize: '0.76rem', padding: '0.3rem 0.6rem' }}
                          >
                            {isThisRejoining ? 'Rejoining...' : 'Quick Rejoin'}
                          </button>
                          <button
                            type="button"
                            className="btn btn-secondary"
                            data-testid={`${testId}-analytics-${lounge.loungeId}`}
                            onClick={() => {
                              if (typeof onInspectAnalytics === 'function') {
                                onInspectAnalytics(lounge.loungeId);
                              }
                            }}
                            style={{ fontSize: '0.76rem', padding: '0.3rem 0.6rem' }}
                          >
                            Analytics
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p
            data-testid={`${testId}-presence-disclosure`}
            style={{
              margin: '0.55rem 0 0 0',
              fontSize: '0.74rem',
              color: 'var(--text-secondary)',
            }}
          >
            * Participant and peak counts are reconstructed from persisted presence events and may
            include users whose WebSocket disconnect grace period expired without a persisted leave
            event.
          </p>
        </div>
      )}
    </section>
  );
}
