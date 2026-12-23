/**
 * DispatchProcessCard — 会话流内原生「派遣过程卡片」与同轮并发分组（PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1）。
 *
 * 严格对齐已验收主原型（方案 A）与共享契约 §3.2：
 * - 紧凑三段式轻骨架（头部：身份 + Harness·模型 + 活态阶段；中部：Prompt 文件胶囊直开 FileViewer 或行内展开；
 *   底栏：单号 + 续接轮次 + 耗时 + 快捷跳转 / 认领空窗禁用态 / 定位回传）；
 * - 严守视觉红线：双主题对称 CSS 变量、五态同源语义色、无单边粗彩条、无硬编码文案。
 */

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowDown,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronRight,
  FileText,
  Maximize2,
  Terminal,
  X,
} from 'lucide-react';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import type { DispatchRunProjection, DispatchRunState } from '@/ontology/runtime';
import { isTerminalDispatchRunState } from '@/ontology/runtime';
import {
  dispatchPromptFileName,
  formatDispatchDuration,
  formatHarnessDisplayName,
  formatModelDisplayName,
} from '@/utils/dispatchRecords';

interface StageVisualMeta {
  className: string;
  labelKey: string;
  showDot: boolean;
  showCheck?: boolean;
}

const STAGE_META: Record<DispatchRunState, StageVisualMeta> = {
  running: {
    className: 'st-running',
    labelKey: 'workbench.dispatch.state.running',
    showDot: true,
  },
  awaiting_child_decision: {
    className: 'st-decision',
    labelKey: 'workbench.dispatch.state.awaiting_child_decision',
    showDot: true,
  },
  awaiting_callback_delivery: {
    className: 'st-receipt',
    labelKey: 'workbench.dispatch.state.awaiting_callback_delivery',
    showDot: true,
  },
  stalled: {
    className: 'st-stalled',
    labelKey: 'workbench.dispatch.state.stalled',
    showDot: true,
  },
  callback_delivered: {
    className: 'st-delivered',
    labelKey: 'workbench.dispatch.state.callback_delivered',
    showDot: false,
    showCheck: true,
  },
  cancelled: {
    className: 'st-cancelled',
    labelKey: 'workbench.dispatch.state.cancelled',
    showDot: false,
  },
  superseded: {
    className: 'st-cancelled',
    labelKey: 'workbench.dispatch.state.superseded',
    showDot: false,
  },
  failed_no_callback: {
    className: 'st-failed',
    labelKey: 'workbench.dispatch.state.failed_no_callback',
    showDot: false,
  },
  sync_finished: {
    className: 'st-delivered',
    labelKey: 'workbench.dispatch.state.sync_finished',
    showDot: false,
    showCheck: true,
  },
};

function modeLabelKeyOf(dispatch: DispatchRunProjection): string {
  switch (dispatch.mode) {
    case 'ask':
      return 'workbench.dispatch.mode.ask';
    case 'invoke':
      return 'workbench.dispatch.mode.invoke';
    case 'clone':
      return 'workbench.dispatch.mode.clone';
    case 'clone_resume':
      return 'workbench.dispatch.mode.clone_resume';
    case 'resume':
      return 'workbench.dispatch.mode.resume';
    case 'send':
      return 'workbench.dispatch.mode.send';
    default:
      return 'workbench.dispatch.mode.new';
  }
}

export interface DispatchProcessCardProps {
  dispatch: DispatchRunProjection;
  located?: boolean;
  callbackRecordId?: string | null;
  onPreviewFile?: (filePath: string) => void;
  onSelectSession?: (sessionId: string, dispatch: DispatchRunProjection) => void;
  onLocateCallback?: (recordId: string) => void;
}

