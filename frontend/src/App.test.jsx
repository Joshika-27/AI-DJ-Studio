import React from 'react';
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

let mockAuthState = {
  user: {
    id: 'u_501',
    displayName: 'DJ Nova',
    role: 'host',
    email: 'host@spotify-intern.local',
  },
  isAuthenticated: true,
  isLoading: false,
  logout: vi.fn(),
  switchDemoAccount: vi.fn(),
};

vi.mock('./context/AuthContext', () => ({
  AuthProvider: ({ children }) => children,
  SEEDED_ROLE_ACCOUNTS: [
    { email: 'host@spotify-intern.local', role: 'host' },
    { email: 'listener@spotify-intern.local', role: 'listener' },
  ],
  useAuth: () => mockAuthState,
}));

vi.mock('./pages/CatalogPage', () => ({
  default: function MockCatalogPage() {
    return <div data-testid="mock-catalog" />;
  },
}));

vi.mock('./pages/DashboardPage', () => ({
  default: function MockDashboardPage({ onEnterLounge }) {
    return <div data-testid="mock-dashboard" data-has-cb={Boolean(onEnterLounge)} />;
  },
}));

vi.mock('./pages/LoungeLobbyPage', () => ({
  default: function MockLoungeLobbyPage({ onEnterLounge }) {
    return <div data-testid="mock-lobby" data-has-cb={Boolean(onEnterLounge)} />;
  },
}));

vi.mock('./pages/LoungeWarRoomPage', () => ({
  default: function MockLoungeWarRoomPage({ loungeId }) {
    return <div data-testid="mock-warroom" data-lounge-id={loungeId} />;
  },
}));

vi.mock('./pages/AdminUploadPage', () => ({
  default: function MockAdminUploadPage() {
    return <div data-testid="mock-admin" />;
  },
}));

vi.mock('./pages/LoginPage', () => ({
  default: function MockLoginPage() {
    return <div data-testid="mock-login" />;
  },
}));

import { AuthenticatedShell } from './App';
import CatalogPage from './pages/CatalogPage';
import DashboardPage from './pages/DashboardPage';
import LoginPage from './pages/LoginPage';
import LoungeWarRoomPage from './pages/LoungeWarRoomPage';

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

function collectText(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(collectText).join('');
  if (typeof node === 'object' && node.props && node.props.children !== undefined) {
    return collectText(node.props.children);
  }
  return '';
}

const byType = (tree, type) => findElement(tree, (n) => n.type === type);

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

describe('AuthenticatedShell account-switch isolation (H1)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAuthState = {
      user: {
        id: 'u_501',
        displayName: 'DJ Nova',
        role: 'host',
        email: 'host@spotify-intern.local',
      },
      isAuthenticated: true,
      isLoading: false,
      logout: vi.fn(),
      switchDemoAccount: vi.fn(),
    };
  });

  afterEach(() => {
    activeHarness = null;
  });

  it('immediately unmounts LoungeWarRoomPage and resets activeLoungeId and activeTab when user changes', () => {
    const h = createComponentHarness(AuthenticatedShell);
    let tree = h.render({});

    // Switch to Dashboard tab and enter an active lounge
    const dashBtn = findElement(
      tree,
      (n) => n.type === 'button' && collectText(n).trim() === 'Dashboard'
    );
    dashBtn.props.onClick();
    tree = h.render({});

    const dash = byType(tree, DashboardPage);
    expect(dash).not.toBeNull();
    expect(dash.key).toBe('u_501');

    // Enter War Room for lg_war_1
    dash.props.onEnterLounge('lg_war_1');
    tree = h.render({});

    const warRoom = byType(tree, LoungeWarRoomPage);
    expect(warRoom).not.toBeNull();
    expect(warRoom.props.loungeId).toBe('lg_war_1');
    expect(warRoom.key).toBe('u_501:lg_war_1');
    expect(collectText(tree)).toContain('Active Lounge (lg_war_1)');

    // Switch authenticated user to u_502: on the VERY FIRST RENDER, old War Room must unmount
    mockAuthState = {
      ...mockAuthState,
      user: {
        id: 'u_502',
        displayName: 'Alex',
        role: 'listener',
        email: 'listener@spotify-intern.local',
      },
    };

    const firstRenderAfterSwitch = h.render({});
    expect(byType(firstRenderAfterSwitch, LoungeWarRoomPage)).toBeNull();
    expect(byType(firstRenderAfterSwitch, CatalogPage)).not.toBeNull();
    expect(collectText(firstRenderAfterSwitch)).not.toContain('Active Lounge (lg_war_1)');

    // Post-effect render also remains cleanly isolated on catalog with no active lounge
    const postEffectRender = h.render({});
    expect(byType(postEffectRender, LoungeWarRoomPage)).toBeNull();
    expect(byType(postEffectRender, CatalogPage)).not.toBeNull();
    expect(collectText(postEffectRender)).not.toContain('Active Lounge (lg_war_1)');

    h.unmount();
  });

  it('clears activeLoungeId and activeTab on sign-out so re-login does not restore old lounge', () => {
    const h = createComponentHarness(AuthenticatedShell);
    let tree = h.render({});

    const dashBtn = findElement(
      tree,
      (n) => n.type === 'button' && collectText(n).trim() === 'Dashboard'
    );
    dashBtn.props.onClick();
    tree = h.render({});
    byType(tree, DashboardPage).props.onEnterLounge('lg_war_2');
    tree = h.render({});
    expect(byType(tree, LoungeWarRoomPage)).not.toBeNull();

    // Sign out
    mockAuthState = { ...mockAuthState, user: null, isAuthenticated: false };
    tree = h.render({});
    expect(byType(tree, LoginPage)).not.toBeNull();
    expect(byType(tree, LoungeWarRoomPage)).toBeNull();

    // Sign back in as the same user -> must start on catalog, not stale warroom
    mockAuthState = {
      ...mockAuthState,
      user: {
        id: 'u_501',
        displayName: 'DJ Nova',
        role: 'host',
        email: 'host@spotify-intern.local',
      },
      isAuthenticated: true,
    };
    tree = h.render({});
    expect(byType(tree, LoungeWarRoomPage)).toBeNull();
    expect(byType(tree, CatalogPage)).not.toBeNull();
    h.unmount();
  });
});
