import { useTranslation } from 'react-i18next';
import { Check, Loader2, Shield, X } from 'lucide-react';
import type { WhisperChannelProjection } from '@/ontology/readonlyProjection';
import { formatSasCode, formatWhisperRelativeTime } from './whisperUtils';

export interface WhisperConfirmCardProps {
  channel: WhisperChannelProjection;
  confirming: boolean;
  rejecting: boolean;
  onConfirm: () => void;
  onReject: () => void;
}

export default function WhisperConfirmCard({
  channel,
  confirming,
  rejecting,
  onConfirm,
  onReject,
}: WhisperConfirmCardProps) {
  const { t } = useTranslation();
  const peer = channel.peer_login || 'peer';
  const avChar = peer.slice(0, 1).toUpperCase();
  const repliedTime = formatWhisperRelativeTime(channel.updated_at ?? channel.created_at, t);
  const busy = confirming || rejecting;

  return (
    <div className="wh-form-scroll" data-testid="wh-confirm-view">
      <div className="wh-card-box">
        <div className="wh-card-hd">
          <div>
            <h2>{t('whisper.confirm.title')}</h2>
            <p>{t('whisper.confirm.subtitle')}</p>
          </div>
          <span className="wh-tag is-amber">{t('whisper.state.awaitingConfirmation')}</span>
        </div>

        <div className="wh-peer-badge-card" data-testid="wh-confirm-peer-card">
          <span className="wh-peer-av-lg">{avChar}</span>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: 15, fontWeight: 600, color: 'var(--text-primary)' }}>
              @{peer}
            </div>
            {repliedTime ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                {t('whisper.confirm.repliedAt', { time: repliedTime })}
              </div>
            ) : null}
          </div>
          <span className="wh-tag">
            <Shield size={12} strokeWidth={1.6} />
            {t('whisper.confirm.githubVerifiedTag')}
          </span>
        </div>

        <div className="wh-sas-panel" data-testid="wh-confirm-sas-panel">
          <span className="wh-sas-lbl">{t('whisper.sas.title')}</span>
          <div className="wh-sas-code" data-testid="wh-confirm-sas-code">
            {formatSasCode(channel.sas_code)}
          </div>
          <p className="wh-sas-guide">{t('whisper.confirm.sasGuide')}</p>
        </div>

        <div className="wh-confirm-acts">
          <button
            type="button"
            className="wh-btn wh-btn--primary wh-btn--lg"
            data-testid="wh-confirm-accept-btn"
            disabled={busy}
            onClick={onConfirm}
          >
            {confirming ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <Check size={14} strokeWidth={1.7} />
            )}
            {t('whisper.confirm.acceptBtn')}
          </button>
          <button
            type="button"
            className="wh-btn wh-btn--lg wh-btn--danger"
            data-testid="wh-confirm-reject-btn"
            disabled={busy}
            onClick={onReject}
          >
            {rejecting ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <X size={14} strokeWidth={1.6} />
            )}
            {t('whisper.confirm.rejectBtn')}
          </button>
        </div>
      </div>
    </div>
  );
}
