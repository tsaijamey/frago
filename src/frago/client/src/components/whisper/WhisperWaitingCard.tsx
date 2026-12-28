import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, Loader2, RefreshCw } from 'lucide-react';
import type { WhisperChannelProjection } from '@/ontology/readonlyProjection';
import { copyTextWithFallback, formatSasCode } from './whisperUtils';

export interface WhisperWaitingCardProps {
  channel: WhisperChannelProjection;
  syncing: boolean;
  onCopiedSas: () => void;
  onCheckConnection: () => void;
}

export default function WhisperWaitingCard({
  channel,
  syncing,
  onCopiedSas,
  onCheckConnection,
}: WhisperWaitingCardProps) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);

  const formattedCode = formatSasCode(channel.sas_code);

  const handleCopySas = async () => {
    if (!channel.sas_code) return;
    const ok = await copyTextWithFallback(formattedCode);
    if (ok) {
      setCopied(true);
      onCopiedSas();
      window.setTimeout(() => setCopied(false), 2000);
    }
  };

  return (
    <div className="wh-form-scroll" data-testid="wh-waiting-view">
      <div className="wh-card-box">
        <div className="wh-card-hd">
          <div>
            <h2>
              {t('whisper.waiting.title', { peer: channel.peer_login || 'peer' })}
            </h2>
            <p>{t('whisper.waiting.subtitle')}</p>
          </div>
          <span className="wh-tag is-amber">{t('whisper.state.pendingActivation')}</span>
        </div>

        <div className="wh-sas-panel" data-testid="wh-waiting-sas-panel">
          <span className="wh-sas-lbl">{t('whisper.waiting.sasLabel')}</span>
          <div className="wh-sas-code" data-testid="wh-waiting-sas-code">
            {formattedCode}
          </div>
          <div>
            <button
              type="button"
              className="wh-btn"
              data-testid="wh-copy-sas-btn"
              disabled={!channel.sas_code}
              onClick={() => void handleCopySas()}
            >
              {copied ? <Check size={13} strokeWidth={1.7} /> : <Copy size={13} strokeWidth={1.6} />}
              {copied ? t('whisper.waiting.copiedSasBtn') : t('whisper.waiting.copySasBtn')}
            </button>
          </div>
          <p className="wh-sas-guide">{t('whisper.waiting.sasGuide')}</p>
        </div>

        <div className="wh-wait-bar">
          <div className="wh-wait-l">
            <span className="wh-dot wh-dot--pulse" />
            <span>{t('whisper.waiting.autoPollHint')}</span>
          </div>
          <div className="wh-wait-r">
            <button
              type="button"
              className="wh-btn wh-btn--primary"
              data-testid="wh-waiting-check-btn"
              disabled={syncing}
              onClick={onCheckConnection}
            >
              {syncing ? (
                <Loader2 size={13} strokeWidth={1.6} className="cs-spin" />
              ) : (
                <RefreshCw size={13} strokeWidth={1.6} />
              )}
              {t('whisper.waiting.checkNowBtn')}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
