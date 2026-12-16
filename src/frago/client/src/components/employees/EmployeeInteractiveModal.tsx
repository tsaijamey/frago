/**
 * EmployeeInteractiveModal — 多员工交互决策 / 图示大浮窗。
 *
 * 严格 1:1 复现权威原型与四阶段规格书：
 * - 统一全站宽浮窗基准（`--modal-w: min(920px, 90vw)` × `--modal-h: min(84vh, 800px)`）；
 * - 顶栏左侧强制标明所属 Employee（40px 圆形头像 + 员工名 + 精简头衔）与来源微标（主任务 / 关联 Worker 任务）；
 * - 顶栏右侧展示队列位置 + 平滑动态自减 SVG 圆环 +「倒计时结束自动重新排队」（悬浮显示精确剩余秒数），
 *   移除顶栏下方重复细横进度条；
 * - 决策提交后通过 `/api/workbench/sessions/{sid}/send` 真实投递答复，立即移出队列并停表，
 *   但**绝不自动关闭窗口**；
 * - 队列切换三路径保持遮罩稳定不闪烁，浮窗本体平滑平移缩放过渡（支持 `prefers-reduced-motion` 降级）。
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { ArrowUpRight, Bot, Check, Clock, Loader2, X } from 'lucide-react';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { ModalTransitionPhase } from '@/hooks/useEmployeeModalQueue';
import { composeAnswer, isMany } from '@/utils/decisionBlock';
import {
  EMQ_RING_C,
  EMQ_RING_R,
  computeCountdownRing,
  type EmployeeModalQueueItem,
} from '@/utils/employeeModalQueue';
import { useSessionLedgerStore, type LedgerQueuedItem } from '@/stores/sessionLedgerStore';
import EmployeeAvatar from './EmployeeAvatar';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

const MODAL_SUBMIT_FALLBACK_ERROR = '提交未送达，已保留你的选择与备注，请稍后重试';
const MODAL_SUBMIT_TECH_ERROR_RE =
  /\bHTTP\s*\d{3}\b|Failed to fetch|NetworkError|TypeError|SyntaxError|AbortError|ECONN|ETIMEDOUT|queue_rev|inbox_rev|boot_id|ontology|status\s*\d{3}/i;

/** 将底层异常或状态码映射为用户可懂的大白话，严禁向界面暴露 HTTP 状态码或工程术语（C-3）。 */
export function humanizeModalSubmitError(err: unknown): string {
  const raw = err instanceof Error ? err.message.trim() : typeof err === 'string' ? err.trim() : '';
  if (!raw || MODAL_SUBMIT_TECH_ERROR_RE.test(raw)) {
    return MODAL_SUBMIT_FALLBACK_ERROR;
  }
  return raw;
}

