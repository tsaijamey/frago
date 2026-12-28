import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Check,
  Copy,
  Info,
  Loader2,
  RefreshCw,
  X,
} from 'lucide-react';
import type {
  WhisperChannelProjection,
  WhisperSecurityAlertProjection,
} from '@/ontology/readonlyProjection';
import {
  copyTextWithFallback,
  formatWhisperClockTime,
  formatWhisperExpiry,
} from './whisperUtils';

export interface WhisperInviteCardProps {
  channel: WhisperChannelProjection;
  inviteToken: string | null;
  securityAlerts: WhisperSecurityAlertProjection[];
  syncing: boolean;
  rejecting: boolean;
  onCopied: () => void;
  onRefresh: () => void;
  onCancelAndRevoke: () => void;
}

export default function WhisperInviteCard({
  channel,
  inviteToken,
  securityAlerts,
  syncing,
  rejecting,
  onCopied,
  onRefresh,
  onCancelAndRevoke,
}: WhisperInviteCardProps) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const [histOpen, setHistOpen] = useState(true);

  const hijackAlerts = useMemo(
    () =>
      securityAlerts
        .filter((a) => a.event_type === 'handshake_rejected_unauthorized')
        .slice()
        .reverse(),
    [securityAlerts]
  );

  const latestAlert = hijackAlerts[0] ?? null;
  const expiryText = formatWhisperExpiry(channel.expires_at, t);

  const handleCopy = async () => {
    if (!inviteToken) return;
    const ok = await copyTextWithFallback(inviteToken);
    if (ok) {
      setCopied(true);
      onCopied();
      window.setTimeout(() => setCopied(false), 2200);
    }
  };

  return (
    <div className="wh-form-scroll" data-testid="wh-invite-view">
      <div className="wh-card-box">
        {channel.rejected_unauthorized_count > 0 ? (
          <div className="wh-banner is-err" data-testid="wh-hijack-alert-banner">
            <AlertTriangle size={16} strokeWidth={1.6} className="wh-banner-ico" />
            <div className="wh-banner-body">
              <div className="wh-banner-title">
                {t('whisper.invite.hijackTitle', { n: channel.rejected_unauthorized_count })}
              </div>
              <div>
                {t('whisper.invite.hijackBody', {
                  attacker: latestAlert?.comment_author || t('whisper.invite.unknownAttacker'),
                  expected: channel.expected_peer || '',
                })}
              </div>
              {hijackAlerts.length > 1 ? (
                <div>
                  <button
                    type="button"
                    className="wh-alert-hist-btn"
                    data-testid="wh-alert-hist-toggle"
                    onClick={() => setHistOpen((v) => !v)}
                  >
                    {histOpen
                      ? t('whisper.invite.hideAlertHistory')
                      : t('whisper.invite.showAlertHistory', { n: hijackAlerts.length })}
                  </button>
                  {histOpen ? (
                    <div className="wh-alert-hist" data-testid="wh-alert-hist-list">
                      {hijackAlerts.map((a, idx) => (
                        <div key={`${a.occurred_at}-${idx}`}>
                          <span className="wh-mono">{formatWhisperClockTime(a.occurred_at)}</span>
                          {' · '}
                          <b>@{a.comment_author || t('whisper.invite.unknownAttacker')}</b>
                          {a.reason ? ` — ${a.reason}` : ''}
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>
          </div>
        ) : null}

        <div className="wh-card-hd">
          <div>
            <h2>{t('whisper.invite.title')}</h2>
            <p>
              {channel.expected_peer
                ? t('whisper.invite.subtitleLocked', { peer: channel.expected_peer })
                : t('whisper.invite.subtitleOpen')}
            </p>
          </div>
          <span className={`wh-tag ${channel.expected_peer ? 'is-green' : ''}`}>
            {channel.expected_peer
              ? t('whisper.invite.tagLocked', { peer: channel.expected_peer })
              : t('whisper.invite.tagOpen')}
          </span>
        </div>

        {inviteToken ? (
          <>
            <div className="wh-token-box" data-testid="wh-invite-token-box">
              {inviteToken}
            </div>
            <div className="wh-token-acts">
              <button
                type="button"
                className="wh-btn wh-btn--primary wh-btn--lg"
                data-testid="wh-copy-invite-btn"
                onClick={() => void handleCopy()}
              >
                {copied ? <Check size={14} strokeWidth={1.7} /> : <Copy size={14} strokeWidth={1.6} />}
                {copied ? t('whisper.invite.copiedBtn') : t('whisper.invite.copyBtn')}
              </button>
              <span className="wh-tag">{t('whisper.invite.memoryOnlyTag')}</span>
            </div>
          </>
        ) : (
          <div className="wh-banner is-warn" data-testid="wh-invite-token-cleared">
            <Info size={16} strokeWidth={1.6} className="wh-banner-ico" />
            <div className="wh-banner-body">{t('whisper.invite.tokenMissingAfterRefresh')}</div>
          </div>
        )}

        <div className="wh-reminders" data-testid="wh-invite-reminders">
          <div className="wh-reminders-item">
            <AlertTriangle size={14} strokeWidth={1.6} className="wh-reminders-ico" />
            <span>
              <b>{t('whisper.invite.reminder1Prefix')}</b>
              {t('whisper.invite.reminder1Body')}
            </span>
          </div>
          <div className="wh-reminders-item">
            <Info size={14} strokeWidth={1.6} className="wh-reminders-ico" />
            <span>{t('whisper.invite.reminder2Body')}</span>
          </div>
        </div>

        <div className="wh-wait-bar">
          <div className="wh-wait-l">
            <span className="wh-dot wh-dot--pulse" />
            <span>{t('whisper.invite.waitingPoll')}</span>
            {expiryText ? (
              <span className="wh-tag">{t('whisper.invite.validUntil', { time: expiryText })}</span>
            ) : null}
          </div>
          <div className="wh-wait-r">
            <button
              type="button"
              className="wh-btn"
              data-testid="wh-invite-refresh-btn"
              disabled={syncing || rejecting}
              onClick={onRefresh}
            >
              {syncing ? (
                <Loader2 size={13} strokeWidth={1.6} className="cs-spin" />
              ) : (
                <RefreshCw size={13} strokeWidth={1.6} />
              )}
              {t('whisper.invite.refreshBtn')}
            </button>
            <button
              type="button"
              className="wh-btn wh-btn--danger"
              data-testid="wh-invite-cancel-btn"
              disabled={rejecting}
              onClick={onCancelAndRevoke}
            >
              {rejecting ? (
                <Loader2 size={13} strokeWidth={1.6} className="cs-spin" />
              ) : (
                <X size={13} strokeWidth={1.6} />
              )}
              {t('whisper.invite.cancelRevokeBtn')}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
