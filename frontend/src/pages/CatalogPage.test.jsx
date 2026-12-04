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

vi.mock('../context/AuthContext', () => ({
  useAuth: () => ({
    user: mockAuthUser,
    isAuthenticated: Boolean(mockAuthUser),
  }),
}));

vi.mock('../api/httpClient', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  resolveAssetUrl: (path) => (path ? `http://localhost:8000${path}` : ''),
}));

import httpClient from '../api/httpClient';
import RecommendationRail from '../components/dashboard/RecommendationRail';
import CatalogPage from './CatalogPage';

function findElement(node, predicate) {
  if (!node || typeof node !== 'object') {
    return null;
  }
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findElement(child, predicate);
      if (found) return found;
    }
    return null;
  }
  if (predicate(node)) {
    return node;
  }
  if (node.props && node.props.children) {
    return findElement(node.props.children, predicate);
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

  function render(props = {}) {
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

  return { render, unmount, getTree: () => lastTree };
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

const MOCK_CATALOG_TRACKS = [
  {
    trackId: 't_2001',
    title: 'Night Drive',
    artist: 'Nova Circuit',
    durationSeconds: 200,
    audioAssetUrl: '/assets/audio/t_2001.wav',
    acoustic: { bpm: 124, camelotKey: '8A', energy: 0.78, valence: 0.65 },
    timeline: [{ ts: 12, type: 'sample_credit', text: 'Vocal chop from 1981 soul record.' }],
  },
  {
    trackId: 't_2009',
    title: 'Lo-Fi Rain',
    artist: 'Velvet Tape',
    durationSeconds: 180,
    audioAssetUrl: '/assets/audio/t_2009.wav',
    acoustic: { bpm: 96, camelotKey: '3A', energy: 0.36, valence: 0.44 },
    timeline: [],
  },
];

describe('CatalogPage RecommendationRail integration', () => {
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

  it('renders RecommendationRail alongside the catalog header and filter controls', () => {
    const html = renderToStaticMarkup(<CatalogPage />);
    expect(html).toContain('Royalty-Free Track Catalog &amp; Acoustic Vectors');
    expect(html).toContain('Recommended for You');
    expect(html).toContain('Hybrid AI Engine');
    expect(html).toContain('Reset Filters');
  });

  it('passes catalog track metadata, refreshTrigger, and onInspectTrack into RecommendationRail', async () => {
    httpClient.get.mockResolvedValueOnce({ tracks: MOCK_CATALOG_TRACKS });
    const h = createComponentHarness(CatalogPage);
    h.render();
    await flushMicrotasks();
    const tree = h.render();

    expect(httpClient.get).toHaveBeenCalledWith('/api/v1/tracks');
    const railEl = findElement(tree, (n) => n.type === RecommendationRail);
    expect(railEl).not.toBeNull();
    expect(railEl.props.limit).toBe(5);
    expect(railEl.props.refreshTrigger).toBe(0);
    expect(railEl.props.tracksById.t_2001.durationSeconds).toBe(200);
    expect(railEl.props.tracksById.t_2009.audioAssetUrl).toBe('/assets/audio/t_2009.wav');
    expect(typeof railEl.props.onInspectTrack).toBe('function');
    h.unmount();
  });

  it('logs catalog Like and audio onEnded interactions and bumps RecommendationRail refreshTrigger', async () => {
    httpClient.get.mockResolvedValueOnce({ tracks: MOCK_CATALOG_TRACKS });
    httpClient.post
      .mockResolvedValueOnce({ interactionId: 'int_cat_like', recordedAt: '2026-12-03T10:00:00Z' })
      .mockResolvedValueOnce({ interactionId: 'int_cat_play', recordedAt: '2026-12-03T10:02:00Z' });

    const h = createComponentHarness(CatalogPage);
    h.render();
    await flushMicrotasks();
    let tree = h.render();

    // 1. Click Like on t_2001
    const likeBtn = findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001');
    expect(likeBtn).not.toBeNull();
    await likeBtn.props.onClick();
    await flushMicrotasks();
    tree = h.render();

    expect(httpClient.post).toHaveBeenNthCalledWith(1, '/api/v1/interactions', {
      trackId: 't_2001',
      playedSeconds: 0,
      completed: false,
      liked: true,
      coListenedWith: [],
    });
    let railEl = findElement(tree, (n) => n.type === RecommendationRail);
    expect(railEl.props.refreshTrigger).toBe(1);
    expect(
      collectText(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-interaction-feedback'))
    ).toContain('Liked "Night Drive"');

    // 2. Finish audio preview on t_2001 -> triggers completed play interaction & increments refreshTrigger again
    const audioEl = findElement(tree, (n) => n.type === 'audio');
    expect(audioEl).not.toBeNull();
    await audioEl.props.onEnded();
    await flushMicrotasks();
    tree = h.render();

    expect(httpClient.post).toHaveBeenNthCalledWith(2, '/api/v1/interactions', {
      trackId: 't_2001',
      playedSeconds: 180,
      completed: true,
      liked: false,
      coListenedWith: [],
    });
    railEl = findElement(tree, (n) => n.type === RecommendationRail);
    expect(railEl.props.refreshTrigger).toBe(2);
    h.unmount();
  });

  it('opens the RAG Acoustic Profile modal when RecommendationRail triggers onInspectTrack', async () => {
    httpClient.get
      .mockResolvedValueOnce({ tracks: MOCK_CATALOG_TRACKS })
      .mockResolvedValueOnce({
        trackId: 't_2001',
        title: 'Night Drive',
        artist: 'Nova Circuit',
        acoustic: { bpm: 124, camelotKey: '8A', energy: 0.78, valence: 0.65 },
        timeline: [{ ts: 12, type: 'sample_credit', text: 'Vocal chop from 1981 soul record.' }],
      });

    const h = createComponentHarness(CatalogPage);
    h.render();
    await flushMicrotasks();
    let tree = h.render();

    const railEl = findElement(tree, (n) => n.type === RecommendationRail);
    await railEl.props.onInspectTrack('t_2001');
    await flushMicrotasks();
    tree = h.render();

    expect(httpClient.get).toHaveBeenCalledWith('/api/v1/tracks/t_2001/acoustic-profile');
    const modal = findElement(tree, (n) => n.props?.role === 'dialog');
    expect(modal).not.toBeNull();
    expect(collectText(modal)).toContain('Vocal chop from 1981 soul record.');
    h.unmount();
  });

  it('clears catalog interaction feedback and liked state when authenticated user switches', async () => {
    httpClient.get.mockResolvedValueOnce({ tracks: MOCK_CATALOG_TRACKS });
    httpClient.post.mockResolvedValueOnce({ interactionId: 'int_u502', recordedAt: '2026-12-03T10:00:00Z' });

    const h = createComponentHarness(CatalogPage);
    h.render();
    await flushMicrotasks();
    let tree = h.render();

    await findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001').props.onClick();
    await flushMicrotasks();
    tree = h.render();
    expect(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-interaction-feedback')).not.toBeNull();

    // Switch account to Host u_501 (first render runs user-switch effect; second render reflects state reset)
    mockAuthUser = {
      id: 'u_501',
      displayName: 'DJ Nova',
      role: 'host',
      email: 'host@spotify-intern.local',
    };
    h.render();
    tree = h.render();
    expect(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-interaction-feedback')).toBeNull();
    expect(
      collectText(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001'))
    ).toBe('Like');
    h.unmount();
  });

  it('syncs catalog Liked state when RecommendationRail records a Like via onInteractionRecorded', async () => {
    httpClient.get.mockResolvedValueOnce({ tracks: MOCK_CATALOG_TRACKS });
    const h = createComponentHarness(CatalogPage);
    h.render();
    await flushMicrotasks();
    let tree = h.render();

    const railEl = findElement(tree, (n) => n.type === RecommendationRail);
    expect(typeof railEl.props.onInteractionRecorded).toBe('function');
    railEl.props.onInteractionRecorded({ action: 'like', trackId: 't_2001' });
    tree = h.render();

    expect(
      collectText(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001'))
    ).toBe('Liked');
    h.unmount();
  });

  it('ignores stale out-of-order catalog filter responses', async () => {
    let resolveFilterA;
    let resolveFilterB;
    const filterAPromise = new Promise((resolve) => {
      resolveFilterA = resolve;
    });
    const filterBPromise = new Promise((resolve) => {
      resolveFilterB = resolve;
    });

    httpClient.get
      .mockResolvedValueOnce({ tracks: MOCK_CATALOG_TRACKS }) // initial unfiltered load
      .mockReturnValueOnce(filterAPromise) // filter 8A (slow)
      .mockReturnValueOnce(filterBPromise); // filter 3A (fast)

    const h = createComponentHarness(CatalogPage);
    h.render();
    await flushMicrotasks();
    let tree = h.render();

    const keySelect = findElement(tree, (n) => n.props?.id === 'catalog-camelot-filter');
    keySelect.props.onChange({ target: { value: '8A' } });
    tree = h.render();

    const keySelect2 = findElement(tree, (n) => n.props?.id === 'catalog-camelot-filter');
    keySelect2.props.onChange({ target: { value: '3A' } });
    h.render();

    // Newer 3A response resolves first
    resolveFilterB({ tracks: [MOCK_CATALOG_TRACKS[1]] });
    await flushMicrotasks();
    tree = h.render();
    expect(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2009')).not.toBeNull();
    expect(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001')).toBeNull();

    // Slower stale 8A response resolves later -> MUST be ignored!
    resolveFilterA({ tracks: [MOCK_CATALOG_TRACKS[0]] });
    await flushMicrotasks();
    tree = h.render();
    expect(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2009')).not.toBeNull();
    expect(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001')).toBeNull();
    h.unmount();
  });

  it('prevents duplicate catalog Like submits across account switches and surfaces POST errors', async () => {
    let resolveUserAPost;
    let resolveUserBPost;
    const userAPost = new Promise((resolve) => {
      resolveUserAPost = resolve;
    });
    const userBPost = new Promise((resolve) => {
      resolveUserBPost = resolve;
    });

    httpClient.get.mockResolvedValueOnce({ tracks: MOCK_CATALOG_TRACKS });
    httpClient.post
      .mockReturnValueOnce(userAPost)
      .mockReturnValueOnce(userBPost)
      .mockRejectedValueOnce(new Error('Interaction write rejected'));

    const h = createComponentHarness(CatalogPage);
    h.render();
    await flushMicrotasks();
    let tree = h.render();

    // u_502 starts slow Like on t_2001
    const pA = findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001').props.onClick();

    // Switch to u_501 -> reset effect clears lock -> u_501 clicks Like on same track t_2001
    mockAuthUser = {
      id: 'u_501',
      displayName: 'DJ Nova',
      role: 'host',
      email: 'host@spotify-intern.local',
    };
    h.render();
    tree = h.render();
    const pB = findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001').props.onClick();

    // u_502 settles first -> MUST NOT clear u_501's lock token
    resolveUserAPost({ interactionId: 'int_a', recordedAt: '2026-12-03T10:00:00Z' });
    await pA;
    await flushMicrotasks();

    // Duplicate click by u_501 while pB is still pending MUST be ignored
    await findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2001').props.onClick();
    expect(httpClient.post).toHaveBeenCalledTimes(2);

    resolveUserBPost({ interactionId: 'int_b', recordedAt: '2026-12-03T10:01:00Z' });
    await pB;
    await flushMicrotasks();
    tree = h.render();

    // Subsequent failed POST surfaces catalog-interaction-error without bumping refreshTrigger
    const triggerBefore = findElement(tree, (n) => n.type === RecommendationRail).props.refreshTrigger;
    await findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-like-t_2009').props.onClick();
    await flushMicrotasks();
    tree = h.render();

    expect(
      collectText(findElement(tree, (n) => n.props?.['data-testid'] === 'catalog-interaction-error'))
    ).toContain('Interaction write rejected');
    expect(findElement(tree, (n) => n.type === RecommendationRail).props.refreshTrigger).toBe(triggerBefore);
    h.unmount();
  });
});
