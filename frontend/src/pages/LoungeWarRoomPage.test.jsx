import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LoungeWarRoomPage from './LoungeWarRoomPage';

// Mock AuthContext
const mockUser = {
  id: 'u_101',
  displayName: 'DJ Nova',
  role: 'host',
  email: 'host@spotify-intern.local',
};

vi.mock('../context/AuthContext', () => ({
  useAuth: () => ({
    user: mockUser,
    isAuthenticated: true,
  }),
}));

// Mock httpClient
const mockLoungeDetail = {
  loungeId: 'lounge_test_888',
  vibeProfile: 'Peak-Hour Festival House',
  inviteCode: 'SP-FEST',
  hostUserId: 'u_101',
  hostDisplayName: 'DJ Nova',
  status: 'live',
  isLocked: false,
  maxParticipants: 50,
  peakParticipants: 32,
  participantCount: 14,
  participants: [
    { userId: 'u_101', displayName: 'DJ Nova', role: 'host', isMuted: false },
    { userId: 'u_202', displayName: 'Alex', role: 'listener', isMuted: false },
    { userId: 'u_303', displayName: 'Pulse', role: 'co_dj', isMuted: false },
  ],
  nowPlaying: {
    trackId: 't_2001',
    title: 'Starlight Anthem',
    artist: 'Celestial Sound',
    bpm: 128,
    camelotKey: '8B',
    energy: 0.94,
    valence: 0.72,
    durationSeconds: 210,
    audioAssetUrl: '/audio/t_2001.mp3',
  },
  nextUp: [
    {
      queueEntryId: 'qe_99',
      trackId: 't_2002',
      title: 'Neon Odyssey',
      artist: 'Hyperion',
      bpm: 126,
      camelotKey: '9B',
      energy: 0.88,
      voteCount: 4,
    },
  ],
  settings: {
    bpmTolerancePct: 8,
    aiVerbosity: 'normal',
    soundclashEnabled: true,
  },
};

vi.mock('../api/httpClient', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  resolveAssetUrl: (url) => url || '',
}));

import httpClient from '../api/httpClient';

// Mock useLoungeWebSocket
let mockWsState = {};

vi.mock('../hooks/useLoungeWebSocket', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useLoungeWebSocket: () => mockWsState,
  };
});

