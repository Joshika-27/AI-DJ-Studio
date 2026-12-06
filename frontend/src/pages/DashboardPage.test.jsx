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

let mockAuthUser = {
  id: 'u_502',
  displayName: 'Alex',
  role: 'listener',
  email: 'listener@spotify-intern.local',
};

vi.mock('../context/AuthContext', () => ({
  useAuth: () => ({ user: mockAuthUser, isAuthenticated: Boolean(mockAuthUser) }),
}));

vi.mock('../api/httpClient', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  resolveAssetUrl: (path) => (path ? `http://localhost:8000${path}` : ''),
}));

import httpClient from '../api/httpClient';
import PastLoungesTable, {
  formatDuration,
  isQuickRejoinAllowed,
} from '../components/dashboard/PastLoungesTable';
import RecommendationRail, {
  buildRecommendationInteractionPayload,
} from '../components/dashboard/RecommendationRail';
import SessionAnalyticsModal from '../components/dashboard/SessionAnalyticsModal';
import TasteProfileCard, { normalizeTasteProfile } from '../components/dashboard/TasteProfileCard';
import DashboardPage, { normalizeDashboardResponse } from './DashboardPage';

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
  if (node.props && node.props.children) return findElement(node.props.children, predicate);
  return null;
}

const byTestId = (tree, id) => findElement(tree, (n) => n.props && n.props['data-testid'] === id);
const byType = (tree, type) => findElement(tree, (n) => n.type === type);
const tableById = (tree, testId) =>
  findElement(tree, (n) => n.type === PastLoungesTable && n.props.testId === testId);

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

function lounge(overrides = {}) {
  return {
    loungeId: 'lg_live',
    inviteCode: 'SP-LIVE',
    vibeProfile: 'High-Energy EDM',
    status: 'live',
    hostUserId: 'u_501',
    hostDisplayName: 'DJ Nova',
    roleInLounge: 'listener',
    participantCount: 3,
    peakParticipants: 4,
    currentTrackId: 't_2001',
    currentTrackTitle: 'Night Drive',
    createdAt: '2026-11-01T12:00:00Z',
    endedAt: null,
    durationSeconds: null,
    canRejoin: true,
    ...overrides,
  };
}

const ENDED = lounge({
  loungeId: 'lg_ended',
  inviteCode: 'SP-DONE',
  status: 'ended',
  endedAt: '2026-11-01T13:00:00Z',
  durationSeconds: 3600,
  canRejoin: false,
});
const KICKED = lounge({ loungeId: 'lg_kicked', inviteCode: 'SP-KICK', canRejoin: false });

function dashboardResponse(overrides = {}) {
  return {
    userId: 'u_502',
    displayName: 'Alex',
    role: 'listener',
    attendedLounges: [lounge(), ENDED, KICKED],
    hostedLounges: [],
    activeLounges: [lounge()],
    acousticTasteProfile: {
      bpmRange: [124, 128, 125.71],
      minBpm: 124,
      maxBpm: 128,
      avgBpm: 125.71,
      preferredKeys: ['8A', '9A'],
      avgEnergy: 0.85,
      avgValence: 0.7,
      interactionCount: 3,
      positiveInteractionCount: 2,
    },
    recommendations: [],
    ...overrides,
  };
}

