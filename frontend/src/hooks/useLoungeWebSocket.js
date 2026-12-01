/**
 * Real-Time WebSocket Hook for AI DJ Studio (Module 8.6A — REQ-060..REQ-068, REQ-078).
 *
 * Provides a managed WebSocket connection to a DJ Lounge:
 * - Connects to `/ws/lounges/{loungeId}?token={token}` using ws:// or wss://
 * - Fetches fresh tokens on every connection/reconnect via getAccessToken()
 * - Tracks connection lifecycle with exponential backoff within a 15-second grace window
 * - Inbound event handling:
 *     - lounge.state.snapshot (immediate state synchronization)
 *     - lounge.queue.update (version-guarded monotonic queue updates)
 *     - lounge.presence.update (participant joins/leaves)
 *     - lounge.chat.message (real-time chat stream with sentimentBucket)
 *     - lounge.chat.typing (user typing indicators with auto-expiry)
 *     - lounge.chat.reaction (message emoji reactions)
 *     - lounge.sentiment.score (rolling 60s room sentiment updates)
 *     - lounge.host.status (host disconnect, mutation freeze, Co-DJ promotion)
 *     - lounge.ai.dj_announcement (AI DJ transition banter & grounded callouts)
 *     - lounge.sync.pong (client-server clock and roundtrip latency calculation)
 *     - lounge.error (structured domain/permission error notifications)
 * - Outbound action methods:
 *     - voteTrack(trackId)
 *     - sendChatMessage(body)
 *     - sendTyping(isTyping)
 *     - sendReaction(messageId, emoji, action)
 *     - sendPing()
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { getAccessToken, getApiBaseUrl } from '../api/httpClient';

const RECONNECT_INITIAL_DELAY_MS = 1000;
const RECONNECT_MAX_DELAY_MS = 4000;
const RECONNECT_GRACE_WINDOW_MS = 15000;
const PING_INTERVAL_MS = 10000;
const TYPING_TIMEOUT_MS = 4000;
const MAX_AI_ANNOUNCEMENTS = 50;
const MAX_CHAT_MESSAGES = 200;
const SENTIMENT_TREND_EPSILON = 0.02;

export const DEFAULT_SENTIMENT_STATE = Object.freeze({
  rollingScore: 0.5,
  windowSeconds: 60,
  sampleSize: 0,
  previousScore: null,
  trend: 'steady',
  updatedAt: null,
});

const VALID_SENTIMENT_BUCKETS = new Set(['positive', 'neutral', 'negative']);

export function normalizeSentimentBucket(value) {
  if (typeof value !== 'string') {
    return 'neutral';
  }
  const normalized = value.trim().toLowerCase();
  return VALID_SENTIMENT_BUCKETS.has(normalized) ? normalized : 'neutral';
}

export function normalizeSentimentPayload(
  payload,
  prev = DEFAULT_SENTIMENT_STATE,
  ts = null,
  { isLiveUpdate = false } = {}
) {
  const safePrev = prev || DEFAULT_SENTIMENT_STATE;
  const rawScore = Number(payload?.rollingScore);
  const clampedScore = Number.isFinite(rawScore)
    ? Math.round(Math.max(0, Math.min(1, rawScore)) * 10000) / 10000
    : safePrev.rollingScore;

  const rawWindow = Number(payload?.windowSeconds);
  const windowSeconds =
    Number.isFinite(rawWindow) && rawWindow > 0
      ? Math.round(rawWindow)
      : safePrev.windowSeconds || 60;

  const rawSamples = Number(payload?.sampleSize);
  const sampleSize =
    Number.isFinite(rawSamples) && rawSamples >= 0
      ? Math.round(rawSamples)
      : safePrev.sampleSize || 0;

  let previousScore = safePrev.previousScore ?? null;
  let trend = 'steady';

  if (sampleSize === 0) {
    previousScore = null;
    trend = 'steady';
  } else if (isLiveUpdate || safePrev.updatedAt !== null) {
    previousScore = safePrev.rollingScore;
    const delta = clampedScore - safePrev.rollingScore;
    if (delta >= SENTIMENT_TREND_EPSILON) {
      trend = 'rising';
    } else if (delta <= -SENTIMENT_TREND_EPSILON) {
      trend = 'falling';
    } else {
      trend = 'steady';
    }
  }

  return {
    rollingScore: clampedScore,
    windowSeconds,
    sampleSize,
    previousScore,
    trend,
    updatedAt: typeof ts === 'number' && Number.isFinite(ts) ? ts : Date.now(),
  };
}

export const TERMINAL_CLOSE_CODES = new Set([
  4001, // Unauthorized / Expired token
  4003, // Forbidden / Kicked / Locked non-member
  4004, // Lounge not found
  4009, // Lounge ended / Capacity exceeded
]);

/**
 * Constructs the canonical WebSocket URL for a given lounge and access token.
 */
