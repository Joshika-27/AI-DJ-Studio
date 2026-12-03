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
    useMemo: (fn, deps) => (activeHarness ? activeHarness.useMemo(fn, deps) : actual.useMemo(fn, deps)),
    useEffect: (fn, deps) => (activeHarness ? activeHarness.useEffect(fn, deps) : actual.useEffect(fn, deps)),
  };
});

vi.mock('../../api/httpClient', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
}));

import httpClient from '../../api/httpClient';
import SoundclashArenaPanel, {
  canUserControlSoundclash,
  computeSoundclashTally,
  formatCountdown,
  getEligibleCatalogTracks,
  getResolvedWinnerBannerCopy,
  pruneSelectedCandidates,
  shouldRevertOptimisticVote,
  validateCandidateSelection,
} from './SoundclashArenaPanel';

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
  let memoSlots = [];
  let memoIndex = 0;
  let effectSlots = [];
  let effectIndex = 0;
  let cleanups = [];
  let latestTree = null;
  let latestProps = null;
  let isMounted = true;
  let isRendering = false;
  let isFlushing = false;
  let pendingRender = false;

  const dispatcher = {
    useState(initialValue) {
      const idx = stateIndex++;
      if (idx >= stateSlots.length) {
        stateSlots[idx] = typeof initialValue === 'function' ? initialValue() : initialValue;
      }
      const setState = (action) => {
        const prev = stateSlots[idx];
        const next = typeof action === 'function' ? action(prev) : action;
        if (Object.is(next, prev)) return;
        stateSlots[idx] = next;
        if (isMounted && !isRendering && !isFlushing) {
          render(latestProps);
        } else {
          pendingRender = true;
        }
      };
      return [stateSlots[idx], setState];
    },
    useRef(initialValue) {
      const idx = refIndex++;
      if (idx >= refSlots.length) {
        refSlots[idx] = { current: initialValue };
      }
      return refSlots[idx];
    },
    useMemo(factory, deps) {
      const idx = memoIndex++;
      const prev = memoSlots[idx];
      const changed = !prev || !deps || deps.some((d, i) => !Object.is(d, prev.deps[i]));
      if (changed) {
        const value = factory();
        memoSlots[idx] = { value, deps };
        return value;
      }
      return prev.value;
    },
    useEffect(effect, deps) {
      const idx = effectIndex++;
      const prev = effectSlots[idx];
      const changed = !prev || !deps || deps.some((d, i) => !Object.is(d, prev.deps[i]));
      if (changed) {
        effectSlots[idx] = { effect, deps, pending: true };
      }
    },
  };

  function flushEffects() {
    isFlushing = true;
    try {
      for (let i = 0; i < effectSlots.length; i++) {
        const item = effectSlots[i];
        if (item && item.pending) {
          if (cleanups[i]) {
            try {
              cleanups[i]();
            } catch {}
            cleanups[i] = null;
          }
          item.pending = false;
          const cleanup = item.effect();
          if (typeof cleanup === 'function') {
            cleanups[i] = cleanup;
          }
        }
      }
    } finally {
      isFlushing = false;
    }
    if (pendingRender && isMounted) {
      pendingRender = false;
      render(latestProps);
    }
  }

  function render(props) {
    latestProps = props;
    stateIndex = 0;
    refIndex = 0;
    memoIndex = 0;
    effectIndex = 0;
    activeHarness = dispatcher;
    isRendering = true;
    try {
      latestTree = Component(props);
    } finally {
      isRendering = false;
      activeHarness = null;
    }
    flushEffects();
    return latestTree;
  }

  function unmount() {
    isMounted = false;
    for (let i = 0; i < cleanups.length; i++) {
      if (cleanups[i]) {
        try {
          cleanups[i]();
        } catch {}
        cleanups[i] = null;
      }
    }
  }

  return {
    render,
    unmount,
    get tree() {
      return latestTree;
    },
  };
}

