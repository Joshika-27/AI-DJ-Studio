import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// ----------------------------------------------------------------------------
// Pure-Node Hook Test Harness (used ONLY when testing useRagQaController directly)
// ----------------------------------------------------------------------------
let activeDispatcher = null;

vi.mock('react', async () => {
  const actual = await vi.importActual('react');
  const wrapped = {
    ...actual,
    useState: (init) => (activeDispatcher ? activeDispatcher.useState(init) : actual.useState(init)),
    useRef: (init) => (activeDispatcher ? activeDispatcher.useRef(init) : actual.useRef(init)),
    useCallback: (fn, deps) =>
      activeDispatcher ? activeDispatcher.useCallback(fn, deps) : actual.useCallback(fn, deps),
    useEffect: (effect, deps) =>
      activeDispatcher ? activeDispatcher.useEffect(effect, deps) : actual.useEffect(effect, deps),
  };
  return {
    ...wrapped,
    default: wrapped,
  };
});

import RagQaDrawer, {
  buildQaRequestPayload,
  formatQaTimestamp,
  MAX_QA_QUESTION_LENGTH,
  useRagQaController,
  validateQaQuestion,
} from './RagQaDrawer';

function createHookHarness(hookFn) {
  let stateSlots = [];
  let stateIndex = 0;
  let refSlots = [];
  let refIndex = 0;
  let callbackSlots = [];
  let callbackIndex = 0;
  let effectSlots = [];
  let effectIndex = 0;
  let cleanups = [];
  let latestProps = undefined;
  let latestResult = null;
  let isMounted = true;
  let isRendering = false;
  let isFlushingEffects = false;
  let pendingUpdate = false;

  const dispatcher = {
    useState(initialValue) {
      const idx = stateIndex++;
      if (idx >= stateSlots.length) {
        stateSlots[idx] = typeof initialValue === 'function' ? initialValue() : initialValue;
      }
      const setState = (action) => {
        const prev = stateSlots[idx];
        const nextValue = typeof action === 'function' ? action(prev) : action;
        if (Object.is(nextValue, prev)) {
          return;
        }
        stateSlots[idx] = nextValue;
        if (isMounted && !isRendering && !isFlushingEffects) {
          render(latestProps);
        } else {
          pendingUpdate = true;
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
    useCallback(fn, deps) {
      const idx = callbackIndex++;
      const prev = callbackSlots[idx];
      const changed = !prev || !deps || deps.some((d, i) => !Object.is(d, prev.deps[i]));
      if (changed) {
        callbackSlots[idx] = { fn, deps };
        return fn;
      }
      return prev.fn;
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
    isFlushingEffects = true;
    try {
      for (let i = 0; i < effectSlots.length; i++) {
        const item = effectSlots[i];
        if (item && item.pending) {
          if (cleanups[i]) {
            cleanups[i]();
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
      isFlushingEffects = false;
    }
    if (pendingUpdate && isMounted) {
      pendingUpdate = false;
      render(latestProps);
    }
  }

  function render(props) {
    latestProps = props;
    stateIndex = 0;
    refIndex = 0;
    callbackIndex = 0;
    effectIndex = 0;
    activeDispatcher = dispatcher;
    isRendering = true;
    try {
      latestResult = hookFn(props);
    } finally {
      isRendering = false;
      activeDispatcher = null;
    }
    flushEffects();
    return latestResult;
  }

  function unmount() {
    isMounted = false;
    for (let i = 0; i < cleanups.length; i++) {
      if (cleanups[i]) {
        cleanups[i]();
        cleanups[i] = null;
      }
    }
  }

  return {
    render,
    unmount,
    get result() {
      return latestResult;
    },
  };
}

describe('RagQaDrawer Helpers (Module 10 Frontend Slice B)', () => {
  it('validates question non-empty, trims whitespace, and enforces 500-char limit', () => {
    expect(validateQaQuestion('')).toMatchObject({ valid: false });
    expect(validateQaQuestion('    ')).toMatchObject({ valid: false });
    expect(validateQaQuestion('a'.repeat(MAX_QA_QUESTION_LENGTH + 1))).toMatchObject({
      valid: false,
    });
    expect(validateQaQuestion('  Where   is this sample from?  ')).toEqual({
      valid: true,
      cleaned: 'Where is this sample from?',
      error: null,
    });
  });

  it('builds exact POST /ai/qa payload without blank trackId or extra keys', () => {
    expect(buildQaRequestPayload('Where is this sample from?', null)).toEqual({
      question: 'Where is this sample from?',
    });
    expect(buildQaRequestPayload('Where is this sample from?', '   ')).toEqual({
      question: 'Where is this sample from?',
    });
    expect(buildQaRequestPayload('Where is this sample from?', ' t_2003 ')).toEqual({
      question: 'Where is this sample from?',
      trackId: 't_2003',
    });
  });

  it('formats valid timestamps cleanly and rejects invalid ones safely', () => {
    expect(formatQaTimestamp('2026-12-01T11:05:09Z')).toBe('11:05:09 UTC');
    expect(formatQaTimestamp(Date.UTC(2026, 11, 1, 8, 2, 3))).toBe('08:02:03 UTC');
    expect(formatQaTimestamp('')).toBeNull();
    expect(formatQaTimestamp('invalid')).toBeNull();
  });
});

describe('useRagQaController Behavior (Module 10 Frontend Slice B)', () => {
  let mockApiClient;

  beforeEach(() => {
    activeDispatcher = null;
    mockApiClient = { post: vi.fn() };
  });

  afterEach(() => {
    activeDispatcher = null;
  });

  it('submits grounded Q&A with exact loungeId and trackId, deduplicates citations, and clears input', async () => {
    mockApiClient.post.mockResolvedValueOnce({
      answer: "For 'Night Drive' by Nova Circuit: Vocal chop sampled from a 1981 soul record.",
      trackId: 't_2001',
      sourceEvents: ['evt_5541', 'evt_5541'],
      grounded: true,
      generatedAt: '2026-12-01T12:00:00Z',
    });

    const harness = createHookHarness((props) => useRagQaController(props));
    harness.render({
      loungeId: 'lg_100',
      currentTrackId: 't_2001',
      availableTracks: [{ trackId: 't_2001', title: 'Night Drive' }],
      apiClient: mockApiClient,
    });

    harness.result.handleQuestionChange('Where is this sample from?');
    const ok = await harness.result.submitQuestion();

    expect(ok).toBe(true);
    expect(mockApiClient.post).toHaveBeenCalledTimes(1);
    expect(mockApiClient.post).toHaveBeenCalledWith('/api/v1/lounges/lg_100/ai/qa', {
      question: 'Where is this sample from?',
      trackId: 't_2001',
    });
    expect(harness.result.question).toBe('');
    expect(harness.result.entries).toHaveLength(1);
    expect(harness.result.entries[0]).toMatchObject({
      question: 'Where is this sample from?',
      trackId: 't_2001',
      sourceEvents: ['evt_5541'],
      grounded: true,
    });
    harness.unmount();
  });

  it('records ungrounded refusal responses cleanly with grounded=false and empty sourceEvents', async () => {
    mockApiClient.post.mockResolvedValueOnce({
      answer: "I don't have ingested metadata for 'Night Drive' by Nova Circuit that answers that question, so I won't guess.",
      trackId: 't_2001',
      sourceEvents: [],
      grounded: false,
      generatedAt: '2026-12-01T12:01:00Z',
    });

    const harness = createHookHarness((props) => useRagQaController(props));
    harness.render({
      loungeId: 'lg_100',
      currentTrackId: 't_2001',
      apiClient: mockApiClient,
    });

    const ok = await harness.result.submitQuestion('Did this record win a Grammy?');
    expect(ok).toBe(true);
    expect(harness.result.entries[0].grounded).toBe(false);
    expect(harness.result.entries[0].sourceEvents).toEqual([]);
    harness.unmount();
  });

  it('prevents accidental duplicate submissions while a request is in flight', async () => {
    let resolvePending;
    mockApiClient.post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePending = resolve;
        })
    );

    const harness = createHookHarness((props) => useRagQaController(props));
    harness.render({
      loungeId: 'lg_100',
      currentTrackId: 't_2001',
      apiClient: mockApiClient,
    });

    const firstPromise = harness.result.submitQuestion('Where is this sample from?');
    expect(harness.result.submitting).toBe(true);

    // Immediate duplicate click before first resolves
    const secondOk = await harness.result.submitQuestion('Where is this sample from?');
    expect(secondOk).toBe(false);
    expect(mockApiClient.post).toHaveBeenCalledTimes(1);

    resolvePending({
      answer: 'Sampled from a 1981 soul record.',
      trackId: 't_2001',
      sourceEvents: ['evt_5541'],
      grounded: true,
      generatedAt: '2026-12-01T12:02:00Z',
    });
    const firstOk = await firstPromise;
    expect(firstOk).toBe(true);
    expect(harness.result.submitting).toBe(false);
    harness.unmount();
  });

  it('rejects empty/oversized validation and supports error + retry recovery', async () => {
    const harness = createHookHarness((props) => useRagQaController(props));
    harness.render({
      loungeId: 'lg_100',
      currentTrackId: 't_2001',
      apiClient: mockApiClient,
    });

    // Empty question blocked client-side
    const emptyOk = await harness.result.submitQuestion('   ');
    expect(emptyOk).toBe(false);
    expect(harness.result.validationError).toContain('cannot be empty');
    expect(mockApiClient.post).not.toHaveBeenCalled();

    // First API call fails -> error + retry state recorded
    mockApiClient.post.mockRejectedValueOnce(new Error('Network timeout'));
    harness.result.handleQuestionChange('Any trivia about Berlin?');
    const failedOk = await harness.result.submitQuestion();
    expect(failedOk).toBe(false);
    expect(harness.result.apiError).toBe('Network timeout');
    expect(harness.result.lastFailedRequest).toEqual({
      loungeId: 'lg_100',
      question: 'Any trivia about Berlin?',
      trackId: 't_2001',
    });

    // Retry succeeds with same question & trackId
    mockApiClient.post.mockResolvedValueOnce({
      answer: 'Produced during an all-night session in Berlin.',
      trackId: 't_2001',
      sourceEvents: ['evt_5543'],
      grounded: true,
      generatedAt: '2026-12-01T12:03:00Z',
    });
    const retryOk = await harness.result.retryLastQuestion();
    expect(retryOk).toBe(true);
    expect(harness.result.apiError).toBeNull();
    expect(harness.result.lastFailedRequest).toBeNull();
    expect(harness.result.entries).toHaveLength(1);
    expect(mockApiClient.post).toHaveBeenCalledTimes(2);
    harness.unmount();
  });

  it('tracks currentTrackId updates, preserves manual track selection, and resets cleanly on loungeId change', async () => {
    let resolveStale;
    mockApiClient.post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveStale = resolve;
        })
    );

    const tracks = [
      { trackId: 't_2001', title: 'Night Drive' },
      { trackId: 't_2003', title: 'Solar Flare' },
    ];
    const harness = createHookHarness((props) => useRagQaController(props));
    harness.render({
      loungeId: 'lg_alpha',
      currentTrackId: 't_2001',
      availableTracks: tracks,
      apiClient: mockApiClient,
    });
    expect(harness.result.selectedTrackId).toBe('t_2001');

    // Follows currentTrackId change automatically when no manual override
    harness.render({
      loungeId: 'lg_alpha',
      currentTrackId: 't_2003',
      availableTracks: tracks,
      apiClient: mockApiClient,
    });
    expect(harness.result.selectedTrackId).toBe('t_2003');

    // Manual track selection preserved across re-render while track remains available
    harness.result.handleTrackChange('t_2001');
    expect(harness.result.selectedTrackId).toBe('t_2001');

    // Start in-flight request for lg_alpha, then switch to lg_beta
    const stalePromise = harness.result.submitQuestion('Where is this sample from?');
    harness.render({
      loungeId: 'lg_beta',
      currentTrackId: 't_2004',
      availableTracks: [{ trackId: 't_2004', title: 'Velvet Pulse' }],
      apiClient: mockApiClient,
    });

    expect(harness.result.entries).toEqual([]);
    expect(harness.result.selectedTrackId).toBe('t_2004');
    expect(harness.result.submitting).toBe(false);

    // Late resolution from lg_alpha MUST NOT leak into lg_beta
    resolveStale({
      answer: 'Stale answer from lg_alpha',
      trackId: 't_2001',
      sourceEvents: ['evt_5541'],
      grounded: true,
      generatedAt: '2026-12-01T12:04:00Z',
    });
    const staleOk = await stalePromise;
    expect(staleOk).toBe(false);
    expect(harness.result.entries).toEqual([]);
    harness.unmount();
  });

  it('blocks submissions when lounge status is ended', async () => {
    const harness = createHookHarness((props) => useRagQaController(props));
    harness.render({
      loungeId: 'lg_ended',
      currentTrackId: 't_2001',
      loungeStatus: 'ended',
      apiClient: mockApiClient,
    });

    expect(harness.result.isEnded).toBe(true);
    const ok = await harness.result.submitQuestion('Where is this sample from?');
    expect(ok).toBe(false);
    expect(mockApiClient.post).not.toHaveBeenCalled();
    harness.unmount();
  });
});

describe('RagQaDrawer Rendering & States (Module 10 Frontend Slice B)', () => {
  const sampleTracks = [
    { trackId: 't_2001', title: 'Night Drive', artist: 'Nova Circuit' },
    { trackId: 't_2003', title: 'Solar Flare', artist: 'Nova Circuit' },
  ];
  const sampleLookup = {
    t_2001: sampleTracks[0],
    t_2003: sampleTracks[1],
  };

  it('renders empty state, track selector, suggested prompts, and dark Spotify design tokens', () => {
    const html = renderToStaticMarkup(
      <RagQaDrawer
        loungeId="lg_100"
        currentTrackId="t_2001"
        availableTracks={sampleTracks}
        trackLookup={sampleLookup}
      />
    );

    expect(html).toContain('Ask the AI DJ (RAG Q&amp;A)');
    expect(html).toContain('Now Playing: Night Drive — Nova Circuit');
    expect(html).toContain('Next Up: Solar Flare — Nova Circuit');
    expect(html).toContain('Where is this sample from?');
    expect(html).toContain('0/500');
    expect(html).toContain('No questions asked yet.');
    expect(html).toContain('#111916');
    expect(html).toContain('#080D0B');
    expect(html).toContain('#1ED760');
    expect(html).toContain('#9B8AFB');
    expect(html).toContain('#26332D');
  });

  it('renders grounded answers with citations, profile-grounded answers, and ungrounded refusals distinctly', () => {
    const initialEntries = [
      {
        id: 'qa_1',
        question: 'Where is this sample from?',
        answer: "For 'Night Drive': Vocal chop sampled from a 1981 soul record.",
        trackId: 't_2001',
        sourceEvents: ['evt_5541'],
        grounded: true,
        generatedAt: '2026-12-01T12:10:00Z',
      },
      {
        id: 'qa_2',
        question: 'What BPM is this?',
        answer: "For 'Solar Flare': its tempo is 128 BPM.",
        trackId: 't_2003',
        sourceEvents: [],
        grounded: true,
        generatedAt: '2026-12-01T12:11:00Z',
      },
      {
        id: 'qa_3',
        question: 'Did this record win a Grammy?',
        answer: "I don't have ingested metadata for 'Night Drive' that answers that question, so I won't guess.",
        trackId: 't_2001',
        sourceEvents: [],
        grounded: false,
        generatedAt: '2026-12-01T12:12:00Z',
      },
    ];

    const html = renderToStaticMarkup(
      <RagQaDrawer
        loungeId="lg_100"
        currentTrackId="t_2001"
        availableTracks={sampleTracks}
        trackLookup={sampleLookup}
        initialEntries={initialEntries}
      />
    );

    expect(html).toContain('3 Answers');
    expect(html).toContain('✓ GROUNDED');
    expect(html).toContain('evt_5541');
    expect(html).toContain('Track Profile Metadata');
    expect(html).toContain('⚠ UNGROUNDED / NO METADATA');
    expect(html).toContain('No matching timeline citations');
    expect(html).toContain('12:10:00 UTC');
    expect(html).toContain('♪ Night Drive — Nova Circuit');
    expect(html).toContain('♪ Solar Flare — Nova Circuit');
  });

  it('renders loading, validation error, API error with Retry button, ended lounge, and collapsed state', () => {
    const retryFn = vi.fn();
    const html = renderToStaticMarkup(
      <RagQaDrawer
        loungeId="lg_100"
        currentTrackId="t_2001"
        availableTracks={sampleTracks}
        controllerOverride={{
          question: 'Where is this sample from?',
          selectedTrackId: 't_2001',
          entries: [],
          submitting: true,
          validationError: 'Question cannot exceed 500 characters.',
          apiError: 'AI DJ service temporarily unreachable.',
          lastFailedRequest: { loungeId: 'lg_100', question: 'Where is this sample from?', trackId: 't_2001' },
          isEnded: false,
          handleQuestionChange: vi.fn(),
          handleTrackChange: vi.fn(),
          submitQuestion: vi.fn(),
          retryLastQuestion: retryFn,
        }}
      />
    );

    expect(html).toContain('Asking AI DJ...');
    expect(html).toContain('Consulting track lore &amp; ingested metadata...');
    expect(html).toContain('Question cannot exceed 500 characters.');
    expect(html).toContain('AI DJ service temporarily unreachable.');
    expect(html).toContain('Retry');

    const endedHtml = renderToStaticMarkup(
      <RagQaDrawer loungeId="lg_100" loungeStatus="ended" availableTracks={sampleTracks} />
    );
    expect(endedHtml).toContain('This lounge has ended — AI DJ Q&amp;A is closed.');

    const collapsedHtml = renderToStaticMarkup(
      <RagQaDrawer loungeId="lg_100" isOpen={false} availableTracks={sampleTracks} />
    );
    expect(collapsedHtml).toContain('Open Q&amp;A');
    expect(collapsedHtml).not.toContain('rag-qa-form');
  });
});
