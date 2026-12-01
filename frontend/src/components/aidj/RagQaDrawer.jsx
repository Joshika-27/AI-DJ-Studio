/**
 * AI DJ RAG-Grounded Q&A Drawer (Module 10 Frontend Slice B — REQ-037, REQ-040).
 *
 * Connects to POST /api/v1/lounges/{id}/ai/qa via the centralized httpClient
 * without creating any duplicate WebSocket connections.
 */

import React, { useCallback, useEffect, useRef, useState } from 'react';
import httpClient from '../../api/httpClient';

export const MAX_QA_QUESTION_LENGTH = 500;
const MAX_QA_HISTORY = 30;

export const SUGGESTED_QUESTIONS = [
  'Where is this sample from?',
  'Any trivia about this track?',
  'What BPM and Camelot key is this?',
];

const COLORS = {
  bgDeep: '#080D0B',
  bgCard: '#111916',
  borderSubtle: '#26332D',
  accentGreen: '#1ED760',
  accentAi: '#9B8AFB',
  accentAmber: '#F59E0B',
  accentDanger: '#EF4444',
  textPrimary: '#F8FAFC',
  textSecondary: '#94A3B8',
};

/**
 * Validates and normalizes a listener's Q&A question before sending to the API.
 */
export function validateQaQuestion(rawQuestion) {
  if (typeof rawQuestion !== 'string') {
    return { valid: false, cleaned: '', error: 'Please enter a question for the AI DJ.' };
  }
  const cleaned = rawQuestion.replace(/[ \t]+/g, ' ').trim();
  if (!cleaned) {
    return { valid: false, cleaned: '', error: 'Question cannot be empty.' };
  }
  if (cleaned.length > MAX_QA_QUESTION_LENGTH) {
    return {
      valid: false,
      cleaned,
      error: `Question cannot exceed ${MAX_QA_QUESTION_LENGTH} characters (${cleaned.length}/${MAX_QA_QUESTION_LENGTH}).`,
    };
  }
  return { valid: true, cleaned, error: null };
}

/**
 * Builds the exact request body expected by POST /api/v1/lounges/{id}/ai/qa (extra="forbid").
 */
export function buildQaRequestPayload(question, trackId = null) {
  const payload = { question };
  if (typeof trackId === 'string' && trackId.trim()) {
    payload.trackId = trackId.trim();
  }
  return payload;
}

/**
 * Formats an ISO-8601 timestamp or epoch ms into HH:MM:SS UTC safely.
 */