const SAMPLE_LOUNGE = {
  loungeId: 'lg_sc_101',
  status: 'live',
  hostUserId: 'u_host',
  currentTrackId: 't_now',
  settings: {
    soundclashEnabled: true,
    bpmTolerancePct: 8,
    aiVerbosity: 'normal',
  },
  moderationState: {
    hostUserId: 'u_host',
    isLocked: false,
    mutedUserIds: [],
    removedUserIds: [],
    participantRoles: {
      u_host: 'host',
      u_codj: 'co_dj',
      u_listener: 'listener',
      u_global_codj_as_listener: 'listener',
    },
  },
  participants: [
    { userId: 'u_host', displayName: 'DJ Nova', role: 'host', isMuted: false },
    { userId: 'u_codj', displayName: 'Pulse', role: 'co_dj', isMuted: false },
    { userId: 'u_listener', displayName: 'Alex', role: 'listener', isMuted: false },
    { userId: 'u_global_codj_as_listener', displayName: 'Sam', role: 'listener', isMuted: false },
  ],
};

const SAMPLE_CATALOG = [
  { trackId: 't_now', title: 'Now Playing Track', artist: 'DJ Active', bpm: 128, camelotKey: '8B', energy: 0.9 },
  { trackId: 't_2003', title: 'Solar Flare', artist: 'Aether', bpm: 126, camelotKey: '8B', energy: 0.88 },
  { trackId: 't_2005', title: 'Midnight Pulse', artist: 'Vortex', bpm: 130, camelotKey: '9B', energy: 0.92 },
  { trackId: 't_2006', title: 'Velvet Echo', artist: 'Luma', bpm: 124, camelotKey: '7B', energy: 0.81 },
];

const SAMPLE_LOOKUP = Object.fromEntries(SAMPLE_CATALOG.map((t) => [t.trackId, t]));

describe('SoundclashArenaPanel Pure Helpers (Module 12 Phase 3)', () => {
  beforeEach(() => {
    activeHarness = null;
    vi.clearAllMocks();
  });

  afterEach(() => {
    activeHarness = null;
  });

  it('enforces strictly lounge-scoped RBAC (never grants control from global co_dj alone)', () => {
    expect(canUserControlSoundclash(SAMPLE_LOUNGE, { id: 'u_host', role: 'host' })).toBe(true);
    expect(canUserControlSoundclash(SAMPLE_LOUNGE, { id: 'u_codj', role: 'listener' })).toBe(true);
    expect(canUserControlSoundclash(SAMPLE_LOUNGE, { id: 'u_admin', role: 'admin' })).toBe(true);
    expect(canUserControlSoundclash(SAMPLE_LOUNGE, { id: 'u_listener', role: 'listener' })).toBe(false);
    expect(
      canUserControlSoundclash(SAMPLE_LOUNGE, { id: 'u_global_codj_as_listener', role: 'co_dj' })
    ).toBe(false);
  });

  it('validates 2-4 unique challenger candidates, prunes current Now Playing track, and excludes it from eligible list', () => {
    expect(validateCandidateSelection(['t_2003'], 't_now').valid).toBe(false);
    expect(validateCandidateSelection(['t_2003', 't_2003'], 't_now').valid).toBe(false);
    expect(validateCandidateSelection(['t_2003', 't_now'], 't_now').valid).toBe(false);
    expect(
      validateCandidateSelection(['t_1', 't_2', 't_3', 't_4', 't_5'], 't_now').valid
    ).toBe(false);

    const ok = validateCandidateSelection(['t_2003', 't_2005', 't_2006'], 't_now');
    expect(ok.valid).toBe(true);
    expect(ok.cleaned).toEqual(['t_2003', 't_2005', 't_2006']);

    expect(pruneSelectedCandidates(['t_2003', 't_2005', 't_2003'], 't_2003')).toEqual(['t_2005']);

    const eligible = getEligibleCatalogTracks(SAMPLE_CATALOG, 't_now');
    expect(eligible.map((t) => t.trackId)).toEqual(['t_2003', 't_2005', 't_2006']);
  });

  it('formats countdown timers and clamps expired timestamps at 00:00', () => {
    expect(formatCountdown(24100)).toBe('00:25');
    expect(formatCountdown(65000)).toBe('01:05');
    expect(formatCountdown(0)).toBe('00:00');
    expect(formatCountdown(-3500)).toBe('00:00');
  });

  it('computes live tally vote percentages, leader state, tie detection, vote-error detection, and spliced banner copy', () => {
    const clearLeader = computeSoundclashTally(['t_2003', 't_2005'], { t_2003: 1, t_2005: 3 });
    expect(clearLeader.totalVotes).toBe(4);
    expect(clearLeader.isTied).toBe(false);
    expect(clearLeader.topTrackIds).toEqual(['t_2005']);
    expect(clearLeader.rows[0]).toMatchObject({ trackId: 't_2003', votes: 1, percentage: 25, isLeader: false });
    expect(clearLeader.rows[1]).toMatchObject({ trackId: 't_2005', votes: 3, percentage: 75, isLeader: true });

    const tied = computeSoundclashTally(['t_2003', 't_2005'], { t_2003: 2, t_2005: 2 });
    expect(tied.isTied).toBe(true);
    expect(tied.topTrackIds).toEqual(['t_2003', 't_2005']);
    expect(tied.rows.every((r) => r.isLeader && r.percentage === 50)).toBe(true);

    expect(shouldRevertOptimisticVote({ code: 'BATTLE_CLOSED', message: 'Closed' })).toBe(true);
    expect(shouldRevertOptimisticVote(null)).toBe(false);

    expect(getResolvedWinnerBannerCopy({ spliced: true }).heading).toContain('Locked Into Next Up #1');
    expect(getResolvedWinnerBannerCopy({ spliced: false }).heading).toBe(
      '🏆 Soundclash Winner (Already Playing)'
    );
  });
});

