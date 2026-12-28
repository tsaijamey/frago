import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ChevronLeft,
  HelpCircle,
  IdCard,
  KeyRound,
  RefreshCw,
  Trash2,
  Users,
  X,
} from 'lucide-react';
import type { WhisperAuthCheckResult, WhisperAuthStatus } from '@/api/whisper';
import type { FriendProfileProjection } from '@/ontology/readonlyProjection';
import { formatAuthSourceLabel } from './whisperUtils';

export interface WhisperHeaderProps {
  authReady: boolean;
  authStatus: WhisperAuthStatus | null;
  authCheck: WhisperAuthCheckResult | null;
  authChecking: boolean;
  myProfile: FriendProfileProjection;
  showMobileBack: boolean;
  helpOpen: boolean;
  onMobileBack: () => void;
  onOpenMyCard: () => void;
  onToggleHelp: () => void;
  onRecheckAuth: () => void;
  onOpenPatGate: () => void;
  onClearLocalToken: () => void;
  clearingToken: boolean;
}

export default function WhisperHeader({
  authReady,
  authStatus,
  authCheck,
  authChecking,
  myProfile,
  showMobileBack,
  helpOpen,
  onMobileBack,
  onOpenMyCard,
  onToggleHelp,
  onRecheckAuth,
  onOpenPatGate,
  onClearLocalToken,
  clearingToken,
}: WhisperHeaderProps) {
  const { t } = useTranslation();
  const [authPopOpen, setAuthPopOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!authPopOpen) return;
    const onMouseDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setAuthPopOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setAuthPopOpen(false);
    };
    document.addEventListener('mousedown', onMouseDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onMouseDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [authPopOpen]);

  const loginName = authCheck?.login || '';
  const sourceLabel = formatAuthSourceLabel(authCheck?.source ?? authStatus?.source, t);
  const specialtyCount = myProfile.specialties.length;

  return (
    <>
      <header className="wh-ph">
        {showMobileBack ? (
          <button
            type="button"
            className="wh-btn wh-btn--ghost wh-mob-back-btn"
            data-testid="wh-mob-back"
            onClick={onMobileBack}
          >
            <ChevronLeft size={14} strokeWidth={1.7} />
            {t('whisper.header.channelsBack')}
          </button>
        ) : null}

        <div className="wh-ph-title-grp">
          <h1>
            <Users size={15} strokeWidth={1.6} className="wh-ph-title-icon" />
            {t('whisper.title')}
          </h1>
          <span className="wh-ph-sub">{t('whisper.subtitle')}</span>
        </div>

        <div className="wh-ph-acts">
          {authReady ? (
            <>
              <button
                type="button"
                className="fr-mycard-btn"
                data-testid="fr-mycard-btn"
                onClick={onOpenMyCard}
              >
                <IdCard size={14} strokeWidth={1.6} />
                <span className="lb-txt">{t('whisper.header.myCardBtn')}</span>
                {specialtyCount > 0 ? <span className="cnt">{specialtyCount}</span> : null}
              </button>

              <div className="wh-auth-wrap" ref={wrapRef}>
                <button
                  type="button"
                  className="wh-auth-pill"
                  data-testid="wh-auth-pill"
                  aria-expanded={authPopOpen}
                  onClick={() => setAuthPopOpen((v) => !v)}
                >
                  <span className="wh-auth-dot" />
                  <span className="wh-trunc">
                    {loginName ? (
                      <>
                        <span className="wh-auth-prefix">{t('whisper.header.directPrefix')} · </span>
                        @{loginName}
                      </>
                    ) : authChecking ? (
                      t('whisper.auth.verifyingShort')
                    ) : (
                      t('whisper.auth.connectedShort')
                    )}
                  </span>
                  {sourceLabel ? <span className="wh-auth-src">{sourceLabel}</span> : null}
                </button>

                {authPopOpen ? (
                  <div className="wh-auth-pop" data-testid="wh-auth-popover" role="menu">
                    <div className="wh-auth-pop-hd">
                      <div className="wh-auth-pop-login">
                        <span className="wh-auth-dot" />
                        {loginName ? `@${loginName}` : t('whisper.auth.connectedShort')}
                      </div>
                      <div className="wh-auth-pop-meta">
                        {t('whisper.auth.verifiedMeta', {
                          source: sourceLabel || t('whisper.auth.sourceGh'),
                        })}
                      </div>
                    </div>
                    <button
                      type="button"
                      className="wh-auth-pop-item"
                      data-testid="wh-auth-recheck-btn"
                      disabled={authChecking}
                      onClick={() => {
                        setAuthPopOpen(false);
                        onRecheckAuth();
                      }}
                    >
                      <RefreshCw size={14} strokeWidth={1.6} />
                      <span>{t('whisper.auth.recheckBtn')}</span>
                    </button>
                    <button
                      type="button"
                      className="wh-auth-pop-item"
                      data-testid="wh-auth-switch-pat-btn"
                      onClick={() => {
                        setAuthPopOpen(false);
                        onOpenPatGate();
                      }}
                    >
                      <KeyRound size={14} strokeWidth={1.6} />
                      <span>{t('whisper.auth.switchPatBtn')}</span>
                    </button>
                    {authStatus?.has_file ? (
                      <button
                        type="button"
                        className="wh-auth-pop-item is-danger"
                        data-testid="wh-auth-clear-token-btn"
                        disabled={clearingToken}
                        onClick={() => {
                          setAuthPopOpen(false);
                          onClearLocalToken();
                        }}
                      >
                        <Trash2 size={14} strokeWidth={1.6} />
                        <span>{t('whisper.auth.clearLocalTokenBtn')}</span>
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>
            </>
          ) : (
            <button
              type="button"
              className="wh-auth-pill is-err"
              data-testid="wh-auth-pill-unready"
              onClick={onOpenPatGate}
            >
              <span className="wh-auth-dot" />
              <span className="wh-trunc">{t('whisper.auth.notConnected')}</span>
            </button>
          )}

          <button
            type="button"
            className={`wh-btn wh-btn--icon wh-btn--ghost ${helpOpen ? 'is-on' : ''}`}
            data-testid="wh-help-btn"
            title={t('whisper.help.toggleTitle')}
            aria-label={t('whisper.help.toggleTitle')}
            aria-expanded={helpOpen}
            onClick={onToggleHelp}
          >
            <HelpCircle size={15} strokeWidth={1.6} />
          </button>
        </div>
      </header>

      {helpOpen ? (
        <div className="wh-help-bar" data-testid="wh-help-drawer">
          <div style={{ flex: 1, minWidth: 0 }}>
            <div>
              <b>{t('whisper.help.compareLabel')}</b>
              {t('whisper.help.compareBody')}
            </div>
            <div className="wh-help-grid">
              <div className="wh-help-step">
                <strong>{t('whisper.help.step1Title')}</strong>
                {t('whisper.help.step1Body')}
              </div>
              <div className="wh-help-step">
                <strong>{t('whisper.help.step2Title')}</strong>
                {t('whisper.help.step2Body')}
              </div>
              <div className="wh-help-step">
                <strong>{t('whisper.help.step3Title')}</strong>
                {t('whisper.help.step3Body')}
              </div>
            </div>
          </div>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            title={t('whisper.common.close')}
            aria-label={t('whisper.common.close')}
            onClick={onToggleHelp}
          >
            <X size={14} strokeWidth={1.6} />
          </button>
        </div>
      ) : null}
    </>
  );
}
