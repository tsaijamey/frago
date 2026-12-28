import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Loader2, Lock, X } from 'lucide-react';
import WhisperSessionBindSelector, { type WhisperBindMode } from './WhisperSessionBindSelector';
import { cleanExpectedPeer, resolveWhisperErrorText } from './whisperUtils';

const TTL_OPTIONS = [
  { seconds: 3600, labelKey: 'whisper.open.ttl1h' },
  { seconds: 86400, labelKey: 'whisper.open.ttl24h' },
  { seconds: 604800, labelKey: 'whisper.open.ttl7d' },
] as const;

export interface WhisperOpenFormProps {
  busy: boolean;
  onCancel: () => void;
  onSubmit: (params: {
    session_id: string;
    expected_peer: string;
    ttl_seconds: number;
  }) => Promise<void>;
}

export default function WhisperOpenForm({ busy, onCancel, onSubmit }: WhisperOpenFormProps) {
  const { t } = useTranslation();
  const [bindMode, setBindMode] = useState<WhisperBindMode>('none');
  const [sessionId, setSessionId] = useState('');
  const [expectedPeer, setExpectedPeer] = useState('');
  const [ttlSeconds, setTtlSeconds] = useState<number>(86400);
  const [error, setError] = useState<string | null>(null);

  const cleanedPeer = cleanExpectedPeer(expectedPeer);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setError(null);
    try {
      await onSubmit({
        session_id: bindMode === 'session' ? sessionId : '',
        expected_peer: cleanedPeer,
        ttl_seconds: ttlSeconds,
      });
    } catch (err) {
      setError(resolveWhisperErrorText(err, t));
    }
  };

  return (
    <div className="wh-form-scroll" data-testid="wh-open-form">
      <form className="wh-card-box" onSubmit={handleSubmit}>
        <div className="wh-card-hd">
          <div>
            <h2>{t('whisper.open.title')}</h2>
            <p>{t('whisper.open.subtitle')}</p>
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

        <WhisperSessionBindSelector
          bindMode={bindMode}
          sessionId={sessionId}
          onChangeBindMode={setBindMode}
          onChangeSessionId={setSessionId}
          label={t('whisper.open.step1Label')}
          testIdPrefix="wh-open"
          allowQuickCreate
        />

        <div className="wh-field">
          <label htmlFor="wh-peer-input">
            <span>{t('whisper.open.step2Label')}</span>
          </label>
          <input
            id="wh-peer-input"
            data-testid="wh-open-peer-input"
            className="wh-input wh-mono"
            type="text"
            autoComplete="off"
            spellCheck={false}
            placeholder={t('whisper.open.peerPlaceholder')}
            value={expectedPeer}
            onChange={(e) => setExpectedPeer(e.target.value)}
          />
          <div className="wh-inline-hint" data-testid="wh-open-peer-hint">
            {cleanedPeer ? (
              <>
                <b>{t('whisper.open.lockedModePrefix')}</b>
                {t('whisper.open.lockedModeDesc', { peer: cleanedPeer })}
              </>
            ) : (
              <>
                <b>{t('whisper.open.verifyModePrefix')}</b>
                {t('whisper.open.verifyModeDesc')}
              </>
            )}
          </div>
        </div>

        <div className="wh-field">
          <label>
            <span>{t('whisper.open.step3Label')}</span>
          </label>
          <div className="wh-ttl-row">
            {TTL_OPTIONS.map((opt) => (
              <button
                key={opt.seconds}
                type="button"
                className={`wh-ttl-pill ${ttlSeconds === opt.seconds ? 'on' : ''}`}
                data-testid={`wh-ttl-${opt.seconds}`}
                aria-pressed={ttlSeconds === opt.seconds}
                onClick={() => setTtlSeconds(opt.seconds)}
              >
                {t(opt.labelKey)}
              </button>
            ))}
          </div>
        </div>

        {error ? (
          <div className="wh-inline-err" data-testid="wh-open-error">
            <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
            <span>{error}</span>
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
            data-testid="wh-open-submit-btn"
            disabled={busy || (bindMode === 'session' && !sessionId)}
          >
            {busy ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <Lock size={14} strokeWidth={1.6} />
            )}
            {busy ? t('whisper.open.submitting') : t('whisper.open.submitBtn')}
          </button>
        </div>
      </form>
    </div>
  );
}
