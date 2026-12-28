import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, ChevronUp, Lock, Shield } from 'lucide-react';
import { activityTs, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type {
  WhisperChannelProjection,
  WhisperPolicyProjection,
  WhisperPolicyRead,
  WhisperUiPolicyChange,
} from '@/ontology/readonlyProjection';

export interface WhisperPolicyBarProps {
  channel: WhisperChannelProjection;
  policy: WhisperPolicyProjection;
  sessions: WorkbenchSession[];
  boundSessionTitle: string | null;
  savingPolicy: boolean;
  savingSession: boolean;
  onChangePolicy: (patch: { read?: WhisperPolicyRead; change?: WhisperUiPolicyChange }) => void;
  onChangeBoundSession: (sessionId: string) => void;
  onGoToAssist: () => void;
}

/**
 * 底部低权来信处理策略条（下沉低噪音，严格遵循 PM-RELEASE-20261228-SOCIAL-ASSIST-1）：
 * - 默认收起为单行摘要：「好友来信处理方式 · 仅人工查阅与手动采纳（推荐）— 不会自动触发本机代理」；
 * - 展开后仅允许在「一律拒绝（默认）」与「先问我再做」间切换，**界面严禁渲染 `change="allow"` 按钮**；
 * - 右侧固定轻路标引导需要直接代操的用户前往「远程协助」。
 */
export default function WhisperPolicyBar({
  channel,
  policy,
  sessions,
  boundSessionTitle,
  savingPolicy,
  savingSession,
  onChangePolicy,
  onChangeBoundSession,
  onGoToAssist,
}: WhisperPolicyBarProps) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);

  const sortedSessions = useMemo(
    () => [...sessions].sort((a, b) => activityTs(b) - activityTs(a)).slice(0, 40),
    [sessions]
  );

  const hasBoundSession = Boolean(channel.session_id);

  return (
    <div className="fr-bottom-policy" data-testid="wh-policy-bar">
      <div className="fr-bp-summary">
        <div className="fr-bp-left">
          <Shield size={13} strokeWidth={1.6} />
          <b>{t('whisper.policy.title')}</b>
          {hasBoundSession ? (
            <span className="wh-tag is-green" data-testid="fr-policy-bound-tag">
              {t('whisper.policy.boundSummary', {
                title: boundSessionTitle || channel.session_id,
              })}
            </span>
          ) : (
            <span>{t('whisper.policy.manualSummary')}</span>
          )}
          <button
            type="button"
            className="wh-btn wh-btn--ghost"
            style={{ height: 22, padding: '0 7px', fontSize: 11.5 }}
            data-testid="fr-policy-toggle"
            aria-expanded={expanded}
            onClick={() => setExpanded((v) => !v)}
          >
            {expanded ? (
              <>
                {t('whisper.policy.collapse')}
                <ChevronUp size={12} strokeWidth={1.6} />
              </>
            ) : (
              <>
                {hasBoundSession
                  ? t('whisper.policy.expandAdjust')
                  : t('whisper.policy.expandBind')}
                <ChevronDown size={12} strokeWidth={1.6} />
              </>
            )}
          </button>
        </div>

        <button
          type="button"
          className="fr-bp-signpost"
          data-testid="fr-policy-goto-assist"
          onClick={onGoToAssist}
        >
          <span>{t('whisper.policy.signpostPrefix')}</span>
          <strong>{t('whisper.policy.signpostLink')} ›</strong>
        </button>
      </div>

      {expanded ? (
        <div className="fr-bp-detail" data-testid="fr-policy-detail">
          <div className="wh-policy-grp">
            <span className="wh-policy-lbl">{t('whisper.policy.sessionLabel')}</span>
            <select
              className="wh-select"
              data-testid="fr-policy-session-select"
              style={{ width: 'auto', minWidth: 200, maxWidth: 280, padding: '4px 8px', fontSize: 12 }}
              disabled={savingSession}
              value={channel.session_id || ''}
              onChange={(e) => onChangeBoundSession(e.target.value)}
            >
              <option value="">{t('whisper.policy.sessionUnbound')}</option>
              {channel.session_id &&
              !sortedSessions.some((s) => s.session_id === channel.session_id) ? (
                <option value={channel.session_id}>
                  {boundSessionTitle || channel.session_id}
                </option>
              ) : null}
              {sortedSessions.map((s) => (
                <option key={s.session_id} value={s.session_id}>
                  {s.title || s.session_id}
                </option>
              ))}
            </select>
          </div>

          <div className="wh-policy-grp">
            <span className="wh-policy-lbl">{t('whisper.policy.readLabel')}</span>
            <div
              className="wh-policy-seg"
              role="group"
              aria-label={t('whisper.policy.readGroupAria')}
            >
              <button
                type="button"
                className={policy.read === 'allow' ? 'on' : ''}
                data-testid="wh-pol-read-allow"
                disabled={savingPolicy}
                aria-pressed={policy.read === 'allow'}
                onClick={() => {
                  if (policy.read !== 'allow') onChangePolicy({ read: 'allow' });
                }}
              >
                {t('whisper.policy.allow')}
              </button>
              <button
                type="button"
                className={policy.read === 'ask' ? 'on' : ''}
                data-testid="wh-pol-read-ask"
                disabled={savingPolicy}
                aria-pressed={policy.read === 'ask'}
                onClick={() => {
                  if (policy.read !== 'ask') onChangePolicy({ read: 'ask' });
                }}
              >
                {t('whisper.policy.askRead')}
              </button>
            </div>
          </div>

          <div className="wh-policy-grp">
            <span className="wh-policy-lbl">{t('whisper.policy.changeLabel')}</span>
            <div
              className="wh-policy-seg"
              role="group"
              aria-label={t('whisper.policy.changeGroupAria')}
            >
              <button
                type="button"
                className={policy.change === 'deny' ? 'on is-deny' : ''}
                data-testid="wh-pol-change-deny"
                disabled={savingPolicy}
                aria-pressed={policy.change === 'deny'}
                onClick={() => {
                  if (policy.change !== 'deny') onChangePolicy({ change: 'deny' });
                }}
              >
                {t('whisper.policy.deny')}
              </button>
              <button
                type="button"
                className={policy.change === 'ask' ? 'on' : ''}
                data-testid="wh-pol-change-ask"
                disabled={savingPolicy}
                aria-pressed={policy.change === 'ask'}
                onClick={() => {
                  if (policy.change !== 'ask') onChangePolicy({ change: 'ask' });
                }}
              >
                {t('whisper.policy.ask')}
              </button>
            </div>
          </div>

          <span
            className="wh-policy-hard"
            data-testid="wh-pol-hardline"
            title={t('whisper.policy.hardlineTooltip')}
          >
            <Lock size={12} strokeWidth={1.6} />
            <span>
              {t('whisper.policy.hardlinePrefix')} → <b>{t('whisper.policy.hardlineAlwaysDeny')}</b>
            </span>
          </span>
        </div>
      ) : null}
    </div>
  );
}
