import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import LiveChatPanel, {
  formatChatTimestamp,
  getSentimentBadgeMeta,
} from './LiveChatPanel';

describe('LiveChatPanel (Module 11 Frontend — REQ-008, REQ-023, REQ-063)', () => {
  it('maps positive, neutral, negative, and unknown sentiment buckets cleanly', () => {
    expect(getSentimentBadgeMeta('positive')).toMatchObject({ bucket: 'positive', label: 'Positive' });
    expect(getSentimentBadgeMeta('NEGATIVE')).toMatchObject({ bucket: 'negative', label: 'Negative' });
    expect(getSentimentBadgeMeta('neutral')).toMatchObject({ bucket: 'neutral', label: 'Neutral' });
    expect(getSentimentBadgeMeta(null)).toMatchObject({ bucket: 'neutral', label: 'Neutral' });
    expect(getSentimentBadgeMeta('unexpected')).toMatchObject({ bucket: 'neutral', label: 'Neutral' });
  });

  it('formats timestamps safely into UTC labels', () => {
    expect(formatChatTimestamp('2026-09-18T14:05:09Z')).toBe('14:05:09 UTC');
    expect(formatChatTimestamp(Date.UTC(2026, 8, 18, 9, 3, 2))).toBe('09:03:02 UTC');
    expect(formatChatTimestamp(null)).toBeNull();
    expect(formatChatTimestamp('bad-date')).toBeNull();
  });

  it('renders contextual empty states for connected, connecting, and ended lounges', () => {
    const connectedHtml = renderToStaticMarkup(
      <LiveChatPanel messages={[]} connectionStatus="connected" loungeStatus="live" />
    );
    expect(connectedHtml).toContain('Live Lounge Chat (0)');
    expect(connectedHtml).toContain('LIVE CHAT');
    expect(connectedHtml).toContain('No messages yet.');

    const connectingHtml = renderToStaticMarkup(
      <LiveChatPanel messages={[]} connectionStatus="connecting" loungeStatus="live" />
    );
    expect(connectingHtml).toContain('CONNECTING');
    expect(connectingHtml).toContain('Connecting to live lounge chat...');

    const endedHtml = renderToStaticMarkup(
      <LiveChatPanel messages={[]} connectionStatus="disconnected" loungeStatus="ended" />
    );
    expect(endedHtml).toContain('ENDED');
    expect(endedHtml).toContain('This lounge has ended — chat is read-only.');
    expect(endedHtml).toContain('No chat messages were recorded in this session.');
  });

  it('renders messages with per-message positive, neutral, and negative sentiment badges, summary counts, reactions, and typing indicators', () => {
    const messages = [
      {
        messageId: 'msg_1',
        userId: 'u_202',
        displayName: 'Alex',
        body: 'This synth drop is fire! 🔥',
        sentimentBucket: 'positive',
        createdAt: '2026-09-18T14:10:00Z',
        reactions: { '🔥': ['u_101', 'u_303'] },
      },
      {
        messageId: 'msg_2',
        userId: 'u_303',
        displayName: 'Pulse',
        body: 'When does the next song start?',
        sentimentBucket: 'neutral',
        createdAt: '2026-09-18T14:10:15Z',
        reactions: {},
      },
      {
        messageId: 'msg_3',
        userId: 'u_404',
        displayName: 'Sam',
        body: 'Feeling kinda bored tbh 😴',
        sentimentBucket: 'negative',
        createdAt: '2026-09-18T14:10:30Z',
        reactions: {},
      },
    ];

    const html = renderToStaticMarkup(
      <LiveChatPanel
        messages={messages}
        typingUsers={[
          { userId: 'u_101', displayName: 'DJ Nova' },
          { userId: 'u_202', displayName: 'Alex' },
        ]}
        connectionStatus="connected"
        loungeStatus="live"
        currentUserId="u_101"
        onSendMessage={vi.fn()}
        onReaction={vi.fn()}
      />
    );

    expect(html).toContain('Live Lounge Chat (3)');
    expect(html).toContain('data-testid="chat-sentiment-badge-msg_1"');
    expect(html).toContain('data-sentiment="positive"');
    expect(html).toContain('Positive');
    expect(html).toContain('data-testid="chat-sentiment-badge-msg_2"');
    expect(html).toContain('data-sentiment="neutral"');
    expect(html).toContain('Neutral');
    expect(html).toContain('data-testid="chat-sentiment-badge-msg_3"');
    expect(html).toContain('data-sentiment="negative"');
    expect(html).toContain('Negative');
    expect(html).toContain('14:10:00 UTC');
    expect(html).toContain('🔥 2');
    // Filters out currentUserId (u_101) from typing indicator
    expect(html).toContain('Alex is typing...');
    expect(html).not.toContain('DJ Nova is typing...');
  });

  it('preserves messages and disables composer during reconnect, disconnect, and mute states', () => {
    const messages = [
      {
        messageId: 'msg_keep',
        userId: 'u_202',
        displayName: 'Alex',
        body: 'Keeping prior chat visible on reconnect',
        sentimentBucket: 'positive',
        createdAt: '2026-09-18T14:11:00Z',
        reactions: {},
      },
    ];

    const reconnectingHtml = renderToStaticMarkup(
      <LiveChatPanel
        messages={messages}
        connectionStatus="reconnecting"
        loungeStatus="live"
      />
    );
    expect(reconnectingHtml).toContain('RECONNECTING');
    expect(reconnectingHtml).toContain('Reconnecting to live chat (15s grace). Previous messages remain visible.');
    expect(reconnectingHtml).toContain('Keeping prior chat visible on reconnect');
    expect(reconnectingHtml).toContain('disabled=""');

    const mutedHtml = renderToStaticMarkup(
      <LiveChatPanel
        messages={messages}
        connectionStatus="connected"
        loungeStatus="live"
        isCurrentUserMuted={true}
      />
    );
    expect(mutedHtml).toContain('You are muted by the Host and cannot send chat messages.');
    expect(mutedHtml).toContain('You are muted in this lounge');
  });
});