export function DispatchProcessCard({
  dispatch,
  located = false,
  callbackRecordId = null,
  onPreviewFile,
  onSelectSession,
  onLocateCallback,
}: DispatchProcessCardProps) {
  const { t } = useTranslation();
  const [promptExpanded, setPromptExpanded] = useState(false);
  const [fullModalOpen, setFullModalOpen] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const isSettled = isTerminalDispatchRunState(dispatch.state);

  // 运行中温和每 15 秒更新耗时显示；终态后零定时器冻结
  useEffect(() => {
    if (isSettled) return;
    setNowMs(Date.now());
    const id = setInterval(() => setNowMs(Date.now()), 15_000);
    return () => clearInterval(id);
  }, [isSettled]);

  const stageMeta = STAGE_META[dispatch.state] ?? STAGE_META.running;
  const harnessLabel = formatHarnessDisplayName(dispatch.harness);
  const modelLabel = formatModelDisplayName(dispatch.model, t('workbench.dispatch.defaultModel'));
  const modelTooltip = dispatch.profile_name
    ? t('workbench.dispatch.modelTooltipWithProfile', {
        profile: dispatch.profile_name,
        source: t(`workbench.dispatch.modelSource.${dispatch.model_source}`, {
          defaultValue: dispatch.model_source,
        }),
      })
    : t('workbench.dispatch.modelTooltip', {
        source: t(`workbench.dispatch.modelSource.${dispatch.model_source}`, {
          defaultValue: dispatch.model_source,
        }),
      });

  const isClaiming = !isSettled && (!dispatch.session_jump_ready || !dispatch.target_session_id);
  const canJump = Boolean(dispatch.session_jump_ready && dispatch.target_session_id && onSelectSession);
  const isDecisionPending = dispatch.state === 'awaiting_child_decision';
  const showFileMode = dispatch.prompt_source === 'file' && Boolean(dispatch.prompt_file);
  const promptFileBase = dispatchPromptFileName(dispatch.prompt_file);
  const inlineFullText = dispatch.user_prompt || dispatch.task_summary || '';
  const isVeryLongInline = inlineFullText.length > 2000;

  const endTs =
    dispatch.callback_delivered_at ||
    dispatch.execution_completed_at ||
    (isSettled ? dispatch.updated_at : null);
  const durationStr = formatDispatchDuration(dispatch.created_at, endTs, nowMs);

  const showRoundBadge =
    (typeof dispatch.target_turn_seq === 'number' && dispatch.target_turn_seq > 1) ||
    dispatch.mode === 'resume' ||
    dispatch.mode === 'clone_resume';
  const roundLabel =
    typeof dispatch.target_turn_seq === 'number' && dispatch.target_turn_seq > 1
      ? t('workbench.dispatch.roundLabel', { n: dispatch.target_turn_seq })
      : t('workbench.dispatch.resumeRoundLabel');

  const canLocateCallback =
    dispatch.state === 'callback_delivered' && Boolean(callbackRecordId && onLocateCallback);

  return (
    <div
      id={`dp-card-${dispatch.job_id}`}
      data-testid={`dispatch-card-${dispatch.job_id}`}
      data-dispatch-job={dispatch.job_id}
      data-dispatch-state={dispatch.state}
      className={`dp-card${isSettled ? ' is-settled' : ''}${located ? ' is-located' : ''}`}
    >
      {/* 1. 头部行：身份 + Harness·模型 + 活态阶段 */}
      <div className="dp-hd">
        <div className="dp-id">
          {dispatch.kind === 'clone' ? (
            <>
              {dispatch.employee_id ? (
                <EmployeeAvatar
                  employeeId={dispatch.employee_id}
                  size={18}
                  testId={`dp-av-${dispatch.job_id}`}
                />
              ) : null}
              <span className="dp-kind is-clone">{t('workbench.dispatch.kind.clone')}</span>
              <span className="dp-name">
                {dispatch.clone_label ||
                  dispatch.employee_title ||
                  t('workbench.dispatch.kind.cloneFallback')}
              </span>
            </>
          ) : dispatch.kind === 'employee' ? (
            <>
              {dispatch.employee_id ? (
                <EmployeeAvatar
                  employeeId={dispatch.employee_id}
                  size={18}
                  testId={`dp-av-${dispatch.job_id}`}
                />
              ) : null}
              <span className="dp-name">
                {dispatch.employee_id
                  ? `@${dispatch.employee_id}`
                  : dispatch.employee_title || t('workbench.dispatch.kind.employee')}
              </span>
              <span className="dp-kind is-employee">{t(modeLabelKeyOf(dispatch))}</span>
            </>
          ) : (
            <>
              <span className="dp-worker-ic" aria-hidden="true">
                <Terminal size={11} strokeWidth={2} />
              </span>
              <span className="dp-name">
                {dispatch.clone_label ||
                  dispatch.employee_title ||
                  t('workbench.dispatch.kind.worker')}
              </span>
              <span className="dp-kind is-worker">{t(modeLabelKeyOf(dispatch))}</span>
            </>
          )}
        </div>

        <span
          className="dp-model"
          data-testid={`dp-model-${dispatch.job_id}`}
          title={modelTooltip}
        >
          <span>{harnessLabel}</span>
          <span className="dp-hm-sep" aria-hidden="true">
            ·
          </span>
          <span>{modelLabel}</span>
        </span>

        {canLocateCallback ? (
          <button
            type="button"
            className={`dp-stage ${stageMeta.className}`}
            data-testid={`dp-stage-${dispatch.job_id}`}
            title={t('workbench.dispatch.locateCallbackHint')}
            onClick={() => {
              if (callbackRecordId) onLocateCallback?.(callbackRecordId);
            }}
          >
            <Check size={11} strokeWidth={2.2} aria-hidden="true" />
            <span>{t(stageMeta.labelKey)}</span>
          </button>
        ) : (
          <span
            className={`dp-stage ${stageMeta.className}`}
            data-testid={`dp-stage-${dispatch.job_id}`}
          >
            {stageMeta.showDot ? <i className="sdot" aria-hidden="true" /> : null}
            {stageMeta.showCheck ? <Check size={11} strokeWidth={2.2} aria-hidden="true" /> : null}
            <span>{t(stageMeta.labelKey)}</span>
          </span>
        )}
      </div>

      {/* 2. 任务内容行：文件胶囊直开 FileViewer 或 行内 Prompt 原地展开 */}
      <div className="dp-body">
        {showFileMode && dispatch.prompt_file ? (
          <div className="dp-file-row">
            <button
              type="button"
              className="dp-file-chip"
              data-testid={`dp-prompt-file-${dispatch.job_id}`}
              title={t('workbench.dispatch.previewPromptFileTitle', { path: dispatch.prompt_file })}
              onClick={() => onPreviewFile?.(dispatch.prompt_file!)}
            >
              <FileText size={12} strokeWidth={1.8} aria-hidden="true" />
              <span>{promptFileBase}</span>
            </button>
            {dispatch.task_summary ? (
              <span className="dp-file-sum" title={dispatch.task_summary}>
                {dispatch.task_summary}
              </span>
            ) : null}
          </div>
        ) : (
          <div className="dp-inline-wrap">
            <div
              className={`dp-inline-txt${promptExpanded ? ' is-open' : ''}`}
              data-testid={`dp-inline-prompt-${dispatch.job_id}`}
            >
              {inlineFullText || t('workbench.dispatch.emptyPrompt')}
            </div>
            {inlineFullText.length > 0 ? (
              <div className="dp-inline-acts">
                <button
                  type="button"
                  className="dp-expand-btn"
                  data-testid={`dp-expand-prompt-${dispatch.job_id}`}
                  aria-expanded={promptExpanded}
                  onClick={() => setPromptExpanded((v) => !v)}
                >
                  <span>
                    {promptExpanded
                      ? t('workbench.dispatch.collapsePrompt')
                      : t('workbench.dispatch.expandPrompt')}
                  </span>
                  {promptExpanded ? (
                    <ChevronDown size={11} aria-hidden="true" />
                  ) : (
                    <ChevronRight size={11} aria-hidden="true" />
                  )}
                </button>
                {promptExpanded && isVeryLongInline ? (
                  <button
                    type="button"
                    className="dp-expand-btn"
                    data-testid={`dp-fullscreen-prompt-${dispatch.job_id}`}
                    title={t('workbench.dispatch.viewFullPrompt')}
                    onClick={() => setFullModalOpen(true)}
                  >
                    <Maximize2 size={10} aria-hidden="true" />
                  </button>
                ) : null}
              </div>
            ) : null}
          </div>
        )}
      </div>

      {/* 3. 底栏行：单号、续接轮次、耗时 + 定位回传 / 快捷跳转 */}
      <div className="dp-foot">
        <div className="dp-foot-meta">
          <span className="font-mono">{dispatch.job_id}</span>
          {showRoundBadge ? <span className="dp-round-pill">{roundLabel}</span> : null}
          {durationStr ? (
            <span className="tabular-nums">
              {dispatch.state === 'cancelled'
                ? t('workbench.dispatch.elapsedCancelled', { d: durationStr })
                : isSettled
                  ? t('workbench.dispatch.elapsedTotal', { d: durationStr })
                  : t('workbench.dispatch.elapsedRunning', { d: durationStr })}
            </span>
          ) : null}
        </div>

        <div className="dp-foot-acts">
          {canLocateCallback ? (
            <button
              type="button"
              className="dp-jump-btn"
              data-testid={`dp-locate-cb-${dispatch.job_id}`}
              onClick={() => {
                if (callbackRecordId) onLocateCallback?.(callbackRecordId);
              }}
            >
              <span>{t('workbench.dispatch.locateCallback')}</span>
              <ArrowDown size={11} aria-hidden="true" />
            </button>
          ) : null}

          {isClaiming ? (
            <button
              type="button"
              className="dp-jump-btn is-claiming"
              data-testid={`dp-jump-${dispatch.job_id}`}
              disabled
              title={t('workbench.dispatch.claimingHint')}
            >
              <span className="dp-spin" aria-hidden="true" />
              <span>{t('workbench.dispatch.claimingButton')}</span>
            </button>
          ) : canJump ? (
            <button
              type="button"
              className={`dp-jump-btn${isDecisionPending ? ' is-primary' : ''}`}
              data-testid={`dp-jump-${dispatch.job_id}`}
              onClick={() => {
                if (dispatch.target_session_id) {
                  onSelectSession?.(dispatch.target_session_id, dispatch);
                }
              }}
            >
              <span>
                {isDecisionPending
                  ? t('workbench.dispatch.jumpToDecision')
                  : t('workbench.dispatch.jumpToSession')}
              </span>
              <ArrowRight size={11} aria-hidden="true" />
            </button>
          ) : null}
        </div>
      </div>

      {/* 超长行内 Prompt (>2000 字) 只读全屏弹层 */}
      {fullModalOpen ? (
        <div
          className="dp-prompt-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={t('workbench.dispatch.fullPromptTitle')}
          onClick={() => setFullModalOpen(false)}
        >
          <div className="dp-prompt-modal" onClick={(e) => e.stopPropagation()}>
            <div className="dp-prompt-modal-hd">
              <span className="font-mono">{dispatch.job_id}</span>
              <span>{t('workbench.dispatch.fullPromptTitle')}</span>
              <button
                type="button"
                className="dp-expand-btn ml-auto"
                onClick={() => setFullModalOpen(false)}
                aria-label={t('common.close')}
              >
                <X size={12} aria-hidden="true" />
              </button>
            </div>
            <pre className="dp-prompt-modal-body">{inlineFullText}</pre>
          </div>
        </div>
      ) : null}
    </div>
  );
}

