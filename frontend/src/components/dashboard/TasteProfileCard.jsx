import React from 'react';

function toFiniteNumber(value) {
  if (value === null || value === undefined || value === '') {
    return null;
  }
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

export function clampPercent(value) {
  const num = toFiniteNumber(value);
  if (num === null) {
    return 0;
  }
  return Math.max(0, Math.min(100, Math.round(num * 100)));
}

/**
 * Normalize the backend AcousticTasteProfileSchema without inventing fields.
 * Empty profiles (no positive interactions) stay empty: null values, never NaN.
 */
export function normalizeTasteProfile(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const range = Array.isArray(src.bpmRange)
    ? src.bpmRange.map(toFiniteNumber).filter((n) => n !== null)
    : [];
  return {
    bpmRange: range,
    minBpm: toFiniteNumber(src.minBpm),
    maxBpm: toFiniteNumber(src.maxBpm),
    avgBpm: toFiniteNumber(src.avgBpm),
    preferredKeys: Array.isArray(src.preferredKeys)
      ? src.preferredKeys.filter((k) => typeof k === 'string' && k.trim() !== '')
      : [],
    avgEnergy: toFiniteNumber(src.avgEnergy),
    avgValence: toFiniteNumber(src.avgValence),
    interactionCount: Math.max(0, Math.trunc(toFiniteNumber(src.interactionCount) ?? 0)),
    positiveInteractionCount: Math.max(
      0,
      Math.trunc(toFiniteNumber(src.positiveInteractionCount) ?? 0)
    ),
  };
}

export function hasTasteData(profile) {
  return (
    profile.positiveInteractionCount > 0 &&
    profile.minBpm !== null &&
    profile.maxBpm !== null &&
    profile.avgBpm !== null
  );
}

function MetricBar({ label, value, color, testId }) {
  const pct = clampPercent(value);
  return (
    <div style={{ marginTop: '0.7rem' }}>
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          fontSize: '0.78rem',
          marginBottom: '0.2rem',
        }}
      >
        <span>{label}</span>
        <span data-testid={testId}>{value === null ? '—' : value.toFixed(2)}</span>
      </div>
      <div className="metric-bar-track">
        <div className="metric-bar-fill" style={{ width: `${pct}%`, background: color }} />
      </div>
    </div>
  );
}

export default function TasteProfileCard({ profile }) {
  const taste = normalizeTasteProfile(profile);
  const populated = hasTasteData(taste);

  return (
    <section
      className="card"
      aria-label="Acoustic Taste Profile"
      data-testid="taste-profile-card"
      style={{ borderColor: 'rgba(139, 92, 246, 0.35)' }}
    >
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '0.5rem',
          flexWrap: 'wrap',
        }}
      >
        <h2 style={{ margin: 0, fontSize: '1.1rem' }}>Your Acoustic Taste Profile</h2>
        <span className="pill" style={{ color: '#c4b5fd', fontSize: '0.72rem' }}>
          {taste.positiveInteractionCount} of {taste.interactionCount} listens counted
        </span>
      </div>

      {!populated ? (
        <div
          data-testid="taste-profile-empty"
          style={{
            marginTop: '0.9rem',
            padding: '1.1rem',
            textAlign: 'center',
            color: 'var(--text-secondary)',
            fontSize: '0.88rem',
            background: 'var(--bg-secondary)',
            borderRadius: '8px',
            border: '1px dashed var(--border-subtle)',
          }}
        >
          No taste profile yet. Like or finish at least 80% of a track to build your BPM range, key
          preferences, energy and valence.
        </div>
      ) : (
        <div data-testid="taste-profile-populated">
          <div style={{ marginTop: '0.9rem' }}>
            <div style={{ fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
              Preferred BPM range
            </div>
            <div
              data-testid="taste-bpm-range"
              style={{ fontSize: '1.35rem', fontWeight: 700, color: 'var(--accent-emerald)' }}
            >
              {taste.minBpm}–{taste.maxBpm} BPM
            </div>
            <div
              data-testid="taste-bpm-avg"
              style={{ fontSize: '0.8rem', color: 'var(--text-secondary)' }}
            >
              Average {taste.avgBpm} BPM
            </div>
          </div>

          <div style={{ marginTop: '0.8rem' }}>
            <div style={{ fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
              Top Camelot keys
            </div>
            <div
              data-testid="taste-preferred-keys"
              style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', marginTop: '0.3rem' }}
            >
              {taste.preferredKeys.length === 0 ? (
                <span style={{ fontSize: '0.8rem', color: 'var(--text-secondary)' }}>—</span>
              ) : (
                taste.preferredKeys.map((key) => (
                  <span key={key} className="pill" style={{ color: 'var(--accent-cyan)' }}>
                    {key}
                  </span>
                ))
              )}
            </div>
          </div>

          <MetricBar
            label="Average energy"
            value={taste.avgEnergy}
            color="var(--accent-emerald)"
            testId="taste-avg-energy"
          />
          <MetricBar
            label="Average valence (positivity)"
            value={taste.avgValence}
            color="var(--accent-cyan)"
            testId="taste-avg-valence"
          />
        </div>
      )}
    </section>
  );
}