describe('TasteProfileCard', () => {
  it('renders a populated taste profile', () => {
    const html = renderToStaticMarkup(
      <TasteProfileCard profile={dashboardResponse().acousticTasteProfile} />
    );
    expect(html).toContain('Your Acoustic Taste Profile');
    expect(html).toContain('124–128 BPM');
    expect(html).toContain('Average 125.71 BPM');
    expect(html).toContain('8A');
    expect(html).toContain('9A');
    expect(html).toContain('0.85');
    expect(html).toContain('0.70');
    expect(html).toContain('2 of 3 listens counted');
  });

  it('renders a clean empty state with no NaN or fabricated values', () => {
    const html = renderToStaticMarkup(
      <TasteProfileCard
        profile={{
          bpmRange: [],
          minBpm: null,
          maxBpm: null,
          avgBpm: null,
          preferredKeys: [],
          avgEnergy: null,
          avgValence: null,
          interactionCount: 1,
          positiveInteractionCount: 0,
        }}
      />
    );
    expect(html).toContain('No taste profile yet');
    expect(html).not.toContain('NaN');
    expect(html).not.toContain('BPM</div>');
    expect(html).toContain('0 of 1 listens counted');
  });

  it('survives a missing profile object', () => {
    const html = renderToStaticMarkup(<TasteProfileCard profile={undefined} />);
    expect(html).toContain('No taste profile yet');
    expect(normalizeTasteProfile(null).positiveInteractionCount).toBe(0);
  });
});

describe('PastLoungesTable', () => {
  it('renders rows with status, role, counts and duration', () => {
    const html = renderToStaticMarkup(
      <PastLoungesTable title="Attended" testId="t" lounges={[lounge(), ENDED]} />
    );
    expect(html).toContain('lg_live');
    expect(html).toContain('lg_ended');
    expect(html).toContain('3 / 4');
    expect(html).toContain('1h 0m 0s');
    expect(html).toContain('Host DJ Nova');
  });

  it('renders the empty message when there are no lounges', () => {
    const html = renderToStaticMarkup(
      <PastLoungesTable title="Hosted" testId="t" lounges={[]} emptyMessage="Nothing hosted." />
    );
    expect(html).toContain('Nothing hosted.');
  });

  it('only allows Quick Rejoin when the backend permits it and the lounge is not ended', () => {
    expect(isQuickRejoinAllowed(lounge())).toBe(true);
    expect(isQuickRejoinAllowed(KICKED)).toBe(false);
    expect(isQuickRejoinAllowed(ENDED)).toBe(false);
    expect(isQuickRejoinAllowed(lounge({ status: 'ended', canRejoin: true }))).toBe(false);
    expect(isQuickRejoinAllowed(lounge({ canRejoin: 'true' }))).toBe(false);
    expect(isQuickRejoinAllowed(null)).toBe(false);
  });

  it('disables the rejoin button for denied lounges and fires the callback only when allowed', () => {
    const onQuickRejoin = vi.fn();
    const onInspectAnalytics = vi.fn();
    const tree = PastLoungesTable({
      title: 'Active',
      testId: 't',
      lounges: [lounge(), KICKED, ENDED],
      onQuickRejoin,
      onInspectAnalytics,
    });

    const allowed = byTestId(tree, 't-rejoin-lg_live');
    const kicked = byTestId(tree, 't-rejoin-lg_kicked');
    const ended = byTestId(tree, 't-rejoin-lg_ended');
    expect(allowed.props.disabled).toBe(false);
    expect(kicked.props.disabled).toBe(true);
    expect(ended.props.disabled).toBe(true);

    kicked.props.onClick();
    ended.props.onClick();
    expect(onQuickRejoin).not.toHaveBeenCalled();

    allowed.props.onClick();
    expect(onQuickRejoin).toHaveBeenCalledTimes(1);
    expect(onQuickRejoin.mock.calls[0][0].loungeId).toBe('lg_live');

    byTestId(tree, 't-analytics-lg_ended').props.onClick();
    expect(onInspectAnalytics).toHaveBeenCalledWith('lg_ended');
  });

  it('formats durations deterministically', () => {
    expect(formatDuration(null)).toBe('—');
    expect(formatDuration(-4)).toBe('—');
    expect(formatDuration(59)).toBe('59s');
    expect(formatDuration(125)).toBe('2m 5s');
    expect(formatDuration(3725)).toBe('1h 2m 5s');
  });

  it('discloses honestly that participant/peak counts may include grace-expired disconnects (M4)', () => {
    const html = renderToStaticMarkup(
      <PastLoungesTable title="Attended" testId="t" lounges={[lounge()]} />
    );
    const lower = html.toLowerCase();
    expect(html).toContain('data-testid="t-presence-disclosure"');
    expect(lower).toContain('grace period expired');
    expect(lower).toContain('without a persisted leave event');
    expect(lower).not.toContain('disconnected users are excluded');
  });
});

