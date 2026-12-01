import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import TransitionBanterFeed, { formatBanterTimestamp } from './TransitionBanterFeed';

describe('TransitionBanterFeed (Module 10 Frontend Slice A — REQ-036, REQ-040, REQ-067)', () => {
  it('formats valid timestamps cleanly and handles invalid/missing values safely', () => {
    expect(formatBanterTimestamp(Date.UTC(2026, 8, 18, 10, 15, 5))).toBe('10:15:05 UTC');
    expect(formatBanterTimestamp('2026-09-18T14:03:09Z')).toBe('14:03:09 UTC');
    expect(formatBanterTimestamp(null)).toBeNull();
    expect(formatBanterTimestamp('')).toBeNull();
    expect(formatBanterTimestamp('not-a-date')).toBeNull();
  });

  it('renders loading state when loading and no announcements exist yet', () => {
    const html = renderToStaticMarkup(
      <TransitionBanterFeed
        announcements={[]}
        connectionStatus="connecting"
        loading={true}
        aiVerbosity="normal"
      />
    );
    expect(html).toContain('Syncing AI DJ banter feed...');
    expect(html).toContain('CONNECTING');
    expect(html).toContain('Verbosity: normal');
  });

  it('renders contextual empty states when connected, connecting, and disconnected', () => {
    const connectedHtml = renderToStaticMarkup(
      <TransitionBanterFeed announcements={[]} connectionStatus="connected" loading={false} />
    );
    expect(connectedHtml).toContain('AI DJ Banter Feed (0)');
    expect(connectedHtml).toContain('LIVE FEED');
    expect(connectedHtml).toContain('transition banter and segue announcements will appear here live');

    const connectingHtml = renderToStaticMarkup(
      <TransitionBanterFeed announcements={[]} connectionStatus="connecting" loading={false} />
    );
    expect(connectingHtml).toContain('Connecting to the lounge stream');

    const disconnectedHtml = renderToStaticMarkup(
      <TransitionBanterFeed
        announcements={[]}
        connectionStatus="disconnected"
        loading={false}
        onReconnect={vi.fn()}
      />
    );
    expect(disconnectedHtml).toContain('PAUSED');
    expect(disconnectedHtml).toContain('Live AI DJ banter feed paused while disconnected.');
    expect(disconnectedHtml).toContain('Reconnect');
  });

  it('renders live announcements newest-first with timestamps, track enrichment, and sourceEvents citations', () => {
    const announcements = [
      {
        id: 'ai_1',
        text: "Keeping the energy up — locking in 8A on 'Night Drive'.",
        relatedTrackId: 't_2001',
        sourceEvents: ['evt_5541'],
        ts: Date.UTC(2026, 8, 18, 10, 15, 0),
        createdAt: '2026-09-18T10:15:00Z',
      },
      {
        id: 'ai_2',
        text: "Stepping harmonic wheel into 9A on 'Solar Flare' (notably Produced in Berlin).",
        relatedTrackId: 't_2003',
        sourceEvents: ['evt_5543'],
        ts: Date.UTC(2026, 8, 18, 10, 19, 30),
        createdAt: '2026-09-18T10:19:30Z',
      },
    ];

    const trackLookup = {
      t_2003: { trackId: 't_2003', title: 'Solar Flare', artist: 'Nova Circuit' },
    };

    const html = renderToStaticMarkup(
      <TransitionBanterFeed
        announcements={announcements}
        connectionStatus="connected"
        aiVerbosity="high"
        trackLookup={trackLookup}
      />
    );

    expect(html).toContain('AI DJ Banter Feed (2)');
    expect(html).toContain('Verbosity: high');
    expect(html).toContain('LATEST');
    // Newest announcement (ai_2) appears before older announcement (ai_1)
    expect(html.indexOf('Solar Flare')).toBeLessThan(html.indexOf('Night Drive'));
    // Enriched track label for t_2003 and fallback ID for t_2001
    expect(html).toContain('♪ Solar Flare — Nova Circuit');
    expect(html).toContain('♪ t_2001');
    // Grounded citations & timestamps
    expect(html).toContain('evt_5543');
    expect(html).toContain('evt_5541');
    expect(html).toContain('10:19:30 UTC');
    expect(html).toContain('10:15:00 UTC');
    // Design system tokens (#111916 card, #080D0B item surface, #9B8AFB AI accent, #1ED760 live accent)
    expect(html).toContain('#111916');
    expect(html).toContain('#080D0B');
    expect(html).toContain('#9B8AFB');
    expect(html).toContain('#1ED760');
  });

  it('preserves existing banter during reconnecting and disconnected states and wires Reconnect button', () => {
    const onReconnect = vi.fn();
    const announcements = [
      {
        id: 'ai_keep',
        text: 'Smooth half-time drop into Subzero Drift.',
        relatedTrackId: 't_2002',
        sourceEvents: ['evt_5542'],
        ts: Date.UTC(2026, 8, 18, 11, 0, 0),
      },
    ];

    const reconnectingHtml = renderToStaticMarkup(
      <TransitionBanterFeed
        announcements={announcements}
        connectionStatus="reconnecting"
      />
    );
    expect(reconnectingHtml).toContain('RECONNECTING');
    expect(reconnectingHtml).toContain('Connection interrupted — reconnecting to live AI DJ announcements');
    expect(reconnectingHtml).toContain('Smooth half-time drop into Subzero Drift.');

    const element = TransitionBanterFeed({
      announcements,
      connectionStatus: 'disconnected',
      onReconnect,
    });
    const disconnectedNotice = element.props.children[2];
    const reconnectBtn = disconnectedNotice.props.children[1];
    reconnectBtn.props.onClick();
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });
});