export function getWebSocketUrl(loungeId, token) {
  if (!loungeId) {
    return '';
  }
  const baseUrl = getApiBaseUrl();
  const wsProtocol = baseUrl.startsWith('https://') ? 'wss://' : 'ws://';
  const hostAndPath = baseUrl.replace(/^https?:\/\//, '');
  const encodedToken = encodeURIComponent(token || '');
  return `${wsProtocol}${hostAndPath}/ws/lounges/${loungeId}?token=${encodedToken}`;
}

/**
 * Constructs the canonical WebSocket envelope dictionary (REQ-060).
 */
export function makeWsEnvelope(event, loungeId, payload = {}) {
  return JSON.stringify({
    event,
    loungeId,
    payload,
    ts: Date.now(),
  });
}

export function useLoungeWebSocket(loungeId, options = {}) {
  const {
    autoConnect = true,
    pingIntervalMs = PING_INTERVAL_MS,
    reconnectGraceMs = RECONNECT_GRACE_WINDOW_MS,
    tokenProvider = getAccessToken,
    WebSocketClass = typeof window !== 'undefined' ? window.WebSocket : null,
  } = options;

  // Stable references for options to prevent unnecessary socket re-creations
  const tokenProviderRef = useRef(tokenProvider);
  tokenProviderRef.current = tokenProvider;

  const webSocketClassRef = useRef(WebSocketClass);
  webSocketClassRef.current = WebSocketClass;

  const pingIntervalMsRef = useRef(pingIntervalMs);
  pingIntervalMsRef.current = pingIntervalMs;

  const reconnectGraceMsRef = useRef(reconnectGraceMs);
  reconnectGraceMsRef.current = reconnectGraceMs;

  // Connection and latency states
  const [connectionStatus, setConnectionStatus] = useState('idle'); // 'idle' | 'connecting' | 'connected' | 'reconnecting' | 'disconnected' | 'error'
  const [latencyMs, setLatencyMs] = useState(null);
  const [lastError, setLastError] = useState(null);

  // Authoritative room states
  const [nowPlaying, setNowPlaying] = useState(null);
  const [queue, setQueue] = useState([]);
  const [queueVersion, setQueueVersion] = useState(0);
  const [participants, setParticipants] = useState([]);
  const [chatMessages, setChatMessages] = useState([]);
  const [aiAnnouncements, setAiAnnouncements] = useState([]);
  const [typingUsers, setTypingUsers] = useState([]);
  const [soundclash, setSoundclash] = useState({
    active: false,
    battleId: null,
    candidates: [],
    votes: {},
    closesAt: null,
  });
  const [sentiment, setSentiment] = useState({ ...DEFAULT_SENTIMENT_STATE });
  const [hostStatus, setHostStatus] = useState({
    status: 'connected',
    activeHostUserId: null,
    mutationsFrozen: false,
  });

  // Internal refs to preserve identity across renders
  const socketRef = useRef(null);
  const isUnmountedRef = useRef(false);
  const reconnectTimeoutRef = useRef(null);
  const pingIntervalRef = useRef(null);
  const reconnectStartTimeRef = useRef(null);
  const reconnectDelayRef = useRef(RECONNECT_INITIAL_DELAY_MS);
  const typingTimeoutsRef = useRef(new Map());
  const queueVersionRef = useRef(0);

  // Keep queueVersionRef in sync
  useEffect(() => {
    queueVersionRef.current = queueVersion;
  }, [queueVersion]);

  // Clear typing users on expiry
  const addTypingUser = useCallback((user) => {
    if (!user || !user.userId) return;

    if (typingTimeoutsRef.current.has(user.userId)) {
      clearTimeout(typingTimeoutsRef.current.get(user.userId));
    }

    setTypingUsers((prev) => {
      const filtered = prev.filter((u) => u.userId !== user.userId);
      return [...filtered, { userId: user.userId, displayName: user.displayName || user.userId }];
    });

    const timeoutId = setTimeout(() => {
      setTypingUsers((prev) => prev.filter((u) => u.userId !== user.userId));
      typingTimeoutsRef.current.delete(user.userId);
    }, TYPING_TIMEOUT_MS);

    typingTimeoutsRef.current.set(user.userId, timeoutId);
  }, []);

  const removeTypingUser = useCallback((userId) => {
    if (!userId) return;
    if (typingTimeoutsRef.current.has(userId)) {
      clearTimeout(typingTimeoutsRef.current.get(userId));
      typingTimeoutsRef.current.delete(userId);
    }
    setTypingUsers((prev) => prev.filter((u) => u.userId !== userId));
  }, []);

  // --------------------------------------------------------------------------
  // Outbound Message Sender
  // --------------------------------------------------------------------------
  const sendEnvelope = useCallback(
    (event, payload = {}) => {
      if (!socketRef.current || socketRef.current.readyState !== 1 /* OPEN */) {
        return false;
      }
      try {
        const raw = makeWsEnvelope(event, loungeId, payload);
        socketRef.current.send(raw);
        return true;
      } catch (err) {
        setLastError({ code: 'SEND_FAILED', message: err.message || 'Failed to send event' });
        return false;
      }
    },
    [loungeId]
  );

  // Public action methods
  const voteTrack = useCallback(
    (trackId) => {
      if (hostStatus.mutationsFrozen) {
        setLastError({ code: 'MUTATION_FROZEN', message: 'Queue mutations are currently frozen' });
        return false;
      }
      return sendEnvelope('lounge.queue.vote', { trackId });
    },
    [hostStatus.mutationsFrozen, sendEnvelope]
  );

  const sendChatMessage = useCallback(
    (body) => {
      if (typeof body !== 'string' || !body.trim()) {
        return false;
      }
      return sendEnvelope('lounge.chat.message', { body: body.trim() });
    },
    [sendEnvelope]
  );

  const sendTyping = useCallback(
    (isTyping = true) => {
      return sendEnvelope('lounge.chat.typing', { isTyping: Boolean(isTyping) });
    },
    [sendEnvelope]
  );

  const sendReaction = useCallback(
    (messageId, emoji, action = 'toggle') => {
      if (!messageId || !emoji) {
        return false;
      }
      return sendEnvelope('lounge.chat.reaction', { messageId, emoji, action });
    },
    [sendEnvelope]
  );

  const sendPing = useCallback(() => {
    return sendEnvelope('lounge.sync.ping', { clientSentAt: Date.now() });
  }, [sendEnvelope]);

  // --------------------------------------------------------------------------
  // Inbound Message Processor
  // --------------------------------------------------------------------------
  const handleIncomingMessage = useCallback(
    (eventData) => {
      let parsed;
      try {
        parsed = typeof eventData === 'string' ? JSON.parse(eventData) : eventData;
      } catch {
        return;
      }

      if (!parsed || !parsed.event) {
        return;
      }

      const { event, payload = {} } = parsed;

      switch (event) {
        case 'lounge.state.snapshot': {
          // Authoritative initial snapshot (REQ-028)
          if (payload.nowPlaying !== undefined) {
            setNowPlaying(payload.nowPlaying);
          }
          if (Array.isArray(payload.queue)) {
            setQueue(payload.queue);
          }
          if (payload.queueVersion !== undefined) {
            setQueueVersion(payload.queueVersion);
          }
          if (Array.isArray(payload.participants)) {
            setParticipants(payload.participants);
          }
          if (Array.isArray(payload.chatHistory) && payload.chatHistory.length > 0) {
            // Normalize chat history messages while preserving existing messages on empty reconnect snapshots
            const formatted = payload.chatHistory.map((m) => ({
              id: m.id || m.messageId,
              messageId: m.id || m.messageId,
              userId: m.userId,
              displayName: m.displayName || m.userId,
              body: m.body,
              sentimentBucket: normalizeSentimentBucket(m.sentimentBucket),
              tsSeconds: m.tsSeconds,
              createdAt: m.createdAt,
              reactions: m.reactions || {},
            }));
            setChatMessages((prev) => {
              const seen = new Set(formatted.map((m) => m.messageId || m.id));
              const merged = [
                ...formatted,
                ...prev.filter((m) => !seen.has(m.messageId || m.id)),
              ];
              return merged.length > MAX_CHAT_MESSAGES
                ? merged.slice(-MAX_CHAT_MESSAGES)
                : merged;
            });
          }
          if (Array.isArray(payload.aiAnnouncements)) {
            const normalizedAnnouncements = payload.aiAnnouncements
              .filter((a) => a && typeof a.text === 'string' && a.text.trim())
              .map((a, idx) => {
                const ts =
                  typeof a.ts === 'number' && Number.isFinite(a.ts)
                    ? a.ts
                    : a.createdAt
                    ? Date.parse(a.createdAt) || Date.now()
                    : Date.now();
                const text = a.text.trim();
                const relatedTrackId = a.relatedTrackId || null;
                return {
                  id: a.id || a.announcementId || `ai_${ts}_${relatedTrackId || 'track'}_${idx}`,
                  text,
                  relatedTrackId,
                  sourceEvents: Array.isArray(a.sourceEvents)
                    ? a.sourceEvents.filter((e) => typeof e === 'string' && e.trim())
                    : [],
                  ts,
                  createdAt: a.createdAt || new Date(ts).toISOString(),
                };
              })
              .slice(-MAX_AI_ANNOUNCEMENTS);
            setAiAnnouncements(normalizedAnnouncements);
          }
          if (payload.soundclash) {
            setSoundclash(payload.soundclash);
          }
          if (payload.sentiment && typeof payload.sentiment === 'object') {
            const snapshotTs =
              typeof parsed.ts === 'number' && Number.isFinite(parsed.ts)
                ? parsed.ts
                : Date.now();
            setSentiment((prev) =>
              normalizeSentimentPayload(payload.sentiment, prev, snapshotTs, {
                isLiveUpdate: false,
              })
            );
          }
          if (payload.hostStatus) {
            setHostStatus((prev) => ({
              ...prev,
              status: payload.hostStatus,
              mutationsFrozen: payload.hostStatus === 'host_disconnected',
            }));
          }
          break;
        }

        case 'lounge.queue.update': {
          // Guard against stale out-of-order queue updates
          const incomingVersion = payload.version ?? 0;
          if (incomingVersion >= queueVersionRef.current) {
            setQueueVersion(incomingVersion);
            if (Array.isArray(payload.queue)) {
              setQueue(payload.queue);
            }
            if (payload.nowPlaying !== undefined) {
              setNowPlaying(payload.nowPlaying);
            }
          }
          break;
        }

        case 'lounge.presence.update': {
          const { participantId, action, participantCount, displayName } = payload;
          setParticipants((prev) => {
            if (action === 'left') {
              return prev.filter((p) => p.userId !== participantId);
            }
            if (action === 'joined') {
              const existingIdx = prev.findIndex((p) => p.userId === participantId);
              if (existingIdx >= 0) {
                return prev;
              }
              return [
                ...prev,
                {
                  userId: participantId,
                  displayName: displayName || participantId,
                  role: payload.role || 'listener',
                  isMuted: Boolean(payload.isMuted),
                  joinedAt: new Date().toISOString(),
                },
              ];
            }
            return prev;
          });
          break;
        }

        case 'lounge.chat.message': {
          const newMsg = {
            id: payload.messageId || `msg_${Date.now()}`,
            messageId: payload.messageId,
            userId: payload.userId,
            displayName: payload.displayName || payload.userId,
            body: payload.body,
            sentimentBucket: normalizeSentimentBucket(payload.sentimentBucket),
            tsSeconds: payload.tsSeconds,
            createdAt: payload.createdAt || new Date().toISOString(),
            reactions: {},
          };
          setChatMessages((prev) => {
            // Deduplicate by messageId
            if (prev.some((m) => m.messageId === newMsg.messageId)) {
              return prev;
            }
            const next = [...prev, newMsg];
            return next.length > MAX_CHAT_MESSAGES
              ? next.slice(-MAX_CHAT_MESSAGES)
              : next;
          });
          // Remove from typing if this user sent a message
          removeTypingUser(payload.userId);
          break;
        }

        case 'lounge.sentiment.score': {
          if (payload && typeof payload === 'object') {
            const eventTs =
              typeof parsed.ts === 'number' && Number.isFinite(parsed.ts)
                ? parsed.ts
                : Date.now();
            setSentiment((prev) =>
              normalizeSentimentPayload(payload, prev, eventTs, {
                isLiveUpdate: true,
              })
            );
          }
          break;
        }

        case 'lounge.chat.typing': {
          const { userId, displayName, isTyping, action } = payload;
          if (isTyping === true || action === 'started') {
            addTypingUser({ userId, displayName });
          } else {
            removeTypingUser(userId);
          }
          break;
        }

        case 'lounge.chat.reaction': {
          const { messageId, userId, emoji, action } = payload;
          setChatMessages((prev) =>
            prev.map((msg) => {
              if (msg.messageId !== messageId) {
                return msg;
              }
              const currentReactions = { ...(msg.reactions || {}) };
              const userList = Array.isArray(currentReactions[emoji])
                ? [...currentReactions[emoji]]
                : [];

              if (action === 'add') {
                if (!userList.includes(userId)) {
                  userList.push(userId);
                }
              } else if (action === 'remove') {
                const idx = userList.indexOf(userId);
                if (idx >= 0) {
                  userList.splice(idx, 1);
                }
              }

              if (userList.length === 0) {
                delete currentReactions[emoji];
              } else {
                currentReactions[emoji] = userList;
              }

              return { ...msg, reactions: currentReactions };
            })
          );
          break;
        }

        case 'lounge.host.status': {
          const { status, activeHostUserId, mutationsFrozen } = payload;
          setHostStatus({
            status: status || 'connected',
            activeHostUserId: activeHostUserId || null,
            mutationsFrozen: Boolean(mutationsFrozen),
          });
          break;
        }

        case 'lounge.ai.dj_announcement': {
          const text = typeof payload.text === 'string' ? payload.text.trim() : '';
          if (!text) {
            break;
          }
          const relatedTrackId = payload.relatedTrackId || null;
          const sourceEvents = Array.isArray(payload.sourceEvents)
            ? payload.sourceEvents.filter((e) => typeof e === 'string' && e.trim())
            : [];
          const ts =
            typeof parsed.ts === 'number' && Number.isFinite(parsed.ts)
              ? parsed.ts
              : Date.now();
          const announcementId =
            payload.announcementId ||
            payload.id ||
            `ai_${ts}_${relatedTrackId || 'track'}_${text.slice(0, 32)}`;

          const entry = {
            id: announcementId,
            text,
            relatedTrackId,
            sourceEvents,
            ts,
            createdAt: new Date(ts).toISOString(),
          };

          setAiAnnouncements((prev) => {
            if (prev.some((item) => item.id === entry.id)) {
              return prev;
            }
            const next = [...prev, entry];
            return next.length > MAX_AI_ANNOUNCEMENTS
              ? next.slice(-MAX_AI_ANNOUNCEMENTS)
              : next;
          });
          break;
        }

        case 'lounge.sync.pong': {
          if (payload.clientSentAt) {
            const calculatedLatency = Math.max(0, Date.now() - payload.clientSentAt);
            setLatencyMs(calculatedLatency);
          }
          break;
        }

        case 'lounge.error': {
          setLastError({
            code: payload.code || 'UNKNOWN_ERROR',
            message: payload.message || 'An error occurred on the WebSocket gateway',
          });
          break;
        }

        default:
          break;
      }
    },
    [addTypingUser, removeTypingUser]
  );

  // --------------------------------------------------------------------------
  // Connection Lifecycle Manager
  // --------------------------------------------------------------------------
  const connect = useCallback(() => {
    if (!loungeId || isUnmountedRef.current) {
      return;
    }

    const WSClass = webSocketClassRef.current;
    if (!WSClass) {
      return;
    }

    const token = tokenProviderRef.current ? tokenProviderRef.current() : null;
    if (!token) {
      setConnectionStatus('error');
      setLastError({ code: 'AUTH_REQUIRED', message: 'No access token available for WebSocket connection' });
      return;
    }

    const url = getWebSocketUrl(loungeId, token);
    setConnectionStatus((prev) => (prev === 'idle' ? 'connecting' : 'reconnecting'));

    try {
      const ws = new WSClass(url);
      socketRef.current = ws;

      ws.onopen = () => {
        if (isUnmountedRef.current) {
          ws.close(1000, 'Unmounted');
          return;
        }
        setConnectionStatus('connected');
        setLastError(null);
        reconnectStartTimeRef.current = null;
        reconnectDelayRef.current = RECONNECT_INITIAL_DELAY_MS;

        // Start periodic sync ping
        if (pingIntervalRef.current) clearInterval(pingIntervalRef.current);
        const interval = pingIntervalMsRef.current || PING_INTERVAL_MS;
        pingIntervalRef.current = setInterval(() => {
          if (ws.readyState === 1 /* OPEN */) {
            ws.send(makeWsEnvelope('lounge.sync.ping', loungeId, { clientSentAt: Date.now() }));
          }
        }, interval);
      };

      ws.onmessage = (evt) => {
        if (!isUnmountedRef.current) {
          handleIncomingMessage(evt.data);
        }
      };

      ws.onerror = (err) => {
        if (!isUnmountedRef.current) {
          setLastError({ code: 'SOCKET_ERROR', message: err?.message || 'WebSocket error encountered' });
        }
      };

      ws.onclose = (evt) => {
        if (pingIntervalRef.current) {
          clearInterval(pingIntervalRef.current);
          pingIntervalRef.current = null;
        }

        if (isUnmountedRef.current) {
          return;
        }

        // Terminal close codes: do NOT retry
        if (TERMINAL_CLOSE_CODES.has(evt.code)) {
          setConnectionStatus('error');
          setLastError({
            code: `TERMINAL_CLOSE_${evt.code}`,
            message: evt.reason || `Connection terminated by server (code ${evt.code})`,
          });
          return;
        }

        // Normal voluntary closure
        if (evt.code === 1000) {
          setConnectionStatus('disconnected');
          return;
        }

        // Handle exponential backoff within grace window (REQ-078)
        if (!reconnectStartTimeRef.current) {
          reconnectStartTimeRef.current = Date.now();
        }

        const graceWindow = reconnectGraceMsRef.current || RECONNECT_GRACE_WINDOW_MS;
        const elapsedMs = Date.now() - reconnectStartTimeRef.current;
        if (elapsedMs < graceWindow) {
          setConnectionStatus('reconnecting');
          const delay = reconnectDelayRef.current;
          reconnectDelayRef.current = Math.min(reconnectDelayRef.current * 2, RECONNECT_MAX_DELAY_MS);

          reconnectTimeoutRef.current = setTimeout(() => {
            if (!isUnmountedRef.current) {
              const currentElapsed = Date.now() - (reconnectStartTimeRef.current || Date.now());
              if (currentElapsed >= graceWindow) {
                setConnectionStatus('disconnected');
                setLastError({
                  code: 'RECONNECT_TIMEOUT',
                  message: `Connection lost. Reconnect grace period (${Math.round(graceWindow / 1000)}s) exceeded.`,
                });
                return;
              }
              connect();
            }
          }, delay);
        } else {
          setConnectionStatus('disconnected');
          setLastError({
            code: 'RECONNECT_TIMEOUT',
            message: `Connection lost. Reconnect grace period (${Math.round(graceWindow / 1000)}s) exceeded.`,
          });
        }
      };
    } catch (err) {
      setConnectionStatus('error');
      setLastError({ code: 'CONNECTION_FAILED', message: err.message || 'Failed to initialize WebSocket' });
    }
  }, [loungeId, handleIncomingMessage]);

  const disconnect = useCallback(() => {
    if (reconnectTimeoutRef.current) {
      clearTimeout(reconnectTimeoutRef.current);
      reconnectTimeoutRef.current = null;
    }
    if (pingIntervalRef.current) {
      clearInterval(pingIntervalRef.current);
      pingIntervalRef.current = null;
    }
    if (socketRef.current) {
      socketRef.current.close(1000, 'User disconnect');
      socketRef.current = null;
    }
    setConnectionStatus('disconnected');
  }, []);

  // Reset lounge-scoped realtime streams when switching lounges
  useEffect(() => {
    setAiAnnouncements([]);
    setChatMessages([]);
    setTypingUsers([]);
    setSentiment({ ...DEFAULT_SENTIMENT_STATE });
  }, [loungeId]);

  // Initialize connection on mount or loungeId change
  useEffect(() => {
    isUnmountedRef.current = false;

    if (autoConnect && loungeId) {
      connect();
    }

    return () => {
      isUnmountedRef.current = true;
      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current);
        reconnectTimeoutRef.current = null;
      }
      if (pingIntervalRef.current) {
        clearInterval(pingIntervalRef.current);
        pingIntervalRef.current = null;
      }
      typingTimeoutsRef.current.forEach((timeoutId) => clearTimeout(timeoutId));
      typingTimeoutsRef.current.clear();
      if (socketRef.current) {
        socketRef.current.close(1000, 'Component unmount');
        socketRef.current = null;
      }
    };
  }, [autoConnect, loungeId, connect]);

  return {
    connectionStatus,
    latencyMs,
    lastError,
    nowPlaying,
    queue,
    queueVersion,
    participants,
    chatMessages,
    aiAnnouncements,
    typingUsers,
    soundclash,
    sentiment,
    hostStatus,
    voteTrack,
    sendChatMessage,
    sendTyping,
    sendReaction,
    sendPing,
    connect,
    disconnect,
  };
}

export default useLoungeWebSocket;