function mockDashboardAndTracks({
  dashboard = dashboardResponse(),
  tracks = [
    { trackId: 't_2001', title: 'Midnight Pulse', artist: 'DJ Nova', durationSeconds: 220 },
    { trackId: 't_2002', title: 'Velvet Horizon', artist: 'Luna', durationSeconds: 185 },
  ],
} = {}) {
  const dashQueue = Array.isArray(dashboard) ? [...dashboard] : [dashboard];
  httpClient.get.mockImplementation((url) => {
    if (url === '/api/v1/tracks') {
      return Promise.resolve({ tracks });
    }
    if (url.startsWith('/api/v1/users/me/dashboard')) {
      const next = dashQueue.length > 1 ? dashQueue.shift() : dashQueue[0];
      if (next instanceof Error) return Promise.reject(next);
      if (typeof next === 'function') return next(url);
      return Promise.resolve(next);
    }
    return Promise.reject(new Error(`Unexpected GET ${url}`));
  });
}

describe('DashboardPage', () => {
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

  it('renders the loading shell on first paint', () => {
    const html = renderToStaticMarkup(<DashboardPage />);
    expect(html).toContain('Your Dashboard');
    expect(html).toContain('Loading your dashboard...');
  });

  it('normalizes the backend response and denies rejoin unless canRejoin is boolean true', () => {
    expect(normalizeDashboardResponse(null)).toBeNull();
    expect(normalizeDashboardResponse({})).toBeNull();
    const norm = normalizeDashboardResponse(
      dashboardResponse({
        activeLounges: [lounge({ canRejoin: 'yes' }), lounge({ loungeId: 'lg_b', canRejoin: true }), null, {}],
      })
    );
    expect(norm.activeLounges).toHaveLength(2);
    expect(norm.activeLounges[0].canRejoin).toBe(false);
    expect(norm.activeLounges[1].canRejoin).toBe(true);
  });

  it('fetches dashboard with includeRecommendations=false, fetches catalog tracks, and passes real tracksById to RecommendationRail (M3, L3)', async () => {
    mockDashboardAndTracks();
    const h = createComponentHarness(DashboardPage);
    h.render({ onEnterLounge: vi.fn() });
    expect(byTestId(h.render({ onEnterLounge: vi.fn() }), 'dashboard-loading')).not.toBeNull();
    await flush();
    const tree = h.render({ onEnterLounge: vi.fn() });

    expect(httpClient.get).toHaveBeenCalledWith(
      '/api/v1/users/me/dashboard?includeRecommendations=false'
    );
    expect(httpClient.get).toHaveBeenCalledWith('/api/v1/tracks');
    expect(collectText(tree)).toContain("Alex's Dashboard");

    const profile = byType(tree, TasteProfileCard);
    expect(profile.props.profile.preferredKeys).toEqual(['8A', '9A']);

    expect(tableById(tree, 'dashboard-active-lounges').props.lounges).toHaveLength(1);
    expect(tableById(tree, 'dashboard-hosted-lounges').props.lounges).toHaveLength(0);
    expect(tableById(tree, 'dashboard-attended-lounges').props.lounges).toHaveLength(3);

    const rail = byType(tree, RecommendationRail);
    expect(rail).not.toBeNull();
    expect(rail.props.userId).toBe('u_502');
    expect(rail.key).toBe('rail-u_502');
    expect(rail.props.tracksById.t_2001.durationSeconds).toBe(220);

    // M3: Verify a 220-second track logs 198 playedSeconds on Play action
    const playPayload = buildRecommendationInteractionPayload({
      trackId: 't_2001',
      action: 'play',
      durationSeconds: rail.props.tracksById.t_2001.durationSeconds,
    });
    expect(playPayload).toEqual({
      trackId: 't_2001',
      playedSeconds: 198,
      completed: true,
      liked: false,
      coListenedWith: [],
    });

    expect(byTestId(tree, 'dashboard-empty')).toBeNull();
    h.unmount();
  });

  it('refreshes the acoustic taste profile silently after a RecommendationRail interaction (L3)', async () => {
    mockDashboardAndTracks({
      dashboard: [
        dashboardResponse(),
        dashboardResponse({
          acousticTasteProfile: {
            ...dashboardResponse().acousticTasteProfile,
            interactionCount: 4,
            positiveInteractionCount: 3,
            preferredKeys: ['8A', '9A', '10A'],
          },
        }),
      ],
    });
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    let tree = h.render({});

    const rail = byType(tree, RecommendationRail);
    expect(typeof rail.props.onInteractionRecorded).toBe('function');

    rail.props.onInteractionRecorded();
    // Silent refresh must NOT collapse the dashboard into the loading spinner
    tree = h.render({});
    expect(byTestId(tree, 'dashboard-loading')).toBeNull();

    await flush();
    tree = h.render({});
    expect(byType(tree, TasteProfileCard).props.profile.interactionCount).toBe(4);
    expect(byType(tree, TasteProfileCard).props.profile.preferredKeys).toEqual(['8A', '9A', '10A']);
    h.unmount();
  });

  it('shows an empty state when the user has no lounges', async () => {
    mockDashboardAndTracks({
      dashboard: dashboardResponse({
        attendedLounges: [],
        hostedLounges: [],
        activeLounges: [],
        acousticTasteProfile: {
          bpmRange: [],
          minBpm: null,
          maxBpm: null,
          avgBpm: null,
          preferredKeys: [],
          avgEnergy: null,
          avgValence: null,
          interactionCount: 0,
          positiveInteractionCount: 0,
        },
      }),
    });
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    const tree = h.render({});

    expect(byTestId(tree, 'dashboard-empty')).not.toBeNull();
    expect(tableById(tree, 'dashboard-active-lounges').props.lounges).toEqual([]);
    expect(byType(tree, TasteProfileCard)).not.toBeNull();
    h.unmount();
  });

  it('shows an error with a working Retry', async () => {
    mockDashboardAndTracks({
      dashboard: [new Error('Dashboard unavailable'), dashboardResponse()],
    });
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    let tree = h.render({});

    expect(collectText(byTestId(tree, 'dashboard-error'))).toContain('Dashboard unavailable');
    expect(byType(tree, TasteProfileCard)).toBeNull();

    byTestId(tree, 'dashboard-retry').props.onClick();
    await flush();
    tree = h.render({});
    expect(byTestId(tree, 'dashboard-error')).toBeNull();
    expect(byType(tree, TasteProfileCard)).not.toBeNull();
    h.unmount();
  });

  it('treats a malformed dashboard response as an error', async () => {
    mockDashboardAndTracks({ dashboard: { nope: 1 } });
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    const tree = h.render({});
    expect(collectText(byTestId(tree, 'dashboard-error'))).toContain('malformed');
    h.unmount();
  });

  it('Quick Rejoin calls POST /api/v1/lounges/join/{inviteCode} before onEnterLounge and prevents duplicates (M1)', async () => {
    mockDashboardAndTracks();
    let resolveJoin;
    const joinPromise = new Promise((resolve) => {
      resolveJoin = resolve;
    });
    httpClient.post.mockReturnValueOnce(joinPromise);

    const onEnterLounge = vi.fn();
    const h = createComponentHarness(DashboardPage);
    h.render({ onEnterLounge });
    await flush();
    let tree = h.render({ onEnterLounge });

    const onQuickRejoin = tableById(tree, 'dashboard-active-lounges').props.onQuickRejoin;
    const attendedByIds = tableById(tree, 'dashboard-attended-lounges').props.lounges;

    // Disallowed lounges never call POST or onEnterLounge
    onQuickRejoin(attendedByIds.find((l) => l.loungeId === 'lg_kicked'));
    onQuickRejoin(attendedByIds.find((l) => l.loungeId === 'lg_ended'));
    onQuickRejoin(null);
    expect(httpClient.post).not.toHaveBeenCalled();
    expect(onEnterLounge).not.toHaveBeenCalled();

    // Permitted lounge calls join endpoint; duplicate click while in flight is ignored
    const liveRow = attendedByIds.find((l) => l.loungeId === 'lg_live');
    onQuickRejoin(liveRow);
    onQuickRejoin(liveRow);
    expect(httpClient.post).toHaveBeenCalledTimes(1);
    expect(httpClient.post).toHaveBeenCalledWith('/api/v1/lounges/join/SP-LIVE');
    expect(onEnterLounge).not.toHaveBeenCalled(); // Must wait for join to succeed

    resolveJoin({ loungeId: 'lg_live', status: 'live' });
    await flush();
    tree = h.render({ onEnterLounge });
    expect(onEnterLounge).toHaveBeenCalledTimes(1);
    expect(onEnterLounge).toHaveBeenCalledWith('lg_live');
    expect(byTestId(tree, 'dashboard-rejoin-error')).toBeNull();
    h.unmount();
  });

  it('handles 403 and 409 join errors on Quick Rejoin without navigating (M1)', async () => {
    mockDashboardAndTracks();
    httpClient.post
      .mockRejectedValueOnce(new Error('403 Forbidden: This lounge is locked.'))
      .mockRejectedValueOnce(new Error('409 Conflict: Lounge is at capacity.'));

    const onEnterLounge = vi.fn();
    const h = createComponentHarness(DashboardPage);
    h.render({ onEnterLounge });
    await flush();
    let tree = h.render({ onEnterLounge });

    const onQuickRejoin = tableById(tree, 'dashboard-active-lounges').props.onQuickRejoin;

    // 403 error -> shows banner, does NOT navigate
    await onQuickRejoin(lounge());
    await flush();
    tree = h.render({ onEnterLounge });
    expect(onEnterLounge).not.toHaveBeenCalled();
    expect(collectText(byTestId(tree, 'dashboard-rejoin-error'))).toContain('403');

    // 409 error -> shows banner, does NOT navigate
    await onQuickRejoin(lounge());
    await flush();
    tree = h.render({ onEnterLounge });
    expect(onEnterLounge).not.toHaveBeenCalled();
    expect(collectText(byTestId(tree, 'dashboard-rejoin-error'))).toContain('409');
    h.unmount();
  });

  it('does not throw when Quick Rejoin succeeds without an onEnterLounge callback', async () => {
    mockDashboardAndTracks();
    httpClient.post.mockResolvedValueOnce({ loungeId: 'lg_live', status: 'live' });
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    const tree = h.render({});
    const onQuickRejoin = tableById(tree, 'dashboard-active-lounges').props.onQuickRejoin;
    await expect(onQuickRejoin(lounge())).resolves.toBeUndefined();
    h.unmount();
  });

  it('opens and closes the session analytics modal for a selected lounge', async () => {
    mockDashboardAndTracks();
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    let tree = h.render({});
    expect(byType(tree, SessionAnalyticsModal)).toBeNull();

    tableById(tree, 'dashboard-attended-lounges').props.onInspectAnalytics('lg_ended');
    tree = h.render({});
    const modal = byType(tree, SessionAnalyticsModal);
    expect(modal.props.loungeId).toBe('lg_ended');
    expect(modal.key).toBe('u_502:lg_ended');

    modal.props.onClose();
    tree = h.render({});
    expect(byType(tree, SessionAnalyticsModal)).toBeNull();
    h.unmount();
  });

  it('refetches on refresh', async () => {
    mockDashboardAndTracks({
      dashboard: [
        dashboardResponse(),
        dashboardResponse({ displayName: 'Alex Updated' }),
      ],
    });
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    let tree = h.render({});
    byTestId(tree, 'dashboard-refresh').props.onClick();
    await flush();
    tree = h.render({});
    expect(collectText(tree)).toContain("Alex Updated's Dashboard");
    h.unmount();
  });

  it('protects against stale responses and data leakage when the authenticated user switches', async () => {
    let resolveFirst;
    const first = new Promise((resolve) => {
      resolveFirst = resolve;
    });
    const hostDashboard = dashboardResponse({
      userId: 'u_501',
      displayName: 'DJ Nova',
      role: 'host',
      attendedLounges: [],
      hostedLounges: [lounge({ loungeId: 'lg_hosted', roleInLounge: 'host' })],
      activeLounges: [lounge({ loungeId: 'lg_hosted', roleInLounge: 'host' })],
    });
    mockDashboardAndTracks({
      dashboard: [() => first, hostDashboard],
    });

    const h = createComponentHarness(DashboardPage);
    h.render({});

    mockAuthUser = { id: 'u_501', displayName: 'DJ Nova', role: 'host', email: 'host@spotify-intern.local' };
    h.render({});
    await flush();
    let tree = h.render({});
    expect(collectText(tree)).toContain("DJ Nova's Dashboard");
    expect(tableById(tree, 'dashboard-hosted-lounges').props.lounges[0].loungeId).toBe('lg_hosted');

    // Stale response from the previous account resolves late and MUST be discarded
    resolveFirst(dashboardResponse({ displayName: 'STALE ALEX' }));
    await flush();
    tree = h.render({});
    expect(collectText(tree)).toContain("DJ Nova's Dashboard");
    expect(collectText(tree)).not.toContain('STALE ALEX');
    expect(byType(tree, RecommendationRail).props.userId).toBe('u_501');
    h.unmount();
  });

  it('hides previous user dashboard and analytics modal on the VERY FIRST RENDER after account switch (M2)', async () => {
    let resolveSecond;
    const second = new Promise((resolve) => {
      resolveSecond = resolve;
    });
    mockDashboardAndTracks({
      dashboard: [dashboardResponse(), () => second],
    });

    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    let tree = h.render({});
    tableById(tree, 'dashboard-attended-lounges').props.onInspectAnalytics('lg_ended');
    tree = h.render({});
    expect(byType(tree, SessionAnalyticsModal)).not.toBeNull();

    // Switch authenticated user and inspect the VERY FIRST render tree (before any post-effect render!)
    mockAuthUser = { id: 'u_501', displayName: 'DJ Nova', role: 'host', email: 'host@spotify-intern.local' };
    const firstRenderAfterSwitch = h.render({});

    expect(byType(firstRenderAfterSwitch, SessionAnalyticsModal)).toBeNull();
    expect(byType(firstRenderAfterSwitch, TasteProfileCard)).toBeNull();
    expect(byType(firstRenderAfterSwitch, RecommendationRail)).toBeNull();
    expect(collectText(firstRenderAfterSwitch)).not.toContain('Alex');
    expect(byTestId(firstRenderAfterSwitch, 'dashboard-loading')).not.toBeNull();

    resolveSecond(
      dashboardResponse({
        userId: 'u_501',
        displayName: 'DJ Nova',
        attendedLounges: [],
        activeLounges: [],
        hostedLounges: [],
      })
    );
    await flush();
    tree = h.render({});
    expect(collectText(tree)).toContain("DJ Nova's Dashboard");
    h.unmount();
  });

  it('shows no data and makes no request when there is no authenticated user', async () => {
    mockAuthUser = null;
    const h = createComponentHarness(DashboardPage);
    h.render({});
    await flush();
    const tree = h.render({});
    expect(httpClient.get).not.toHaveBeenCalled();
    expect(byType(tree, TasteProfileCard)).toBeNull();
    h.unmount();
  });
});
