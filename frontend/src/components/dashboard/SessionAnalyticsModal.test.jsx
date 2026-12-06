import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// ----------------------------------------------------------------------------
// Optional Pure-Node Component Hook Harness (only active when explicitly armed)
// ----------------------------------------------------------------------------
let activeHarness = null;

vi.mock('react', async () => {
  const actual = await vi.importActual('react');
  return {
    ...actual,
    default: actual.default || actual,
    useState: (init) => (activeHarness ? activeHarness.useState(init) : actual.useState(init)),
    useRef: (init) => (activeHarness ? activeHarness.useRef(init) : actual.useRef(init)),
    useCallback: (fn, deps) =>
      activeHarness ? activeHarness.useCallback(fn, deps) : actual.useCallback(fn, deps),
    useEffect: (fn, deps) =>
      activeHarness ? activeHarness.useEffect(fn, deps) : actual.useEffect(fn, deps),
  };
});

vi.mock('../../api/httpClient', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
}));

import httpClient from '../../api/httpClient';
import SessionAnalyticsModal, {
  buildTimelinePoints,
  isReconciliationVerified,
  normalizeAnalytics,
} from './SessionAnalyticsModal';

function findElement(node, predicate) {
  if (!node || typeof node !== 'object') return null;
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findElement(child, predicate);
      if (found) return found;
    }
    return null;
  }
  if (predicate(node)) return node;
  // Expand hook-free nested function components (MetricCard, SentimentTimelineChart)
  if (typeof node.type === 'function') {
    return findElement(node.type(node.props), predicate);
  }
  if (node.props && node.props.children) return findElement(node.props.children, predicate);
  return null;
}

function byTestId(tree, testId) {
  return findElement(tree, (n) => n.props && n.props['data-testid'] === testId);
}

function collectText(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(collectText).join('');
  if (typeof node === 'object' && node.props && node.props.children !== undefined) {
    return collectText(node.props.children);
  }
  return '';
}

function createComponentHarness(Component) {
  const stateSlots = [];
  let stateIndex = 0;
  const refSlots = [];
  let refIndex = 0;
  const cbSlots = [];
  let cbIndex = 0;
  const effectSlots = [];
  let effectIndex = 0;
  const cleanups = [];
  const pendingEffects = [];
  let lastTree = null;

  function depsChanged(prev, next) {
    if (!prev || !next || prev.length !== next.length) return true;
    return next.some((v, i) => !Object.is(prev[i], v));
  }

  const harness = {
    useState(init) {
      const idx = stateIndex++;
      if (stateSlots.length <= idx) {
        stateSlots[idx] = typeof init === 'function' ? init() : init;
      }
      const setState = (next) => {
        stateSlots[idx] = typeof next === 'function' ? next(stateSlots[idx]) : next;
      };
      return [stateSlots[idx], setState];
    },
    useRef(init) {
      const idx = refIndex++;
      if (refSlots.length <= idx) refSlots[idx] = { current: init };
      return refSlots[idx];
    },
    useCallback(fn, deps) {
      const idx = cbIndex++;
      const prev = cbSlots[idx];
      if (!prev || depsChanged(prev.deps, deps)) cbSlots[idx] = { fn, deps };
      return cbSlots[idx].fn;
    },
    useEffect(fn, deps) {
      const idx = effectIndex++;
      const prev = effectSlots[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        effectSlots[idx] = { deps };
        pendingEffects.push({ idx, fn });
      }
    },
  };

  function render(props = {}) {
    stateIndex = 0;
    refIndex = 0;
    cbIndex = 0;
    effectIndex = 0;
    activeHarness = harness;
    try {
      lastTree = Component(props);
    } finally {
      activeHarness = null;
    }
    const queue = pendingEffects.splice(0, pendingEffects.length);
    for (const { idx, fn } of queue) {
      if (typeof cleanups[idx] === 'function') cleanups[idx]();
      const cleanup = fn();
      cleanups[idx] = typeof cleanup === 'function' ? cleanup : null;
    }
    return lastTree;
  }

  function unmount() {
    cleanups.forEach((c, i) => {
      if (typeof c === 'function') {
        c();
        cleanups[i] = null;
      }
    });
  }

  return { render, unmount };
}

async function flush() {
  for (let i = 0; i < 8; i += 1) {
    await Promise.resolve();
  }
}

const CHECK_OK = (primary, event) => ({
  matched: true,
  primaryValue: primary,
  eventLogValue: event,
  detail: 'Matches.',
});

