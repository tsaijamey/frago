import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Check, Loader2, Quote, Shield, X } from 'lucide-react';
import { activityTs, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { FriendSessionSnippetResponse } from '@/api/whisper';
import { resolveWhisperErrorText } from './whisperUtils';

export interface AttachedSessionQuote {
  session_id: string;
  session_title: string;
  text: string;
}

export interface QuoteSnippetModalProps {
  open: boolean;
  sessions: WorkbenchSession[];
  fetchSnippet: (sessionId: string, turns?: number) => Promise<FriendSessionSnippetResponse>;
  onClose: () => void;
  onAttach: (quote: AttachedSessionQuote) => void;
}

export default function QuoteSnippetModal({
  open,
  sessions,
  fetchSnippet,
  onClose,
  onAttach,
}: QuoteSnippetModalProps) {
  const { t } = useTranslation();
  const sortedSessions = useMemo(
    () => [...sessions].sort((a, b) => activityTs(b) - activityTs(a)).slice(0, 40),
    [sessions]
  );

  const [selectedId, setSelectedId] = useState('');
  const [snippetTitle, setSnippetTitle] = useState('');
  const [draftText, setDraftText] = useState('');
  const [turnsIncluded, setTurnsIncluded] = useState(0);
  const [redactedCount, setRedactedCount] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    if (!selectedId && sortedSessions.length > 0) {
      setSelectedId(sortedSessions[0].session_id);
    }
  }, [open, selectedId, sortedSessions]);

  useEffect(() => {
    if (!open || !selectedId) return;
    let active = true;
    setLoading(true);
    setError(null);
    void fetchSnippet(selectedId, 3)
      .then((res) => {
        if (!active) return;
        setSnippetTitle(res.title || '');
        setDraftText(res.snippet_text);
        setTurnsIncluded(res.turns_included);
        setRedactedCount(res.redacted_count);
      })
      .catch((err) => {
        if (!active) return;
        setError(resolveWhisperErrorText(err, t));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [open, selectedId, fetchSnippet, t]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const currentSession = sortedSessions.find((s) => s.session_id === selectedId);
  const resolvedTitle = snippetTitle || currentSession?.title || selectedId;

  const handleAttach = () => {
    const cleaned = draftText.trim();
    if (!cleaned || !selectedId) return;
    onAttach({
      session_id: selectedId,
      session_title: resolvedTitle,
      text: cleaned,
    });
  };

  return createPortal(
    <div
      className="wh-modal-mask"
      data-testid="fr-quote-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="wh-modal" role="dialog" aria-modal="true" aria-labelledby="fr-quote-title">
        <div className="wh-modal-hd">
          <h3 id="fr-quote-title">
            <Quote size={15} strokeWidth={1.6} />
            {t('whisper.quote.title')}
          </h3>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            aria-label={t('whisper.common.close')}
            onClick={onClose}
          >
            <X size={14} strokeWidth={1.6} />
          </button>
        </div>

        <div className="wh-modal-bd">
          {sortedSessions.length === 0 ? (
            <div className="wh-inline-hint">{t('whisper.quote.emptySessions')}</div>
          ) : (
            <>
              <div className="wh-field">
                <label htmlFor="fr-quote-session-select">
                  <span>{t('whisper.quote.step1Label')}</span>
                </label>
                <select
                  id="fr-quote-session-select"
                  data-testid="fr-quote-session-select"
                  className="wh-select"
                  value={selectedId}
                  onChange={(e) => setSelectedId(e.target.value)}
                >
                  {sortedSessions.map((s) => (
                    <option key={s.session_id} value={s.session_id}>
                      {s.title || s.session_id}
                    </option>
                  ))}
                </select>
              </div>

              {loading ? (
                <div className="wh-inline-hint" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <Loader2 size={13} className="cs-spin" />
                  <span>{t('whisper.quote.loadingSnippet')}</span>
                </div>
              ) : error ? (
                <div className="wh-inline-err" data-testid="fr-quote-error">
                  <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
                  <span>{error}</span>
                </div>
              ) : (
                <div className="wh-banner is-ok" data-testid="fr-quote-redacted-notice">
                  <Shield size={15} strokeWidth={1.6} className="wh-banner-ico" />
                  <div className="wh-banner-body">
                    {t('whisper.quote.redactedNotice', {
                      turns: turnsIncluded,
                      redacted: redactedCount,
                    })}
                  </div>
                </div>
              )}

              <div className="wh-field">
                <label htmlFor="fr-quote-draft-ta">
                  <span>{t('whisper.quote.step2Label')}</span>
                </label>
                <textarea
                  id="fr-quote-draft-ta"
                  data-testid="fr-quote-draft-ta"
                  className="wh-textarea"
                  rows={5}
                  disabled={loading}
                  value={draftText}
                  onChange={(e) => setDraftText(e.target.value)}
                />
              </div>
            </>
          )}
        </div>

        <div className="wh-modal-ft">
          <button type="button" className="wh-btn wh-btn--lg" onClick={onClose}>
            {t('whisper.common.cancel')}
          </button>
          <button
            type="button"
            className="wh-btn wh-btn--primary wh-btn--lg"
            data-testid="fr-quote-insert-btn"
            disabled={loading || !draftText.trim() || !selectedId}
            onClick={handleAttach}
          >
            <Check size={14} strokeWidth={1.7} />
            {t('whisper.quote.insertBtn')}
          </button>
        </div>
      </div>
    </div>,
    document.body
  );
}
