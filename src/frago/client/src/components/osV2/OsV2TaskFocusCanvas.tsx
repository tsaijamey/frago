/**
 * OsV2TaskFocusCanvas — L3 无窗 70/30 单任务协作与拍板画布。
 *
 * 严格落实红线与 PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1：
 * - 100% 复用既有 `useWorkbenchRecords`、`useSessionQueue`、`useDecisionCards`、`useSessionLedgerStore`、
 *   `sessionCommands.ts`、`sessionLifecycleOf`、`RecordStream`、`Composer`、`DecisionCardContext`；
 * - 强制由父层挂载 `key={sessionId}`，且组件内二次校验 `recordsSessionId === sessionId` 防跨会话串流；
 * - 补齐 1.0 同级中断未完成（状态 A）与执行失败（状态 B）闭环：顶栏红标、整行暗红告警横幅、
 *   「定位中断点 / 从中断处恢复 / 重试恢复」、向 `RecordStream` 透传 `abortedToolCallId` & `abortLocateSeq`、
 *   以及右侧伴随栏红标与速切红点联动；
 * - 修复 L3 预热空窗状态分裂：当新会话刚认领但尚未刷入列表时，顶栏徽标、首句兜底标题、流内预热卡、
 *   队列与底部输入区五处严格同频，绝不闪现「已完成」或裸露 UUID。
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  ArrowLeft,
  Check,
  Crosshair,
  Eye,
  FileCode2,
  Layers,
  Loader2,
  RotateCcw,
} from 'lucide-react';
import { checkStalledIntents, submitDecisionCard } from '@/commands/sessionCommands';
import {
  countInFlightDispatches,
  isHarnessDisabled,
  isQueueCircuitBreakerBlockReason,
  projectSessionWithOptimistic,
  projectSessionsWithOptimistic,
  type DispatchRunProjection,
} from '@/ontology/runtime';
import { useDisabledHarnesses } from '@/hooks/useAgentClients';
import { useOptimisticSessionIntents } from '@/hooks/useOptimisticSessionProjection';
import { isSessionWaitingDecision } from '@/utils/employeeModalQueue';
import {
  createStableWorkbenchNoticeSelector,
  selectLatestFailedIntent,
} from '@/selectors/sessionWorkbenchSelectors';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useUIStore } from '@/stores/uiStore';
import { resolveComposerNotice } from '@/utils/workbenchNoticeCopy';
import {
  computeLaunchElapsedMs,
  extractLaunchPromptPreview,
  formatLaunchClock,
} from '@/utils/launchCopy';
import { revealSessionPath } from '@/api';
import {
  activityTs,
  isSessionAlive,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import { trailSettled, useWorkbenchRecords } from '@/hooks/useWorkbenchRecords';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import { useSessionQueue } from '@/hooks/useSessionQueue';
import { useCallbackInbox } from '@/hooks/useCallbackInbox';
import { useSessionDispatches } from '@/hooks/useSessionDispatches';
import { useSessionChildren } from '@/hooks/useSessionChildren';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import { useSessionObserver } from '@/hooks/useSessionObserver';
import { useSessionFiles } from '@/hooks/useSessionFiles';
import { formatHarnessDisplayName, formatModelDisplayName } from '@/utils/dispatchRecords';
import { DecisionCardContext } from '@/components/sessionWorkbench/DecisionCard';
import RecordStream from '@/components/sessionWorkbench/RecordStream';
import Composer from '@/components/sessionWorkbench/Composer';
import SessionFiles from '@/components/sessionWorkbench/SessionFiles';
import FileViewer from '@/components/sessionWorkbench/FileViewer';
import { sessionLifecycleOf, shortAge } from '@/components/sessionWorkbench/SessionItem';
import { OsV2L3WarmingCard } from './OsV2LaunchUI';
import { cleanV2SessionTitle, isV2SessionRunning } from './osV2Logic';

export interface OsV2ReturnParentInfo {
  parentSessionId: string;
  parentTitle: string;
  jobId?: string | null;
  dispatch?: DispatchRunProjection | null;
}

export interface OsV2TaskFocusCanvasProps {
  sessionId: string;
  session: WorkbenchSession | null;
  siblingSessions: WorkbenchSession[];
  isIndependent: boolean;
  pendingLaunch?: SessionLaunch | null;
  onDismissLaunch?: () => void;
  onEditRetryLaunch?: () => void;
  onRecordsChange?: (sessionId: string | null, count: number) => void;
  onSelectSibling: (sessionId: string) => void;
  onSelectChildSession?: (sessionId: string, dispatch?: DispatchRunProjection) => void;
  returnToParent?: OsV2ReturnParentInfo | null;
  onReturnToParent?: () => void;
  initialScrollTop?: number | null;
  onSessionReplied?: (sessionId: string) => void;
}

/**
 * 独立预热计时叶子组件：将 1s setInterval 隔离在最小文本节点内，彻底消除 OsV2TaskFocusCanvas 顶层整树每秒重渲染。
 */
