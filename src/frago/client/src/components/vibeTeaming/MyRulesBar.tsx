/**
 * 被协助方左栏底部 3 档大白话权限控制条（`ra-perm-dock`）。
 *
 * 严格遵循 PM-RELEASE-20261228-SOCIAL-ASSIST-1（AC-06）：
 * - 三档一键切换：
 *   1. 「直接帮我操作（推荐）」（`change: 'do'`）
 *   2. 「改动前先让我点确认」（`change: 'ask'`）
 *   3. 「仅查看，不改本机」（`change: 'refuse'`）
 * - 附「只读查看也先问我」独立复选框（`read: 'ask' | 'do'`）；
 * - 固定第三档不可变安全红线锁定标识：「密钥口令 · 登录态 · 不可恢复删除 · 绕过规则 → 永远拒绝」。
 */

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Lock, Shield, ShieldCheck } from 'lucide-react';
import { saveRequestRules } from '@/hooks/useTeam';
import type { RequestRules } from './teamRequest';

export default function MyRulesBar({
  rules,
  onSaved,
}: {
  rules: RequestRules;
  onSaved: (rules: RequestRules) => void;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async (next: RequestRules) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      onSaved(await saveRequestRules(next));
    } catch (err) {
      setError(
        t('team.rules.saveFailed', {
          error: err instanceof Error ? err.message : String(err),
        })
      );
    } finally {
      setBusy(false);
    }
  };

  const noteText =
    rules.change === 'do'
      ? t('team.rules.noteDo')
      : rules.change === 'ask'
        ? t('team.rules.noteAsk')
        : t('team.rules.noteRefuse');

  return (
    <div data-testid="my-rules" className="ra-perm-dock">
      <div className="ra-perm-hd">
        <span className="ra-perm-hd-l">
          <Shield size={14} strokeWidth={1.6} />
          {t('team.rules.title')}
        </span>
        <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>
          {t('team.rules.onlyYouSync')}
        </span>
      </div>

      <div className="ra-perm-seg" role="group" aria-label={t('team.rules.title')}>
        <button
          type="button"
          className={rules.change === 'do' ? 'on is-do' : ''}
          data-testid="rule-do"
          disabled={busy}
          aria-pressed={rules.change === 'do'}
          onClick={() => {
            if (rules.change !== 'do') void save({ ...rules, change: 'do' });
          }}
        >
          {t('team.rules.tierDo')}
        </button>
        <button
          type="button"
          className={rules.change === 'ask' ? 'on is-ask' : ''}
          data-testid="rule-ask"
          disabled={busy}
          aria-pressed={rules.change === 'ask'}
          onClick={() => {
            if (rules.change !== 'ask') void save({ ...rules, change: 'ask' });
          }}
        >
          {t('team.rules.tierAsk')}
        </button>
        <button
          type="button"
          className={rules.change === 'refuse' ? 'on' : ''}
          data-testid="rule-refuse"
          disabled={busy}
          aria-pressed={rules.change === 'refuse'}
          onClick={() => {
            if (rules.change !== 'refuse') void save({ ...rules, change: 'refuse' });
          }}
        >
          {t('team.rules.tierRefuse')}
        </button>
      </div>

      <div className="ra-perm-note" data-testid="my-rules-note">
        <ShieldCheck size={13} strokeWidth={1.6} className="ra-perm-note-ico" />
        <span>{noteText}</span>
      </div>

      <div className="ra-perm-foot">
        <label className="ra-perm-extra">
          <input
            type="checkbox"
            data-testid="ra-read-ask-checkbox"
            checked={rules.read === 'ask'}
            disabled={busy}
            onChange={(e) => void save({ ...rules, read: e.target.checked ? 'ask' : 'do' })}
          />
          <span>{t('team.rules.readAskToggle')}</span>
        </label>

        <span
          className="ra-hardline-chip"
          data-testid="ra-rules-hardline"
          title={t('team.tiers.neverTip')}
        >
          <Lock size={11} strokeWidth={1.6} />
          <span>
            {t('team.rules.hardlinePrefix')} → <b>{t('team.rules.hardlineAlwaysDeny')}</b>
          </span>
        </span>
      </div>

      {error ? (
        <p className="text-[11px] text-accent-error" data-testid="my-rules-error">
          {error}
        </p>
      ) : null}
    </div>
  );
}