export function formatQaTimestamp(value) {
  if (value === null || value === undefined || value === '') {
    return null;
  }
  const date = typeof value === 'number' ? new Date(value) : new Date(String(value));
  if (Number.isNaN(date.getTime())) {
    return null;
  }
  const hh = String(date.getUTCHours()).padStart(2, '0');
  const mm = String(date.getUTCMinutes()).padStart(2, '0');
  const ss = String(date.getUTCSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss} UTC`;
}

/**
 * State and async submission controller for the RAG Q&A Drawer.
 * Handles duplicate-submission prevention, stale response guards, lounge/track changes, and retries.
 */
export function useRagQaController({
  loungeId,
  currentTrackId = null,
  availableTracks = [],
  loungeStatus = 'live',
  apiClient = httpClient,
  initialEntries = [],
} = {}) {
  const [question, setQuestion] = useState('');
  const [selectedTrackId, setSelectedTrackId] = useState(currentTrackId || '');
  const [entries, setEntries] = useState(() =>
    Array.isArray(initialEntries) ? initialEntries : []
  );
  const [submitting, setSubmitting] = useState(false);
  const [validationError, setValidationError] = useState(null);
  const [apiError, setApiError] = useState(null);
  const [lastFailedRequest, setLastFailedRequest] = useState(null);

  const inFlightRef = useRef(false);
  const requestSeqRef = useRef(0);
  const activeLoungeIdRef = useRef(loungeId);
  const hasManualTrackSelectionRef = useRef(false);
  const isEnded = String(loungeStatus || '').toLowerCase() === 'ended';

  // Reset all lounge-scoped state and invalidate in-flight requests when loungeId changes
  useEffect(() => {
    const previousLoungeId = activeLoungeIdRef.current;
    activeLoungeIdRef.current = loungeId;
    if (previousLoungeId !== loungeId) {
      requestSeqRef.current += 1;
      inFlightRef.current = false;
      hasManualTrackSelectionRef.current = false;
      setQuestion('');
      setSelectedTrackId(currentTrackId || '');
      setEntries([]);
      setSubmitting(false);
      setValidationError(null);
      setApiError(null);
      setLastFailedRequest(null);
    }
  }, [loungeId, currentTrackId]);

  // Keep selectedTrackId synced with currentTrackId unless the user manually chose another available track
  useEffect(() => {
    const availableIds = new Set(
      (Array.isArray(availableTracks) ? availableTracks : [])
        .map((t) => t && t.trackId)
        .filter(Boolean)
    );
    if (
      !hasManualTrackSelectionRef.current ||
      (selectedTrackId && availableIds.size > 0 && !availableIds.has(selectedTrackId))
    ) {
      hasManualTrackSelectionRef.current = false;
      setSelectedTrackId(currentTrackId || '');
    }
  }, [currentTrackId, availableTracks, selectedTrackId]);

  const handleQuestionChange = useCallback((nextValue) => {
    setQuestion(nextValue);
    setValidationError(null);
  }, []);

  const handleTrackChange = useCallback(
    (nextTrackId) => {
      const normalized = typeof nextTrackId === 'string' ? nextTrackId.trim() : '';
      hasManualTrackSelectionRef.current = Boolean(normalized && normalized !== (currentTrackId || ''));
      setSelectedTrackId(normalized);
      setApiError(null);
      setLastFailedRequest(null);
    },
    [currentTrackId]
  );

  const submitQuestion = useCallback(
    async (overrideQuestion = null, overrideTrackId = undefined) => {
      if (!loungeId || isEnded || inFlightRef.current) {
        return false;
      }

      const rawQ = overrideQuestion !== null ? overrideQuestion : question;
      const check = validateQaQuestion(rawQ);
      if (!check.valid) {
        setValidationError(check.error);
        return false;
      }

      const targetTrackId =
        overrideTrackId !== undefined
          ? overrideTrackId
          : selectedTrackId || currentTrackId || null;

      inFlightRef.current = true;
      const reqSeq = ++requestSeqRef.current;
      const reqLoungeId = loungeId;

      setSubmitting(true);
      setValidationError(null);
      setApiError(null);
      setLastFailedRequest(null);

      const payload = buildQaRequestPayload(check.cleaned, targetTrackId);

      try {
        const response = await apiClient.post(
          `/api/v1/lounges/${encodeURIComponent(reqLoungeId)}/ai/qa`,
          payload
        );

        // Guard against stale responses after lounge switch or newer request
        if (activeLoungeIdRef.current !== reqLoungeId || requestSeqRef.current !== reqSeq) {
          return false;
        }

        const rawSources = Array.isArray(response?.sourceEvents) ? response.sourceEvents : [];
        const uniqueSources = Array.from(
          new Set(rawSources.filter((id) => typeof id === 'string' && id.trim()))
        );

        const newEntry = {
          id: `qa_${reqSeq}_${Date.now()}`,
          question: check.cleaned,
          answer: typeof response?.answer === 'string' ? response.answer : '',
          trackId: response?.trackId || targetTrackId || '',
          sourceEvents: uniqueSources,
          grounded: Boolean(response?.grounded),
          generatedAt: response?.generatedAt || new Date().toISOString(),
        };

        setEntries((prev) => {
          const next = [newEntry, ...prev];
          return next.length > MAX_QA_HISTORY ? next.slice(0, MAX_QA_HISTORY) : next;
        });
        setQuestion('');
        return true;
      } catch (err) {
        if (activeLoungeIdRef.current !== reqLoungeId || requestSeqRef.current !== reqSeq) {
          return false;
        }
        setApiError(err?.message || 'Failed to get an answer from the AI DJ.');
        setLastFailedRequest({
          loungeId: reqLoungeId,
          question: check.cleaned,
          trackId: targetTrackId,
        });
        return false;
      } finally {
        if (requestSeqRef.current === reqSeq) {
          inFlightRef.current = false;
          setSubmitting(false);
        }
      }
    },
    [loungeId, isEnded, question, selectedTrackId, currentTrackId, apiClient]
  );

  const retryLastQuestion = useCallback(async () => {
    if (!lastFailedRequest || lastFailedRequest.loungeId !== loungeId) {
      return false;
    }
    return submitQuestion(lastFailedRequest.question, lastFailedRequest.trackId);
  }, [lastFailedRequest, loungeId, submitQuestion]);

  return {
    question,
    selectedTrackId,
    entries,
    submitting,
    validationError,
    apiError,
    lastFailedRequest,
    isEnded,
    handleQuestionChange,
    handleTrackChange,
    submitQuestion,
    retryLastQuestion,
  };
}

export default function RagQaDrawer({
  loungeId,
  currentTrackId = null,
  availableTracks = [],
  trackLookup = {},
  loungeStatus = 'live',
  isOpen: controlledIsOpen,
  onToggle = null,
  apiClient = httpClient,
  initialEntries = [],
  controllerOverride = null,
}) {
  const [uncontrolledOpen, setUncontrolledOpen] = useState(true);
  const isOpen = controlledIsOpen !== undefined ? controlledIsOpen : uncontrolledOpen;

  const internalController = useRagQaController({
    loungeId,
    currentTrackId,
    availableTracks,
    loungeStatus,
    apiClient,
    initialEntries,
  });
  const ctrl = controllerOverride || internalController;

  const handleToggle = () => {
    if (typeof onToggle === 'function') {
      onToggle(!isOpen);
    } else {
      setUncontrolledOpen((prev) => !prev);
    }
  };

  const handleFormSubmit = (evt) => {
    if (evt && typeof evt.preventDefault === 'function') {
      evt.preventDefault();
    }
    ctrl.submitQuestion();
  };

  const trackOptions = Array.isArray(availableTracks) ? availableTracks : [];
  const effectiveTargetId = ctrl.selectedTrackId || currentTrackId || '';
  const selectedTrackMeta = effectiveTargetId ? trackLookup?.[effectiveTargetId] : null;
  const charCount = (ctrl.question || '').length;
  const isSubmitDisabled = ctrl.submitting || ctrl.isEnded || !loungeId;

  return (
    <section
      className="card"
      aria-label="AI DJ Track Lore RAG Q&A Drawer"
      style={{
        background: COLORS.bgCard,
        border: `1px solid ${COLORS.borderSubtle}`,
        borderRadius: '12px',
        marginTop: '1.25rem',
        display: 'flex',
        flexDirection: 'column',
        gap: '0.9rem',
      }}
      data-testid="rag-qa-drawer"
    >
      {/* Drawer Header */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '0.6rem',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.55rem', flexWrap: 'wrap' }}>
          <span
            aria-hidden="true"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              width: '28px',
              height: '28px',
              borderRadius: '8px',
              background: 'rgba(155, 138, 251, 0.16)',
              border: '1px solid rgba(155, 138, 251, 0.45)',
              color: COLORS.accentAi,
              fontSize: '0.78rem',
              fontWeight: 800,
            }}
          >
            Q&A
          </span>
          <div>
            <h3 style={{ margin: 0, color: COLORS.textPrimary, fontSize: '1.05rem' }}>
              Ask the AI DJ (RAG Q&A)
            </h3>
            <div style={{ fontSize: '0.78rem', color: COLORS.textSecondary }}>
              Grounded answers strictly cited from ingested track metadata
            </div>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
          <span
            className="pill"
            style={{
              color: COLORS.accentAi,
              background: 'rgba(155, 138, 251, 0.1)',
              borderColor: 'rgba(155, 138, 251, 0.35)',
              fontSize: '0.72rem',
            }}
            data-testid="rag-qa-count-pill"
          >
            {ctrl.entries.length} {ctrl.entries.length === 1 ? 'Answer' : 'Answers'}
          </span>
          <button
            type="button"
            className="btn btn-secondary"
            aria-expanded={isOpen}
            aria-controls="rag-qa-drawer-body"
            onClick={handleToggle}
            style={{
              padding: '0.3rem 0.7rem',
              fontSize: '0.78rem',
              background: COLORS.bgDeep,
              borderColor: COLORS.borderSubtle,
              color: COLORS.textPrimary,
            }}
            data-testid="rag-qa-toggle-btn"
          >
            {isOpen ? 'Collapse' : 'Open Q&A'}
          </button>
        </div>
      </div>

      {isOpen && (
        <div
          id="rag-qa-drawer-body"
          style={{ display: 'flex', flexDirection: 'column', gap: '0.9rem' }}
          data-testid="rag-qa-body"
        >
          {/* Ended Lounge Notice */}
          {ctrl.isEnded && (
            <div
              role="status"
              style={{
                padding: '0.6rem 0.85rem',
                borderRadius: '8px',
                background: 'rgba(245, 158, 11, 0.12)',
                border: '1px solid rgba(245, 158, 11, 0.4)',
                color: '#FCD34D',
                fontSize: '0.82rem',
              }}
              data-testid="rag-qa-ended-notice"
            >
              This lounge has ended — AI DJ Q&A is closed.
            </div>
          )}

          {/* Question Form */}
          <form
            onSubmit={handleFormSubmit}
            style={{
              padding: '0.95rem',
              borderRadius: '10px',
              background: COLORS.bgDeep,
              border: `1px solid ${COLORS.borderSubtle}`,
              display: 'flex',
              flexDirection: 'column',
              gap: '0.7rem',
            }}
            data-testid="rag-qa-form"
          >
            {/* Target Track Selector */}
            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: '0.5rem',
              }}
            >
              <label
                htmlFor="rag-qa-track-select"
                style={{
                  fontSize: '0.8rem',
                  fontWeight: 600,
                  color: COLORS.textSecondary,
                }}
              >
                Target Track
              </label>
              {trackOptions.length > 0 ? (
                <select
                  id="rag-qa-track-select"
                  aria-label="Select track for AI DJ question"
                  value={ctrl.selectedTrackId}
                  onChange={(e) => ctrl.handleTrackChange(e.target.value)}
                  disabled={ctrl.submitting || ctrl.isEnded}
                  style={{
                    flex: '1 1 240px',
                    maxWidth: '420px',
                    background: COLORS.bgCard,
                    color: COLORS.textPrimary,
                    border: `1px solid ${COLORS.borderSubtle}`,
                    borderRadius: '6px',
                    padding: '0.4rem 0.65rem',
                    fontSize: '0.82rem',
                  }}
                  data-testid="rag-qa-track-select"
                >
                  {trackOptions.map((track) => {
                    const isNowPlaying = track.trackId === currentTrackId;
                    const label = track.title
                      ? `${track.title}${track.artist ? ` — ${track.artist}` : ''}`
                      : track.trackId;
                    return (
                      <option key={track.trackId} value={track.trackId}>
                        {isNowPlaying ? `Now Playing: ${label}` : `Next Up: ${label}`}
                      </option>
                    );
                  })}
                </select>
              ) : (
                <span
                  style={{ fontSize: '0.8rem', color: COLORS.textSecondary }}
                  data-testid="rag-qa-no-track-label"
                >
                  No active track selected
                </span>
              )}
            </div>

            {/* Question Input Row */}
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.55rem' }}>
              <label htmlFor="rag-qa-question-input" className="sr-only" style={{ position: 'absolute', width: '1px', height: '1px', overflow: 'hidden', clip: 'rect(0, 0, 0, 0)' }}>
                Ask the AI DJ a question about this track
              </label>
              <input
                id="rag-qa-question-input"
                type="text"
                value={ctrl.question}
                onChange={(e) => ctrl.handleQuestionChange(e.target.value)}
                disabled={ctrl.submitting || ctrl.isEnded}
                maxLength={MAX_QA_QUESTION_LENGTH + 50}
                placeholder={
                  selectedTrackMeta?.title
                    ? `Ask about '${selectedTrackMeta.title}' (samples, trivia, BPM, key)...`
                    : 'Ask about sample origins, studio trivia, BPM, or Camelot key...'
                }
                aria-invalid={Boolean(ctrl.validationError)}
                style={{
                  flex: '1 1 260px',
                  background: COLORS.bgCard,
                  color: COLORS.textPrimary,
                  border: ctrl.validationError
                    ? `1px solid ${COLORS.accentDanger}`
                    : `1px solid ${COLORS.borderSubtle}`,
                  borderRadius: '8px',
                  padding: '0.6rem 0.8rem',
                  fontSize: '0.88rem',
                }}
                data-testid="rag-qa-input"
              />
              <button
                type="submit"
                disabled={isSubmitDisabled}
                style={{
                  padding: '0.6rem 1.1rem',
                  borderRadius: '8px',
                  border: 'none',
                  background: isSubmitDisabled ? '#1D2B24' : COLORS.accentGreen,
                  color: isSubmitDisabled ? COLORS.textSecondary : '#06100B',
                  fontWeight: 700,
                  fontSize: '0.86rem',
                  cursor: isSubmitDisabled ? 'not-allowed' : 'pointer',
                  whiteSpace: 'nowrap',
                }}
                data-testid="rag-qa-submit-btn"
              >
                {ctrl.submitting ? 'Asking AI DJ...' : 'Ask AI DJ'}
              </button>
            </div>

            {/* Suggested Prompts & Character Counter */}
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                flexWrap: 'wrap',
                gap: '0.45rem',
              }}
            >
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem' }}>
                {SUGGESTED_QUESTIONS.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    disabled={isSubmitDisabled}
                    onClick={() => ctrl.submitQuestion(prompt)}
                    style={{
                      background: 'rgba(155, 138, 251, 0.1)',
                      border: '1px solid rgba(155, 138, 251, 0.3)',
                      borderRadius: '999px',
                      color: COLORS.accentAi,
                      fontSize: '0.73rem',
                      padding: '0.2rem 0.6rem',
                      cursor: isSubmitDisabled ? 'not-allowed' : 'pointer',
                      opacity: isSubmitDisabled ? 0.5 : 1,
                    }}
                    data-testid="rag-qa-suggested-btn"
                  >
                    {prompt}
                  </button>
                ))}
              </div>
              <span
                style={{
                  fontFamily: 'monospace',
                  fontSize: '0.72rem',
                  color:
                    charCount > MAX_QA_QUESTION_LENGTH ? COLORS.accentDanger : COLORS.textSecondary,
                }}
                data-testid="rag-qa-char-count"
              >
                {charCount}/{MAX_QA_QUESTION_LENGTH}
              </span>
            </div>

            {/* Validation Error */}
            {ctrl.validationError && (
              <div
                role="alert"
                style={{
                  color: '#FCA5A5',
                  fontSize: '0.8rem',
                }}
                data-testid="rag-qa-validation-error"
              >
                {ctrl.validationError}
              </div>
            )}
          </form>

          {/* Loading Indicator */}
          {ctrl.submitting && (
            <div
              role="status"
              aria-live="polite"
              style={{
                padding: '0.75rem 0.9rem',
                borderRadius: '8px',
                background: 'rgba(155, 138, 251, 0.1)',
                border: '1px solid rgba(155, 138, 251, 0.35)',
                color: COLORS.accentAi,
                fontSize: '0.84rem',
              }}
              data-testid="rag-qa-loading"
            >
              Consulting track lore &amp; ingested metadata...
            </div>
          )}

          {/* API Error Banner with Retry */}
          {ctrl.apiError && (
            <div
              role="alert"
              style={{
                padding: '0.7rem 0.9rem',
                borderRadius: '8px',
                background: 'rgba(239, 68, 68, 0.12)',
                border: '1px solid rgba(239, 68, 68, 0.4)',
                color: '#FCA5A5',
                fontSize: '0.82rem',
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                flexWrap: 'wrap',
                gap: '0.5rem',
              }}
              data-testid="rag-qa-error"
            >
              <span>{ctrl.apiError}</span>
              {ctrl.lastFailedRequest && ctrl.lastFailedRequest.loungeId === loungeId && (
                <button
                  type="button"
                  disabled={ctrl.submitting || ctrl.isEnded}
                  onClick={ctrl.retryLastQuestion}
                  style={{
                    background: 'transparent',
                    border: `1px solid ${COLORS.accentGreen}`,
                    borderRadius: '6px',
                    color: COLORS.accentGreen,
                    cursor: ctrl.submitting ? 'not-allowed' : 'pointer',
                    fontSize: '0.76rem',
                    fontWeight: 700,
                    padding: '0.22rem 0.6rem',
                  }}
                  data-testid="rag-qa-retry-btn"
                >
                  Retry
                </button>
              )}
            </div>
          )}

          {/* Answers List / Empty State */}
          {ctrl.entries.length === 0 ? (
            <div
              style={{
                padding: '1.15rem',
                borderRadius: '10px',
                background: COLORS.bgDeep,
                border: `1px dashed ${COLORS.borderSubtle}`,
                color: COLORS.textSecondary,
                fontSize: '0.85rem',
              }}
              data-testid="rag-qa-empty"
            >
              No questions asked yet. Ask about a track&apos;s sample origin, production trivia,
              glossary terms, BPM, or Camelot key for a grounded AI DJ response.
            </div>
          ) : (
            <div
              role="log"
              aria-live="polite"
              style={{
                display: 'flex',
                flexDirection: 'column',
                gap: '0.7rem',
                maxHeight: '380px',
                overflowY: 'auto',
              }}
              data-testid="rag-qa-list"
            >
              {ctrl.entries.map((entry, idx) => {
                const formattedTime = formatQaTimestamp(entry.generatedAt);
                const meta = entry.trackId ? trackLookup?.[entry.trackId] : null;
                const trackLabel = meta?.title
                  ? `${meta.title}${meta.artist ? ` — ${meta.artist}` : ''}`
                  : entry.trackId;
                const citations = Array.isArray(entry.sourceEvents) ? entry.sourceEvents : [];

                return (
                  <article
                    key={entry.id || `qa_${idx}`}
                    style={{
                      padding: '0.85rem 1rem',
                      borderRadius: '10px',
                      background: COLORS.bgDeep,
                      border: entry.grounded
                        ? '1px solid rgba(155, 138, 251, 0.4)'
                        : '1px solid rgba(245, 158, 11, 0.4)',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: '0.5rem',
                    }}
                    data-testid={`rag-qa-entry-${idx}`}
                  >
                    {/* Header: Grounded Badge & Timestamp */}
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        flexWrap: 'wrap',
                        gap: '0.45rem',
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
                        {entry.grounded ? (
                          <span
                            className="pill"
                            style={{
                              fontSize: '0.7rem',
                              fontWeight: 700,
                              color: COLORS.accentGreen,
                              background: 'rgba(30, 215, 96, 0.12)',
                              borderColor: 'rgba(30, 215, 96, 0.35)',
                            }}
                            data-testid={`rag-qa-grounded-badge-${idx}`}
                          >
                            ✓ GROUNDED
                          </span>
                        ) : (
                          <span
                            className="pill"
                            style={{
                              fontSize: '0.7rem',
                              fontWeight: 700,
                              color: COLORS.accentAmber,
                              background: 'rgba(245, 158, 11, 0.14)',
                              borderColor: 'rgba(245, 158, 11, 0.4)',
                            }}
                            data-testid={`rag-qa-ungrounded-badge-${idx}`}
                          >
                            ⚠ UNGROUNDED / NO METADATA
                          </span>
                        )}
                        {trackLabel && (
                          <span
                            className="pill"
                            style={{
                              fontSize: '0.72rem',
                              color: COLORS.textSecondary,
                              borderColor: COLORS.borderSubtle,
                            }}
                            data-testid={`rag-qa-entry-track-${idx}`}
                          >
                            ♪ {trackLabel}
                          </span>
                        )}
                      </div>

                      {formattedTime && (
                        <time
                          dateTime={entry.generatedAt || undefined}
                          style={{
                            fontFamily: 'monospace',
                            fontSize: '0.72rem',
                            color: COLORS.textSecondary,
                          }}
                          data-testid={`rag-qa-entry-time-${idx}`}
                        >
                          {formattedTime}
                        </time>
                      )}
                    </div>

                    {/* Question */}
                    <div
                      style={{
                        fontSize: '0.82rem',
                        color: COLORS.textSecondary,
                        wordBreak: 'break-word',
                      }}
                      data-testid={`rag-qa-entry-question-${idx}`}
                    >
                      <strong style={{ color: COLORS.textPrimary }}>Q:</strong> {entry.question}
                    </div>

                    {/* Answer */}
                    <p
                      style={{
                        margin: 0,
                        fontSize: '0.9rem',
                        color: COLORS.textPrimary,
                        lineHeight: 1.5,
                        wordBreak: 'break-word',
                      }}
                      data-testid={`rag-qa-entry-answer-${idx}`}
                    >
                      {entry.answer}
                    </p>

                    {/* Citations Footer */}
                    <div
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        alignItems: 'center',
                        gap: '0.4rem',
                        paddingTop: '0.15rem',
                      }}
                    >
                      {citations.length > 0 ? (
                        citations.map((evtId) => (
                          <span
                            key={evtId}
                            className="pill"
                            style={{
                              fontFamily: 'monospace',
                              fontSize: '0.7rem',
                              color: COLORS.accentAi,
                              background: 'rgba(155, 138, 251, 0.14)',
                              borderColor: 'rgba(155, 138, 251, 0.35)',
                            }}
                            title={`Grounded timeline event citation: ${evtId}`}
                            data-testid={`rag-qa-citation-${evtId}`}
                          >
                            {evtId}
                          </span>
                        ))
                      ) : entry.grounded ? (
                        <span
                          className="pill"
                          style={{
                            fontSize: '0.7rem',
                            color: COLORS.accentAi,
                            background: 'rgba(155, 138, 251, 0.08)',
                            borderColor: 'rgba(155, 138, 251, 0.25)',
                          }}
                          data-testid={`rag-qa-profile-citation-${idx}`}
                        >
                          Track Profile Metadata
                        </span>
                      ) : (
                        <span
                          style={{
                            fontSize: '0.74rem',
                            color: COLORS.textSecondary,
                          }}
                          data-testid={`rag-qa-no-citations-${idx}`}
                        >
                          No matching timeline citations
                        </span>
                      )}
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