describe('SoundclashArenaPanel Rendering (Module 12 Phase 3)', () => {
  beforeEach(() => {
    activeHarness = null;
  });

  it('renders 2-4 candidate battle opener for Host/Co-DJ and hides it from Listeners', () => {
    const hostHtml = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={SAMPLE_LOUNGE}
        currentUser={{ id: 'u_host', role: 'host' }}
        nowPlaying={SAMPLE_CATALOG[0]}
        catalogTracks={SAMPLE_CATALOG}
        trackLookup={SAMPLE_LOOKUP}
        connectionStatus="connected"
      />
    );
    expect(hostHtml).toContain('Soundclash Arena');
    expect(hostHtml).toContain('data-testid="soundclash-opener-form"');
    expect(hostHtml).toContain('Select 2–4 Challenger Tracks');
    expect(hostHtml).toContain('Solar Flare');
    expect(hostHtml).toContain('Midnight Pulse');
    expect(hostHtml).not.toContain('btn-pick-candidate-t_now');
    expect(hostHtml).toContain('⚔ Launch Battle');

    const listenerHtml = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={SAMPLE_LOUNGE}
        currentUser={{ id: 'u_listener', role: 'listener' }}
        nowPlaying={SAMPLE_CATALOG[0]}
        catalogTracks={SAMPLE_CATALOG}
        trackLookup={SAMPLE_LOOKUP}
        connectionStatus="connected"
      />
    );
    expect(listenerHtml).not.toContain('data-testid="soundclash-opener-form"');
    expect(listenerHtml).toContain('data-testid="soundclash-listener-standby"');
    expect(listenerHtml).toContain('Waiting for the Host or Co-DJ');
  });

  it('renders live battle countdown, vote tally bars, listener vote buttons, and Host tie-break resolver', () => {
    const now = 1733200000000;
    const activeBattle = {
      active: true,
      battleId: 'bt_live_99',
      candidates: ['t_2003', 't_2005'],
      votes: { t_2003: 2, t_2005: 2 },
      closesAt: now + 24000,
    };

    const hostHtml = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={SAMPLE_LOUNGE}
        currentUser={{ id: 'u_codj', role: 'listener' }}
        soundclash={activeBattle}
        nowPlaying={SAMPLE_CATALOG[0]}
        catalogTracks={SAMPLE_CATALOG}
        trackLookup={SAMPLE_LOOKUP}
        connectionStatus="connected"
        nowMs={now}
      />
    );
    expect(hostHtml).toContain('● BATTLE LIVE');
    expect(hostHtml).toContain('00:24');
    expect(hostHtml).toContain('bt_live_99');
    expect(hostHtml).toContain('4 votes cast');
    expect(hostHtml).toContain('Solar Flare');
    expect(hostHtml).toContain('Midnight Pulse');
    expect(hostHtml).toContain('2 (50%)');
    expect(hostHtml).toContain('TIED #1');
    expect(hostHtml).toContain('data-testid="soundclash-tiebreak-select"');
    expect(hostHtml).toContain('Resolve Battle Now');

    const listenerHtml = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={SAMPLE_LOUNGE}
        currentUser={{ id: 'u_listener', role: 'listener' }}
        soundclash={activeBattle}
        nowPlaying={SAMPLE_CATALOG[0]}
        catalogTracks={SAMPLE_CATALOG}
        trackLookup={SAMPLE_LOOKUP}
        connectionStatus="connected"
        nowMs={now}
      />
    );
    expect(listenerHtml).toContain('data-testid="btn-soundclash-vote-t_2003"');
    expect(listenerHtml).toContain('data-testid="btn-soundclash-vote-t_2005"');
    expect(listenerHtml).not.toContain('data-testid="soundclash-controller-resolve-bar"');
  });

  it('disables voting while Host is disconnected (mutationsFrozen) while keeping countdown visible', () => {
    const now = 1733200000000;
    const html = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={SAMPLE_LOUNGE}
        currentUser={{ id: 'u_listener', role: 'listener' }}
        soundclash={{
          active: true,
          battleId: 'bt_frozen_1',
          candidates: ['t_2003', 't_2005'],
          votes: { t_2003: 1, t_2005: 0 },
          closesAt: now + 8000,
        }}
        trackLookup={SAMPLE_LOOKUP}
        connectionStatus="connected"
        isMutationsFrozen={true}
        nowMs={now}
      />
    );
    expect(html).toContain('00:08');
    expect(html).toContain('data-testid="soundclash-frozen-notice"');
    expect(html).toContain('Active countdown will still auto-resolve on expiry.');
    expect(html).toContain('disabled=""');
  });

  it('renders resolved winner banner respecting spliced=true vs spliced=false and disabled states cleanly', () => {
    const splicedHtml = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={SAMPLE_LOUNGE}
        currentUser={{ id: 'u_listener', role: 'listener' }}
        lastResolvedBattle={{
          battleId: 'bt_done_7',
          winningTrackId: 't_2005',
          votes: { t_2003: 1, t_2005: 4 },
          spliced: true,
          resolvedAt: 1733200050000,
        }}
        trackLookup={SAMPLE_LOOKUP}
        connectionStatus="connected"
      />
    );
    expect(splicedHtml).toContain('● WINNER LOCKED');
    expect(splicedHtml).toContain('data-testid="soundclash-winner-banner"');
    expect(splicedHtml).toContain('🏆 Soundclash Winner Locked Into Next Up #1');
    expect(splicedHtml).toContain('Midnight Pulse');
    expect(splicedHtml).toContain('4 winning vote(s)');

    const alreadyPlayingHtml = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={SAMPLE_LOUNGE}
        currentUser={{ id: 'u_listener', role: 'listener' }}
        lastResolvedBattle={{
          battleId: 'bt_done_8',
          winningTrackId: 't_now',
          votes: { t_now: 3, t_2005: 1 },
          spliced: false,
          resolvedAt: 1733200060000,
        }}
        trackLookup={SAMPLE_LOOKUP}
        connectionStatus="connected"
      />
    );
    expect(alreadyPlayingHtml).toContain('🏆 Soundclash Winner (Already Playing)');
    expect(alreadyPlayingHtml).not.toContain('Locked Into Next Up #1');

    const disabledHtml = renderToStaticMarkup(
      <SoundclashArenaPanel
        loungeId="lg_sc_101"
        lounge={{ ...SAMPLE_LOUNGE, settings: { ...SAMPLE_LOUNGE.settings, soundclashEnabled: false } }}
        currentUser={{ id: 'u_host', role: 'host' }}
        connectionStatus="connected"
      />
    );
    expect(disabledHtml).toContain('● DISABLED');
    expect(disabledHtml).toContain('data-testid="soundclash-disabled-msg"');
  });
});

