/**
 * EmployeeFocusWorkspace — 员工卡片原地放大聚焦工作区（阶段 4A）。
 *
 * 严格遵循 `employee-inline-expand-spec.md` 与 `in-flight-request-and-timer-cross-session-bleed`：
 * 1. 留在「员工」视图内原地展开，左上角固定 `← 返回员工网格` 按钮一键返回网格；
 * 2. 左侧展示该员工「最近 24 小时」会话过滤清单（支持切换「全部」与关键词过滤），高亮选中会话；
 * 3. 右侧复用既有 `useWorkbenchRecords` + `useDecisionCards` + `RecordStream` + `Composer`，
 *    不带全局 Sessions 的左侧导航和重型壳子；
 * 4. 切换会话时通过 `InlineSessionPane key={selectedSession.session_id}` 强制卸载重建并触发
 *    `AbortController` 与定时器清理，彻底杜绝跨会话请求与定时器串流。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, Loader2, Plus, Search, SlidersHorizontal } from 'lucide-react';
import { checkStalledIntents, submitDecisionCard } from '@/commands/sessionCommands';
import {
  isHarnessDisabled,
  isQueueCircuitBreakerBlockReason,
  isSessionRunningProjection,
  projectSessionWithOptimistic,
} from '@/ontology/runtime';
import { useDisabledHarnesses } from '@/hooks/useAgentClients';
import { createStableWorkbenchNoticeSelector, selectLatestFailedIntent } from '@/selectors/sessionWorkbenchSelectors';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useOptimisticSessionIntents, useProjectedSessionList } from '@/hooks/useOptimisticSessionProjection';
import { resolveComposerNotice } from '@/utils/workbenchNoticeCopy';
import type { EmployeePost } from '@/hooks/useEmployees';
import { useEmployeeSessions } from '@/hooks/useEmployeeSessions';
import {
  TODAY_WINDOW_MS,
  activityTs,
  isSessionAlive,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import { useWorkbenchRecords } from '@/hooks/useWorkbenchRecords';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import {
  useSessionLaunch,
  type LaunchFollowUpDraft,
  type SessionLaunch,
} from '@/hooks/useSessionLaunch';
import type { AttachedDoc, AttachedImage } from '@/hooks/useAttachments';
import { useSessionQueue } from '@/hooks/useSessionQueue';
import { useCallbackInbox } from '@/hooks/useCallbackInbox';
import { useSessionDispatches } from '@/hooks/useSessionDispatches';
import { useSessionChildren } from '@/hooks/useSessionChildren';
import { useSessionFiles } from '@/hooks/useSessionFiles';
import { revealSessionPath } from '@/api';
import { useUIStore } from '@/stores/uiStore';
import { DecisionCardContext } from '@/components/sessionWorkbench/DecisionCard';
import NewSessionModal, { type NewSessionDraft } from '@/components/sessionWorkbench/NewSessionModal';
import RecordStream from '@/components/sessionWorkbench/RecordStream';
import Composer from '@/components/sessionWorkbench/Composer';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';
import EmployeeAvatar from './EmployeeAvatar';

type SessionTimeWindow = '24h' | 'all';

function isSessionRunning(s: WorkbenchSession): boolean {
  return isSessionRunningProjection(s);
}

function isSessionError(s: WorkbenchSession): boolean {
  return s.status === 'error' || s.lifecycle_state === 'error';
}

function cleanTitle(s: WorkbenchSession): string {
  return stripTextQuoteBlocks(stripWebBridgeContext(s.title)) || s.title;
}

function launchTitle(launch: SessionLaunch): string {
  const cleaned = launch.text
    ? stripTextQuoteBlocks(stripWebBridgeContext(launch.text)) || launch.text
    : '';
  return cleaned.trim() || '新会话';
}

interface InlineSessionPaneProps {
  session: WorkbenchSession | null;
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
  onRecordsReady?: (sessionId: string | null, count: number) => void;
  onSessionReplied?: (sessionId: string) => void;
  onSelectSession?: (sessionId: string) => void;
}

/**
 * 独立轻量化内嵌会话面板（按 `key` 挂载，同时承接已有会话与新建启动态，彻底消除假壳与跨会话串流）。
 */
