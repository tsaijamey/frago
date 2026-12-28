import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Check,
  ExternalLink,
  Eye,
  EyeOff,
  FileText,
  KeyRound,
  Link2,
  Loader2,
  Shield,
  Terminal,
} from 'lucide-react';
import type { WhisperAuthIssueKind } from '@/hooks/useWhisper';
import { resolveWhisperErrorText } from './whisperUtils';

const CLASSIC_PAT_URL =
  'https://github.com/settings/tokens/new?scopes=gist&description=frago-friends';

export interface WhisperAuthGateProps {
  authIssue: WhisperAuthIssueKind;
  authErrorDetail: string | null;
  localChannelCount: number;
  saving: boolean;
  canReturnToWorkspace: boolean;
  onOpenGhModal: () => void;
  onSavePat: (token: string) => Promise<void>;
  onViewReadOnlyHistory: () => void;
  onReturnToWorkspace?: () => void;
}

export default function WhisperAuthGate({
  authIssue,
  authErrorDetail,
  localChannelCount,
  saving,
  canReturnToWorkspace,
  onOpenGhModal,
  onSavePat,
  onViewReadOnlyHistory,
  onReturnToWorkspace,
}: WhisperAuthGateProps) {
  const { t } = useTranslation();
  const [patDraft, setPatDraft] = useState('');
  const [patVisible, setPatVisible] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const trimmed = patDraft.trim();
  const isFineGrained = trimmed.startsWith('github_pat_');
  const canSave = trimmed.length > 0 && !isFineGrained && !saving;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSave) return;
    setSubmitError(null);
    const tokenToSend = trimmed;
    try {
      await onSavePat(tokenToSend);
      // 严守零留存红线：验证保存成功后立即清空输入值与显隐态，绝不落浏览器存储
      setPatDraft('');
      setPatVisible(false);
    } catch (err) {
      setSubmitError(resolveWhisperErrorText(err, t));
    }
  };

  const renderTopWarning = () => {
    if (authIssue === 'fine_grained_pat') {
      return (
        <div className="wh-banner is-warn" data-testid="wh-auth-top-warning">
          <AlertTriangle size={16} strokeWidth={1.6} className="wh-banner-ico" />
          <div className="wh-banner-body">
            <div className="wh-banner-title">{t('whisper.gate.warnFineGrainedTitle')}</div>
            <div>{t('whisper.gate.warnFineGrainedBody')}</div>
          </div>
        </div>
      );
    }
    if (authIssue === 'missing_gist' || authIssue === 'permission_denied') {
      return (
        <div className="wh-banner is-warn" data-testid="wh-auth-top-warning">
          <AlertTriangle size={16} strokeWidth={1.6} className="wh-banner-ico" />
          <div className="wh-banner-body">
            <div className="wh-banner-title">{t('whisper.gate.warnMissingGistTitle')}</div>
            <div>{authErrorDetail || t('whisper.gate.warnMissingGistBody')}</div>
          </div>
        </div>
      );
    }
    if (authIssue === 'auth_invalid') {
      return (
        <div className="wh-banner is-warn" data-testid="wh-auth-top-warning">
          <AlertTriangle size={16} strokeWidth={1.6} className="wh-banner-ico" />
          <div className="wh-banner-body">
            <div className="wh-banner-title">{t('whisper.gate.warnAuthInvalidTitle')}</div>
            <div>{authErrorDetail || t('whisper.gate.warnAuthInvalidBody')}</div>
          </div>
        </div>
      );
    }
    return null;
  };

  return (
    <div className="wh-center-scroll" data-testid="wh-auth-gate">
      <div className="wh-gate-wrap">
        <div className="wh-gate-hero">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
            <span className="wh-gate-kicker">
              <Shield size={12} strokeWidth={1.6} />
              {t('whisper.gate.kicker')}
            </span>
            {canReturnToWorkspace && onReturnToWorkspace ? (
              <button
                type="button"
                className="wh-btn"
                data-testid="wh-gate-back-btn"
                onClick={onReturnToWorkspace}
              >
                {t('whisper.common.back')}
              </button>
            ) : null}
          </div>
          <h2>{t('whisper.gate.title')}</h2>
          <p>{t('whisper.gate.desc')}</p>
        </div>

        {renderTopWarning()}

        <div className="wh-gate-grid">
          <section className="wh-path-card is-rec" data-testid="wh-auth-path-gh">
            <div className="wh-path-hd">
              <h3>
                <Terminal size={15} strokeWidth={1.6} />
                {t('whisper.gate.pathATitle')}
              </h3>
              <span className="wh-tag is-green">{t('whisper.gate.recommended')}</span>
            </div>
            <p className="wh-path-desc">{t('whisper.gate.pathADesc')}</p>
            <ol className="wh-steps">
              <li>
                <span className="wh-step-no">1</span>
                <span>{t('whisper.gate.pathAStep1')}</span>
              </li>
              <li>
                <span className="wh-step-no">2</span>
                <span>{t('whisper.gate.pathAStep2')}</span>
              </li>
              <li>
                <span className="wh-step-no">3</span>
                <span>{t('whisper.gate.pathAStep3')}</span>
              </li>
            </ol>
            <div className="wh-path-foot">
              <button
                type="button"
                className="wh-btn wh-btn--primary wh-btn--lg"
                data-testid="wh-gh-connect-btn"
                onClick={onOpenGhModal}
              >
                <Link2 size={14} strokeWidth={1.6} />
                {t('whisper.gate.pathACta')}
              </button>
            </div>
          </section>

          <form className="wh-path-card" data-testid="wh-auth-path-pat" onSubmit={handleSubmit}>
            <div className="wh-path-hd">
              <h3>
                <KeyRound size={15} strokeWidth={1.6} />
                {t('whisper.gate.pathBTitle')}
              </h3>
              <span className="wh-tag">{t('whisper.gate.noCliTag')}</span>
            </div>
            <ol className="wh-steps">
              <li>
                <span className="wh-step-no">1</span>
                <span>{t('whisper.gate.pathBStep1')}</span>
              </li>
              <li>
                <span className="wh-step-no">2</span>
                <span>{t('whisper.gate.pathBStep2')}</span>
              </li>
              <li>
                <span className="wh-step-no">3</span>
                <span>{t('whisper.gate.pathBStep3')}</span>
              </li>
            </ol>
            <div>
              <a
                className="wh-btn"
                href={CLASSIC_PAT_URL}
                target="_blank"
                rel="noopener noreferrer"
                data-testid="wh-pat-create-link"
              >
                <ExternalLink size={13} strokeWidth={1.6} />
                {t('whisper.gate.pathBCreateLink')}
              </a>
            </div>
            <div className="wh-field">
              <label htmlFor="wh-pat-input">
                <span>{t('whisper.gate.patInputLabel')}</span>
              </label>
              <div className="wh-input-wrap">
                <input
                  id="wh-pat-input"
                  data-testid="wh-pat-input"
                  className={`wh-input wh-mono has-eye ${isFineGrained ? 'is-error' : ''}`}
                  type={patVisible ? 'text' : 'password'}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="ghp_xxxxxxxxxxxxxxxxxxxx"
                  value={patDraft}
                  onChange={(e) => {
                    setPatDraft(e.target.value);
                    if (submitError) setSubmitError(null);
                  }}
                />
                <button
                  type="button"
                  className="wh-eye-btn"
                  data-testid="wh-pat-eye"
                  title={patVisible ? t('whisper.gate.hideToken') : t('whisper.gate.showToken')}
                  aria-label={patVisible ? t('whisper.gate.hideToken') : t('whisper.gate.showToken')}
                  onClick={() => setPatVisible((v) => !v)}
                >
                  {patVisible ? <EyeOff size={14} strokeWidth={1.6} /> : <Eye size={14} strokeWidth={1.6} />}
                </button>
              </div>
              {isFineGrained ? (
                <div className="wh-inline-warn" data-testid="wh-pat-fine-grained-warn">
                  <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
                  <span>{t('whisper.gate.patFineGrainedBlocked')}</span>
                </div>
              ) : submitError ? (
                <div className="wh-inline-err" data-testid="wh-pat-submit-error">
                  <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
                  <span>{submitError}</span>
                </div>
              ) : (
                <div className="wh-inline-hint">{t('whisper.gate.patClearHint')}</div>
              )}
            </div>
            <div className="wh-path-foot">
              <button
                type="submit"
                data-testid="wh-pat-save-btn"
                className="wh-btn wh-btn--primary wh-btn--lg"
                disabled={!canSave}
              >
                {saving ? (
                  <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
                ) : (
                  <Check size={14} strokeWidth={1.6} />
                )}
                {saving ? t('whisper.gate.savingBtn') : t('whisper.gate.saveBtn')}
              </button>
              {patDraft ? (
                <button
                  type="button"
                  className="wh-btn wh-btn--lg"
                  onClick={() => {
                    setPatDraft('');
                    setSubmitError(null);
                  }}
                >
                  {t('whisper.gate.clearInput')}
                </button>
              ) : null}
            </div>
          </form>
        </div>

        {localChannelCount > 0 && !canReturnToWorkspace ? (
          <div className="wh-ro-history-bar" data-testid="wh-gate-readonly-history">
            <span>{t('whisper.gate.readOnlyHistoryText', { n: localChannelCount })}</span>
            <button
              type="button"
              className="wh-btn"
              data-testid="wh-gate-view-history-btn"
              onClick={onViewReadOnlyHistory}
            >
              <FileText size={13} strokeWidth={1.6} />
              {t('whisper.gate.readOnlyHistoryBtn')}
            </button>
          </div>
        ) : null}
      </div>
    </div>
  );
}
