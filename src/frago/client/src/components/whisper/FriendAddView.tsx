import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Check,
  Loader2,
  Plus,
  ScreenShare,
  Shield,
  X,
} from 'lucide-react';
import {
  cleanExpectedPeer,
  cleanInviteCiphertext,
  looksLikeRemoteAssistCode,
  resolveWhisperErrorText,
} from './whisperUtils';

const TTL_OPTIONS = [
  { seconds: 3600, labelKey: 'whisper.open.ttl1h' },
  { seconds: 86400, labelKey: 'whisper.open.ttl24h' },
  { seconds: 604800, labelKey: 'whisper.open.ttl7d' },
] as const;

export interface FriendAddViewProps {
  initialTab: 'share' | 'enter';
  openBusy: boolean;
  joinBusy: boolean;
  onCancel: () => void;
  onGoToAssist: () => void;
  onSubmitOpen: (params: {
    session_id: string;
    expected_peer: string;
    ttl_seconds: number;
  }) => Promise<void>;
  onSubmitJoin: (inviteToken: string, sessionId: string) => Promise<void>;
}

export default function FriendAddView({
  initialTab,
  openBusy,
  joinBusy,
  onCancel,
  onGoToAssist,
  onSubmitOpen,
  onSubmitJoin,
}: FriendAddViewProps) {
  const { t } = useTranslation();
  const [tab, setTab] = useState<'share' | 'enter'>(initialTab);
  const [expectedPeer, setExpectedPeer] = useState('');
  const [ttlSeconds, setTtlSeconds] = useState<number>(86400);
  const [openError, setOpenError] = useState<string | null>(null);

  const [rawToken, setRawToken] = useState('');
  const [joinError, setJoinError] = useState<string | null>(null);
  const openSubmittingRef = useRef(false);
  const joinSubmittingRef = useRef(false);

  useEffect(() => {
    setTab(initialTab);
  }, [initialTab]);

  const cleanedPeer = cleanExpectedPeer(expectedPeer);
  const cleanedToken = cleanInviteCiphertext(rawToken);
  const isAssistCodeMistake = looksLikeRemoteAssistCode(cleanedToken);
  const isInvalidPrefix = cleanedToken.length > 0 && !cleanedToken.startsWith('fgw1_');
  const canJoin = cleanedToken.startsWith('fgw1_') && cleanedToken.length >= 16 && !joinBusy;

  const handleOpenSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (openBusy || openSubmittingRef.current) return;
    openSubmittingRef.current = true;
    setOpenError(null);
    try {
      // 新加好友强制默认不绑定自动触发会话（session_id: ''）
      await onSubmitOpen({
        session_id: '',
        expected_peer: cleanedPeer,
        ttl_seconds: ttlSeconds,
      });
    } catch (err) {
      setOpenError(resolveWhisperErrorText(err, t));
    } finally {
      openSubmittingRef.current = false;
    }
  };

  const handleJoinSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canJoin || joinSubmittingRef.current) return;
    joinSubmittingRef.current = true;
    setJoinError(null);
    try {
      await onSubmitJoin(cleanedToken, '');
      setRawToken('');
    } catch (err) {
      setJoinError(resolveWhisperErrorText(err, t));
    } finally {
      joinSubmittingRef.current = false;
    }
  };

  return (
    <div className="wh-form-scroll" data-testid="fr-add-friend-view">
      <div className="wh-card-box">
        <div className="wh-card-hd">
          <div>
            <h2>{t('whisper.addFriend.title')}</h2>
            <p>{t('whisper.addFriend.subtitle')}</p>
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

        <div className="fr-add-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'share'}
            className={`fr-add-tab ${tab === 'share' ? 'on' : ''}`}
            data-testid="fr-add-tab-share"
            onClick={() => setTab('share')}
          >
            <b>{t('whisper.addFriend.tabShareTitle')}</b>
            <span>{t('whisper.addFriend.tabShareDesc')}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'enter'}
            className={`fr-add-tab ${tab === 'enter' ? 'on' : ''}`}
            data-testid="fr-add-tab-enter"
            onClick={() => setTab('enter')}
          >
            <b>{t('whisper.addFriend.tabEnterTitle')}</b>
            <span>{t('whisper.addFriend.tabEnterDesc')}</span>
          </button>
        </div>

        {tab === 'share' ? (
          <form onSubmit={(e) => void handleOpenSubmit(e)} data-testid="wh-open-form" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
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

            <div className="wh-reminders">
              <div className="wh-reminders-item">
                <Shield size={14} strokeWidth={1.6} className="wh-reminders-ico" />
                <span>{t('whisper.addFriend.safetyNote')}</span>
              </div>
            </div>

            {openError ? (
              <div className="wh-inline-err" data-testid="wh-open-error">
                <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
                <span>{openError}</span>
              </div>
            ) : null}

            <div className="wh-card-foot">
              <button
                type="button"
                className="wh-btn wh-btn--lg"
                disabled={openBusy}
                onClick={onCancel}
              >
                {t('whisper.common.cancel')}
              </button>
              <button
                type="submit"
                className="wh-btn wh-btn--primary wh-btn--lg"
                data-testid="wh-open-submit-btn"
                disabled={openBusy}
              >
                {openBusy ? (
                  <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
                ) : (
                  <Plus size={14} strokeWidth={1.7} />
                )}
                {openBusy ? t('whisper.open.submitting') : t('whisper.open.submitBtn')}
              </button>
            </div>
          </form>
        ) : (
          <form onSubmit={(e) => void handleJoinSubmit(e)} data-testid="wh-join-form" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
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
                  if (joinError) setJoinError(null);
                }}
              />
              {isInvalidPrefix ? (
                <div className="wh-inline-warn" data-testid="wh-join-format-warn">
                  <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
                  <div style={{ flex: 1 }}>
                    <div>
                      {isAssistCodeMistake
                        ? t('whisper.join.assistCodeWarn')
                        : t('whisper.join.invalidPrefixWarn')}
                    </div>
                    <div style={{ marginTop: 6 }}>
                      <button
                        type="button"
                        className="wh-btn"
                        style={{ height: 24, fontSize: 11.5 }}
                        data-testid="fr-join-goto-assist-btn"
                        onClick={onGoToAssist}
                      >
                        <ScreenShare size={12} strokeWidth={1.6} />
                        {t('whisper.join.goToAssistBtn')} ›
                      </button>
                    </div>
                  </div>
                </div>
              ) : (
                <div className="wh-inline-hint">{t('whisper.join.trimHint')}</div>
              )}
            </div>

            {joinError ? (
              <div className="wh-inline-err" data-testid="wh-join-submit-error">
                <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
                <span>{joinError}</span>
              </div>
            ) : null}

            <div className="wh-card-foot">
              <button
                type="button"
                className="wh-btn wh-btn--lg"
                disabled={joinBusy}
                onClick={onCancel}
              >
                {t('whisper.common.cancel')}
              </button>
              <button
                type="submit"
                className="wh-btn wh-btn--primary wh-btn--lg"
                data-testid="wh-join-submit-btn"
                disabled={!canJoin}
              >
                {joinBusy ? (
                  <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
                ) : (
                  <Check size={14} strokeWidth={1.7} />
                )}
                {joinBusy ? t('whisper.join.submitting') : t('whisper.join.submitBtn')}
              </button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