describe('SoundclashArenaPanel Stateful Regression Lifecycle (Audit Fixes #2-#4)', () => {
  beforeEach(() => {
    activeHarness = null;
    vi.clearAllMocks();
  });

  afterEach(() => {
    activeHarness = null;
  });

  it('prunes newly-playing track from selectedCandidates and resets all local state when switching lounges', () => {
    const harness = createComponentHarness(SoundclashArenaPanel);
    const baseProps = {
      loungeId: 'lg_sc_101',
      lounge: SAMPLE_LOUNGE,
      currentUser: { id: 'u_host', role: 'host' },
      nowPlaying: SAMPLE_CATALOG[0], // t_now
      catalogTracks: SAMPLE_CATALOG,
      trackLookup: SAMPLE_LOOKUP,
      connectionStatus: 'connected',
    };

    harness.render(baseProps);

    // Pick 2 candidates: t_2003 and t_2005 -> Selected: 2 / 4, Launch enabled
    findElementByTestId(harness.tree, 'btn-pick-candidate-t_2003').props.onClick();
    findElementByTestId(harness.tree, 'btn-pick-candidate-t_2005').props.onClick();
    expect(collectText(findElementByTestId(harness.tree, 'soundclash-selected-count'))).toContain('Selected: 2 / 4');
    expect(findElementByTestId(harness.tree, 'btn-soundclash-open').props.disabled).toBe(false);

    // Now Playing transitions to t_2003 -> t_2003 MUST be automatically pruned from selectedCandidates!
    harness.render({
      ...baseProps,
      nowPlaying: SAMPLE_CATALOG[1], // t_2003 is now playing!
      lounge: { ...SAMPLE_LOUNGE, currentTrackId: 't_2003' },
    });
    expect(collectText(findElementByTestId(harness.tree, 'soundclash-selected-count'))).toContain('Selected: 1 / 4');
    expect(findElementByTestId(harness.tree, 'btn-soundclash-open').props.disabled).toBe(true);

    // Pick t_2006 so count returns to 2 / 4 -> Launch becomes valid again (not trapped!)
    findElementByTestId(harness.tree, 'btn-pick-candidate-t_2006').props.onClick();
    expect(collectText(findElementByTestId(harness.tree, 'soundclash-selected-count'))).toContain('Selected: 2 / 4');
    expect(findElementByTestId(harness.tree, 'btn-soundclash-open').props.disabled).toBe(false);

    // Switch loungeId -> selectedCandidates and all local panel state MUST reset to 0 / 4!
    harness.render({
      ...baseProps,
      loungeId: 'lg_sc_202',
      lounge: { ...SAMPLE_LOUNGE, loungeId: 'lg_sc_202' },
    });
    expect(collectText(findElementByTestId(harness.tree, 'soundclash-selected-count'))).toContain('Selected: 0 / 4');
    expect(findElementByTestId(harness.tree, 'btn-soundclash-open').props.disabled).toBe(true);

    harness.unmount();
  });

  it('reverts optimistic WS vote highlight and surfaces backend error when wsError rejects the vote', () => {
    const harness = createComponentHarness(SoundclashArenaPanel);
    const onVoteSoundclash = vi.fn(() => true);
    const now = 1733200000000;
    const activeBattle = {
      active: true,
      battleId: 'bt_vote_err',
      candidates: ['t_2003', 't_2005'],
      votes: { t_2003: 1, t_2005: 0 },
      closesAt: now + 20000,
    };

    const baseProps = {
      loungeId: 'lg_sc_101',
      lounge: SAMPLE_LOUNGE,
      currentUser: { id: 'u_listener', role: 'listener' },
      soundclash: activeBattle,
      nowPlaying: SAMPLE_CATALOG[0],
      catalogTracks: SAMPLE_CATALOG,
      trackLookup: SAMPLE_LOOKUP,
      connectionStatus: 'connected',
      wsError: null,
      onVoteSoundclash,
      nowMs: now,
    };

    harness.render(baseProps);

    // Cast optimistic WS vote for t_2005
    findElementByTestId(harness.tree, 'btn-soundclash-vote-t_2005').props.onClick();
    expect(onVoteSoundclash).toHaveBeenCalledWith('bt_vote_err', 't_2005');
    expect(collectText(findElementByTestId(harness.tree, 'btn-soundclash-vote-t_2005'))).toContain('✓ Voted');

    // Unrelated parent re-render with cloned votes object (same values) must NOT drop rollback tracking!
    harness.render({
      ...baseProps,
      soundclash: { ...activeBattle, votes: { t_2003: 1, t_2005: 0 } },
    });

    // Server rejects vote via lounge.error -> optimistic highlight reverts and error displays
    harness.render({
      ...baseProps,
      wsError: { code: 'BATTLE_CLOSED', message: 'Soundclash battle is already closed.' },
    });
    expect(collectText(findElementByTestId(harness.tree, 'btn-soundclash-vote-t_2005'))).toContain('⚡ Vote');
    expect(collectText(harness.tree)).toContain('Soundclash battle is already closed.');

    harness.unmount();
  });

  it('reverts local vote and displays error on REST vote failure and respects spliced=false on REST resolve', async () => {
    const harness = createComponentHarness(SoundclashArenaPanel);
    const now = 1733200000000;
    const activeBattle = {
      active: true,
      battleId: 'bt_rest_err',
      candidates: ['t_2003', 't_2005'],
      votes: { t_2003: 0, t_2005: 0 },
      closesAt: now + 20000,
    };

    httpClient.post.mockRejectedValueOnce(new Error('You were removed from this lounge.'));

    const props = {
      loungeId: 'lg_sc_101',
      lounge: SAMPLE_LOUNGE,
      currentUser: { id: 'u_host', role: 'host' },
      soundclash: activeBattle,
      nowPlaying: SAMPLE_CATALOG[0],
      catalogTracks: SAMPLE_CATALOG,
      trackLookup: SAMPLE_LOOKUP,
      connectionStatus: 'connected',
      onVoteSoundclash: null, // exercise REST vote path
      nowMs: now,
    };

    harness.render(props);
    await findElementByTestId(harness.tree, 'btn-soundclash-vote-t_2005').props.onClick();

    expect(collectText(findElementByTestId(harness.tree, 'btn-soundclash-vote-t_2005'))).toContain('⚡ Vote');
    expect(collectText(harness.tree)).toContain('You were removed from this lounge.');

    // Resolve returns spliced=false -> feedback reflects already-playing winner accurately
    httpClient.post.mockResolvedValueOnce({
      battleId: 'bt_rest_err',
      winningTrackId: 't_2003',
      votes: { t_2003: 1, t_2005: 0 },
      spliced: false,
    });
    await findElementByTestId(harness.tree, 'btn-soundclash-resolve').props.onClick();
    expect(collectText(harness.tree)).toContain('already playing in Now Playing');

    harness.unmount();
  });
});
