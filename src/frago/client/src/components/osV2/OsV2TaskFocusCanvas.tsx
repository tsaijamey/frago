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

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
} from 'react';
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
  extractLaunchPromptPreview,
  formatLaunchShortCwd,
} from '@/utils/launchCopy';
import type { AttachedDoc, AttachedImage } from '@/hooks/useAttachments';
import { revealSessionPath } from '@/api';
import {
  activityTs,
  isSessionAlive,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import { trailSettled, useWorkbenchRecords } from '@/hooks/useWorkbenchRecords';
import type { LaunchFollowUpDraft, SessionLaunch } from '@/hooks/useSessionLaunch';
import { useSessionQueue } from '@/hooks/useSessionQueue';
import { useCallbackInbox } from '@/hooks/useCallbackInbox';
import { useSessionDispatches } from '@/hooks/useSessionDispatches';
import { useSessionChildren } from '@/hooks/useSessionChildren';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import { useSessionObserver } from '@/hooks/useSessionObserver';
import { useSessionFiles } from '@/hooks/useSessionFiles';
import { useSessionMarksAndBranch } from '@/hooks/useSessionMarksAndBranch';
import { formatHarnessDisplayName, formatModelDisplayName } from '@/utils/dispatchRecords';
import { DecisionCardContext } from '@/components/sessionWorkbench/DecisionCard';
import RecordStream from '@/components/sessionWorkbench/RecordStream';
import CiteDrawer, { type CiteDrawerTarget } from '@/components/sessionWorkbench/CiteDrawer';
import Composer from '@/components/sessionWorkbench/Composer';
import SessionFiles from '@/components/sessionWorkbench/SessionFiles';
import FileViewer, { type FileEditSendPayload } from '@/components/sessionWorkbench/FileViewer';
import StackPopover, { StackUndoToast } from '@/components/sessionWorkbench/StackPopover';
import {
  CITE_DRAWER_STANDARD_PCT,
  CITE_DRAWER_WIDE_PCT,
  CITE_DRAWER_WIDE_THRESHOLD_PCT,
  computeDetailTrack,
  computeResizedCiteDrawerPct,
  readStoredCiteDrawerWidthPct,
  writeStoredCiteDrawerWidthPct,
} from '@/components/sessionWorkbench/SessionWorkbenchPage';
import { sessionLifecycleOf, shortAge } from '@/components/sessionWorkbench/SessionItem';
import { cleanV2SessionTitle, isV2SessionRunning } from './osV2Logic';

export interface OsV2ReturnParentInfo {
  parentSessionId: string;
  parentTitle: string;
  jobId?: string | null;
  dispatch?: DispatchRunProjection | null;
}

export interface OsV2TaskFocusCanvasProps {
  sessionId: string | null;
  session: WorkbenchSession | null;
  siblingSessions: WorkbenchSession[];
  isIndependent: boolean;
  /** 当前会话所属员工名（用于伴随卡 3「其他任务」右上角轻标，与左轨跨员工视野正交）。 */
  employeeTitle?: string | null;
  /** 嵌入 L3 左侧的双形态班底视野轨插槽。 */
  crewRail?: React.ReactNode;
  /** 班底视野轨当前是否为 64px 微轨紧凑态。 */
  crewRailCompact?: boolean;
  pendingLaunch?: SessionLaunch | null;
  onRetryLaunch?: () => void;
  onDismissLaunch?: () => void;
  onEditRetryLaunch?: () => void;
  onEnqueueLaunchFollowUp?: (draft: Omit<LaunchFollowUpDraft, 'id' | 'createdAt'>) => void;
  onRemoveLaunchFollowUp?: (itemId: string) => void;
  onMoveLaunchFollowUp?: (itemId: string, direction: 'up' | 'down') => void;
  onReplaceLaunchFollowUps?: (items: LaunchFollowUpDraft[]) => void;
  onResendFromFailedLaunch?: (draft: {
    text: string;
    images: AttachedImage[];
    documents: AttachedDoc[];
    skills: string[];
  }) => Promise<void> | void;
  onRecordsChange?: (sessionId: string | null, count: number) => void;
  onSelectSibling: (sessionId: string) => void;
  /** 跨员工感知的会话跳转（分支「打开」与「带回主线」）；未传时回落至 onSelectSibling。 */
  onOpenSession?: (sessionId: string) => void;
  /** 分支发起/收口后通知外层刷新员工与会话清单。 */
  onSessionsChanged?: () => void;
  onSelectChildSession?: (sessionId: string, dispatch?: DispatchRunProjection) => void;
  returnToParent?: OsV2ReturnParentInfo | null;
  onReturnToParent?: () => void;
  initialScrollTop?: number | null;
  onSessionReplied?: (sessionId: string) => void;
}

export default function OsV2TaskFocusCanvas({
  sessionId,
  session,
  siblingSessions,
  isIndependent,
  employeeTitle = null,
  crewRail = null,
  crewRailCompact = false,
  pendingLaunch = null,
  onRetryLaunch,
  onDismissLaunch,
  onEditRetryLaunch,
  onEnqueueLaunchFollowUp,
  onRemoveLaunchFollowUp,
  onMoveLaunchFollowUp,
  onReplaceLaunchFollowUps,
  onResendFromFailedLaunch,
  onRecordsChange,
  onSelectSibling,
  onOpenSession,
  onSessionsChanged,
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
  const launchFailed = Boolean(pendingLaunch && pendingLaunch.phase === 'failed');
  const isLaunchActive = Boolean(pendingLaunch && pendingLaunch.phase !== 'failed');
  // 只要启动尚未落盘首条真实记录，即保持记录流 live 轮询/推送，杜绝「列表先到但记录流停更导致首句挂死」
  const live = Boolean(
    (projectedSession ? isSessionAlive(projectedSession) || baseRunning : isLaunchActive) ||
      isLaunchActive
  );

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
  const scopedRecords = sessionId && recordsSessionId === sessionId ? records : [];

  useEffect(() => {
    onRecordsChange?.(recordsSessionId, scopedRecords.length);
  }, [recordsSessionId, scopedRecords.length, onRecordsChange]);

  // 启动空窗统一判定：新会话刚发起或刚认领、尚未刷进全量列表（projectedSession 为空）时，与常规运转态完全对齐
  const isWarming = Boolean(isLaunchActive && !projectedSession);
  const [failedLaunchPrefill, setFailedLaunchPrefill] = useState<{
    text: string;
    images?: AttachedImage[];
    documents?: AttachedDoc[];
    at: number;
  } | null>(null);
  const failedPrefillSeqRef = useRef(0);
  const handleInPlaceEditRetry = useCallback(() => {
    if (!pendingLaunch) {
      onEditRetryLaunch?.();
      return;
    }
    if (onResendFromFailedLaunch) {
      failedPrefillSeqRef.current += 1;
      setFailedLaunchPrefill({
        text: pendingLaunch.draft?.text ?? pendingLaunch.text,
        images: pendingLaunch.draft?.images ?? [],
        documents: pendingLaunch.draft?.documents ?? [],
        at: failedPrefillSeqRef.current,
      });
      return;
    }
    onEditRetryLaunch?.();
  }, [pendingLaunch, onResendFromFailedLaunch, onEditRetryLaunch]);

  // P1-2: 参照 SessionWorkbenchPage 计算 latestTrail / inFlight，令 sessionRunning 纳入 awaitingAgent、在途态与启动空窗态
  const latestTrail = useMemo(() => {
    for (let i = trails.length - 1; i >= 0; i -= 1) {
      if (!trails[i].expired) return trails[i];
    }
    return null;
  }, [trails]);
  const inFlight = latestTrail !== null && !trailSettled(latestTrail);
  const sessionRunning = Boolean(
    !launchFailed && (baseRunning || awaitingAgent || inFlight || isWarming || isLaunchActive)
  );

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

  const openRelatedSession = useCallback(
    (targetSid: string) => {
      if (onOpenSession) onOpenSession(targetSid);
      else onSelectSibling(targetSid);
    },
    [onOpenSession, onSelectSibling]
  );

  // 1.0/2.0 共享的划选引用、暂存、分支与跨会话交接账（零新增本体实体，零重复实现）
  const {
    marks,
    activeStackMarks,
    quoteMarks,
    unloadedMarkIds,
    inDraftMarkIds,
    setComposerQuotes,
    quote,
    removeQuoteByMarkId,
    stackPopover,
    setStackPopover,
    closeStackPopover,
    handleOpenStackSummaryFromComposer,
    fillFromStack,
    removeFromDraft,
    deleteStackWithUndo,
    undoDeleteStack,
    undoDeleteToast,
    locateTarget,
    locateState,
    onLocateResult,
    onLocateMark,
    onQuote,
    onStack,
    onBranch,
    onCloseBranch,
    branchComposerNotice,
    canBringBack,
    bringBack,
    registerRidingForIntent,
    handleSendFailed: handleMarksSendFailed,
    landOutbound,
  } = useSessionMarksAndBranch({
    sessionId,
    session: projectedSession ?? session,
    records: scopedRecords,
    recordsSessionId,
    trails,
    onOpenSession: openRelatedSession,
    onSessionsChanged,
    showToast,
  });

  // L3 内联文档伴读抽屉托管（与右侧伴随栏自动让位、暂存轨自动退让为底栏小胶囊）
  const [streamView, setStreamView] = useState<{
    nonRail: boolean;
    showMinimap: boolean;
    hasStackGutter: boolean;
  }>({
    nonRail: true,
    showMinimap: false,
    hasStackGutter: false,
  });
  const [streamSbw, setStreamSbw] = useState(0);
  const splitBodyRef = useRef<HTMLDivElement>(null);
  const streamColRef = useRef<HTMLDivElement>(null);
  const [citeDrawer, setCiteDrawer] = useState<CiteDrawerTarget | null>(null);
  const [citeDrawerWidthPct, setCiteDrawerWidthPct] = useState<number | null>(() =>
    readStoredCiteDrawerWidthPct()
  );
  const [isResizingCite, setIsResizingCite] = useState(false);
  const citeResizeCleanupRef = useRef<(() => void) | null>(null);
  const citePeekSeq = useRef(0);
  const [citePeekRequest, setCitePeekRequest] = useState<{
    sessionId: string;
    path: string;
    line?: string;
    scope?: 'touched' | 'cited';
    at: number;
  } | null>(null);
  const [packedPrompt, setPackedPrompt] = useState<{
    text: string;
    count: number;
    tracePath: string;
    at: number;
  } | null>(null);
  const packedSeq = useRef(0);
  const [directSend, setDirectSend] = useState<{ text: string; at: number } | null>(null);
  const directSendSeq = useRef(0);

  const hasCiteDrawer = Boolean(citeDrawer && sessionId);
  const isCiteDrawerWide =
    citeDrawerWidthPct != null && citeDrawerWidthPct >= CITE_DRAWER_WIDE_THRESHOLD_PCT;

  useEffect(() => {
    setCiteDrawer(null);
    setCitePeekRequest(null);
    setPackedPrompt(null);
    setDirectSend(null);
  }, [sessionId]);

  useEffect(
    () => () => {
      citeResizeCleanupRef.current?.();
      citeResizeCleanupRef.current = null;
    },
    []
  );

  const handleStreamViewChange = useCallback(
    (view: { nonRail: boolean; showMinimap: boolean; hasStackGutter: boolean }) => {
      setStreamView((prev) =>
        prev.nonRail === view.nonRail &&
        prev.showMinimap === view.showMinimap &&
        prev.hasStackGutter === view.hasStackGutter
          ? prev
          : view
      );
    },
    []
  );

  const handleToggleCiteWide = useCallback(() => {
    setCiteDrawerWidthPct((prev) => {
      const next =
        prev != null && prev >= CITE_DRAWER_WIDE_THRESHOLD_PCT
          ? CITE_DRAWER_STANDARD_PCT
          : CITE_DRAWER_WIDE_PCT;
      writeStoredCiteDrawerWidthPct(next);
      return next;
    });
  }, []);

  const handleResetCiteWidth = useCallback(() => {
    setCiteDrawerWidthPct(null);
    writeStoredCiteDrawerWidthPct(null);
  }, []);

  const handleCiteResizeStart = useCallback((ev: ReactPointerEvent<HTMLDivElement>) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    const splitEl = splitBodyRef.current;
    if (!splitEl) return;
    citeResizeCleanupRef.current?.();
    setIsResizingCite(true);
    let latestPct: number | null = null;
    const onMove = (moveEvent: PointerEvent) => {
      const rect = splitEl.getBoundingClientRect();
      const pct = computeResizedCiteDrawerPct(rect, moveEvent.clientX);
      if (pct == null) return;
      latestPct = pct;
      setCiteDrawerWidthPct(pct);
    };
    const cleanup = () => {
      setIsResizingCite(false);
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      citeResizeCleanupRef.current = null;
    };
    const onUp = () => {
      cleanup();
      if (latestPct != null) {
        writeStoredCiteDrawerWidthPct(latestPct);
      }
    };
    citeResizeCleanupRef.current = cleanup;
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  }, []);

  const [paneWidth, setPaneWidth] = useState(0);
  const [viewportWidth, setViewportWidth] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1280
  );
  const [isNarrowViewport, setIsNarrowViewport] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(max-width: 1024px)').matches
      : false
  );
  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const hasMq = typeof window.matchMedia === 'function';
    const mqNarrow = hasMq ? window.matchMedia('(max-width: 1024px)') : null;
    const sync = () => {
      setViewportWidth(window.innerWidth);
      if (mqNarrow) setIsNarrowViewport(mqNarrow.matches);
    };
    sync();
    window.addEventListener('resize', sync);
    mqNarrow?.addEventListener?.('change', sync);
    return () => {
      window.removeEventListener('resize', sync);
      mqNarrow?.removeEventListener?.('change', sync);
    };
  }, []);
  useLayoutEffect(() => {
    const el = streamColRef.current;
    if (!el) return undefined;
    const syncWidth = () => {
      const next = el.clientWidth;
      setPaneWidth((prev) => (prev === next ? prev : next));
    };
    syncWidth();
    if (typeof ResizeObserver !== 'function') return undefined;
    const ro = new ResizeObserver(syncWidth);
    ro.observe(el);
    return () => ro.disconnect();
  }, [sessionId, hasCiteDrawer]);

  const isCompactStackCol =
    isNarrowViewport || hasCiteDrawer || (paneWidth > 0 && paneWidth < 720);

  const detailTrack = useMemo(
    () =>
      computeDetailTrack({
        viewportWidth,
        paneWidth,
        showMinimap: streamView.showMinimap,
        hasStackGutter: streamView.hasStackGutter && !isCompactStackCol,
      }),
    [viewportWidth, paneWidth, streamView.showMinimap, streamView.hasStackGutter, isCompactStackCol]
  );

  const mainPaneTrackStyle = useMemo(
    () =>
      ({
        '--detail-gutter-l': `${detailTrack.gutterL}px`,
        '--detail-gutter-r': `${detailTrack.gutterR}px`,
        '--stream-sbw': `${streamSbw}px`,
      }) as CSSProperties,
    [detailTrack.gutterL, detailTrack.gutterR, streamSbw]
  );

  const isReadOnly = Boolean(
    (projectedSession ?? session)?.read_only ||
      ((projectedSession ?? session) &&
        isHarnessDisabled((projectedSession ?? session)!.family, disabledHarnesses))
  );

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
    if (!sessionId) return;
    useSessionLedgerStore.getState().queueDraftPrefill(sessionId, draft, 'replace');
    document.querySelector<HTMLTextAreaElement>('[data-testid="composer-input"]')?.focus();
    const readyCopy = isToolAborted
      ? t('workbench.abort.resumeReady')
      : t('osV2.abort.retryReady');
    setResumePrefillNotice(readyCopy);
    showToast(readyCopy, 'info');
  }, [sessionId, isToolAborted, abortedToolInfo?.name, showToast, t]);

  const ledgerEntry = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId] : undefined
  );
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
    if (!sessionId || !latestFailed) return;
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
        branchNotice: branchComposerNotice,
        t,
        onCheckStalled: sessionId
          ? () => {
              void checkStalledIntents(sessionId);
            }
          : undefined,
        onDismissFailed: sessionId
          ? () => {
              useSessionLedgerStore.getState().dismissFailedIntent(sessionId);
            }
          : undefined,
        onRetryFailed:
          sessionId && latestFailed && latestFailed.kind !== 'outbound'
            ? handleRetryFailedIntent
            : undefined,
        queueCircuitBreakerReason,
        queueResuming: sessionQueue.resuming,
        onResumeQueue: sessionId
          ? () => {
              void sessionQueue.resume();
            }
          : undefined,
      }),
    [
      noticeDecision,
      branchComposerNotice,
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
      if (sessionId) onSessionReplied?.(sessionId);
      void reload();
    },
  });

  const handleSent = useCallback(() => {
    setResumePrefillNotice(null);
    if (sessionId) onSessionReplied?.(sessionId);
    void reload();
  }, [sessionId, onSessionReplied, reload]);

  // 真实观察者旁路摘要与真实会话文件清单（P1-2: 解构稳定 ensure 引用，彻底消除失败重试死循环）
  const observer = useSessionObserver(sessionId);
  const sessionFiles = useSessionFiles(sessionId);
  const { ensure: ensureSessionFiles, reload: reloadSessionFiles } = sessionFiles;

  const handleSendFileEdit = useCallback(
    (payload: FileEditSendPayload) => {
      setDirectSend({ text: payload.text, at: (directSendSeq.current += 1) });
      reloadSessionFiles();
    },
    [reloadSessionFiles]
  );

  useEffect(() => {
    if (sessionId) ensureSessionFiles();
  }, [sessionId, ensureSessionFiles]);

  const handleRevealFile = useCallback(
    async (filePath: string) => {
      if (!sessionId) return;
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
      className={`v2-container--full${crewRail ? ' v2-container--l3-wide' : ''}`}
      data-testid="v2-l3-focus-canvas"
      data-session-id={sessionId ?? ''}
      data-warming={isWarming ? 'true' : 'false'}
    >
      <div
        className={`v2-l3-layout${crewRail ? ' has-crew-rail' : ''}${
          crewRail && crewRailCompact ? ' is-rail-compact' : ''
        }${hasCiteDrawer ? ' has-cite-drawer' : ''}`}
      >
        {crewRail ? <div className="v2-l3-crew-slot">{crewRail}</div> : null}

        {/* 中央主对话与拍板流 + 暗红中断/失败告警横幅 + 底部安全留白 Composer */}
        <div
          className="v2-tile-dense v2-l3-main"
          data-testid="v2-l3-main"
          style={mainPaneTrackStyle}
        >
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
              {launchFailed ? (
                <span className="v2-badge danger" data-testid="v2-l3-launch-failed-badge">
                  <span className="v2-dot danger" />
                  {t('workbench.launch.failedTitle')}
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
              {relTime ? (
                <span
                  style={{ fontSize: 12, color: 'var(--text-muted)', flexShrink: 0 }}
                  data-testid="v2-l3-head-time"
                >
                  {relTime}
                </span>
              ) : pendingLaunch?.cwd ? (
                <span
                  style={{
                    fontSize: 12,
                    color: 'var(--text-muted)',
                    fontFamily: 'var(--font-mono)',
                    flexShrink: 0,
                  }}
                  title={pendingLaunch.cwd}
                  data-testid="v2-l3-head-cwd"
                >
                  {formatLaunchShortCwd(pendingLaunch.cwd)}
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
            <div
              ref={splitBodyRef}
              data-testid="v2-l3-split-body"
              className={`wb-detail-split relative flex min-h-0 min-w-0 flex-1 flex-row overflow-hidden${
                hasCiteDrawer ? ' has-cite-drawer' : ''
              }${isResizingCite ? ' is-resizing' : ''}`}
            >
              <div
                ref={streamColRef}
                data-testid="v2-l3-stream-col"
                className="wb-detail-stream-col flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden"
              >
                <div className="v2-l3-stream-body">
                  <RecordStream
                    sessionId={sessionId}
                    pendingLaunch={pendingLaunch}
                    onRetryLaunch={onRetryLaunch}
                    retryingLaunch={Boolean(pendingLaunch?.retrying)}
                    onDismissLaunch={onDismissLaunch}
                    onEditRetryLaunch={handleInPlaceEditRetry}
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
                    onQuote={onQuote}
                    onStack={onStack}
                    onBranch={
                      isReadOnly
                        ? undefined
                        : (anchor, note, extras) => void onBranch(anchor, note, extras)
                    }
                    onOpenBranch={openRelatedSession}
                    onCloseBranch={onCloseBranch}
                    marks={marks.marks}
                    minimap
                    hideStackRail={isCompactStackCol}
                    inDraftMarkIds={inDraftMarkIds}
                    stackPopover={stackPopover}
                    onOpenStackPopover={setStackPopover}
                    onCloseStackPopover={closeStackPopover}
                    onStreamViewChange={handleStreamViewChange}
                    onStreamScrollbarWidthChange={setStreamSbw}
                    locateTarget={locateTarget}
                    onLocateResult={onLocateResult}
                    onLocateMark={onLocateMark}
                    fileViewerOpen={viewerIndex !== null}
                    onCloseFileViewer={() => setViewerIndex(null)}
                    citeDrawer={citeDrawer}
                    onCiteDrawerChange={setCiteDrawer}
                    externalCiteDrawer
                    citePeekRequest={
                      citePeekRequest && citePeekRequest.sessionId === sessionId
                        ? citePeekRequest
                        : null
                    }
                    sessionFiles={sessionFiles.files}
                    onRevealFile={handleRevealFile}
                    onPackPrompt={(payload) =>
                      setPackedPrompt({ ...payload, at: (packedSeq.current += 1) })
                    }
                    onSendFileEdit={handleSendFileEdit}
                    childrenData={sessionChildren.data}
                    childrenLoading={sessionChildren.loading}
                    dispatches={sessionDispatches.dispatches}
                    locatedDispatchJobId={dispatchLocateTarget?.jobId ?? null}
                    dispatchLocateSeq={dispatchLocateTarget?.seq ?? 0}
                    hasBottomCoaxialBar={hasBottomCoaxialBar}
                    onSelectSession={(sid) =>
                      onSelectChildSession ? onSelectChildSession(sid) : openRelatedSession(sid)
                    }
                    onSelectDispatchSession={(sid, dispatch) =>
                      onSelectChildSession
                        ? onSelectChildSession(sid, dispatch)
                        : openRelatedSession(sid)
                    }
                  />
                </div>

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
                    readOnly={isReadOnly}
                    launchPending={Boolean(
                      (isWarming && scopedRecords.length === 0) || (isLaunchActive && !sessionId)
                    )}
                    launchFailed={launchFailed}
                    launchFollowUps={pendingLaunch?.queuedFollowUps}
                    onEnqueueLaunchFollowUp={onEnqueueLaunchFollowUp}
                    onRemoveLaunchFollowUp={onRemoveLaunchFollowUp}
                    onMoveLaunchFollowUp={onMoveLaunchFollowUp}
                    onReplaceLaunchFollowUps={onReplaceLaunchFollowUps}
                    onStopLaunch={onDismissLaunch}
                    failedLaunchPrefill={failedLaunchPrefill}
                    onResendFromFailedLaunch={onResendFromFailedLaunch}
                    running={sessionRunning}
                    onSendStart={cards.onSendStart}
                    onIntentCreated={registerRidingForIntent}
                    onSent={(outboundId) => {
                      handleSent();
                      void callbackInbox.reload();
                      void sessionDispatches.reload();
                      if (outboundId) landOutbound(outboundId);
                    }}
                    onSendFailed={(outboundId) => {
                      cards.onSendFailed?.(outboundId);
                      handleMarksSendFailed(outboundId);
                    }}
                    deliveredAt={deliveredAt}
                    outbound={outbound}
                    trails={trails}
                    quote={quote}
                    removeQuoteByMarkId={removeQuoteByMarkId}
                    onQuotesChange={setComposerQuotes}
                    stackCount={activeStackMarks.length}
                    quoteCount={quoteMarks.length}
                    showStackPill={streamView.nonRail || isCompactStackCol}
                    onOpenStackSummary={handleOpenStackSummaryFromComposer}
                    packedPrompt={packedPrompt}
                    directSend={directSend}
                    onBringBack={canBringBack ? bringBack : undefined}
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
                        : openRelatedSession(sid)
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
              </div>

              {hasCiteDrawer && sessionId && citeDrawer ? (
                <>
                  <div
                    role="separator"
                    aria-orientation="vertical"
                    aria-label={t('workbench.citations.resizerAria')}
                    data-testid="cite-drawer-resizer"
                    title={t('workbench.citations.resizerHint')}
                    className={`cite-resizer${isResizingCite ? ' is-dragging' : ''}`}
                    onPointerDown={handleCiteResizeStart}
                    onDoubleClick={handleResetCiteWidth}
                  />
                  <CiteDrawer
                    sessionId={sessionId}
                    target={citeDrawer}
                    widthPct={citeDrawerWidthPct}
                    isWide={isCiteDrawerWide}
                    onToggleWide={handleToggleCiteWide}
                    onClose={() => setCiteDrawer(null)}
                    onReveal={(p) => void handleRevealFile(p)}
                    onOpenFullViewer={(p, line) => {
                      setCiteDrawer(null);
                      setCitePeekRequest({
                        sessionId,
                        path: p,
                        line,
                        scope: 'cited',
                        at: (citePeekSeq.current += 1),
                      });
                    }}
                  />
                </>
              ) : null}
            </div>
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

            {isWarming || launchFailed ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', lineHeight: 1.5 }}>
                {t('osV2.l3.observerEmpty')}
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

          {/* 伴随卡 3：同员工 / 同独立会话其他任务速切（右上角轻标当前员工名，与左轨跨员工视野正交） */}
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
              {!isIndependent && employeeTitle ? (
                <span className="v2-aside-emp-tag" title={employeeTitle}>
                  {employeeTitle}
                </span>
              ) : null}
            </div>

            {visibleSiblings.length > 0 || (pendingLaunch && (!sessionId || !visibleSiblings.some((s) => s.session_id === sessionId))) ? (
              <div>
                {pendingLaunch && (!sessionId || !visibleSiblings.some((s) => s.session_id === sessionId)) ? (
                  <div
                    className={`v2-sibling-row active ${launchFailed ? 'is-danger' : ''}`}
                    data-testid="v2-l3-sibling-launching"
                    data-sibling-status={launchFailed ? 'danger' : 'green'}
                    title={title}
                  >
                    <span
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 6,
                        minWidth: 0,
                      }}
                    >
                      <span className={`v2-dot ${launchFailed ? 'danger' : 'green'}`} />
                      <span
                        style={{
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {title}
                      </span>
                    </span>
                    <span
                      style={{
                        fontSize: 11,
                        color: launchFailed ? 'var(--v2-danger)' : 'var(--v2-brand-green)',
                        fontWeight: launchFailed ? 600 : 400,
                        flexShrink: 0,
                      }}
                    >
                      {t('osV2.launch.justNow')}
                    </span>
                  </div>
                ) : null}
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

      {/* 暂存 3 态浮层与 4 秒撤销条（内部统一 Portal 至 document.body，实底不透明零裁切） */}
      <StackPopover
        state={stackPopover}
        marks={marks.marks}
        inDraftMarkIds={inDraftMarkIds}
        unloadedMarkIds={unloadedMarkIds}
        locateState={locateState}
        onClose={closeStackPopover}
        onSwitchToItem={(markId, backTo) =>
          setStackPopover((prev) =>
            prev
              ? {
                  mode: 'item',
                  markId,
                  anchorRect: prev.anchorRect,
                  triggerEl: prev.triggerEl,
                  placement: prev.placement,
                  backTo,
                }
              : null
          )
        }
        onBack={() =>
          setStackPopover((prev) => {
            if (!prev || prev.mode !== 'item' || !prev.backTo) return prev;
            if (prev.backTo.mode === 'cluster') {
              return {
                mode: 'cluster',
                clusterId: prev.backTo.clusterId,
                markIds: prev.backTo.markIds,
                anchorRect: prev.anchorRect,
                triggerEl: prev.triggerEl,
                placement: prev.placement,
              };
            }
            return {
              mode: 'summary',
              anchorRect: prev.anchorRect,
              triggerEl: prev.triggerEl,
              placement: prev.placement,
            };
          })
        }
        onFill={fillFromStack}
        onRemoveFromDraft={removeFromDraft}
        onLocate={onLocateMark}
        onDelete={deleteStackWithUndo}
        onNoteChange={marks.setNote}
      />

      <StackUndoToast
        visible={Boolean(undoDeleteToast)}
        onUndo={undoDeleteStack}
        inOsV2
      />

      {/* 会话文件预览浮窗（FileViewer 内部已统一 Portal 至 document.body，并接通批注回填与编辑直发） */}
      {sessionId && viewerIndex !== null && sessionFiles.files && sessionFiles.files[viewerIndex] ? (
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
          onPackPrompt={(payload) =>
            setPackedPrompt({ ...payload, at: (packedSeq.current += 1) })
          }
          onSendFileEdit={handleSendFileEdit}
        />
      ) : null}
    </div>
  );
}
