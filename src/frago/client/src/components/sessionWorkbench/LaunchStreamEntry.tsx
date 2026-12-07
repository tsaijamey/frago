/**
 * LaunchStreamEntry — 直接嵌入真实 `RecordStream` 对话流内的新建会话首句与投递状态链。
 *
 * 彻底撤销独立的假输入框过渡壳：新建提交后与已有会话发消息后共享同一套对话流骨架，
 * 首句即时上屏，下方紧跟统一用户语言单行状态链「准备会话 › 发送中 › 已接手」；
 * 启动失败时保留用户原话与附件标签，原位提供「编辑重发 / 放弃」。
 */

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Check, FileText, Image as ImageIcon, Loader2 } from 'lucide-react';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import { splitEmployeeBlocks } from '@/utils/employeeBlocks';
import { splitSkillBlocks } from '@/utils/skillBlocks';
import { parseTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { parseWebBridgeContext } from '@/utils/webBridgeContext';
import { EmployeeQuotes } from './EmployeeQuote';
import { KIND_LABEL_KEY, formatClock, formatDuration } from './RecordCard';
import { SkillQuotes } from './SkillQuote';
import { TextQuoteBlocksView } from './TextQuote';
import WebBridgeContextView from './WebBridgeContextView';

export interface LaunchStreamEntryProps {
  launch: SessionLaunch;
  onDismiss?: () => void;
  onBackToEdit?: () => void;
}

type StepState = 'waiting' | 'active' | 'done';

function Step({ state, label }: { state: StepState; label: string }) {
  return (
    <span
      data-testid="launch-step"
      data-state={state}
      className={`inline-flex items-center gap-1 text-[11px] ${
        state === 'waiting'
          ? 'text-text-muted'
          : state === 'active'
            ? 'font-medium text-text-primary'
            : 'text-text-secondary'
      }`}
    >
      <span className="flex h-3.5 w-3.5 shrink-0 items-center justify-center">
        {state === 'done' ? (
          <Check size={12} className="text-accent-primary" />
        ) : state === 'active' ? (
          <Loader2 size={11} className="animate-spin text-text-secondary" />
        ) : (
          <span className="h-1.5 w-1.5 rounded-full bg-text-muted" />
        )}
      </span>
      <span>{label}</span>
    </span>
  );
}

export default function LaunchStreamEntry({
  launch,
  onDismiss,
  onBackToEdit,
}: LaunchStreamEntryProps) {
  const { t } = useTranslation();
  const failed = launch.phase === 'failed';
  const claiming = launch.phase === 'claiming';
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (failed) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(id);
  }, [failed, launch.at]);

  const clock = formatClock(launch.at);
  const elapsed = formatDuration(Math.max(1_000, now - launch.at));
  const { text: afterEmp, employees: launchEmployees } = splitEmployeeBlocks(launch.text ?? '');
  const { text: launchRawSaid, skills: launchSkills } = splitSkillBlocks(afterEmp);
  const launchBridge = parseWebBridgeContext(launchRawSaid);
  const launchSaid = launchBridge.hasBridgeContext ? launchBridge.userPrompt : launchRawSaid;
  const launchQuotes = launchSaid ? parseTextQuoteBlocks(launchSaid) : null;
  const draftImages = launch.draft?.images ?? [];
  const draftDocs = launch.draft?.documents ?? [];
  const hasAttachments = draftImages.length > 0 || draftDocs.length > 0;

  return (
    <div
      data-testid="unified-launch-entry"
      data-phase={launch.phase}
      className="flex w-full min-w-0 flex-col gap-2"
    >
      {launch.text || hasAttachments ? (
        <div className="flex min-w-0 flex-col gap-1.5">
          <div
            data-testid="trail-bubble"
            data-fresh="true"
            className="rounded-[9px] outline outline-1 outline-offset-2 outline-[var(--sel-border)]"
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
          className="flex flex-wrap items-center gap-2.5 rounded-[8px] border border-accent-error-border bg-accent-error-10 px-3.5 py-2.5 text-[12px] text-accent-error"
        >
          <AlertTriangle size={14} className="shrink-0 text-accent-error" />
          <p data-testid="launch-error" className="min-w-0 flex-1 leading-5 text-accent-error">
            {t('workbench.launch.failed', { reason: launch.error ?? '' })}
          </p>
          <div className="flex shrink-0 items-center gap-1.5">
            {onBackToEdit ? (
              <button
                type="button"
                data-testid="launch-back-to-edit"
                onClick={onBackToEdit}
                className="rounded-[6px] border border-border-color bg-bg-card px-2.5 py-1 text-[12px] font-medium text-text-primary hover:bg-bg-hover"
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
                className="rounded-[6px] border border-border-color bg-bg-card px-2.5 py-1 text-[12px] text-text-secondary hover:bg-bg-hover hover:text-text-primary"
              >
                {t('workbench.launch.dismiss')}
              </button>
            ) : null}
          </div>
        </div>
      ) : (
        <div
          data-testid="unified-launch-progress"
          className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1 px-3 text-[11px]"
        >
          <Step state={claiming ? 'active' : 'done'} label={t('workbench.launch.stepPrepare')} />
          <span aria-hidden className="text-text-dim">
            ›
          </span>
          <Step state={claiming ? 'waiting' : 'done'} label={t('workbench.launch.stepSending')} />
          <span aria-hidden className="text-text-dim">
            ›
          </span>
          <Step
            state={claiming ? 'waiting' : 'active'}
            label={t('workbench.launch.stepPickedUp')}
          />
          <span aria-hidden className="text-text-dim">
            ·
          </span>
          <span
            data-testid="launch-elapsed"
            className="shrink-0 font-mono text-[11px] text-text-dim"
          >
            {elapsed}
          </span>
        </div>
      )}
    </div>
  );
}