async function sendDecisionToSession(sessionId: string, text: string): Promise<void> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/send`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // 传 wait: false 走异步入队调度，立即返回不阻塞等整轮（防 180s 超时与 120s 倒计时打架）
      body: JSON.stringify({ text, wait: false }),
    }
  );
  if (!res.ok) {
    let detail = '';
    try {
      const body = (await res.json()) as { detail?: string };
      detail = typeof body.detail === 'string' ? body.detail.trim() : '';
    } catch {
      detail = '';
    }
    throw new Error(humanizeModalSubmitError(detail));
  }
  try {
    const body = (await res.json()) as {
      items?: LedgerQueuedItem[];
      queue_rev?: number;
      abort_epoch?: number;
      queue_suspended?: boolean;
      block_reason?: string | null;
      server_boot_id?: string;
    };
    if (body && Array.isArray(body.items)) {
      useSessionLedgerStore.getState().applyQueueSnapshot(sessionId, {
        items: body.items,
        queueRev: typeof body.queue_rev === 'number' ? body.queue_rev : undefined,
        abortEpoch: typeof body.abort_epoch === 'number' ? body.abort_epoch : undefined,
        queueSuspended: body.queue_suspended,
        blockReason: body.block_reason,
        serverBootId: body.server_boot_id ?? null,
        allowUnversioned: typeof body.queue_rev !== 'number',
      });
    }
  } catch {
    /* 允许空体或非 JSON 成功响应 */
  }
}

export interface EmployeeInteractiveModalProps {
  activeItem: EmployeeModalQueueItem | null;
  employee: EmployeePost | null;
  queueLength: number;
  decided: boolean;
  decisionSummary: string;
  decidedAt: string;
  notice: string;
  remainingMs: number;
  durationSec: number;
  transitionPhase: ModalTransitionPhase;
  /** 可选自定义发送实现（供单测注入，缺省走真实 `/api/workbench/sessions/{sid}/send`）。 */
  onSendDecision?: (sessionId: string, text: string) => Promise<void>;
  /** 提交请求在途状态变更通知（用于暂停/恢复倒计时，防止请求未完被倒计时切走）。 */
  onSubmittingChange?: (submitting: boolean) => void;
  /** 收起浮窗并直达该条目对应的具体会话（未决策与已决策复核态均可用，提交在途禁用）。 */
  onGoToSession?: (item: EmployeeModalQueueItem) => void;
  onDecided: (summary: string, expectedItemId?: string) => void;
  onClose: (dismissToCapsule?: boolean) => void;
}

export default function EmployeeInteractiveModal({
  activeItem,
  employee,
  queueLength,
  decided,
  decisionSummary,
  decidedAt,
  notice,
  remainingMs,
  durationSec,
  transitionPhase,
  onSendDecision,
  onSubmittingChange,
  onGoToSession,
  onDecided,
  onClose,
}: EmployeeInteractiveModalProps) {
  const { t } = useTranslation();
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const [note, setNote] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const activeItemId = activeItem?.id;
  const activeItemIdRef = useRef<string | undefined>(activeItemId);
  activeItemIdRef.current = activeItemId;
  const activeTriggerKind = activeItem?.triggerKind;
  const activeDecisionBlock = activeItem?.decisionBlock;

  // 切换队列条目时重置表单选态与错误
  useEffect(() => {
    if (!activeItemId) return;
    setSubmitError(null);
    setSubmitting(false);
    onSubmittingChange?.(false);
    setNote(activeDecisionBlock?.draft ?? '');
    if (activeTriggerKind === 'stop_card' && activeDecisionBlock) {
      const opts = activeDecisionBlock.options;
      const rec = opts.find((o) => o.recommended) ?? opts[0];
      setSelectedKeys(rec ? [rec.key] : []);
    } else {
      setSelectedKeys([]);
    }
  }, [activeItemId, activeTriggerKind, activeDecisionBlock, onSubmittingChange]);

  // Esc 关闭浮窗（收起至胶囊或结束当前已决策浮窗）
  useEffect(() => {
    if (!activeItem) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) {
        e.preventDefault();
        onClose(true);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [activeItem, submitting, onClose]);

  const snap = useMemo(
    () => computeCountdownRing(remainingMs, durationSec, decided),
    [remainingMs, durationSec, decided]
  );

  if (!activeItem) return null;

  const empTitle = employee?.title || activeItem.employeeId;
  const empRole = employee?.description || employee?.work_scope || '';
  const qPosText = decided
    ? queueLength > 0
      ? `已移出队列 · 余 ${queueLength} 位待拍板`
      : '已移出队列 · 队列已清空'
    : `第 1 / ${Math.max(1, queueLength)} 位员工`;

  const kindLabel = '最后 stop 交互卡';

  const tipText = decided
    ? '已决策 · 已移出队列并停表'
    : `剩余 ${snap.remSec} 秒（${snap.formattedTime}）`;

  const winPhaseClass =
    transitionPhase === 'leaving'
      ? 'is-leaving'
      : transitionPhase === 'entering-init'
        ? 'is-entering-init'
        : transitionPhase === 'entering'
          ? 'is-entering'
          : '';

  const block = activeItem.decisionBlock;
  const multiSelect = block ? isMany(block) : false;

  const toggleOption = (key: string) => {
    if (decided || submitting) return;
    if (multiSelect) {
      setSelectedKeys((prev) =>
        prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]
      );
    } else {
      setSelectedKeys([key]);
    }
  };

  const handleSubmitStopCard = async () => {
    if (!block || decided || submitting) return;
    const pickedOptions = block.options.filter((o) => selectedKeys.includes(o.key));
    const trimmedNote = note.trim();
    if (block.type !== 'text-answer' && pickedOptions.length === 0) return;
    if (block.type === 'text-answer' && !trimmedNote) return;

    const answerText = composeAnswer(block, pickedOptions, trimmedNote);
    const summaryText =
      pickedOptions.length > 0
        ? pickedOptions.map((o) => `[${o.key}] ${o.label}`).join('、') +
          (trimmedNote ? `（附注：${trimmedNote}）` : '')
        : trimmedNote;

    const targetItemId = activeItem.id;
    const targetSessionId = activeItem.sessionId;
    const modalIntentId = `modal-decision-${targetItemId}-${Date.now()}`;
    setSubmitting(true);
    onSubmittingChange?.(true);
    setSubmitError(null);
    // 同源立即入账在途乐观意图，确保浮窗点击当帧即锁住会话页内嵌 DecisionCard（修复案例 B）
    useSessionLedgerStore.getState().addOptimisticIntent({
      clientIntentId: modalIntentId,
      sessionId: targetSessionId,
      kind: 'decision_answer',
      text: answerText,
      source: 'modal',
      createdAt: Date.now(),
    });
    try {
      const sender = onSendDecision ?? sendDecisionToSession;
      await sender(targetSessionId, answerText);
      onDecided(`已选择 ${summaryText}`, targetItemId);
    } catch (err) {
      useSessionLedgerStore.getState().ackOptimisticIntent(targetSessionId, modalIntentId);
      if (activeItemIdRef.current === targetItemId) {
        setSubmitError(humanizeModalSubmitError(err));
      }
    } finally {
      if (activeItemIdRef.current === targetItemId) {
        setSubmitting(false);
      }
      onSubmittingChange?.(false);
    }
  };

  const canConfirmStopCard =
    !decided &&
    !submitting &&
    Boolean(block) &&
    (block?.type === 'text-answer' ? note.trim().length > 0 : selectedKeys.length > 0);

  return createPortal(
    <div
      className="emq-modal"
      data-testid="emp-queue-modal"
      role="dialog"
      aria-modal="true"
      aria-label="员工交互浮窗"
    >
      <div
        className="emq-bd"
        data-testid="emq-modal-backdrop"
        onClick={() => {
          if (!submitting) onClose(true);
        }}
      />
      <div
        className={`emq-win ${winPhaseClass}`.trim()}
        data-testid="emq-modal-window"
        data-trigger-kind={activeItem.triggerKind}
        data-emp-id={activeItem.employeeId}
        data-decided={decided ? 'true' : 'false'}
      >
        <div className="emq-hd">
          <div className="emq-id">
            <EmployeeAvatar
              employeeId={activeItem.employeeId}
              avatar={employee?.avatar_resolved}
              size={40}
              testId="emq-modal-avatar"
              ariaLabel={empTitle}
            />
            <div className="emq-id-meta">
              <div className="emq-id-row1">
                <span className="emq-emp-name" data-testid="emq-modal-emp-name">
                  {empTitle}
                </span>
                {empRole ? <span className="emq-emp-role">{empRole}</span> : null}
              </div>
              <div className="emq-id-row2">
                <span className="emq-source-pill is-kind" data-testid="emq-modal-kind-pill">
                  {kindLabel}
                </span>
                {activeItem.sourceType === 'worker' ? (
                  <span
                    className="emq-source-pill is-worker"
                    data-testid="modal-worker-source-tag"
                  >
                    <Bot size={11.5} strokeWidth={1.8} />
                    关联执行任务 · {activeItem.workerTaskTitle || activeItem.sessionTitle}
                  </span>
                ) : (
                  <span className="emq-source-pill" data-testid="modal-employee-source-tag">
                    所属员工主任务
                  </span>
                )}
              </div>
            </div>
          </div>

          <div className="emq-ctrl">
            <span className="emq-qpos" data-testid="modal-queue-pos">
              {qPosText}
            </span>
            <span
              className={`emq-timer ${snap.isUrgent ? 'is-urgent' : ''} ${decided ? 'is-stopped' : ''}`}
              tabIndex={0}
              data-testid="modal-countdown"
              data-remaining-sec={String(snap.remSec)}
              data-ring-ratio={snap.ratio.toFixed(4)}
              title={tipText}
              aria-label={decided ? '已决策 · 已移出队列' : `倒计时结束自动重新排队，${tipText}`}
            >
              {decided ? (
                <>
                  <Check size={13.5} strokeWidth={2.2} />
                  <span className="emq-timer-txt">已决策 · 已移出队列</span>
                </>
              ) : (
                <>
                  <svg
                    className="emq-ring-svg"
                    viewBox="0 0 20 20"
                    width="18"
                    height="18"
                    aria-hidden="true"
                    data-testid="modal-countdown-ring"
                  >
                    <circle
                      className="emq-ring-track"
                      cx="10"
                      cy="10"
                      r={EMQ_RING_R}
                      strokeWidth="2.1"
                    />
                    <circle
                      className="emq-ring-prog"
                      cx="10"
                      cy="10"
                      r={EMQ_RING_R}
                      strokeWidth="2.1"
                      strokeLinecap="round"
                      style={{
                        strokeDasharray: EMQ_RING_C,
                        strokeDashoffset: snap.dashOffset,
                      }}
                    />
                  </svg>
                  <span className="emq-timer-txt">倒计时结束自动重新排队</span>
                </>
              )}
              <span
                className="emq-ring-tip"
                role="tooltip"
                data-testid="modal-countdown-tooltip"
              >
                {tipText}
              </span>
            </span>

            <button
              type="button"
              className="emq-close"
              data-testid="modal-close-btn"
              title="收起至顶部胶囊 (Esc)"
              aria-label="Close"
              disabled={submitting}
              onClick={() => onClose(true)}
            >
              <X size={15} strokeWidth={1.8} />
            </button>
          </div>
        </div>

        <div className="emq-body">
          {notice ? (
            <div className="emq-notice-bar" data-testid="emq-notice-bar">
              <Clock size={14} strokeWidth={1.8} />
              <span>{notice}</span>
            </div>
          ) : null}

          {decided ? (
            <div className="emq-decided-banner" data-testid="emq-decided-banner">
              <Check size={16} strokeWidth={2.2} style={{ color: 'var(--accent-primary)', flexShrink: 0, marginTop: 1 }} />
              <div>
                <div className="t">已决策 · {decidedAt}</div>
                <div className="d">
                  {decisionSummary}。该条目已立即移出待拍板队列并停止倒计时，当前窗口保持打开供你复核。
                </div>
              </div>
            </div>
          ) : null}

          <div className="emq-section-head">
            <div className="emq-title">{activeItem.title}</div>
            {activeItem.description ? (
              <div className="emq-desc">{activeItem.description}</div>
            ) : null}
            <div className="emq-meta-line">
              {onGoToSession ? (
                <button
                  type="button"
                  className="emq-session-link"
                  data-testid="emq-session-link"
                  disabled={submitting}
                  title={t('employees.interactiveModal.goToSessionTitle', {
                    title: activeItem.sessionTitle,
                    defaultValue: `收起浮窗并前往会话：${activeItem.sessionTitle}`,
                  })}
                  onClick={() => {
                    if (!submitting) onGoToSession(activeItem);
                  }}
                >
                  <span>
                    {t('employees.interactiveModal.sessionMeta', {
                      title: activeItem.sessionTitle,
                      defaultValue: `所属会话：${activeItem.sessionTitle}`,
                    })}
                  </span>
                  <ArrowUpRight size={12} strokeWidth={1.9} className="emq-session-link-ico" />
                </button>
              ) : (
                <span>
                  {t('employees.interactiveModal.sessionMeta', {
                    title: activeItem.sessionTitle,
                    defaultValue: `所属会话：${activeItem.sessionTitle}`,
                  })}
                </span>
              )}
              {activeItem.requeuedCount > 0 ? (
                <span>· 已超时重排 {activeItem.requeuedCount} 次</span>
              ) : null}
            </div>
          </div>

          {activeItem.triggerKind === 'stop_card' && block ? (
            <>
              {block.options.length > 0 ? (
                <div
                  className="emq-opts"
                  role={multiSelect ? 'group' : 'radiogroup'}
                  aria-label="决策选项"
                  data-testid="emq-stop-card-options"
                >
                  {block.options.map((opt) => {
                    const active = selectedKeys.includes(opt.key);
                    return (
                      <button
                        key={opt.key}
                        type="button"
                        className={`emq-opt ${active ? 'on' : ''}`}
                        data-testid={`emq-opt-${opt.key}`}
                        aria-pressed={active}
                        disabled={decided || submitting}
                        onClick={() => toggleOption(opt.key)}
                      >
                        <span className="emq-opt-key">{opt.key}</span>
                        <span className="emq-opt-body">
                          <span className="emq-opt-top">
                            <span className="emq-opt-lbl">{opt.label}</span>
                            {opt.recommended ? (
                              <span className="emq-opt-rec">推荐</span>
                            ) : null}
                          </span>
                          <span className="emq-opt-eff">{opt.effect}</span>
                        </span>
                      </button>
                    );
                  })}
                </div>
              ) : null}

              {block.why ? <div className="emq-why">{block.why}</div> : null}

              {!decided ? (
                <textarea
                  className="emq-note-inp"
                  data-testid="emq-decision-note"
                  value={note}
                  disabled={submitting}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder={
                    block.type === 'text-answer'
                      ? '输入你的答复…'
                      : '可选：补充给该员工的执行备注…'
                  }
                />
              ) : null}
            </>
          ) : null}

          {submitError ? (
            <div className="rounded-[8px] border border-accent-error-border bg-accent-error-10 px-3 py-2 text-[12px] text-accent-error">
              {submitError}
            </div>
          ) : null}
        </div>

        <div className="emq-ft">
          {decided ? (
            <>
              <span className="emq-ft-hint" data-testid="emq-decided-footer-hint">
                已决策并停表，窗口不会自动关闭；关闭后
                {queueLength > 0
                  ? `自动展示下一位员工（余 ${queueLength} 位）`
                  : '返回员工驾驶舱'}
                。
              </span>
              <div className="emq-ft-acts">
                {onGoToSession ? (
                  <button
                    type="button"
                    className="emp-btn"
                    data-testid="emq-goto-session-btn"
                    disabled={submitting}
                    title={t('employees.interactiveModal.goToSessionTitle', {
                      title: activeItem.sessionTitle,
                      defaultValue: `收起浮窗并前往会话：${activeItem.sessionTitle}`,
                    })}
                    onClick={() => {
                      if (!submitting) onGoToSession(activeItem);
                    }}
                  >
                    <ArrowUpRight size={13} strokeWidth={1.9} />
                    {t('employees.interactiveModal.goToSession', '前往会话')}
                  </button>
                ) : null}
                <button
                  type="button"
                  className="emp-btn emp-btn-primary"
                  data-testid="emq-close-after-decide-btn"
                  onClick={() => onClose(false)}
                >
                  {queueLength > 0
                    ? `关闭窗口并查看下一位 (${queueLength})`
                    : '完成并关闭窗口'}
                </button>
              </div>
            </>
          ) : (
            <>
              <span className="emq-ft-hint">
                超时未决策将自动关闭并排回队尾；提交决策后立即移出队列并停表，保留窗口供复核。
              </span>
              <div className="emq-ft-acts">
                {onGoToSession ? (
                  <button
                    type="button"
                    className="emp-btn"
                    data-testid="emq-goto-session-btn"
                    disabled={submitting}
                    title={t('employees.interactiveModal.goToSessionTitle', {
                      title: activeItem.sessionTitle,
                      defaultValue: `收起浮窗并前往会话：${activeItem.sessionTitle}`,
                    })}
                    onClick={() => {
                      if (!submitting) onGoToSession(activeItem);
                    }}
                  >
                    <ArrowUpRight size={13} strokeWidth={1.9} />
                    {t('employees.interactiveModal.goToSession', '前往会话')}
                  </button>
                ) : null}
                <button
                  type="button"
                  className="emp-btn"
                  data-testid="emq-defer-btn"
                  disabled={submitting}
                  onClick={() => onClose(false)}
                >
                  暂不拍板（排回队尾）
                </button>
                <button
                  type="button"
                  className="emp-btn emp-btn-primary"
                  data-testid="emq-confirm-decision-btn"
                  disabled={!canConfirmStopCard}
                  onClick={() => void handleSubmitStopCard()}
                >
                  {submitting ? (
                    <Loader2 size={13} className="cs-spin" />
                  ) : (
                    <Check size={13} strokeWidth={2} />
                  )}
                  确认拍板
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>,
    document.body
  );
}
