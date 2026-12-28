import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Check, Loader2, X } from 'lucide-react';
import WhisperSessionBindSelector, { type WhisperBindMode } from './WhisperSessionBindSelector';
import { cleanInviteCiphertext, resolveWhisperErrorText } from './whisperUtils';

export interface WhisperJoinFormProps {
  busy: boolean;
  onCancel: () => void;
  onSubmit: (inviteToken: string, sessionId: string) => Promise<void>;
}

export default function WhisperJoinForm({ busy, onCancel, onSubmit }: WhisperJoinFormProps) {
  const { t } = useTranslation();
  const [rawToken, setRawToken] = useState('');
  const [bindMode, setBindMode] = useState<WhisperBindMode>('none');
  const [sessionId, setSessionId] = useState('');
  const [submitError, setSubmitError] = useState<string | null>(null);

  const cleaned = cleanInviteCiphertext(rawToken);
  const isInvalidPrefix = cleaned.length > 0 && !cleaned.startsWith('fgw1_');
  const canSubmit =
    cleaned.startsWith('fgw1_') &&
    cleaned.length >= 16 &&
    !busy &&
    (bindMode === 'none' || Boolean(sessionId));

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    setSubmitError(null);
    try {
      await onSubmit(cleaned, bindMode === 'session' ? sessionId : '');
      setRawToken('');
    } catch (err) {
      setSubmitError(resolveWhisperErrorText(err, t));
    }
  };

  return (
    <div className="wh-form-scroll" data-testid="wh-join-form">
      <form className="wh-card-box" onSubmit={handleSubmit}>
        <div className="wh-card-hd">
          <div>
            <h2>{t('whisper.join.title')}</h2>
            <p>{t('whisper.join.subtitle')}</p>
          </div>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            title={t('whisper.common.back')}
            aria-label={t('whisper.common.back')}
            onClick={onCancel}
          >
            <X size={14} strokeWidth={1.6} />
          </button>
        </div>

        <div className="wh-field">
          <label htmlFor="wh-join-token-input">
            <span>{t('whisper.join.tokenLabel')}</span>
          </label>
          <textarea
            id="wh-join-token-input"
            data-testid="wh-join-token-input"
            rows={3}
            className={`wh-textarea wh-mono ${isInvalidPrefix ? 'is-error' : ''}`}
            spellCheck={false}
            placeholder={t('whisper.join.tokenPlaceholder')}
            value={rawToken}
            onChange={(e) => {
              setRawToken(e.target.value);
              if (submitError) setSubmitError(null);
            }}
          />
          {isInvalidPrefix ? (
            <div className="wh-inline-warn" data-testid="wh-join-format-warn">
              <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
              <span>{t('whisper.join.invalidPrefixWarn')}</span>
            </div>
          ) : (
            <div className="wh-inline-hint">{t('whisper.join.trimHint')}</div>
          )}
        </div>

        <WhisperSessionBindSelector
          bindMode={bindMode}
          sessionId={sessionId}
          onChangeBindMode={setBindMode}
          onChangeSessionId={setSessionId}
          label={t('whisper.join.bindLabel')}
          testIdPrefix="wh-join"
          allowQuickCreate
        />

        {submitError ? (
          <div className="wh-inline-err" data-testid="wh-join-submit-error">
            <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
            <span>{submitError}</span>
          </div>
        ) : null}

        <div className="wh-card-foot">
          <button
            type="button"
            className="wh-btn wh-btn--lg"
            disabled={busy}
            onClick={onCancel}
          >
            {t('whisper.common.cancel')}
          </button>
          <button
            type="submit"
            className="wh-btn wh-btn--primary wh-btn--lg"
            data-testid="wh-join-submit-btn"
            disabled={!canSubmit}
          >
            {busy ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <Check size={14} strokeWidth={1.7} />
            )}
            {busy ? t('whisper.join.submitting') : t('whisper.join.submitBtn')}
          </button>
        </div>
      </form>
    </div>
  );
}
