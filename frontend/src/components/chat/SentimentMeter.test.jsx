import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import SentimentMeter, {
  classifyRoomSentiment,
  formatTrendBadge,
} from './SentimentMeter';

describe('SentimentMeter (Module 11 Frontend — REQ-008, REQ-035, REQ-041, REQ-064)', () => {
  it('classifies room sentiment scores cleanly across thresholds and edge cases', () => {
    expect(classifyRoomSentiment(0.5, 0).label).toBe('Awaiting Signal');
    expect(classifyRoomSentiment(0.5, 4).label).toBe('Balanced Vibe');
    expect(classifyRoomSentiment(0.58, 2).label).toBe('High Energy');
    expect(classifyRoomSentiment(0.84, 9).bucket).toBe('positive');
    expect(classifyRoomSentiment(0.42, 3).label).toBe('Energy Dip');
    expect(classifyRoomSentiment(0.18, 6).bucket).toBe('negative');
    // Clamps out-of-range/invalid values safely
    expect(classifyRoomSentiment(1.8, 2).bucket).toBe('positive');
    expect(classifyRoomSentiment(-0.4, 2).bucket).toBe('negative');
    expect(classifyRoomSentiment(NaN, 0).label).toBe('Awaiting Signal');
  });

  it('formats trend badges with signed percentage deltas', () => {
    const rising = formatTrendBadge('rising', 0.82, 0.65, 5);
    expect(rising.direction).toBe('rising');
    expect(rising.label).toBe('Rising (+17%)');

    const falling = formatTrendBadge('falling', 0.28, 0.55, 8);
    expect(falling.direction).toBe('falling');
    expect(falling.label).toBe('Falling (-27%)');

    const steady = formatTrendBadge('steady', 0.5, 0.5, 0);
    expect(steady.direction).toBe('steady');
    expect(steady.label).toBe('Steady');
  });

  it('renders empty state when sampleSize is 0 and switches copy while connecting', () => {
    const emptyConnected = renderToStaticMarkup(
      <SentimentMeter
        sentiment={{ rollingScore: 0.5, windowSeconds: 60, sampleSize: 0, trend: 'steady', updatedAt: null }}
        connectionStatus="connected"
      />
    );
    expect(emptyConnected).toContain('Room Energy &amp; Sentiment');
    expect(emptyConnected).toContain('50%');
    expect(emptyConnected).toContain('Awaiting Signal');
    expect(emptyConnected).toContain('0 msgs sampled');
    expect(emptyConnected).toContain('No messages scored in the last 60 seconds.');
    expect(emptyConnected).toContain('role="meter"');
    expect(emptyConnected).toContain('aria-valuenow="50"');

    const emptyConnecting = renderToStaticMarkup(
      <SentimentMeter
        sentiment={{ rollingScore: 0.5, windowSeconds: 60, sampleSize: 0, trend: 'steady', updatedAt: null }}
        connectionStatus="connecting"
      />
    );
    expect(emptyConnecting).toContain('CONNECTING');
    expect(emptyConnecting).toContain('Connecting to live sentiment telemetry...');
  });

  it('renders live positive and negative sentiment snapshots with trend, sample count, and window', () => {
    const hypeHtml = renderToStaticMarkup(
      <SentimentMeter
        sentiment={{
          rollingScore: 0.86,
          windowSeconds: 60,
          sampleSize: 7,
          previousScore: 0.68,
          trend: 'rising',
          updatedAt: Date.UTC(2026, 8, 18, 12, 0, 0),
        }}
        connectionStatus="connected"
      />
    );
    expect(hypeHtml).toContain('86%');
    expect(hypeHtml).toContain('(0.86 / 1.00)');
    expect(hypeHtml).toContain('High Energy');
    expect(hypeHtml).toContain('Rising (+18%)');
    expect(hypeHtml).toContain('7 msgs sampled');
    expect(hypeHtml).toContain('60s Window');
    expect(hypeHtml).toContain('Crowd energy is surging');
    expect(hypeHtml).not.toContain('No messages scored in the last 60 seconds.');

    const dipHtml = renderToStaticMarkup(
      <SentimentMeter
        sentiment={{
          rollingScore: 0.24,
          windowSeconds: 60,
          sampleSize: 1,
          previousScore: 0.5,
          trend: 'falling',
          updatedAt: Date.UTC(2026, 8, 18, 12, 1, 0),
        }}
        connectionStatus="connected"
      />
    );
    expect(dipHtml).toContain('24%');
    expect(dipHtml).toContain('Energy Dip');
    expect(dipHtml).toContain('Falling (-26%)');
    expect(dipHtml).toContain('1 msg sampled');
    expect(dipHtml).toContain('Chat signals fatigue');
  });

  it('uses REST fallbackScore before initial WS snapshot arrives and retains last live score on reconnect/disconnect', () => {
    const restFallbackHtml = renderToStaticMarkup(
      <SentimentMeter
        sentiment={{ rollingScore: 0.5, windowSeconds: 60, sampleSize: 0, updatedAt: null }}
        fallbackScore={0.74}
        connectionStatus="connecting"
      />
    );
    expect(restFallbackHtml).toContain('74%');
    expect(restFallbackHtml).toContain('High Energy');

    const reconnectingHtml = renderToStaticMarkup(
      <SentimentMeter
        sentiment={{
          rollingScore: 0.79,
          windowSeconds: 60,
          sampleSize: 4,
          previousScore: 0.65,
          trend: 'rising',
          updatedAt: Date.UTC(2026, 8, 18, 12, 2, 0),
        }}
        connectionStatus="reconnecting"
      />
    );
    expect(reconnectingHtml).toContain('RECONNECTING');
    expect(reconnectingHtml).toContain('Showing last recorded room energy.');
    expect(reconnectingHtml).toContain('79%');

    const onReconnect = vi.fn();
    const disconnectedHtml = renderToStaticMarkup(
      <SentimentMeter
        sentiment={{
          rollingScore: 0.79,
          windowSeconds: 60,
          sampleSize: 4,
          updatedAt: Date.UTC(2026, 8, 18, 12, 2, 0),
        }}
        connectionStatus="disconnected"
        onReconnect={onReconnect}
      />
    );
    expect(disconnectedHtml).toContain('PAUSED');
    expect(disconnectedHtml).toContain('Live sentiment updates paused while disconnected.');
    expect(disconnectedHtml).toContain('Reconnect');
  });
});