function buildAnalytics(overrides = {}) {
  return {
    loungeId: 'lg_1',
    inviteCode: 'SP-AAAA',
    vibeProfile: 'High-Energy EDM',
    status: 'ended',
    createdAt: '2026-11-01T12:00:00Z',
    endedAt: '2026-11-01T13:02:05Z',
    durationSeconds: 3725,
    peakConcurrentParticipants: 3,
    soundclashBattlesHeld: 2,
    completedSoundclashBattles: 1,
    cancelledSoundclashBattles: 1,
    aiQuestionsAsked: 2,
    groundedAiAnswers: 1,
    ungroundedAiRefusals: 1,
    sentimentTimeline: [
      { ts: 1000, tsSeconds: 10, rollingScore: 0.9, sampleSize: 1 },
      { ts: 2000, tsSeconds: 85, rollingScore: 0.2, sampleSize: 1 },
      { ts: 3000, tsSeconds: 120, rollingScore: 0.5, sampleSize: 2 },
    ],
    reconciliation: {
      verified: true,
      duration: CHECK_OK(3725, 3725),
      peakConcurrentParticipants: CHECK_OK(3, 3),
      soundclashBattlesHeld: CHECK_OK(2, 2),
      aiQuestionsAsked: CHECK_OK(1, 1),
      sentimentTimeline: CHECK_OK(3, 3),
      mismatches: [],
    },
    ...overrides,
  };
}

describe('SessionAnalyticsModal pure helpers', () => {
  it('treats reconciliation as verified only when flag, mismatches and all 5 checks agree', () => {
    expect(isReconciliationVerified(buildAnalytics().reconciliation)).toBe(true);
    expect(isReconciliationVerified(null)).toBe(false);
    expect(isReconciliationVerified({})).toBe(false);

    const flaggedButEmpty = { ...buildAnalytics().reconciliation, verified: false };
    expect(isReconciliationVerified(flaggedButEmpty)).toBe(false);

    const withMismatch = { ...buildAnalytics().reconciliation, mismatches: ['duration: drift'] };
    expect(isReconciliationVerified(withMismatch)).toBe(false);

    const oneCheckFailed = {
      ...buildAnalytics().reconciliation,
      aiQuestionsAsked: { ...CHECK_OK(1, 0), matched: false },
    };
    expect(isReconciliationVerified(oneCheckFailed)).toBe(false);

    const missingCheck = { ...buildAnalytics().reconciliation };
    delete missingCheck.sentimentTimeline;
    expect(isReconciliationVerified(missingCheck)).toBe(false);

    const missingMismatches = { ...buildAnalytics().reconciliation };
    delete missingMismatches.mismatches;
    expect(isReconciliationVerified(missingMismatches)).toBe(false);
  });

  it('normalizes analytics and drops malformed timeline points without producing NaN', () => {
    expect(normalizeAnalytics(null)).toBeNull();
    expect(normalizeAnalytics({})).toBeNull();
    const norm = normalizeAnalytics(
      buildAnalytics({
        sentimentTimeline: [
          { ts: 1, tsSeconds: 5, rollingScore: 0.4, sampleSize: 1 },
          { ts: 2, tsSeconds: 'x', rollingScore: 0.4, sampleSize: 1 },
          { ts: 3, tsSeconds: 9, rollingScore: 1.7, sampleSize: 1 },
        ],
      })
    );
    expect(norm.sentimentTimeline).toHaveLength(1);
    expect(norm.verified).toBe(true);
    expect(normalizeAnalytics(buildAnalytics({ durationSeconds: null })).durationSeconds).toBeNull();
  });

  it('maps timeline points to finite SVG coordinates, including single-point timelines', () => {
    expect(buildTimelinePoints([])).toEqual([]);
    const pts = buildTimelinePoints(normalizeAnalytics(buildAnalytics()).sentimentTimeline);
    expect(pts).toHaveLength(3);
    pts.forEach((p) => {
      expect(Number.isFinite(p.x)).toBe(true);
      expect(Number.isFinite(p.y)).toBe(true);
    });
    expect(pts[0].x).toBeLessThan(pts[2].x);
    expect(pts[0].y).toBeLessThan(pts[1].y); // higher score -> higher on chart (smaller y)

    const single = buildTimelinePoints([{ ts: 1, tsSeconds: 50, rollingScore: 0.5, sampleSize: 1 }]);
    expect(Number.isFinite(single[0].x)).toBe(true);
  });
});