export interface DispatchProcessGroupProps {
  dispatches: readonly DispatchRunProjection[];
  locatedJobId?: string | null;
  callbackRecordIdByJobId?: ReadonlyMap<string, string>;
  onPreviewFile?: (filePath: string) => void;
  onSelectSession?: (sessionId: string, dispatch: DispatchRunProjection) => void;
  onLocateCallback?: (recordId: string) => void;
}

export function DispatchProcessGroup({
  dispatches,
  locatedJobId = null,
  callbackRecordIdByJobId,
  onPreviewFile,
  onSelectSession,
  onLocateCallback,
}: DispatchProcessGroupProps) {
  const { t } = useTranslation();
  if (dispatches.length === 0) return null;
  if (dispatches.length === 1) {
    const item = dispatches[0];
    return (
      <DispatchProcessCard
        dispatch={item}
        located={locatedJobId === item.job_id}
        callbackRecordId={callbackRecordIdByJobId?.get(item.job_id) ?? null}
        onPreviewFile={onPreviewFile}
        onSelectSession={onSelectSession}
        onLocateCallback={onLocateCallback}
      />
    );
  }

  return (
    <div className="dp-group" data-testid="dispatch-concurrent-group">
      <div className="dp-group-hd">
        <span className="dp-gcnt">
          {t('workbench.dispatch.concurrentCount', { n: dispatches.length })}
        </span>
        <span>{t('workbench.dispatch.concurrentSubtitle')}</span>
      </div>
      {dispatches.map((item) => (
        <DispatchProcessCard
          key={item.job_id}
          dispatch={item}
          located={locatedJobId === item.job_id}
          callbackRecordId={callbackRecordIdByJobId?.get(item.job_id) ?? null}
          onPreviewFile={onPreviewFile}
          onSelectSession={onSelectSession}
          onLocateCallback={onLocateCallback}
        />
      ))}
    </div>
  );
}

export default DispatchProcessCard;