function WarmingClockBadge({ pendingLaunch }: { pendingLaunch: SessionLaunch }) {
  const [warmNow, setWarmNow] = useState(() => Date.now());
  useEffect(() => {
    setWarmNow(Date.now());
    const id = setInterval(() => setWarmNow(Date.now()), 1_000);
    return () => clearInterval(id);
  }, [pendingLaunch.handle]);

  return (
    <span className="v2-l3-warm-clock" data-testid="v2-l3-head-time">
      {formatLaunchClock(computeLaunchElapsedMs(pendingLaunch, warmNow))}
    </span>
  );
}

export default function OsV2TaskFocusCanvas({
  sessionId,
  session,
  siblingSessions,
  isIndependent,
  pendingLaunch = null,
  onDismissLaunch,
  onEditRetryLaunch,
  onRecordsChange,
  onSelectSibling,
  onSelectChildSession,
  returnToParent = null,
  onReturnToParent,
  initialScrollTop = null,
  onSessionReplied,
}: OsV2TaskFocusCanvasProps) {
  const { t } = useTranslation();
  const showToast = useUIStore((s) => s.showToast);
  const disabledHarnesses = useDisabledHarnesses();

  const { intentsBySession: optimisticIntentsBySession, nowMs: optimisticNowMs } =
    useOptimisticSessionIntents();
  const projectedSession = useMemo(
    () =>
      session
        ? projectSessionWithOptimistic(
            session,
            optimisticIntentsBySession[session.session_id],
            optimisticNowMs
          )
        : null,
    [session, optimisticIntentsBySession, optimisticNowMs]
  );
  const projectedSiblings = useMemo(
    () =>
      projectSessionsWithOptimistic(
        siblingSessions,
        optimisticIntentsBySession,
        optimisticNowMs
      ),
    [siblingSessions, optimisticIntentsBySession, optimisticNowMs]
  );

  const baseRunning = projectedSession ? isV2SessionRunning(projectedSession) : false;
  const live = projectedSession ? isSessionAlive(projectedSession) || baseRunning : true;

  const {
    records,
    recordsSessionId,
    loading,
    loadingOlder,
    hasOlder,
    error,
    loadOlder,
    reload,
    awaitingAgent,
    outbound,
    trails,
    deliveredAt,
  } = useWorkbenchRecords(sessionId, { live });

  // 双保险防跨会话串流
  const scopedRecords = recordsSessionId === sessionId ? records : [];

  useEffect(() => {
    onRecordsChange?.(recordsSessionId, scopedRecords.length);
  }, [recordsSessionId, scopedRecords.length, onRecordsChange]);

  // 预热空窗统一判定：新会话刚认领切入 L3、尚未刷进全量列表（projectedSession 为空）时，五处同频按 warming 渲染
  const isWarming = Boolean(
    pendingLaunch && pendingLaunch.phase !== 'failed' && !projectedSession
  );

  // P1-2: 参照 SessionWorkbenchPage 计算 latestTrail / inFlight，令 sessionRunning 纳入 awaitingAgent、在途态与预热态
  const latestTrail = useMemo(() => {
    for (let i = trails.length - 1; i >= 0; i -= 1) {
      if (!trails[i].expired) return trails[i];
    }
    return null;
  }, [trails]);
  const inFlight = latestTrail !== null && !trailSettled(latestTrail);
  const sessionRunning = Boolean(baseRunning || awaitingAgent || inFlight || isWarming);

  // 100% 复用 1.0 未配对 tool.call 倒查逻辑，精确定位中断工具卡片
  const abortedToolInfo = useMemo<{ id: string; name: string } | null>(() => {
    if (!sessionId || recordsSessionId !== sessionId || scopedRecords.length === 0) return null;
    const completedCallIds = new Set<string>();
    for (const r of scopedRecords) {
      if (r.kind === 'tool.result' && !r.agent_path.length) {
        const cid = typeof r.payload.call_id === 'string' ? r.payload.call_id : '';
        if (cid) completedCallIds.add(cid);
      }
    }
    for (let i = scopedRecords.length - 1; i >= 0; i -= 1) {
      const r = scopedRecords[i];
      if (r.agent_path.length > 0) continue;
      if (r.kind === 'agent.say' && typeof r.payload.text === 'string' && r.payload.text.trim()) {
        return null;
      }
      if (r.kind === 'tool.call') {
        const cid = typeof r.payload.call_id === 'string' ? r.payload.call_id : '';
        if (!cid || !completedCallIds.has(cid)) {
          const name = typeof r.payload.tool_name === 'string' ? r.payload.tool_name : '';
          return { id: r.id, name };
        }
      }
    }
    return null;
  }, [scopedRecords, recordsSessionId, sessionId]);

  const sessionLifecycle = useMemo(
    () =>
      projectedSession
        ? sessionLifecycleOf(projectedSession, {
            sending: inFlight,
            agentOnIt: awaitingAgent,
            hasRunningWorker: Boolean(projectedSession.has_running_worker),
          })
        : null,
    [projectedSession, inFlight, awaitingAgent]
  );

  // 状态 A：中断未完成（tool_aborted 优先级最高，严禁被 completed/idle 掩盖）
  const isToolAborted = Boolean(
    !isWarming &&
      !sessionRunning &&
      projectedSession &&
      (sessionLifecycle?.aborted === true ||
        projectedSession.tool_aborted === true ||
        (projectedSession.lifecycle_state === 'error' &&
          projectedSession.status !== 'done' &&
          abortedToolInfo !== null))
  );

  // 状态 B：普通执行失败（error 且非 tool_aborted）
  const isGeneralError = Boolean(
    !isWarming &&
      !sessionRunning &&
      !isToolAborted &&
      sessionLifecycle?.key === 'error'
  );

  const sessionQueue = useSessionQueue(sessionId, {
    records: scopedRecords,
    recordsSessionId,
    running: sessionRunning,
    onInjected: () => {
      void reload();
    },
  });
  const callbackInbox = useCallbackInbox(sessionId, projectedSession?.callback_inbox);
  const sessionDispatches = useSessionDispatches(sessionId, projectedSession?.dispatch_rev);
  const sessionChildren = useSessionChildren(sessionId, { live });
  const [dispatchLocateTarget, setDispatchLocateTarget] = useState<{
    jobId: string;
    seq: number;
  } | null>(null);
  const handleLocateDispatch = useCallback((jobId: string) => {
    setDispatchLocateTarget((prev) => ({ jobId, seq: (prev?.seq ?? 0) + 1 }));
  }, []);
  const callbackHolding =
    callbackInbox.inbox.blocked_reason === 'blocked_by_card' ||
    sessionQueue.blockedByCard ||
    Boolean(projectedSession && isSessionWaitingDecision(projectedSession));
  const hasBottomCoaxialBar =
    sessionDispatches.dispatches.active_count > 0 || callbackInbox.inbox.count > 0;

  const [scrollTarget, setScrollTarget] = useState<{ recordId: string; at: number } | null>(null);
  const [abortLocateSeq, setAbortLocateSeq] = useState(0);
  const [resumePrefillNotice, setResumePrefillNotice] = useState<string | null>(null);
  const [viewerIndex, setViewerIndex] = useState<number | null>(null);

  const handleLocateAbort = useCallback(() => {
    setAbortLocateSeq((n) => n + 1);
    if (abortedToolInfo?.id) {
      setScrollTarget({ recordId: abortedToolInfo.id, at: Date.now() });
    }
  }, [abortedToolInfo?.id]);

  const handleResumeFromAbort = useCallback(() => {
    if (!sessionId) return;
    const draft = isToolAborted
      ? abortedToolInfo?.name
        ? t('workbench.abort.resumeDraft', { tool: abortedToolInfo.name })
        : t('workbench.abort.resumeDraftGeneric')
      : t('osV2.abort.retryDraft');
    useSessionLedgerStore.getState().queueDraftPrefill(sessionId, draft, 'replace');
    document.querySelector<HTMLTextAreaElement>('[data-testid="composer-input"]')?.focus();
    const readyCopy = isToolAborted
      ? t('workbench.abort.resumeReady')
      : t('osV2.abort.retryReady');
    setResumePrefillNotice(readyCopy);
    showToast(readyCopy, 'info');
  }, [sessionId, isToolAborted, abortedToolInfo?.name, showToast, t]);

  const ledgerEntry = useSessionLedgerStore((state) => state.sessionsById[sessionId]);
  const wsConnected = useSessionLedgerStore((state) => state.wsConnected);
  const wsReconciling = useSessionLedgerStore((state) => state.wsReconciling);
  const reconcileOffline = useSessionLedgerStore((state) => state.reconcileOffline);
  const stableNoticeSelector = useMemo(() => createStableWorkbenchNoticeSelector(), []);
  const noticeDecision = stableNoticeSelector({
    entry: ledgerEntry,
    wsConnected,
    wsReconciling,
    reconcileOffline,
    effectiveBlockedByCard: sessionQueue.blockedByCard && sessionQueue.items.length > 0,
  });

  const latestFailed = useMemo(() => selectLatestFailedIntent(ledgerEntry), [ledgerEntry]);
  const handleRetryFailedIntent = useCallback(() => {
    if (!latestFailed) return;
    if (latestFailed.kind === 'queue_add' && latestFailed.text.trim()) {
      void sessionQueue.enqueue(latestFailed.text);
      return;
    }
    if (latestFailed.kind === 'decision_answer' && latestFailed.text.trim()) {
      void submitDecisionCard({
        sessionId,
        text: latestFailed.text,
        source: 'card',
        recordId: latestFailed.recordId,
        cardSessionId: sessionId,
      });
      return;
    }
    if (latestFailed.kind === 'queue_delete' && latestFailed.targetItemId) {
      void sessionQueue.remove(latestFailed.targetItemId);
      return;
    }
    if (latestFailed.kind === 'queue_resume') {
      void sessionQueue.resume();
    }
  }, [sessionId, latestFailed, sessionQueue]);

  const queueCircuitBreakerReason =
    sessionQueue.queueSuspended && isQueueCircuitBreakerBlockReason(sessionQueue.blockReason)
      ? sessionQueue.blockReason
      : null;

  const inlineNotice = useMemo(
    () =>
      resolveComposerNotice({
        decision: noticeDecision,
        branchNotice: null,
        t,
        onCheckStalled: () => {
          void checkStalledIntents(sessionId);
        },
        onDismissFailed: () => {
          useSessionLedgerStore.getState().dismissFailedIntent(sessionId);
        },
        onRetryFailed:
          latestFailed && latestFailed.kind !== 'outbound'
            ? handleRetryFailedIntent
            : undefined,
        queueCircuitBreakerReason,
        queueResuming: sessionQueue.resuming,
        onResumeQueue: () => {
          void sessionQueue.resume();
        },
      }),
    [
      noticeDecision,
      t,
      sessionId,
      latestFailed,
      handleRetryFailedIntent,
      queueCircuitBreakerReason,
      sessionQueue.resuming,
      sessionQueue.resume,
    ]
  );

  const cards = useDecisionCards({
    sessionId,
    records: scopedRecords,
    blockedReason: null,
    queuedItems: sessionQueue.items,
    directSubmit: true,
    onAnswerSubmitted: () => {
      setResumePrefillNotice(null);
      onSessionReplied?.(sessionId);
      void reload();
    },
  });

  const handleSent = useCallback(() => {
    setResumePrefillNotice(null);
    onSessionReplied?.(sessionId);
    void reload();
  }, [sessionId, onSessionReplied, reload]);

  const handleShowInStream = useCallback((recordId: string) => {
    setScrollTarget({ recordId, at: Date.now() });
  }, []);

  // 真实观察者旁路摘要与真实会话文件清单（P1-2: 解构稳定 ensure 引用，彻底消除失败重试死循环）
  const observer = useSessionObserver(sessionId);
  const sessionFiles = useSessionFiles(sessionId);
  const { ensure: ensureSessionFiles } = sessionFiles;

  useEffect(() => {
    ensureSessionFiles();
  }, [sessionId, ensureSessionFiles]);

  const handleRevealFile = useCallback(
    async (filePath: string) => {
      try {
        await revealSessionPath(sessionId, filePath);
      } catch (e) {
        showToast(e instanceof Error ? e.message : String(e), 'error');
      }
    },
    [sessionId, showToast]
  );

  // 预热空窗首句兜底标题：绝不裸露 UUID
  const warmingFallbackTitle = pendingLaunch
    ? extractLaunchPromptPreview(pendingLaunch.text, 80)
    : '';
  const title = projectedSession
    ? cleanV2SessionTitle(projectedSession)
    : warmingFallbackTitle || t('osV2.launch.warmingDefaultTitle');

  const relTime = !isWarming && projectedSession
    ? shortAge(activityTs(projectedSession))
    : '';
  const obsState = observer.state;
  const recentHappened = obsState?.happened?.slice(0, 4) ?? [];
  const visibleSiblings = projectedSiblings.slice(0, 8);

  const abortBannerDesc = useMemo(() => {
    if (isToolAborted) {
      if (
        projectedSession?.abort_reason &&
        projectedSession.abort_reason !== 'process_terminated_mid_turn'
      ) {
        return projectedSession.abort_reason;
      }
      return abortedToolInfo?.name
        ? t('workbench.abort.bannerDescTool', { tool: abortedToolInfo.name })
        : t('osV2.abort.l3BannerDescAborted');
    }
    return (
      (projectedSession?.digest_stuck || projectedSession?.abort_reason || '').trim() ||
      t('osV2.abort.l3BannerDescError')
    );
  }, [isToolAborted, projectedSession, abortedToolInfo?.name, t]);

  return (
    <div
      className="v2-container--full"
      data-testid="v2-l3-focus-canvas"
      data-session-id={sessionId}
      data-warming={isWarming ? 'true' : 'false'}
    >
      <div className="v2-l3-layout">
        {/* 左 ~70%：主对话与拍板流 + 暗红中断/失败告警横幅 + 底部安全留白 Composer */}
        <div className="v2-tile-dense v2-l3-main" data-testid="v2-l3-main">
          {/* OS 2.0 跨岗/无岗位子会话顶栏「← 返回父会话」来源回程条 */}
          {returnToParent && onReturnToParent ? (
            <div className="os2-v2-return-parent" data-testid="os2-return-parent-bar">
              <div className="os2-v2-return-left">
                <button
                  type="button"
                  className="os2-v2-return-btn"
                  data-testid="os2-return-parent-btn"
                  onClick={onReturnToParent}
                >
                  <ArrowLeft size={13} strokeWidth={2} aria-hidden="true" />
                  <span>{t('workbench.dispatch.returnToParent')}</span>
                </button>
                <span
                  className="os2-v2-return-title"
                  title={returnToParent.parentTitle}
                >
                  {t('workbench.dispatch.returnToParentFrom', {
                    title: returnToParent.parentTitle,
                  })}
                </span>
                {returnToParent.jobId ? (
                  <span className="dp-kind font-mono">{returnToParent.jobId}</span>
                ) : null}
              </div>
              {returnToParent.dispatch ? (
                <span className="dp-model">
                  <span>{formatHarnessDisplayName(returnToParent.dispatch.harness)}</span>
                  <span className="dp-hm-sep" aria-hidden="true">
                    ·
                  </span>
                  <span>
                    {formatModelDisplayName(
                      returnToParent.dispatch.model,
                      t('workbench.dispatch.defaultModel')
                    )}
                  </span>
                </span>
              ) : (
                <span className="os2-v2-return-hint">
                  {t('workbench.dispatch.returnToParentHint')}
                </span>
              )}
            </div>
          ) : null}

          <div className="v2-l3-stream-head">
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
              {isWarming ? (
                <span className="v2-badge green" data-testid="v2-l3-warming-badge">
                  <span className="v2-spinner is-sm" aria-hidden="true" />
                  <span>{t('osV2.launch.warmingBadge')}</span>
                </span>
              ) : sessionRunning ? (
                <span className="v2-badge green" data-testid="v2-l3-running-badge">
                  <span className="v2-dot green" />
                  {t('osV2.l2.colRunning')}
                </span>
              ) : projectedSession && isSessionWaitingDecision(projectedSession) ? (
                <span className="v2-badge amber" data-testid="v2-l3-decision-badge">
                  <span className="v2-dot amber" />
                  {t('osV2.l2.colDecision')}
                </span>
              ) : isToolAborted ? (
                <span className="v2-badge danger" data-testid="v2-l3-abort-badge">
                  <span className="v2-dot danger" />
                  {t('osV2.abort.badgeAborted')}
                </span>
              ) : isGeneralError ? (
                <span className="v2-badge danger" data-testid="v2-l3-error-badge">
                  <span className="v2-dot danger" />
                  {t('osV2.abort.badgeError')}
                </span>
              ) : (
                <span className="v2-badge" data-testid="v2-l3-completed-badge">
                  {t('osV2.l2.colCompleted')}
                </span>
              )}
              <span
                style={{
                  fontWeight: 600,
                  fontSize: 14,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
                title={title}
                data-testid="v2-l3-session-title"
              >
                {title}
              </span>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
              {(() => {
                const inFlightCount = countInFlightDispatches(sessionDispatches.dispatches);
                if (inFlightCount <= 0) return null;
                return (
                  <span
                    className={`v2-l3-progress-pill${
                      sessionDispatches.dispatches.awaiting_decision_count > 0 ||
                      sessionDispatches.dispatches.stalled_count > 0
                        ? ' has-warn'
                        : ''
                    }`}
                    data-testid="v2-l3-dispatch-progress-pill"
                  >
                    {t('workbench.dispatch.progressBadgeRunning', {
                      n: inFlightCount,
                    })}
                  </span>
                );
              })()}
              {isWarming && pendingLaunch ? (
                <WarmingClockBadge pendingLaunch={pendingLaunch} />
              ) : relTime ? (
                <span
                  style={{ fontSize: 12, color: 'var(--text-muted)', flexShrink: 0 }}
                  data-testid="v2-l3-head-time"
                >
                  {relTime}
                </span>
              ) : null}
            </div>
          </div>

          {/* 1.0 同级整行暗红告警横幅：精确区隔「中断未完成」与「执行失败」 */}
          {isToolAborted || isGeneralError ? (
            <div
              className="v2-abort-banner"
              role="alert"
              data-testid="v2-l3-abort-banner"
              data-abort-variant={isToolAborted ? 'aborted' : 'error'}
            >
              <div className="v2-abort-main">
                <AlertTriangle size={16} strokeWidth={2.1} className="v2-abort-ico" aria-hidden="true" />
                <div style={{ minWidth: 0 }}>
                  <div className="v2-abort-title">
                    {isToolAborted
                      ? t('osV2.abort.l3BannerTitleAborted')
                      : t('osV2.abort.l3BannerTitleError')}
                  </div>
                  <div className="v2-abort-desc">{abortBannerDesc}</div>
                </div>
              </div>
              <div className="v2-abort-acts">
                {isToolAborted && abortedToolInfo?.id ? (
                  <button
                    type="button"
                    className="v2-abort-btn"
                    data-testid="v2-l3-locate-abort-btn"
                    onClick={handleLocateAbort}
                  >
                    <Crosshair size={13} strokeWidth={2} aria-hidden="true" />
                    <span>{t('workbench.abort.locate')}</span>
                  </button>
                ) : null}
                <button
                  type="button"
                  className="v2-abort-btn primary"
                  data-testid={isToolAborted ? 'v2-l3-resume-btn' : 'v2-l3-retry-btn'}
                  onClick={handleResumeFromAbort}
                >
                  <RotateCcw size={13} strokeWidth={2.1} aria-hidden="true" />
                  <span>
                    {isToolAborted ? t('osV2.abort.resumeCta') : t('osV2.abort.retryCta')}
                  </span>
                </button>
              </div>
            </div>
          ) : null}

          <DecisionCardContext.Provider value={cards.host}>
            <div className="v2-l3-stream-body">
              {isWarming && pendingLaunch && scopedRecords.length === 0 ? (
                <OsV2L3WarmingCard launch={pendingLaunch} />
              ) : (
                <RecordStream
                  sessionId={sessionId}
                  pendingLaunch={pendingLaunch}
                  onDismissLaunch={onDismissLaunch}
                  onEditRetryLaunch={onEditRetryLaunch}
                  records={scopedRecords}
                  loading={loading}
                  loadingOlder={loadingOlder}
                  hasOlder={hasOlder}
                  error={error}
                  onLoadOlder={loadOlder}
                  awaitingAgent={awaitingAgent}
                  sessionRunning={sessionRunning}
                  trails={trails}
                  scrollTarget={scrollTarget}
                  initialScrollTop={initialScrollTop}
                  abortedToolCallId={isToolAborted ? (abortedToolInfo?.id ?? null) : null}
                  abortLocateSeq={abortLocateSeq}
                  sessionFiles={sessionFiles.files}
                  onRevealFile={handleRevealFile}
                  childrenData={sessionChildren.data}
                  childrenLoading={sessionChildren.loading}
                  dispatches={sessionDispatches.dispatches}
                  locatedDispatchJobId={dispatchLocateTarget?.jobId ?? null}
                  dispatchLocateSeq={dispatchLocateTarget?.seq ?? 0}
                  hasBottomCoaxialBar={hasBottomCoaxialBar}
                  onSelectSession={(sid) =>
                    onSelectChildSession ? onSelectChildSession(sid) : onSelectSibling(sid)
                  }
                  onSelectDispatchSession={(sid, dispatch) =>
                    onSelectChildSession
                      ? onSelectChildSession(sid, dispatch)
                      : onSelectSibling(sid)
                  }
                />
              )}
            </div>

            {pendingLaunch && pendingLaunch.phase === 'failed' ? null : (
              <div
                className={`v2-l3-composer-wrap ${resumePrefillNotice ? 'is-resumed-highlight' : ''}`}
                data-testid="v2-l3-composer"
              >
                {resumePrefillNotice ? (
                  <div className="v2-l3-resume-toast" data-testid="v2-l3-resume-prefill-notice">
                    <Check size={13} strokeWidth={2.2} aria-hidden="true" />
                    <span>{resumePrefillNotice}</span>
                  </div>
                ) : null}
                <Composer
                  sessionId={sessionId}
                  family={projectedSession?.family ?? session?.family ?? null}
                  readOnly={Boolean(
                    (projectedSession ?? session)?.read_only ||
                      ((projectedSession ?? session) &&
                        isHarnessDisabled((projectedSession ?? session)!.family, disabledHarnesses))
                  )}
                  launchPending={Boolean(
                    isWarming || (pendingLaunch && !sessionId && pendingLaunch.phase !== 'failed')
                  )}
                  running={
                    sessionRunning ||
                    Boolean(pendingLaunch && pendingLaunch.phase !== 'failed')
                  }
                  onSendStart={cards.onSendStart}
                  onSent={() => {
                    handleSent();
                    void callbackInbox.reload();
                    void sessionDispatches.reload();
                  }}
                  onSendFailed={cards.onSendFailed}
                  deliveredAt={deliveredAt}
                  outbound={outbound}
                  trails={trails}
                  onShowInStream={handleShowInStream}
                  answer={cards.answer}
                  notice={inlineNotice}
                  queueItems={sessionQueue.items}
                  queueBlockedByCard={sessionQueue.blockedByCard}
                  queueSuspended={sessionQueue.queueSuspended}
                  queueBlockReason={sessionQueue.blockReason}
                  callbackInbox={callbackInbox.inbox}
                  callbackHolding={callbackHolding}
                  dispatches={sessionDispatches.dispatches}
                  onLocateDispatch={handleLocateDispatch}
                  onJumpDispatch={(sid, dispatch) =>
                    onSelectChildSession
                      ? onSelectChildSession(sid, dispatch)
                      : onSelectSibling(sid)
                  }
                  onStopDispatch={async (dispatch) => {
                    if (!dispatch.target_session_id) return;
                    await sessionDispatches.stopChildSession(dispatch.target_session_id);
                    void sessionChildren.reload();
                  }}
                  onEnqueue={sessionQueue.enqueue}
                  onRemoveQueueItem={sessionQueue.remove}
                  onMoveQueueItem={sessionQueue.move}
                  onInterruptSent={() => {
                    void sessionQueue.reload();
                    void reload();
                  }}
                  onStopped={() => {
                    void reload();
                    void sessionChildren.reload();
                    void sessionDispatches.reload();
                  }}
                />
              </div>
            )}
          </DecisionCardContext.Provider>
        </div>

        {/* 右 ~30%：真实观察者旁路摘要（含中断/失败摘要联动）+ 真实会话文件 + 同属任务速切（含红点联动） */}
        <aside className="v2-l3-aside" data-testid="v2-l3-aside">
          {/* 伴随卡 1：观察者旁路摘要 */}
          <section className="v2-tile-dense v2-aside-card" data-testid="v2-l3-observer-card">
            <div className="v2-aside-title">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
                <Eye size={14} strokeWidth={1.6} />
                <span>{t('osV2.l3.observerTitle')}</span>
              </span>
              {isToolAborted ? (
                <span className="v2-badge danger" data-testid="v2-l3-aside-abort-badge">
                  {t('osV2.abort.asideAborted')}
                </span>
              ) : isGeneralError ? (
                <span className="v2-badge danger" data-testid="v2-l3-aside-error-badge">
                  {t('osV2.abort.asideError')}
                </span>
              ) : observer.loading ? (
                <Loader2 size={13} className="cs-spin" />
              ) : null}
            </div>

            {isWarming ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', lineHeight: 1.5 }}>
                {t('osV2.launch.warmingObserverHint')}
              </div>
            ) : obsState && obsState.status === 'unbound' && !isToolAborted && !isGeneralError ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', lineHeight: 1.5 }}>
                {t('osV2.l3.observerUnbound')}
              </div>
            ) : (obsState &&
                (obsState.phase_goal ||
                  obsState.tail?.text ||
                  obsState.decision ||
                  recentHappened.length > 0)) ||
              isToolAborted ||
              isGeneralError ? (
              <div>
                {obsState?.phase_goal ? (
                  <div className="v2-obs-item">
                    <div className="v2-obs-label">{t('osV2.l3.phaseGoal')}</div>
                    <div>{obsState.phase_goal}</div>
                  </div>
                ) : null}

                {isToolAborted || isGeneralError ? (
                  <div className="v2-obs-item" data-testid="v2-l3-aside-abort-detail">
                    <div className="v2-obs-label" style={{ color: 'var(--v2-danger)' }}>
                      {isToolAborted
                        ? t('osV2.abort.asideInterruptLabel')
                        : t('osV2.abort.asideFailureLabel')}
                    </div>
                    <div style={{ color: 'var(--v2-danger)' }}>{abortBannerDesc}</div>
                  </div>
                ) : null}

                {obsState?.decision ? (
                  <div className="v2-obs-item">
                    <div className="v2-obs-label" style={{ color: 'var(--v2-amber)' }}>
                      {t('osV2.l3.decisionNeed')}
                    </div>
                    <div style={{ color: 'var(--text-primary)' }}>{obsState.decision}</div>
                  </div>
                ) : null}

                {obsState?.tail?.text ? (
                  <div className="v2-obs-item">
                    <div className="v2-obs-label">{t('osV2.l3.currentTail')}</div>
                    <div>{obsState.tail.text}</div>
                  </div>
                ) : null}

                {recentHappened.length > 0 ? (
                  <div className="v2-obs-item">
                    <div className="v2-obs-label">{t('osV2.l3.happened')}</div>
                    <ul style={{ margin: 0, paddingLeft: 16 }}>
                      {recentHappened.map((line, i) => (
                        <li key={i} style={{ marginBottom: 3 }}>
                          {line}
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </div>
            ) : (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', lineHeight: 1.5 }}>
                {t('osV2.l3.observerEmpty')}
              </div>
            )}
          </section>

          {/* 伴随卡 2：真实会话文件清单 */}
          <section className="v2-tile-dense v2-aside-card" data-testid="v2-l3-files-card">
            <div className="v2-aside-title">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
                <FileCode2 size={14} strokeWidth={1.6} />
                <span>{t('osV2.l3.filesTitle')}</span>
              </span>
              {sessionFiles.files ? (
                <span className="v2-badge">{sessionFiles.files.length}</span>
              ) : null}
            </div>

            {sessionFiles.files && sessionFiles.files.length > 0 ? (
              <div style={{ maxHeight: 240, overflowY: 'auto', margin: '0 -12px' }}>
                <SessionFiles
                  files={sessionFiles.files}
                  loading={sessionFiles.loading}
                  error={sessionFiles.error}
                  onOpen={(idx) => setViewerIndex(idx)}
                  onReload={sessionFiles.reload}
                />
              </div>
            ) : sessionFiles.error ? (
              <div style={{ fontSize: 12, color: 'var(--v2-danger)', display: 'flex', flexDirection: 'column', gap: 6 }}>
                <span>{sessionFiles.error}</span>
                <button
                  type="button"
                  className="v2-btn"
                  style={{ alignSelf: 'flex-start', height: 26, fontSize: 11.5 }}
                  onClick={sessionFiles.reload}
                >
                  {t('common.retry')}
                </button>
              </div>
            ) : sessionFiles.loading ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', display: 'flex', gap: 6, alignItems: 'center' }}>
                <Loader2 size={13} className="cs-spin" />
                <span>{t('common.loading')}</span>
              </div>
            ) : (
              <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                {t('osV2.l3.filesEmpty')}
              </div>
            )}
          </section>

          {/* 伴随卡 3：同员工 / 同独立会话其他任务速切（含异常/中断红点） */}
          <section className="v2-tile-dense v2-aside-card" data-testid="v2-l3-siblings-card">
            <div className="v2-aside-title">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
                <Layers size={14} strokeWidth={1.6} />
                <span>
                  {isIndependent
                    ? t('osV2.l3.siblingsIndependentTitle')
                    : t('osV2.l3.siblingsTitle')}
                </span>
              </span>
            </div>

            {visibleSiblings.length > 0 ? (
              <div>
                {visibleSiblings.map((sib) => {
                  const isCurrent = sib.session_id === sessionId;
                  const sibTitle = cleanV2SessionTitle(sib);
                  const sibLife = sessionLifecycleOf(sib);
                  const sibDanger = sibLife.key === 'error';
                  const sibDotClass = sibDanger
                    ? 'danger'
                    : isSessionWaitingDecision(sib) || sibLife.key === 'waiting'
                      ? 'amber'
                      : sibLife.key === 'running'
                        ? 'green'
                        : 'muted';
                  return (
                    <button
                      key={sib.session_id}
                      type="button"
                      className={`v2-sibling-row ${isCurrent ? 'active' : ''} ${sibDanger ? 'is-danger' : ''}`}
                      data-testid={`v2-l3-sibling-${sib.session_id}`}
                      data-sibling-status={sibDotClass}
                      onClick={() => onSelectSibling(sib.session_id)}
                      title={sibTitle}
                    >
                      <span
                        style={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 6,
                          minWidth: 0,
                        }}
                      >
                        <span className={`v2-dot ${sibDotClass}`} />
                        <span
                          style={{
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                          }}
                        >
                          {sibTitle}
                        </span>
                      </span>
                      <span
                        style={{
                          fontSize: 11,
                          color: sibDanger
                            ? 'var(--v2-danger)'
                            : sibDotClass === 'green'
                              ? 'var(--v2-brand-green)'
                              : 'var(--text-muted)',
                          fontWeight: sibDanger ? 600 : 400,
                          flexShrink: 0,
                        }}
                      >
                        {shortAge(activityTs(sib))}
                      </span>
                    </button>
                  );
                })}
              </div>
            ) : (
              <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                {t('osV2.l3.noSiblings')}
              </div>
            )}
          </section>
        </aside>
      </div>

      {/* 会话文件预览浮窗（复用真实 FileViewer） */}
      {viewerIndex !== null && sessionFiles.files && sessionFiles.files[viewerIndex]
        ? createPortal(
            <FileViewer
              sessionId={sessionId}
              files={sessionFiles.files}
              index={viewerIndex}
              onClose={() => setViewerIndex(null)}
              onStep={(delta) => {
                const len = sessionFiles.files?.length ?? 0;
                if (len <= 0) return;
                setViewerIndex((prev) => ((prev ?? 0) + delta + len) % len);
              }}
              onReveal={(p) => void handleRevealFile(p)}
            />,
            document.body
          )
        : null}
    </div>
  );
}
