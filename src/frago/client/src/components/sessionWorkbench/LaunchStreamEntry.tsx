/**
 * LaunchStreamEntry — 直接嵌入真实 `RecordStream` 对话流内的新建会话首句与真实失败原位兜底。
 *
 * 遵循 PM-RELEASE-20261225-LAUNCH-WAIT-DECLUTTER-1：
 * - 启动空窗期零三步工程进度链、零跳秒计时器，仅以标准「你说 / You said」气泡安静落位，
 *   待首条真实记录到达后再由记录流原位无缝接管；
 * - 仅当底层启动真实失败时，保留首句原话、附件标签与空窗期已排队的追问计数，
 *   原位呈现柔和失败提示条与「原位重试 / 编辑重发 / 放弃」三阶兜底动作。
 */

import { useTranslation } from 'react-i18next';
import { AlertTriangle, FileText, Image as ImageIcon } from 'lucide-react';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import { splitEmployeeBlocks } from '@/utils/employeeBlocks';
import { splitSkillBlocks } from '@/utils/skillBlocks';
import { parseTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { parseWebBridgeContext } from '@/utils/webBridgeContext';
import { EmployeeQuotes } from './EmployeeQuote';
import { KIND_LABEL_KEY, formatClock } from './RecordCard';
import { SkillQuotes } from './SkillQuote';
import { TextQuoteBlocksView } from './TextQuote';
import WebBridgeContextView from './WebBridgeContextView';

export interface LaunchStreamEntryProps {
  launch: SessionLaunch;
  onRetry?: () => void;
  retrying?: boolean;
  onDismiss?: () => void;
  onBackToEdit?: () => void;
}

export default function LaunchStreamEntry({
  launch,
  onRetry,
  retrying = false,
  onDismiss,
  onBackToEdit,
}: LaunchStreamEntryProps) {
  const { t } = useTranslation();
  const failed = launch.phase === 'failed';

  const clock = formatClock(launch.at);
  const { text: afterEmp, employees: launchEmployees } = splitEmployeeBlocks(launch.text ?? '');
  const { text: launchRawSaid, skills: launchSkills } = splitSkillBlocks(afterEmp);
  const launchBridge = parseWebBridgeContext(launchRawSaid);
  const launchSaid = launchBridge.hasBridgeContext ? launchBridge.userPrompt : launchRawSaid;
  const launchQuotes = launchSaid ? parseTextQuoteBlocks(launchSaid) : null;
  const draftImages = launch.draft?.images ?? [];
  const draftDocs = launch.draft?.documents ?? [];
  const hasAttachments = draftImages.length > 0 || draftDocs.length > 0;
  const keptFollowUpCount = launch.queuedFollowUps?.length ?? 0;
  const failReason = (launch.error ?? '').trim();

  return (
    <div
      data-testid="unified-launch-entry"
      data-phase={launch.phase}
      className="flex w-full min-w-0 flex-col gap-3"
    >
      {launch.text || hasAttachments ? (
        <div className="flex min-w-0 flex-col gap-1.5">
          <div
            data-testid="trail-bubble"
            data-fresh={failed ? 'false' : 'true'}
            className={
              failed
                ? 'rounded-[9px]'
                : 'rounded-[9px] outline outline-1 outline-offset-2 outline-[var(--sel-border)]'
            }
          >
            <article
              data-kind="user.say"
              className="min-w-0 rounded-[8px] bg-bg-subtle px-3 py-2 ring-1 ring-border-color"
            >
              <header className="flex items-center gap-2 text-[11px] text-text-muted">
                <span className="inline-flex shrink-0 items-center gap-1 text-[11px] font-semibold text-text-muted">
                  {t(KIND_LABEL_KEY['user.say'])}
                </span>
                {clock ? (
                  <span className="shrink-0 font-mono text-[11px] text-text-muted">{clock}</span>
                ) : null}
                <span className="flex-1" />
              </header>
              <div className="mt-1.5 min-w-0">
                <EmployeeQuotes employees={launchEmployees} />
                <SkillQuotes names={launchSkills} />
                {launchSaid ||
                (!launchBridge.hasBridgeContext &&
                  !launchEmployees.length &&
                  !launchSkills.length &&
                  !hasAttachments) ? (
                  launchQuotes?.hasQuotes ? (
                    <div data-testid="launch-first-message">
                      <TextQuoteBlocksView parsed={launchQuotes} />
                    </div>
                  ) : (
                    <p
                      data-testid="launch-first-message"
                      className="whitespace-pre-wrap break-words text-[16px] leading-[1.72] text-text-primary"
                    >
                      {launchSaid}
                    </p>
                  )
                ) : null}
                {launchBridge.hasBridgeContext ? (
                  <WebBridgeContextView parsed={launchBridge} />
                ) : null}
                {hasAttachments ? (
                  <div className="launch-atts" data-testid="launch-attachments">
                    {draftImages.map((img) => (
                      <span key={img.id} className="launch-att">
                        <ImageIcon size={12} strokeWidth={1.6} />
                        <span>{img.name}</span>
                      </span>
                    ))}
                    {draftDocs.map((doc) => (
                      <span key={doc.id} className="launch-att">
                        <FileText size={12} strokeWidth={1.6} />
                        <span>{doc.name}</span>
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>
            </article>
          </div>
        </div>
      ) : null}

      {failed ? (
        <div
          data-testid="launch-failed-bar"
          role="alert"
          className="launch-failed-bar flex flex-wrap items-center justify-between gap-3 rounded-[12px] border border-accent-error-border bg-accent-error-10 px-3.5 py-3 text-[12px]"
        >
          <div className="flex min-w-0 flex-1 items-start gap-2.5">
            <AlertTriangle size={15} className="mt-0.5 shrink-0 text-accent-error" />
            <div className="min-w-0 flex-1">
              <p
                data-testid="launch-error"
                className="text-[13px] font-semibold leading-[1.45] text-text-primary"
              >
                {failReason
                  ? t('workbench.launch.failedTitleWithReason', { reason: failReason })
                  : t('workbench.launch.failedDefaultTitle')}
              </p>
              <p
                data-testid="launch-failed-hint"
                className="mt-0.5 text-[12px] leading-[1.45] text-text-secondary"
              >
                {t('workbench.launch.failedPreservedHint')}
                {keptFollowUpCount > 0 ? (
                  <span data-testid="launch-failed-followups-kept">
                    {' · '}
                    {t('workbench.launch.failedFollowUpsKept', { n: keptFollowUpCount })}
                  </span>
                ) : null}
              </p>
            </div>
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            {onRetry ? (
              <button
                type="button"
                data-testid="launch-retry"
                disabled={retrying || launch.retrying}
                onClick={onRetry}
                className="h-[30px] rounded-[8px] bg-accent-primary px-3 text-[12px] font-semibold text-white transition-all hover:brightness-110 disabled:opacity-50"
              >
                {t('workbench.launch.retry')}
              </button>
            ) : null}
            {onBackToEdit ? (
              <button
                type="button"
                data-testid="launch-back-to-edit"
                onClick={onBackToEdit}
                className="h-[30px] rounded-[8px] border border-border-strong bg-bg-card px-3 text-[12px] font-semibold text-text-primary transition-colors hover:bg-bg-hover"
              >
                {t('workbench.launch.backToEdit')}
              </button>
            ) : null}
            {onDismiss ? (
              <button
                type="button"
                data-testid="launch-dismiss"
                onClick={onDismiss}
                aria-label={t('workbench.launch.dismiss')}
                className="h-[30px] rounded-[8px] px-2.5 text-[12px] font-medium text-text-muted transition-colors hover:bg-bg-hover hover:text-text-primary"
              >
                {t('workbench.launch.dismiss')}
              </button>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}
