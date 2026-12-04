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
    useMemo: (fn, deps) => (activeHarness ? activeHarness.useMemo(fn, deps) : actual.useMemo(fn, deps)),
    useEffect: (fn, deps) =>
      activeHarness ? activeHarness.useEffect(fn, deps) : actual.useEffect(fn, deps),
  };
});

let mockAuthUser = {
  id: 'u_502',
  displayName: 'Alex',
  role: 'listener',
  email: 'listener@spotify-intern.local',
};

vi.mock('../../context/AuthContext', () => ({
  useAuth: () => ({
    user: mockAuthUser,
    isAuthenticated: Boolean(mockAuthUser),
  }),
}));

vi.mock('../../api/httpClient', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  resolveAssetUrl: (path) => (path ? `http://localhost:8000${path}` : ''),
}));

import httpClient from '../../api/httpClient';
import RecommendationRail, {
  buildRecommendationInteractionPayload,
  clampRecommendationLimit,
  formatMatchPercent,
  getColdStartMeta,
  normalizeRecommendationsResponse,
} from './RecommendationRail';

function findElementByTestId(node, testId) {
  if (!node || typeof node !== 'object') {
    return null;
  }
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findElementByTestId(child, testId);
      if (found) return found;
    }
    return null;
  }
  if (node.props && node.props['data-testid'] === testId) {
    return node;
  }
  if (node.props && node.props.children) {
    return findElementByTestId(node.props.children, testId);
  }
  return null;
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
  let stateSlots = [];
  let stateIndex = 0;
  let refSlots = [];
  let refIndex = 0;
  let cbSlots = [];
  let cbIndex = 0;
  let memoSlots = [];
  let memoIndex = 0;
  let effectSlots = [];
  let effectIndex = 0;
  let cleanups = [];
  let pendingEffects = [];
  let lastProps = {};
  let lastTree = null;

  function depsChanged(prevDeps, nextDeps) {
    if (!prevDeps || !nextDeps || prevDeps.length !== nextDeps.length) {
      return true;
    }
    for (let i = 0; i < nextDeps.length; i += 1) {
      if (!Object.is(prevDeps[i], nextDeps[i])) {
        return true;
      }
    }
    return false;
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
      if (refSlots.length <= idx) {
        refSlots[idx] = { current: init };
      }
      return refSlots[idx];
    },
    useCallback(fn, deps) {
      const idx = cbIndex++;
      const prev = cbSlots[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        cbSlots[idx] = { fn, deps };
      }
      return cbSlots[idx].fn;
    },
    useMemo(fn, deps) {
      const idx = memoIndex++;
      const prev = memoSlots[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        memoSlots[idx] = { value: fn(), deps };
      }
      return memoSlots[idx].value;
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

  function flushEffects() {
    const queue = pendingEffects.splice(0, pendingEffects.length);
    for (const { idx, fn } of queue) {
      if (typeof cleanups[idx] === 'function') {
        cleanups[idx]();
      }
      const cleanup = fn();
      cleanups[idx] = typeof cleanup === 'function' ? cleanup : null;
    }
  }

  function render(props = lastProps) {
    lastProps = props;
    stateIndex = 0;
    refIndex = 0;
    cbIndex = 0;
    memoIndex = 0;
    effectIndex = 0;
    activeHarness = harness;
    try {
      lastTree = Component(props);
    } finally {
      activeHarness = null;
    }
    flushEffects();
    return lastTree;
  }

  function unmount() {
    for (let i = 0; i < cleanups.length; i += 1) {
      if (typeof cleanups[i] === 'function') {
        cleanups[i]();
        cleanups[i] = null;
      }
    }
  }

  return {
    render,
    unmount,
    getTree: () => lastTree,
  };
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

const SAMPLE_RECOMMENDATIONS = [
  {
    trackId: 't_2002',
    title: 'Subzero Drift',
    artist: 'Kairo',
    acoustic: { bpm: 95, camelotKey: '3B', energy: 0.42, valence: 0.48 },
    score: 0.924,
    contentScore: 0.94,
    collabScore: 0.9,
    coldStartMode: 'none',
    reason: 'Matches your 3A / ~96 BPM taste & co-listeners',
  },
  {
    trackId: 't_2009',
    title: 'Lo-Fi Rain',
    artist: 'Velvet Tape',
    acoustic: { bpm: 96, camelotKey: '3A', energy: 0.36, valence: 0.44 },
    score: 0.85,
    contentScore: 1.0,
    collabScore: 0.0,
    coldStartMode: 'track_cold_start',
    reason: 'New track matching your 3A / ~96 BPM acoustic profile (3A / 96 BPM)',
  },
];

describe('RecommendationRail pure helpers', () => {
  it('clamps limit to 1..50 and formats match percentages safely', () => {
    expect(clampRecommendationLimit(5)).toBe(5);
    expect(clampRecommendationLimit(0)).toBe(1);
    expect(clampRecommendationLimit(99)).toBe(50);
    expect(clampRecommendationLimit('bad')).toBe(5);

    expect(formatMatchPercent(0.924)).toBe(92);
    expect(formatMatchPercent(1.5)).toBe(100);
    expect(formatMatchPercent(-0.2)).toBe(0);
    expect(formatMatchPercent(NaN)).toBe(0);
  });

  it('returns distinct cold-start metadata for all backend coldStartMode values', () => {
    expect(getColdStartMeta('none').isColdStart).toBe(false);
    expect(getColdStartMeta('none').label).toBe('Hybrid Match');
    expect(getColdStartMeta('user_cold_start').isColdStart).toBe(true);
    expect(getColdStartMeta('user_cold_start').label).toContain('Cold-Start');
    expect(getColdStartMeta('track_cold_start').label).toContain('New Release');
    expect(getColdStartMeta('user_and_track_cold_start').label).toContain('Cold-Start');
  });

  it('builds strict InteractionCreateRequest payloads without loungeId or spoofed co-listeners', () => {
    const likePayload = buildRecommendationInteractionPayload({
      trackId: 't_2002',
      action: 'like',
      durationSeconds: 210,
    });
    expect(likePayload).toEqual({
      trackId: 't_2002',
      playedSeconds: 0,
      completed: false,
      liked: true,
      coListenedWith: [],
    });
    expect('loungeId' in likePayload).toBe(false);

    const playPayload = buildRecommendationInteractionPayload({
      trackId: 't_2009',
      action: 'play',
      durationSeconds: 200,
    });
    expect(playPayload).toEqual({
      trackId: 't_2009',
      playedSeconds: 180,
      completed: true,
      liked: false,
      coListenedWith: [],
    });
    expect(Number.isInteger(playPayload.playedSeconds)).toBe(true);

    const fallbackPlay = buildRecommendationInteractionPayload({
      trackId: 't_2001',
      action: 'play',
      durationSeconds: null,
    });
    expect(fallbackPlay.playedSeconds).toBe(162);
  });

  it('normalizes malformed recommendation responses gracefully', () => {
    expect(normalizeRecommendationsResponse(null)).toEqual([]);
    expect(normalizeRecommendationsResponse({ recommendations: [null, {}] })).toEqual([]);
    const parsed = normalizeRecommendationsResponse({ recommendations: SAMPLE_RECOMMENDATIONS });
    expect(parsed).toHaveLength(2);
    expect(parsed[0].trackId).toBe('t_2002');
  });
});

describe('RecommendationRail component lifecycle & interactions', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAuthUser = {
      id: 'u_502',
      displayName: 'Alex',
      role: 'listener',
      email: 'listener@spotify-intern.local',
    };
  });

  afterEach(() => {
    activeHarness = null;
  });

  it('renders initial SSR loading shell cleanly', () => {
    const html = renderToStaticMarkup(<RecommendationRail limit={5} />);
    expect(html).toContain('Recommended for You');
    expect(html).toContain('Hybrid AI Engine');
    expect(html).toContain('Computing personalized hybrid recommendations...');
  });

  it('fetches recommendations on mount and renders match percentage, cold-start labels, and explanation badges', async () => {
    httpClient.get.mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS });
    const h = createComponentHarness(RecommendationRail);

    h.render({ limit: 5 });
    expect(httpClient.get).toHaveBeenCalledWith('/api/v1/recommendations?limit=5');
    expect(findElementByTestId(h.getTree(), 'recommendation-rail-loading')).not.toBeNull();

    await flushMicrotasks();
    const tree = h.render({ limit: 5 });

    expect(findElementByTestId(tree, 'recommendation-card-t_2002')).not.toBeNull();
    expect(collectText(findElementByTestId(tree, 'rec-match-t_2002'))).toContain('92% Match');
    expect(collectText(findElementByTestId(tree, 'rec-coldstart-t_2002'))).toBe('Hybrid Match');
    expect(collectText(findElementByTestId(tree, 'rec-reason-t_2002'))).toContain(
      'Matches your 3A / ~96 BPM taste & co-listeners'
    );

    expect(collectText(findElementByTestId(tree, 'rec-coldstart-t_2009'))).toBe(
      'New Release • Acoustic Match'
    );
    h.unmount();
  });

  it('renders empty state when API returns no recommendations', async () => {
    httpClient.get.mockResolvedValueOnce({ recommendations: [] });
    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5 });
    await flushMicrotasks();
    const tree = h.render({ limit: 5 });

    expect(findElementByTestId(tree, 'recommendation-rail-empty')).not.toBeNull();
    h.unmount();
  });

  it('renders error banner with working Retry button', async () => {
    httpClient.get
      .mockRejectedValueOnce(new Error('Recommendation engine unavailable'))
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS });

    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5 });
    await flushMicrotasks();
    let tree = h.render({ limit: 5 });

    const errBanner = findElementByTestId(tree, 'recommendation-rail-error');
    expect(errBanner).not.toBeNull();
    expect(collectText(errBanner)).toContain('Recommendation engine unavailable');

    const retryBtn = findElementByTestId(tree, 'recommendation-rail-retry');
    retryBtn.props.onClick();
    await flushMicrotasks();
    tree = h.render({ limit: 5 });

    expect(findElementByTestId(tree, 'recommendation-rail-error')).toBeNull();
    expect(findElementByTestId(tree, 'recommendation-card-t_2002')).not.toBeNull();
    expect(httpClient.get).toHaveBeenCalledTimes(2);
    h.unmount();
  });

  it('logs Like interaction via POST /api/v1/interactions and immediately refreshes recommendations (REQ-047)', async () => {
    const updatedRecs = [
      {
        trackId: 't_2005',
        title: 'Solar Flare',
        artist: 'Pulsewave',
        acoustic: { bpm: 128, camelotKey: '9A', energy: 0.89, valence: 0.75 },
        score: 0.96,
        contentScore: 0.95,
        collabScore: 0.97,
        coldStartMode: 'none',
        reason: 'Matches your 9A / ~128 BPM taste & co-listeners',
      },
    ];
    httpClient.get
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS })
      .mockResolvedValueOnce({ recommendations: updatedRecs });
    httpClient.post.mockResolvedValueOnce({ interactionId: 'int_abc123', recordedAt: '2026-12-03T10:00:00Z' });

    const onInteractionRecorded = vi.fn();
    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5, onInteractionRecorded });
    await flushMicrotasks();
    let tree = h.render({ limit: 5, onInteractionRecorded });

    const likeBtn = findElementByTestId(tree, 'rec-like-t_2002');
    const clickPromise = likeBtn.props.onClick();
    await clickPromise;
    await flushMicrotasks();
    tree = h.render({ limit: 5, onInteractionRecorded });

    expect(httpClient.post).toHaveBeenCalledWith('/api/v1/interactions', {
      trackId: 't_2002',
      playedSeconds: 0,
      completed: false,
      liked: true,
      coListenedWith: [],
    });
    expect(httpClient.get).toHaveBeenCalledTimes(2);
    expect(onInteractionRecorded).toHaveBeenCalledWith(
      expect.objectContaining({ action: 'like', trackId: 't_2002' })
    );
    expect(collectText(findElementByTestId(tree, 'recommendation-rail-feedback'))).toContain(
      'Liked "Subzero Drift"'
    );
    expect(findElementByTestId(tree, 'recommendation-card-t_2005')).not.toBeNull();
    h.unmount();
  });

  it('logs Play interaction using catalog duration, opens audio preview, and refreshes recommendations', async () => {
    httpClient.get
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS })
      .mockResolvedValueOnce({ recommendations: [SAMPLE_RECOMMENDATIONS[1]] });
    httpClient.post.mockResolvedValueOnce({ interactionId: 'int_play01', recordedAt: '2026-12-03T10:01:00Z' });

    const tracksById = {
      t_2002: {
        trackId: 't_2002',
        durationSeconds: 220,
        audioAssetUrl: '/assets/audio/t_2002.wav',
      },
    };
    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5, tracksById });
    await flushMicrotasks();
    let tree = h.render({ limit: 5, tracksById });

    const playBtn = findElementByTestId(tree, 'rec-play-t_2002');
    await playBtn.props.onClick();
    await flushMicrotasks();
    tree = h.render({ limit: 5, tracksById });

    expect(httpClient.post).toHaveBeenCalledWith('/api/v1/interactions', {
      trackId: 't_2002',
      playedSeconds: 198,
      completed: true,
      liked: false,
      coListenedWith: [],
    });
    expect(findElementByTestId(tree, 'recommendation-rail-preview')).not.toBeNull();
    const previewContainer = findElementByTestId(tree, 'recommendation-rail-preview');
    const findAudio = (node) => {
      if (!node || typeof node !== 'object') return null;
      if (Array.isArray(node)) {
        for (const c of node) {
          const hit = findAudio(c);
          if (hit) return hit;
        }
        return null;
      }
      if (node.type === 'audio') return node;
      return node.props?.children ? findAudio(node.props.children) : null;
    };
    const audioEl = findAudio(previewContainer);
    expect(audioEl).not.toBeNull();
    expect(audioEl.key).toBe('t_2002');
    expect(collectText(findElementByTestId(tree, 'recommendation-rail-feedback'))).toContain(
      'Logged play for "Subzero Drift"'
    );
    h.unmount();
  });

  it('surfaces backend error if POST /api/v1/interactions fails', async () => {
    httpClient.get.mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS });
    httpClient.post.mockRejectedValueOnce(new Error('Database write failed'));

    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5 });
    await flushMicrotasks();
    let tree = h.render({ limit: 5 });

    await findElementByTestId(tree, 'rec-like-t_2002').props.onClick();
    await flushMicrotasks();
    tree = h.render({ limit: 5 });

    const actionErr = findElementByTestId(tree, 'recommendation-rail-action-error');
    expect(actionErr).not.toBeNull();
    expect(collectText(actionErr)).toContain('Database write failed');
    // Should not refetch recommendations on failed interaction
    expect(httpClient.get).toHaveBeenCalledTimes(1);
    h.unmount();
  });

  it('resets transient state and ignores stale responses on user account switch', async () => {
    let resolveFirstFetch;
    const firstFetchPromise = new Promise((resolve) => {
      resolveFirstFetch = resolve;
    });
    const hostRecs = [
      {
        trackId: 't_2007',
        title: 'Host Anthem',
        artist: 'DJ Nova',
        acoustic: { bpm: 126, camelotKey: '8A', energy: 0.88, valence: 0.72 },
        score: 0.91,
        contentScore: 0.9,
        collabScore: 0.92,
        coldStartMode: 'user_cold_start',
        reason: 'Matched to your High-Energy EDM preferences',
      },
    ];
    httpClient.get
      .mockReturnValueOnce(firstFetchPromise)
      .mockResolvedValueOnce({ recommendations: hostRecs });

    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5 });

    // Switch authenticated user before first user's request resolves
    mockAuthUser = {
      id: 'u_501',
      displayName: 'DJ Nova',
      role: 'host',
      email: 'host@spotify-intern.local',
    };
    h.render({ limit: 5 });
    await flushMicrotasks();
    let tree = h.render({ limit: 5 });
    expect(findElementByTestId(tree, 'recommendation-card-t_2007')).not.toBeNull();

    // Now resolve the stale first request from u_502 — MUST be ignored!
    resolveFirstFetch({ recommendations: SAMPLE_RECOMMENDATIONS });
    await flushMicrotasks();
    tree = h.render({ limit: 5 });
    expect(findElementByTestId(tree, 'recommendation-card-t_2007')).not.toBeNull();
    expect(findElementByTestId(tree, 'recommendation-card-t_2002')).toBeNull();
    h.unmount();
  });

  it('performs a silent refresh on refreshTrigger increment without collapsing cards into loading state', async () => {
    let resolveRefresh;
    const pendingRefresh = new Promise((resolve) => {
      resolveRefresh = resolve;
    });
    httpClient.get
      .mockResolvedValueOnce({ recommendations: [SAMPLE_RECOMMENDATIONS[0]] })
      .mockReturnValueOnce(pendingRefresh);

    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5, refreshTrigger: 0 });
    await flushMicrotasks();
    let tree = h.render({ limit: 5, refreshTrigger: 0 });
    expect(findElementByTestId(tree, 'recommendation-card-t_2002')).not.toBeNull();

    // Trigger refresh — cards MUST remain mounted (no full loading placeholder collapse)
    h.render({ limit: 5, refreshTrigger: 1 });
    tree = h.render({ limit: 5, refreshTrigger: 1 });
    expect(findElementByTestId(tree, 'recommendation-rail-loading')).toBeNull();
    expect(findElementByTestId(tree, 'recommendation-card-t_2002')).not.toBeNull();
    expect(collectText(findElementByTestId(tree, 'recommendation-rail-refresh'))).toBe('Refreshing...');

    resolveRefresh({ recommendations: [SAMPLE_RECOMMENDATIONS[1]] });
    await flushMicrotasks();
    tree = h.render({ limit: 5, refreshTrigger: 1 });
    expect(httpClient.get).toHaveBeenCalledTimes(2);
    expect(findElementByTestId(tree, 'recommendation-card-t_2009')).not.toBeNull();
    h.unmount();
  });

  it('never leaks previous user recommendations after account switch, initial fetch failure, and Refresh Rail click', async () => {
    let resolveRetry;
    const pendingRetry = new Promise((resolve) => {
      resolveRetry = resolve;
    });
    httpClient.get
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS }) // u_502 initial load
      .mockRejectedValueOnce(new Error('Temporary 503')) // u_501 initial load fails
      .mockReturnValueOnce(pendingRetry); // u_501 clicks Refresh Rail

    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5 });
    await flushMicrotasks();
    let tree = h.render({ limit: 5 });
    expect(findElementByTestId(tree, 'recommendation-card-t_2002')).not.toBeNull();

    // Switch to u_501 -> initial fetch errors
    mockAuthUser = {
      id: 'u_501',
      displayName: 'DJ Nova',
      role: 'host',
      email: 'host@spotify-intern.local',
    };
    h.render({ limit: 5 });
    await flushMicrotasks();
    tree = h.render({ limit: 5 });
    expect(findElementByTestId(tree, 'recommendation-rail-error')).not.toBeNull();

    // u_501 clicks Refresh Rail while retry is pending -> u_502's cards MUST NOT appear!
    findElementByTestId(tree, 'recommendation-rail-refresh').props.onClick();
    tree = h.render({ limit: 5 });
    expect(findElementByTestId(tree, 'recommendation-card-t_2002')).toBeNull();
    expect(findElementByTestId(tree, 'recommendation-rail-loading')).not.toBeNull();

    resolveRetry({ recommendations: [] });
    await flushMicrotasks();
    h.unmount();
  });

  it('preserves new user in-flight action lock when previous user same-track interaction settles first', async () => {
    let resolveUserAPost;
    let resolveUserBPost;
    const userAPost = new Promise((resolve) => {
      resolveUserAPost = resolve;
    });
    const userBPost = new Promise((resolve) => {
      resolveUserBPost = resolve;
    });

    httpClient.get
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS }) // u_502
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS }) // u_501
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS }); // u_501 refresh
    httpClient.post
      .mockReturnValueOnce(userAPost)
      .mockReturnValueOnce(userBPost);

    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5 });
    await flushMicrotasks();
    let tree = h.render({ limit: 5 });

    // u_502 initiates slow Like on t_2002
    const userAPromise = findElementByTestId(tree, 'rec-like-t_2002').props.onClick();

    // Switch to u_501 and load recs
    mockAuthUser = {
      id: 'u_501',
      displayName: 'DJ Nova',
      role: 'host',
      email: 'host@spotify-intern.local',
    };
    h.render({ limit: 5 });
    await flushMicrotasks();
    tree = h.render({ limit: 5 });

    // u_501 initiates Like on the SAME track t_2002
    const userBPromise = findElementByTestId(tree, 'rec-like-t_2002').props.onClick();
    tree = h.render({ limit: 5 });

    // u_502's stale request finishes FIRST -> MUST NOT unlock u_501's in-flight token!
    resolveUserAPost({ interactionId: 'int_a', recordedAt: '2026-12-03T10:00:00Z' });
    await userAPromise;
    await flushMicrotasks();

    // Attempt a duplicate click as u_501 while u_501's POST is still in flight -> MUST be blocked
    await findElementByTestId(tree, 'rec-like-t_2002').props.onClick();
    expect(httpClient.post).toHaveBeenCalledTimes(2);

    resolveUserBPost({ interactionId: 'int_b', recordedAt: '2026-12-03T10:01:00Z' });
    await userBPromise;
    await flushMicrotasks();
    h.unmount();
  });

  it('does not show contradictory recommendations-updated banner when post-interaction refresh fails', async () => {
    httpClient.get
      .mockResolvedValueOnce({ recommendations: SAMPLE_RECOMMENDATIONS })
      .mockRejectedValueOnce(new Error('Refresh failed'));
    httpClient.post.mockResolvedValueOnce({
      interactionId: 'int_ok',
      recordedAt: '2026-12-03T10:00:00Z',
    });

    const h = createComponentHarness(RecommendationRail);
    h.render({ limit: 5 });
    await flushMicrotasks();
    let tree = h.render({ limit: 5 });

    await findElementByTestId(tree, 'rec-like-t_2002').props.onClick();
    await flushMicrotasks();
    tree = h.render({ limit: 5 });

    expect(findElementByTestId(tree, 'recommendation-rail-error')).not.toBeNull();
    expect(findElementByTestId(tree, 'recommendation-rail-feedback')).toBeNull();
    h.unmount();
  });
});