describe('LoungeWarRoomPage Realtime Queue & WebSocket Integration (Module 8.6B — REQ-020, REQ-021, REQ-029, REQ-060, REQ-061)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    httpClient.get.mockResolvedValue(mockLoungeDetail);

    mockWsState = {
      connectionStatus: 'connected',
      latencyMs: 28,
      lastError: null,
      nowPlaying: null, // falls back to REST lounge.nowPlaying
      queue: [],
      queueVersion: 1,
      chatMessages: [],
      aiAnnouncements: [],
      typingUsers: [],
      sentiment: {
        rollingScore: 0.5,
        windowSeconds: 60,
        sampleSize: 0,
        previousScore: null,
        trend: 'steady',
        updatedAt: null,
      },
      hostStatus: {
        status: 'connected',
        activeHostUserId: 'u_101',
        mutationsFrozen: false,
      },
      voteTrack: vi.fn(),
      sendChatMessage: vi.fn(),
      sendTyping: vi.fn(),
      sendReaction: vi.fn(),
      connect: vi.fn(),
      disconnect: vi.fn(),
    };
  });

  it('renders prompt when loungeId is not provided', () => {
    const html = renderToStaticMarkup(
      <LoungeWarRoomPage loungeId={null} onBackToLobby={() => {}} />
    );
    expect(html).toContain('Select or join a DJ Lounge from the Lobby first.');
    expect(html).toContain('Back to Lobby');
  });

  it('renders loading state initially while fetching lounge detail without initialLounge', () => {
    const html = renderToStaticMarkup(
      <LoungeWarRoomPage loungeId="lounge_test_888" onBackToLobby={() => {}} />
    );
    expect(html).toContain('Loading DJ Lounge War Room...');
  });

  it('renders complete realtime war room with header, deck, live queue, and participants', () => {
    mockWsState.nowPlaying = {
      trackId: 't_realtime',
      title: 'Realtime Hyperdrive',
      artist: 'Acoustic AI',
      bpm: 130,
      camelotKey: '11B',
      energy: 0.96,
      valence: 0.8,
      durationSeconds: 195,
      audioAssetUrl: '/audio/realtime.mp3',
    };
    mockWsState.queue = [
      {
        queueEntryId: 'qe_rt1',
        trackId: 't_rt_next',
        title: 'Deep Horizon',
        artist: 'Pulse Sub',
        bpm: 125,
        camelotKey: '7A',
        energy: 0.75,
        voteCount: 7,
      },
    ];

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    // 1. Header & Connection status
    expect(html).toContain('lounge_test_888');
    expect(html).toContain('LIVE');
    expect(html).toContain('Peak-Hour Festival House');
    expect(html).toContain('DJ Nova');
    expect(html).toContain('SP-FEST');
    expect(html).toContain('🟢 LIVE (28ms)');
    expect(html).toContain('Participants: 14 / 50');

    // 2. Now Playing Deck (realtime track used)
    expect(html).toContain('Now Playing Deck');
    expect(html).toContain('Realtime Hyperdrive');
    expect(html).toContain('Acoustic AI');
    expect(html).toContain('130 BPM');
    expect(html).toContain('Key 11B');
    expect(html).toContain('Energy 0.96');

    // 3. Live Queue Card (realtime queue item used)
    expect(html).toContain('Next Up Queue (1)');
    expect(html).toContain('v1');
    expect(html).toContain('#1');
    expect(html).toContain('Deep Horizon');
    expect(html).toContain('Pulse Sub');
    expect(html).toContain('▲ 7');
    expect(html).toContain('▲ Vote');

    // 4. Room Participants (existing REST presence preserved)
    expect(html).toContain('Room Participants (3)');
    expect(html).toContain('DJ Nova');
    expect(html).toContain('Alex');
    expect(html).toContain('Pulse');
  });

  it('renders host disconnect mutation frozen banner and disables voting when host status is host_disconnected (REQ-029)', () => {
    mockWsState.hostStatus = {
      status: 'host_disconnected',
      activeHostUserId: null,
      mutationsFrozen: true,
    };
    mockWsState.queue = [
      {
        queueEntryId: 'qe_1',
        trackId: 't_1',
        title: 'Track One',
        artist: 'Artist One',
        bpm: 120,
        camelotKey: '5A',
        energy: 0.7,
        voteCount: 2,
      },
    ];

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    // Banner present
    expect(html).toContain('Host Disconnected:');
    expect(html).toContain('Queue mutations and voting are frozen during the host recovery window');
    expect(html).toContain('🔒 FROZEN');
    // Button is disabled
    expect(html).toContain('disabled=""');
    expect(html).toContain('Queue mutations are currently frozen');
  });

  it('disables voting when connectionStatus is not connected', () => {
    mockWsState.connectionStatus = 'connecting';
    mockWsState.queue = [
      {
        queueEntryId: 'qe_1',
        trackId: 't_1',
        title: 'Track One',
        artist: 'Artist One',
        bpm: 120,
        camelotKey: '5A',
        energy: 0.7,
        voteCount: 2,
      },
    ];

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    expect(html).toContain('🟡 CONNECTING...');
    expect(html).toContain('disabled=""');
    expect(html).toContain('Connecting to realtime session...');
  });

  it('renders reconnecting status with 15s grace notice', () => {
    mockWsState.connectionStatus = 'reconnecting';

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    expect(html).toContain('🟠 RECONNECTING (15s GRACE)...');
  });

  it('renders disconnected status with Reconnect button', () => {
    mockWsState.connectionStatus = 'disconnected';

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    expect(html).toContain('🔴 DISCONNECTED');
    expect(html).toContain('Reconnect');
  });

  it('falls back to REST queue when WebSocket queue is empty and queueVersion is 0', () => {
    mockWsState.queue = [];
    mockWsState.queueVersion = 0;

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    // Fallback uses mockLoungeDetail.nextUp
    expect(html).toContain('Next Up Queue (1)');
    expect(html).toContain('Neon Odyssey');
    expect(html).toContain('Hyperion');
    expect(html).toContain('▲ 4');
  });

  it('triggers voteTrack when voting button is clicked', () => {
    mockWsState.queue = [
      {
        queueEntryId: 'qe_rt1',
        trackId: 't_rt_vote',
        title: 'Voted Track',
        artist: 'Pulse Sub',
        bpm: 125,
        camelotKey: '7A',
        energy: 0.75,
        voteCount: 2,
      },
    ];

    let capturedElement = null;
    function TestWrapper() {
      capturedElement = LoungeWarRoomPage({
        loungeId: 'lounge_test_888',
        onBackToLobby: () => {},
        initialLounge: mockLoungeDetail,
      });
      return capturedElement;
    }

    renderToStaticMarkup(<TestWrapper />);
    expect(capturedElement).not.toBeNull();

    // Find the Next Up Queue card (second card in grid)
    const mainDiv = capturedElement;
    const grid = mainDiv.props.children[4].props.children[1];
    const queueCard = grid.props.children[1];
    const itemsList = queueCard.props.children[1];
    const firstQueueItem = itemsList.props.children[0];
    const voteBtn = firstQueueItem.props.children[1].props.children[1];

    voteBtn.props.onClick();
    expect(mockWsState.voteTrack).toHaveBeenCalledWith('t_rt_vote');
  });

  it('integrates TransitionBanterFeed with live aiAnnouncements from the single WebSocket hook', () => {
    mockWsState.aiAnnouncements = [
      {
        id: 'ai_warroom_1',
        text: "Keeping the energy up — sliding into 'Neon Odyssey' with zero brakes.",
        relatedTrackId: 't_2002',
        sourceEvents: ['evt_5542'],
        ts: Date.UTC(2026, 8, 18, 12, 30, 0),
        createdAt: '2026-09-18T12:30:00Z',
      },
    ];

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    expect(html).toContain('AI DJ Banter Feed (1)');
    expect(html).toContain('Keeping the energy up — sliding into &#x27;Neon Odyssey&#x27; with zero brakes.');
    expect(html).toContain('♪ Neon Odyssey — Hyperion');
    expect(html).toContain('evt_5542');
    expect(html).toContain('12:30:00 UTC');
    expect(html).toContain('Verbosity: normal');
  });

  it('shows interruption notice and retains banter inside War Room when reconnecting', () => {
    mockWsState.connectionStatus = 'reconnecting';
    mockWsState.aiAnnouncements = [
      {
        id: 'ai_warroom_2',
        text: 'Harmonic transition locked on Starlight Anthem.',
        relatedTrackId: 't_2001',
        sourceEvents: ['evt_5541'],
        ts: Date.UTC(2026, 8, 18, 12, 35, 0),
      },
    ];

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    expect(html).toContain('Connection interrupted — reconnecting to live AI DJ announcements');
    expect(html).toContain('Harmonic transition locked on Starlight Anthem.');
    expect(html).toContain('♪ Starlight Anthem — Celestial Sound');
  });

  it('integrates RagQaDrawer inside War Room with active and queued track options and ended-lounge handling', () => {
    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    expect(html).toContain('Ask the AI DJ (RAG Q&amp;A)');
    expect(html).toContain('Now Playing: Starlight Anthem — Celestial Sound');
    expect(html).toContain('Next Up: Neon Odyssey — Hyperion');
    expect(html).toContain('Where is this sample from?');

    const endedHtml = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={{ ...mockLoungeDetail, status: 'ended' }}
      />
    );
    expect(endedHtml).toContain('This lounge has ended — AI DJ Q&amp;A is closed.');
    expect(endedHtml).toContain('This lounge has ended — chat is read-only.');
  });

  it('integrates SentimentMeter and LiveChatPanel with live sentiment score and per-message sentiment badges', () => {
    mockWsState.sentiment = {
      rollingScore: 0.84,
      windowSeconds: 60,
      sampleSize: 5,
      previousScore: 0.62,
      trend: 'rising',
      updatedAt: Date.UTC(2026, 8, 18, 12, 40, 0),
    };
    mockWsState.chatMessages = [
      {
        messageId: 'msg_w1',
        userId: 'u_202',
        displayName: 'Alex',
        body: 'Crowd is going wild! 🔥',
        sentimentBucket: 'positive',
        createdAt: '2026-09-18T12:39:50Z',
        reactions: {},
      },
      {
        messageId: 'msg_w2',
        userId: 'u_303',
        displayName: 'Pulse',
        body: 'When does the next song start?',
        sentimentBucket: 'neutral',
        createdAt: '2026-09-18T12:39:55Z',
        reactions: {},
      },
      {
        messageId: 'msg_w3',
        userId: 'u_404',
        displayName: 'Sam',
        body: 'Feeling kinda bored 😴',
        sentimentBucket: 'negative',
        createdAt: '2026-09-18T12:40:00Z',
        reactions: {},
      },
    ];

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );

    // SentimentMeter reflects live rolling score & trend
    expect(html).toContain('Room Energy &amp; Sentiment');
    expect(html).toContain('84%');
    expect(html).toContain('High Energy');
    expect(html).toContain('Rising (+22%)');
    expect(html).toContain('5 msgs sampled');

    // LiveChatPanel displays all 3 sentiment badges from shared WS state
    expect(html).toContain('Live Lounge Chat (3)');
    expect(html).toContain('data-testid="chat-sentiment-badge-msg_w1"');
    expect(html).toContain('data-sentiment="positive"');
    expect(html).toContain('data-testid="chat-sentiment-badge-msg_w2"');
    expect(html).toContain('data-sentiment="neutral"');
    expect(html).toContain('data-testid="chat-sentiment-badge-msg_w3"');
    expect(html).toContain('data-sentiment="negative"');
  });

  it('renders live Soundclash battle arena, highlights resolved winner in Next Up #1, and shows winner AI DJ announcement (Module 12 Phase 3)', () => {
    // 1. Active battle state via shared WebSocket hook
    mockWsState.soundclash = {
      active: true,
      battleId: 'bt_war_77',
      candidates: ['t_2002', 't_2005'],
      votes: { t_2002: 1, t_2005: 4 },
      closesAt: Date.now() + 20000,
    };

    const activeHtml = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );
    expect(activeHtml).toContain('data-testid="soundclash-arena-panel"');
    expect(activeHtml).toContain('● BATTLE LIVE');
    expect(activeHtml).toContain('bt_war_77');
    expect(activeHtml).toContain('5 votes cast');
    expect(activeHtml).toContain('data-testid="btn-soundclash-vote-t_2002"');
    expect(activeHtml).toContain('data-testid="btn-soundclash-vote-t_2005"');
    expect(activeHtml).toContain('Resolve Battle Now');

    // 2. Post-resolution state: winner spliced to Next Up slot #1 + winner banner + AI DJ banter
    mockWsState.soundclash = {
      active: false,
      battleId: null,
      candidates: [],
      votes: {},
      closesAt: null,
    };
    mockWsState.lastResolvedBattle = {
      battleId: 'bt_war_77',
      winningTrackId: 't_2005',
      votes: { t_2002: 1, t_2005: 4 },
      resolvedAt: 1733200030000,
    };
    mockWsState.lastQueueReason = 'battle';
    mockWsState.queue = [
      {
        queueEntryId: 'qe_win_1',
        trackId: 't_2005',
        title: 'Midnight Pulse',
        artist: 'Vortex',
        bpm: 130,
        camelotKey: '9B',
        energy: 0.92,
        voteCount: 0,
      },
      {
        queueEntryId: 'qe_99',
        trackId: 't_2002',
        title: 'Neon Odyssey',
        artist: 'Hyperion',
        bpm: 126,
        camelotKey: '9B',
        energy: 0.88,
        voteCount: 4,
      },
    ];
    mockWsState.aiAnnouncements = [
      {
        id: 'ai_sc_win',
        text: "Soundclash decided: 'Midnight Pulse' by Vortex takes it with 4 votes — spliced into Next Up slot 1.",
        relatedTrackId: 't_2005',
        sourceEvents: ['ev_2005_1'],
        ts: 1733200030500,
      },
    ];

    const resolvedHtml = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={mockLoungeDetail}
      />
    );
    expect(resolvedHtml).toContain('data-testid="soundclash-winner-banner"');
    expect(resolvedHtml).toContain('🏆 SOUNDCLASH WINNER');
    expect(resolvedHtml).toContain('data-testid="queue-soundclash-winner-badge"');
    expect(resolvedHtml).toContain('Midnight Pulse');
    expect(resolvedHtml).toContain('spliced into Next Up slot 1');
    expect(resolvedHtml).toContain('ev_2005_1');
  });

  it('prefers authoritative WebSocket snapshot (soundclashSynced=true) over stale REST soundclash state', () => {
    const staleRestLounge = {
      ...mockLoungeDetail,
      soundclash: {
        active: true,
        battleId: 'bt_stale_rest_99',
        candidates: ['t_2002', 't_2005'],
        votes: { t_2002: 2, t_2005: 1 },
        closesAt: Date.now() + 25000,
      },
    };

    // WS authoritatively reports no active battle (e.g., battle expired between REST detail and WS connect)
    mockWsState.soundclashSynced = true;
    mockWsState.soundclash = {
      active: false,
      battleId: null,
      candidates: [],
      votes: {},
      closesAt: null,
    };
    mockWsState.lastResolvedBattle = null;
    mockWsState.lastQueueReason = null;

    const html = renderToStaticMarkup(
      <LoungeWarRoomPage
        loungeId="lounge_test_888"
        onBackToLobby={() => {}}
        initialLounge={staleRestLounge}
      />
    );

    expect(html).not.toContain('bt_stale_rest_99');
    expect(html).not.toContain('● BATTLE LIVE');
    expect(html).toContain('● STANDBY');
    expect(html).not.toContain('data-testid="queue-soundclash-winner-badge"');
  });
});