describe('SessionAnalyticsModal component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    activeHarness = null;
  });

  it('renders the loading shell on first paint', () => {
    const html = renderToStaticMarkup(<SessionAnalyticsModal loungeId="lg_1" onClose={() => {}} />);
    expect(html).toContain('Loading session analytics...');
    expect(html).toContain('lg_1');
  });

  it('shows all five metrics, the verified badge, SVG timeline points and per-metric checks', async () => {
    httpClient.get.mockResolvedValueOnce(buildAnalytics());
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    const tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });

    expect(httpClient.get).toHaveBeenCalledWith('/api/v1/lounges/lg_1/analytics');
    expect(collectText(byTestId(tree, 'metric-duration'))).toBe('1h 2m 5s');
    expect(collectText(byTestId(tree, 'metric-peak'))).toBe('3');
    expect(collectText(byTestId(tree, 'metric-soundclash'))).toBe('2');
    expect(collectText(byTestId(tree, 'metric-ai'))).toBe('2');
    expect(collectText(byTestId(tree, 'metric-sentiment'))).toBe('3');

    const badge = byTestId(tree, 'analytics-reconciliation-badge');
    expect(badge.props['data-verified']).toBe('true');
    expect(collectText(badge)).toContain('100% reconciled');
    expect(byTestId(tree, 'analytics-mismatches')).toBeNull();

    ['duration', 'peakConcurrentParticipants', 'soundclashBattlesHeld', 'aiQuestionsAsked', 'sentimentTimeline'].forEach(
      (key) => {
        expect(byTestId(tree, `reconcile-${key}`).props['data-matched']).toBe('true');
      }
    );

    expect(byTestId(tree, 'timeline-point-0')).not.toBeNull();
    expect(byTestId(tree, 'timeline-point-2')).not.toBeNull();
    expect(byTestId(tree, 'timeline-point-3')).toBeNull();
    expect(byTestId(tree, 'analytics-timeline-line')).not.toBeNull();

    // M4: Honest disclosure beside peak concurrent participants
    const disclosure = byTestId(tree, 'analytics-presence-disclosure');
    expect(disclosure).not.toBeNull();
    const disclosureText = collectText(disclosure).toLowerCase();
    expect(disclosureText).toContain('grace period expired');
    expect(disclosureText).toContain('without a persisted leave event');
    expect(disclosureText).not.toContain('disconnected users are excluded');
    h.unmount();
  });

  it('never shows verified when the API reports mismatches', async () => {
    const mismatched = buildAnalytics({
      reconciliation: {
        verified: false,
        duration: { matched: false, primaryValue: 3725, eventLogValue: 3600, detail: 'Duration mismatch.' },
        peakConcurrentParticipants: CHECK_OK(3, 3),
        soundclashBattlesHeld: CHECK_OK(2, 2),
        aiQuestionsAsked: CHECK_OK(1, 1),
        sentimentTimeline: CHECK_OK(3, 3),
        mismatches: ['duration: Duration mismatch.'],
      },
    });
    httpClient.get.mockResolvedValueOnce(mismatched);
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    const tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });

    const badge = byTestId(tree, 'analytics-reconciliation-badge');
    expect(badge.props['data-verified']).toBe('false');
    expect(collectText(badge)).toContain('Not verified');
    expect(collectText(badge)).not.toContain('100% reconciled');
    expect(collectText(byTestId(tree, 'analytics-mismatches'))).toContain('duration: Duration mismatch.');
    expect(byTestId(tree, 'reconcile-duration').props['data-matched']).toBe('false');
    expect(byTestId(tree, 'reconcile-peakConcurrentParticipants').props['data-matched']).toBe('true');
    h.unmount();
  });

  it('refuses to show verified when verified=true is contradicted by an unmatched check', async () => {
    const contradictory = buildAnalytics();
    contradictory.reconciliation.aiQuestionsAsked = { matched: false, primaryValue: 1, eventLogValue: 0, detail: 'AI drift.' };
    httpClient.get.mockResolvedValueOnce(contradictory);
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    const tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });

    expect(byTestId(tree, 'analytics-reconciliation-badge').props['data-verified']).toBe('false');
    expect(byTestId(tree, 'analytics-mismatches')).not.toBeNull();
    h.unmount();
  });

  it('refuses to show verified when reconciliation data is missing entirely', async () => {
    const noRec = buildAnalytics();
    delete noRec.reconciliation;
    httpClient.get.mockResolvedValueOnce(noRec);
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    const tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });

    expect(byTestId(tree, 'analytics-reconciliation-badge').props['data-verified']).toBe('false');
    expect(collectText(byTestId(tree, 'analytics-mismatches'))).toContain('missing or incomplete');
    h.unmount();
  });

  it('updates the timeline tooltip on hover and focus', async () => {
    httpClient.get.mockResolvedValueOnce(buildAnalytics());
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    let tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });

    expect(collectText(byTestId(tree, 'analytics-timeline-tooltip'))).toContain('hover or focus');
    byTestId(tree, 'timeline-point-1').props.onMouseEnter();
    tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    const tip = collectText(byTestId(tree, 'analytics-timeline-tooltip'));
    expect(tip).toContain('t = 85s');
    expect(tip).toContain('0.20');

    byTestId(tree, 'timeline-point-2').props.onFocus();
    tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    expect(collectText(byTestId(tree, 'analytics-timeline-tooltip'))).toContain('t = 120s');

    byTestId(tree, 'timeline-point-2').props.onBlur();
    tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    expect(collectText(byTestId(tree, 'analytics-timeline-tooltip'))).toContain('hover or focus');
    h.unmount();
  });

  it('shows a clean empty state for an empty timeline and a null duration', async () => {
    httpClient.get.mockResolvedValueOnce(
      buildAnalytics({ sentimentTimeline: [], durationSeconds: null, status: 'scheduled' })
    );
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    const tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });

    expect(byTestId(tree, 'analytics-timeline-empty')).not.toBeNull();
    expect(collectText(byTestId(tree, 'metric-duration'))).toBe('—');
    expect(collectText(byTestId(tree, 'metric-sentiment'))).toBe('0');
    h.unmount();
  });

  it('shows API errors with a working Retry', async () => {
    httpClient.get
      .mockRejectedValueOnce(new Error('Lounge not found'))
      .mockResolvedValueOnce(buildAnalytics());
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    let tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });

    expect(collectText(byTestId(tree, 'analytics-error'))).toContain('Lounge not found');
    expect(byTestId(tree, 'analytics-reconciliation-badge')).toBeNull();

    byTestId(tree, 'analytics-retry').props.onClick();
    await flush();
    tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    expect(byTestId(tree, 'analytics-error')).toBeNull();
    expect(byTestId(tree, 'analytics-reconciliation-badge')).not.toBeNull();
    h.unmount();
  });

  it('reports a malformed analytics response as an error, never as data', async () => {
    httpClient.get.mockResolvedValueOnce({ unexpected: true });
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    await flush();
    const tree = h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    expect(collectText(byTestId(tree, 'analytics-error'))).toContain('malformed');
    h.unmount();
  });

  it('ignores a stale response when loungeId changes before the first request resolves', async () => {
    let resolveFirst;
    const first = new Promise((resolve) => {
      resolveFirst = resolve;
    });
    httpClient.get
      .mockReturnValueOnce(first)
      .mockResolvedValueOnce(buildAnalytics({ loungeId: 'lg_2', vibeProfile: 'Lo-Fi Chill' }));

    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    h.render({ loungeId: 'lg_2', onClose: vi.fn() });
    await flush();
    let tree = h.render({ loungeId: 'lg_2', onClose: vi.fn() });
    expect(collectText(tree)).toContain('Lo-Fi Chill');

    resolveFirst(buildAnalytics({ loungeId: 'lg_1', vibeProfile: 'STALE LOUNGE' }));
    await flush();
    tree = h.render({ loungeId: 'lg_2', onClose: vi.fn() });
    expect(collectText(tree)).toContain('Lo-Fi Chill');
    expect(collectText(tree)).not.toContain('STALE LOUNGE');
    h.unmount();
  });

  it('ignores a response that resolves after unmount', async () => {
    let resolveLate;
    httpClient.get.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveLate = resolve;
      })
    );
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose: vi.fn() });
    h.unmount();
    resolveLate(buildAnalytics());
    await flush();
    expect(httpClient.get).toHaveBeenCalledTimes(1);
  });

  it('invokes onClose from the close button and the backdrop but not from panel clicks', async () => {
    httpClient.get.mockResolvedValueOnce(buildAnalytics());
    const onClose = vi.fn();
    const h = createComponentHarness(SessionAnalyticsModal);
    h.render({ loungeId: 'lg_1', onClose });
    await flush();
    const tree = h.render({ loungeId: 'lg_1', onClose });

    byTestId(tree, 'analytics-close').props.onClick();
    expect(onClose).toHaveBeenCalledTimes(1);
    tree.props.onClick();
    expect(onClose).toHaveBeenCalledTimes(2);

    const panel = tree.props.children;
    const stop = vi.fn();
    panel.props.onClick({ stopPropagation: stop });
    expect(stop).toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(2);
    h.unmount();
  });
});