function InlineSessionPane({
  session,
  pendingLaunch = null,
  onRetryLaunch,
  onDismissLaunch,
  onEditRetryLaunch,
  onEnqueueLaunchFollowUp,
  onRemoveLaunchFollowUp,
  onMoveLaunchFollowUp,
  onReplaceLaunchFollowUps,
  onResendFromFailedLaunch,
  onRecordsReady,
  onSessionReplied,
  onSelectSession,
}: InlineSessionPaneProps) {
  const { intentsBySession, nowMs: optimisticNowMs } = useOptimisticSessionIntents();
  const projectedSession = useMemo(
    () =>
      session
        ? projectSessionWithOptimistic(
            session,
            intentsBySession[session.session_id],
            optimisticNowMs
          )
        : null,
    [session, intentsBySession, optimisticNowMs]
  );
  const activeSessionId = projectedSession?.session_id ?? pendingLaunch?.sessionId ?? null;
  const launchingActive = Boolean(pendingLaunch && pendingLaunch.phase !== 'failed');
  const launchFailed = Boolean(pendingLaunch && pendingLaunch.phase === 'failed');
  const running = projectedSession
    ? isSessionRunning(projectedSession) || launchingActive
    : launchingActive;
  const errored = projectedSession ? !running && isSessionError(projectedSession) : launchFailed;
  const live = Boolean(
    (projectedSession ? isSessionAlive(projectedSession) || running : launchingActive) ||
      launchingActive
  );
  const [failedLaunchPrefill, setFailedLaunchPrefill] = useState<{
    text: string;
    images?: AttachedImage[];
    documents?: AttachedDoc[];
    at: number;
  } | null>(null);
  const failedPrefillSeqRef = useRef(0);
  const handleInPlaceEditRetry = useCallback(() => {
    if (pendingLaunch && onResendFromFailedLaunch) {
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

  const { t } = useTranslation();
  const showToast = useUIStore((s) => s.showToast);
  const disabledHarnesses = useDisabledHarnesses();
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
  } = useWorkbenchRecords(activeSessionId, { live });

  // 双保险防跨会话串流：仅当 recordsSessionId 严格匹配当前会话时才渲染记录
  const scopedRecords =
    activeSessionId && recordsSessionId === activeSessionId ? records : [];

  useEffect(() => {
    onRecordsReady?.(recordsSessionId, scopedRecords.length);
  }, [onRecordsReady, recordsSessionId, scopedRecords.length]);

  const sessionQueue = useSessionQueue(activeSessionId, {
    records: scopedRecords,
    recordsSessionId,
    running,
    onInjected: () => {
      void reload();
    },
  });
  const callbackInbox = useCallbackInbox(activeSessionId, projectedSession?.callback_inbox);
  const sessionDispatches = useSessionDispatches(activeSessionId, projectedSession?.dispatch_rev);
  const sessionChildren = useSessionChildren(activeSessionId, { live });
  const sessionFiles = useSessionFiles(activeSessionId);
  const { ensure: ensureSessionFiles } = sessionFiles;
  useEffect(() => {
    if (activeSessionId) ensureSessionFiles();
  }, [activeSessionId, ensureSessionFiles]);

  const handleRevealFile = useCallback(
    async (filePath: string) => {
      if (!activeSessionId) return;
      try {
        await revealSessionPath(activeSessionId, filePath);
      } catch (e) {
        showToast(e instanceof Error ? e.message : String(e), 'error');
      }
    },
    [activeSessionId, showToast]
  );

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
    Boolean(projectedSession?.need_decision);
  const hasBottomCoaxialBar =
    sessionDispatches.dispatches.active_count > 0 || callbackInbox.inbox.count > 0;
  const ledgerEntry = useSessionLedgerStore((state) =>
    activeSessionId ? state.sessionsById[activeSessionId] : undefined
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
    if (!activeSessionId || !latestFailed) return;
    if (latestFailed.kind === 'queue_add' && latestFailed.text.trim()) {
      void sessionQueue.enqueue(latestFailed.text);
      return;
    }
    if (latestFailed.kind === 'decision_answer' && latestFailed.text.trim()) {
      void submitDecisionCard({
        sessionId: activeSessionId,
        text: latestFailed.text,
        source: 'card',
        recordId: latestFailed.recordId,
        cardSessionId: activeSessionId,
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
  }, [activeSessionId, latestFailed, sessionQueue]);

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
        onCheckStalled: activeSessionId
          ? () => {
              void checkStalledIntents(activeSessionId);
            }
          : undefined,
        onDismissFailed: activeSessionId
          ? () => {
              useSessionLedgerStore.getState().dismissFailedIntent(activeSessionId);
            }
          : undefined,
        onRetryFailed:
          activeSessionId && latestFailed && latestFailed.kind !== 'outbound'
            ? handleRetryFailedIntent
            : undefined,
        queueCircuitBreakerReason,
        queueResuming: sessionQueue.resuming,
        onResumeQueue: activeSessionId
          ? () => {
              void sessionQueue.resume();
            }
          : undefined,
      }),
    [
      noticeDecision,
      t,
      activeSessionId,
      latestFailed,
      handleRetryFailedIntent,
      queueCircuitBreakerReason,
      sessionQueue.resuming,
      sessionQueue.resume,
    ]
  );

  const cards = useDecisionCards({
    sessionId: activeSessionId,
    records: scopedRecords,
    blockedReason: null,
    queuedItems: sessionQueue.items,
    directSubmit: true,
    onAnswerSubmitted: () => {
      if (activeSessionId) onSessionReplied?.(activeSessionId);
      void reload();
    },
  });

  const handleSent = useCallback(() => {
    if (activeSessionId) {
      onSessionReplied?.(activeSessionId);
    }
    void reload();
  }, [activeSessionId, onSessionReplied, reload]);

  const title = projectedSession ? cleanTitle(projectedSession) : pendingLaunch ? launchTitle(pendingLaunch) : '';
  const relTime = projectedSession
    ? shortAge(activityTs(projectedSession))
    : pendingLaunch
      ? shortAge(pendingLaunch.at)
      : '';

  return (
    <div className="empf-main" data-testid="emp-focus-session-pane">
      <div className="empf-main-hd">
        <span
          className={`empf-main-st ${
            running
              ? 'is-run'
              : errored
                ? 'is-err is-fail'
                : projectedSession?.need_decision
                  ? 'is-wait'
                  : ''
          }`}
        >
          {running
            ? '运行中'
            : errored
              ? launchFailed
                ? '启动失败'
                : '异常'
              : projectedSession?.need_decision
                ? '待拍板'
                : '已完成'}
        </span>
        <span className="empf-main-ttl" title={title} data-testid="emp-focus-active-session-title">
          {title}
        </span>
        <span className="empf-main-tm">{relTime}</span>
      </div>

      <DecisionCardContext.Provider value={cards.host}>
        <div className="empf-stream-host">
          <RecordStream
            sessionId={activeSessionId}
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
            sessionRunning={running}
            trails={trails}
            sessionFiles={sessionFiles.files}
            onRevealFile={handleRevealFile}
            childrenData={sessionChildren.data}
            childrenLoading={sessionChildren.loading}
            dispatches={sessionDispatches.dispatches}
            locatedDispatchJobId={dispatchLocateTarget?.jobId ?? null}
            dispatchLocateSeq={dispatchLocateTarget?.seq ?? 0}
            hasBottomCoaxialBar={hasBottomCoaxialBar}
            onSelectSession={onSelectSession}
            onSelectDispatchSession={(sid) => onSelectSession?.(sid)}
          />
        </div>

        <div className="empf-composer" data-testid="emp-focus-composer">
          <Composer
            sessionId={activeSessionId}
            family={projectedSession?.family ?? session?.family ?? null}
            readOnly={Boolean(
              (projectedSession ?? session)?.read_only ||
                ((projectedSession ?? session) &&
                  isHarnessDisabled((projectedSession ?? session)!.family, disabledHarnesses))
            )}
            launchPending={Boolean(
              launchingActive &&
                (!activeSessionId || (!projectedSession && scopedRecords.length === 0))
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
            running={running}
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
            onJumpDispatch={(sid) => onSelectSession?.(sid)}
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
      </DecisionCardContext.Provider>
    </div>
  );
}

export interface EmployeeFocusWorkspaceProps {
  employee: EmployeePost;
  /** 来自全局 `workbenchSessions` 的归属该员工的最新会话快照（用于合并实时态）。 */
  workbenchSessions: WorkbenchSession[];
  /** 若从卡片底部点击了某条具体会话进入，初始直接定位到该条会话。 */
  initialSessionId?: string | null;
  /** 该员工在待拍板队列中的位次（-1 表示不在队列中）。 */
  pendingQueueIndex: number;
  onBackToGrid: () => void;
  onOpenDetail: (post: EmployeePost) => void;
  onChangeAvatar: (post: EmployeePost) => void;
  onOpenPendingModal: (employeeId: string) => void;
  /** 在员工聚焦页原地新建会话后触发外层刷新全局列表。 */
  onSessionCreated?: () => void;
  /** 用户在聚焦页内嵌会话发送回复/答复决策卡后，通知外层即时回收待拍板队列并刷新列表。 */
  onSessionReplied?: (sessionId: string) => void;
  /** 从派遣过程卡/底栏抽屉/回传卡跳转至跨岗员工或后台 Worker 子会话时的外层路由回调。 */
  onSelectExternalSession?: (sessionId: string) => void;
}

export default function EmployeeFocusWorkspace({
  employee,
  workbenchSessions,
  initialSessionId = null,
  pendingQueueIndex,
  onBackToGrid,
  onOpenDetail,
  onChangeAvatar,
  onOpenPendingModal,
  onSessionCreated,
  onSessionReplied,
  onSelectExternalSession,
}: EmployeeFocusWorkspaceProps) {
  const empSessionsState = useEmployeeSessions(employee.member_post_id, 'all');
  const [timeWindow, setTimeWindow] = useState<SessionTimeWindow>('24h');
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(initialSessionId);
  const [creatingNew, setCreatingNew] = useState(false);
  const [retryDraft, setRetryDraft] = useState<NewSessionDraft | null>(null);
  const [paneRecordsMeta, setPaneRecordsMeta] = useState<{
    sessionId: string | null;
    count: number;
  }>({ sessionId: null, count: 0 });

  // 合并员工接口返回的会话与全局 workbench 最新快照（去重并按活跃时间倒序）
  const rawAllSessions = useMemo(() => {
    const map = new Map<string, WorkbenchSession>();
    for (const s of empSessionsState.sessions) {
      map.set(s.session_id, s);
    }
    for (const s of workbenchSessions) {
      map.set(s.session_id, { ...(map.get(s.session_id) ?? s), ...s });
    }
    return [...map.values()].sort((a, b) => {
      const aRun = isSessionRunning(a) ? 1 : 0;
      const bRun = isSessionRunning(b) ? 1 : 0;
      if (aRun !== bRun) return bRun - aRun;
      return activityTs(b) - activityTs(a);
    });
  }, [empSessionsState.sessions, workbenchSessions]);
  const allSessions = useProjectedSessionList(rawAllSessions);

  const handleReloadAll = useCallback(() => {
    void empSessionsState.reload();
    onSessionCreated?.();
  }, [empSessionsState, onSessionCreated]);

  const {
    launch,
    begin: beginLaunch,
    dismiss: dismissLaunch,
    enqueueFollowUp,
    removeFollowUp,
    moveFollowUp,
    replaceFollowUps,
    retry: retryLaunch,
  } = useSessionLaunch({
    sessions: allSessions,
    reload: handleReloadAll,
    onReady: (sid) => {
      setSelectedSessionId(sid);
      setCreatingNew(false);
    },
    viewingSessionId: selectedSessionId,
    recordsSessionId: paneRecordsMeta.sessionId,
    recordCount: paneRecordsMeta.count,
  });

  const handleRecordsReady = useCallback((sid: string | null, count: number) => {
    setPaneRecordsMeta((prev) =>
      prev.sessionId === sid && prev.count === count ? prev : { sessionId: sid, count }
    );
  }, []);

  const openInlineNew = useCallback(() => {
    setRetryDraft(null);
    setCreatingNew(true);
  }, []);

  const allSessionsRef = useRef(allSessions);
  allSessionsRef.current = allSessions;
  const pendingInitialSessionRef = useRef<string | null>(initialSessionId ?? null);

  // 切换员工或指定初始会话时重置选中项与新建态；若目标会话已就绪且不在 24h 窗内立即切至「全部」
  useEffect(() => {
    setSelectedSessionId(initialSessionId ?? null);
    setSearchQuery('');
    setCreatingNew(false);
    setRetryDraft(null);
    dismissLaunch();
    pendingInitialSessionRef.current = initialSessionId ?? null;
    if (initialSessionId) {
      const target = allSessionsRef.current.find((s) => s.session_id === initialSessionId);
      if (target) {
        const cutoff = Date.now() - TODAY_WINDOW_MS;
        const in24h = isSessionRunning(target) || activityTs(target) >= cutoff;
        setTimeWindow(in24h ? '24h' : 'all');
        pendingInitialSessionRef.current = null;
        return;
      }
    }
    setTimeWindow('24h');
  }, [employee.member_post_id, initialSessionId, dismissLaunch]);

  // 异步会话列表回包后，若待命中的初始会话刚到达且超出 24h 过滤窗，自动切至「全部」并精准选中
  useEffect(() => {
    const pendingId = pendingInitialSessionRef.current;
    if (!pendingId) return;
    const target = allSessions.find((s) => s.session_id === pendingId);
    if (!target) return;
    const cutoff = Date.now() - TODAY_WINDOW_MS;
    const in24h = isSessionRunning(target) || activityTs(target) >= cutoff;
    if (!in24h) {
      setTimeWindow('all');
    }
    setSelectedSessionId(pendingId);
    pendingInitialSessionRef.current = null;
  }, [allSessions]);

  const recent24hSessions = useMemo(() => {
    const cutoff = Date.now() - TODAY_WINDOW_MS;
    return allSessions.filter((s) => isSessionRunning(s) || activityTs(s) >= cutoff);
  }, [allSessions]);

  const visibleSessions = useMemo(() => {
    const base = timeWindow === '24h' ? recent24hSessions : allSessions;
    const q = searchQuery.trim().toLowerCase();
    if (!q) return base;
    return base.filter((s) => cleanTitle(s).toLowerCase().includes(q));
  }, [timeWindow, recent24hSessions, allSessions, searchQuery]);

  // 自动选中当前窗口内第一条会话（若当前无选中且不在新建/启动态；异步等待目标初始会话期间不抢先覆盖）
  useEffect(() => {
    if (creatingNew || launch) return;
    if (!visibleSessions.length) return;
    if (pendingInitialSessionRef.current && empSessionsState.loading) return;
    if (!selectedSessionId || !allSessions.some((s) => s.session_id === selectedSessionId)) {
      setSelectedSessionId(visibleSessions[0].session_id);
    }
  }, [creatingNew, launch, visibleSessions, allSessions, selectedSessionId, empSessionsState.loading]);

  const showLaunchPane = Boolean(
    launch && (!selectedSessionId || selectedSessionId === launch.sessionId)
  );
  const activeSession = useMemo(
    () =>
      showLaunchPane
        ? (launch?.sessionId ? allSessions.find((s) => s.session_id === launch.sessionId) ?? null : null)
        : allSessions.find((s) => s.session_id === selectedSessionId) ??
          visibleSessions[0] ??
          null,
    [showLaunchPane, launch?.sessionId, allSessions, selectedSessionId, visibleSessions]
  );
  const showLaunchRowInList = Boolean(
    launch && !(launch.sessionId && visibleSessions.some((s) => s.session_id === launch.sessionId))
  );

  const roleDesc = (employee.description || employee.work_scope || '').trim();

  return (
    <div
      className="flex min-h-0 flex-1 flex-col"
      data-testid="emp-focus-workspace"
      data-emp-id={employee.member_post_id}
    >
      {/* 聚焦顶栏：左上角固定「← 返回员工网格」 */}
      <header className="empf-header">
        <button
          type="button"
          className="empf-back"
          data-testid="emp-focus-back-btn"
          onClick={onBackToGrid}
        >
          <ArrowLeft size={13} strokeWidth={1.8} />
          <span>返回员工网格</span>
        </button>

        <div className="empf-id">
          <EmployeeAvatar
            asButton
            employeeId={employee.member_post_id}
            avatar={employee.avatar_resolved}
            size={28}
            testId="emp-focus-avatar"
            title={`更换「${employee.title}」头像`}
            ariaLabel={employee.title}
            onClick={() => onChangeAvatar(employee)}
          />
          <div className="empf-id-meta">
            <h1 data-testid="emp-focus-emp-title">{employee.title}</h1>
            {roleDesc ? <span className="sub">{roleDesc}</span> : null}
          </div>
        </div>

        <div className="empf-acts">
          {pendingQueueIndex >= 0 ? (
            <button
              type="button"
              className="emp-sq-pending"
              data-testid="emp-focus-pending-btn"
              onClick={() => onOpenPendingModal(employee.member_post_id)}
            >
              <span className="dot" />
              待拍板 · #{pendingQueueIndex + 1}
            </button>
          ) : null}

          <button
            type="button"
            className="emp-btn"
            data-testid="emp-focus-detail-btn"
            onClick={() => onOpenDetail(employee)}
          >
            <SlidersHorizontal size={13} strokeWidth={1.6} />
            详情设置
          </button>

          <button
            type="button"
            className={`emp-btn ${creatingNew ? '' : 'emp-btn-primary'}`}
            aria-pressed={creatingNew}
            data-testid="emp-focus-new-session-btn"
            onClick={openInlineNew}
          >
            <Plus size={14} strokeWidth={1.8} />
            新建会话
          </button>
        </div>
      </header>

      {/* 主体：左侧 24 小时会话清单 + 右侧独立过程流与快速发送区 */}
      <div className="empf-body">
        <aside className="empf-side" data-testid="emp-focus-session-list">
          <div className="empf-side-hd">
            <div className="empf-side-t">
              <span className="t">会话清单</span>
              <span className="cnt">{visibleSessions.length}</span>
            </div>

            <div className="empf-wins" role="tablist" aria-label="会话时间窗">
              <button
                type="button"
                role="tab"
                aria-selected={timeWindow === '24h'}
                className={`empf-win ${timeWindow === '24h' ? 'on' : ''}`}
                data-testid="emp-focus-win-24h"
                onClick={() => setTimeWindow('24h')}
              >
                最近 24 小时 ({recent24hSessions.length})
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={timeWindow === 'all'}
                className={`empf-win ${timeWindow === 'all' ? 'on' : ''}`}
                data-testid="emp-focus-win-all"
                onClick={() => setTimeWindow('all')}
              >
                全部 ({allSessions.length})
              </button>
            </div>

            <div className="empf-search">
              <Search size={13} strokeWidth={1.6} style={{ color: 'var(--text-muted)', flexShrink: 0 }} />
              <input
                type="text"
                className="empf-search-inp"
                data-testid="emp-focus-session-search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="过滤该员工会话…"
              />
            </div>
          </div>

          <div className="empf-list">
            {showLaunchRowInList && launch ? (
              <button
                type="button"
                className={`empf-row is-launching ${!creatingNew && showLaunchPane ? 'on' : ''}`}
                data-testid="emp-focus-launching-row"
                onClick={() => {
                  setCreatingNew(false);
                  setSelectedSessionId(launch.sessionId);
                }}
              >
                <span
                  className={`empf-dot ${launch.phase === 'failed' ? 'is-err is-fail' : 'is-run'}`}
                />
                <span className="empf-row-body">
                  <span className="empf-row-ttl" title={launchTitle(launch)}>
                    {launchTitle(launch)}
                  </span>
                  <span className="empf-row-meta">
                    <span
                      className={`empf-st ${launch.phase === 'failed' ? 'is-err is-fail' : 'is-run'}`}
                    >
                      {launch.phase === 'failed' ? '启动失败' : '运行中'}
                    </span>
                    <span className="empf-tm">{shortAge(launch.at)}</span>
                  </span>
                </span>
              </button>
            ) : null}

            {empSessionsState.loading && !allSessions.length && !showLaunchRowInList ? (
              <div className="empf-empty flex items-center justify-center gap-2">
                <Loader2 size={13} className="cs-spin" />
                <span>加载会话中…</span>
              </div>
            ) : !visibleSessions.length && !showLaunchRowInList ? (
              <div className="empf-empty" data-testid="emp-focus-empty-list">
                {timeWindow === '24h' && allSessions.length > 0
                  ? '最近 24 小时暂无会话，可切换至「全部」查看历史记录'
                  : '暂无匹配会话'}
              </div>
            ) : (
              visibleSessions.map((s) => {
                const active = !creatingNew && activeSession?.session_id === s.session_id;
                const running = isSessionRunning(s);
                const errored = !running && isSessionError(s);
                const ttl = cleanTitle(s);
                const rel = shortAge(activityTs(s));
                return (
                  <button
                    key={s.session_id}
                    type="button"
                    className={`empf-row ${active ? 'on' : ''}`}
                    data-testid={`emp-focus-session-row-${s.session_id}`}
                    onClick={() => {
                      setCreatingNew(false);
                      setSelectedSessionId(s.session_id);
                    }}
                  >
                    <span
                      className={`empf-dot ${
                        running
                          ? 'is-run'
                          : errored
                            ? 'is-err'
                            : s.need_decision
                              ? 'is-wait'
                              : ''
                      }`}
                    />
                    <span className="empf-row-body">
                      <span className="empf-row-ttl" title={ttl}>
                        {ttl}
                      </span>
                      <span className="empf-row-meta">
                        <span
                          className={`empf-st ${
                            running
                              ? 'is-run'
                              : errored
                                ? 'is-err'
                                : s.need_decision
                                  ? 'is-wait'
                                  : ''
                          }`}
                        >
                          {running
                            ? '运行中'
                            : errored
                              ? '异常'
                              : s.need_decision
                                ? '待拍板'
                                : '已完成'}
                        </span>
                        <span className="empf-tm">{rel}</span>
                      </span>
                    </span>
                  </button>
                );
              })
            )}
          </div>

          <div className="empf-side-ft">
            <button
              type="button"
              className="empf-newlink"
              data-testid="emp-focus-side-new-session"
              onClick={openInlineNew}
            >
              <Plus size={13} strokeWidth={1.8} />
              <span>新建会话</span>
            </button>
          </div>
        </aside>

        {creatingNew ? (
          <div className="empf-main" data-testid="emp-focus-new-pane">
            <NewSessionModal
              isOpen={creatingNew}
              lockedEmployee={employee}
              initialDraft={retryDraft}
              onOpenEmployeeDetail={onOpenDetail}
              onClose={() => {
                setCreatingNew(false);
                setRetryDraft(null);
              }}
              onCreated={(pending, text, draft) => {
                setCreatingNew(false);
                setRetryDraft(null);
                setSelectedSessionId(pending.session_id);
                beginLaunch(pending, text, draft);
                onSessionCreated?.();
              }}
            />
          </div>
        ) : showLaunchPane && launch ? (
          <InlineSessionPane
            key={`launch-${launch.handle}`}
            session={activeSession}
            pendingLaunch={launch}
            onRetryLaunch={() => {
              void retryLaunch(launch.handle).then((nextPending) => {
                if (nextPending) {
                  setSelectedSessionId(nextPending.session_id);
                  onSessionCreated?.();
                }
              });
            }}
            onDismissLaunch={dismissLaunch}
            onEditRetryLaunch={() => {
              setRetryDraft(
                launch.draft ?? {
                  text: launch.text,
                  images: [],
                  documents: [],
                  cwd: launch.cwd,
                }
              );
              dismissLaunch();
              setCreatingNew(true);
            }}
            onEnqueueLaunchFollowUp={(draft) => enqueueFollowUp(launch.handle, draft)}
            onRemoveLaunchFollowUp={(itemId) => removeFollowUp(launch.handle, itemId)}
            onMoveLaunchFollowUp={(itemId, dir) => moveFollowUp(launch.handle, itemId, dir)}
            onReplaceLaunchFollowUps={(items) => replaceFollowUps(launch.handle, items)}
            onResendFromFailedLaunch={async (draft) => {
              const nextPending = await retryLaunch(launch.handle, draft);
              if (nextPending) {
                setSelectedSessionId(nextPending.session_id);
                onSessionCreated?.();
              }
            }}
            onRecordsReady={handleRecordsReady}
            onSessionReplied={onSessionReplied}
            onSelectSession={(sid) => {
              if (allSessions.some((s) => s.session_id === sid)) {
                setCreatingNew(false);
                setSelectedSessionId(sid);
              } else {
                onSelectExternalSession?.(sid);
              }
            }}
          />
        ) : activeSession ? (
          /* key={activeSession.session_id} 保证切换会话彻底隔离请求、定时器与草稿，杜绝跨会话串流 */
          <InlineSessionPane
            key={activeSession.session_id}
            session={activeSession}
            onSessionReplied={onSessionReplied}
            onSelectSession={(sid) => {
              if (allSessions.some((s) => s.session_id === sid)) {
                setCreatingNew(false);
                setSelectedSessionId(sid);
              } else {
                onSelectExternalSession?.(sid);
              }
            }}
          />
        ) : (
          <div className="empf-main">
            <div className="empf-empty-main" data-testid="emp-focus-empty-main">
              <span>当前暂无选中会话</span>
              <button
                type="button"
                className="emp-btn emp-btn-primary"
                onClick={openInlineNew}
              >
                <Plus size={13} strokeWidth={1.8} />
                给「{employee.title}」发起新会话
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
