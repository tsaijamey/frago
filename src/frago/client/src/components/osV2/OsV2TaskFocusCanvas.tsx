/**
 * OsV2TaskFocusCanvas — L3 无窗 70/30 单任务协作与拍板画布。
 *
 * 严格落实红线与蓝队条件：
 * - 100% 复用既有 `useWorkbenchRecords`、`useSessionQueue`、`useDecisionCards`、`useSessionLedgerStore`、
 *   `sessionCommands.ts`、`RecordStream`、`Composer`、`DecisionCardContext`；
 * - 强制由父层挂载 `key={sessionId}`，且组件内二次校验 `recordsSessionId === sessionId` 防跨会话串流；
 * - 右侧 ~30% 分离伴随卡 100% 接真实 `useSessionObserver`、`useSessionFiles` + `FileViewer` 与同属任务速切；
 * - C-2: 单一滚动容器 + Composer 位于 Dock 安全留白上方，不出现双滚动条或遮挡。
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Eye, FileCode2, Layers, Loader2 } from 'lucide-react';
import { checkStalledIntents, submitDecisionCard } from '@/commands/sessionCommands';
import { isHarnessDisabled, isQueueCircuitBreakerBlockReason } from '@/ontology/runtime';
import { useDisabledHarnesses } from '@/hooks/useAgentClients';
import {
  createStableWorkbenchNoticeSelector,
  selectLatestFailedIntent,
} from '@/selectors/sessionWorkbenchSelectors';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useUIStore } from '@/stores/uiStore';
import { resolveComposerNotice } from '@/utils/workbenchNoticeCopy';
import { revealSessionPath } from '@/api';
import {
  activityTs,
  isSessionAlive,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import { trailSettled, useWorkbenchRecords } from '@/hooks/useWorkbenchRecords';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import { useSessionQueue } from '@/hooks/useSessionQueue';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import { useSessionObserver } from '@/hooks/useSessionObserver';
import { useSessionFiles } from '@/hooks/useSessionFiles';
import { DecisionCardContext } from '@/components/sessionWorkbench/DecisionCard';
import RecordStream from '@/components/sessionWorkbench/RecordStream';
import Composer from '@/components/sessionWorkbench/Composer';
import SessionFiles from '@/components/sessionWorkbench/SessionFiles';
import FileViewer from '@/components/sessionWorkbench/FileViewer';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import {
  cleanV2SessionTitle,
  isV2SessionError,
  isV2SessionRunning,
} from './osV2Logic';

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
  onSessionReplied?: (sessionId: string) => void;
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
  onSessionReplied,
}: OsV2TaskFocusCanvasProps) {
  const { t } = useTranslation();
  const showToast = useUIStore((s) => s.showToast);
  const disabledHarnesses = useDisabledHarnesses();

  const baseRunning = session ? isV2SessionRunning(session) : false;
  const live = session ? isSessionAlive(session) || baseRunning : true;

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

  // P1-2: 参照 SessionWorkbenchPage 计算 latestTrail / inFlight，令 sessionRunning 纳入 awaitingAgent 与在途态
  const latestTrail = useMemo(() => {
    for (let i = trails.length - 1; i >= 0; i -= 1) {
      if (!trails[i].expired) return trails[i];
    }
    return null;
  }, [trails]);
  const inFlight = latestTrail !== null && !trailSettled(latestTrail);
  const sessionRunning = Boolean(baseRunning || awaitingAgent || inFlight);
  const errored = session ? !sessionRunning && isV2SessionError(session) : false;

  const sessionQueue = useSessionQueue(sessionId, {
    records: scopedRecords,
    recordsSessionId,
    running: sessionRunning,
    onInjected: () => {
      void reload();
    },
  });

  const [scrollTarget, setScrollTarget] = useState<{ recordId: string; at: number } | null>(null);
  const [viewerIndex, setViewerIndex] = useState<number | null>(null);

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
      onSessionReplied?.(sessionId);
      void reload();
    },
  });

  const handleSent = useCallback(() => {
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

  const title = session ? cleanV2SessionTitle(session) : sessionId;
  const relTime = session ? shortAge(activityTs(session)) : '';
  const obsState = observer.state;
  const recentHappened = obsState?.happened?.slice(0, 4) ?? [];
  const visibleSiblings = siblingSessions.slice(0, 8);

  return (
    <div className="v2-container--full" data-testid="v2-l3-focus-canvas" data-session-id={sessionId}>
      <div className="v2-l3-layout">
        {/* 左 ~70%：主对话与拍板流 + 底部安全留白 Composer */}
        <div className="v2-tile-dense v2-l3-main" data-testid="v2-l3-main">
          <div className="v2-l3-stream-head">
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
              {sessionRunning ? (
                <span className="v2-badge green">
                  <span className="v2-dot green" />
                  {t('osV2.l2.colRunning')}
                </span>
              ) : session?.need_decision ? (
                <span className="v2-badge amber">
                  <span className="v2-dot amber" />
                  {t('osV2.l2.colDecision')}
                </span>
              ) : errored ? (
                <span className="v2-badge danger">{t('common.error')}</span>
              ) : (
                <span className="v2-badge">{t('osV2.l2.colCompleted')}</span>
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
            {relTime ? (
              <span style={{ fontSize: 12, color: 'var(--text-muted)', flexShrink: 0 }}>
                {relTime}
              </span>
            ) : null}
          </div>

          <DecisionCardContext.Provider value={cards.host}>
            <div className="v2-l3-stream-body">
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
              />
            </div>

            {pendingLaunch && pendingLaunch.phase === 'failed' ? null : (
              <div className="v2-l3-composer-wrap" data-testid="v2-l3-composer">
                <Composer
                  sessionId={sessionId}
                  family={session?.family ?? null}
                  readOnly={Boolean(
                    session?.read_only ||
                      (session && isHarnessDisabled(session.family, disabledHarnesses))
                  )}
                  launchPending={Boolean(
                    pendingLaunch && !sessionId && pendingLaunch.phase !== 'failed'
                  )}
                  running={
                    sessionRunning ||
                    Boolean(pendingLaunch && pendingLaunch.phase !== 'failed')
                  }
                onSendStart={cards.onSendStart}
                onSent={handleSent}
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
                onEnqueue={sessionQueue.enqueue}
                onRemoveQueueItem={sessionQueue.remove}
                onMoveQueueItem={sessionQueue.move}
                onInterruptSent={() => {
                  void sessionQueue.reload();
                  void reload();
                }}
                  onStopped={() => {
                    void reload();
                  }}
                />
              </div>
            )}
          </DecisionCardContext.Provider>
        </div>

        {/* 右 ~30%：真实观察者旁路摘要 + 真实会话文件 + 同属任务速切 */}
        <aside className="v2-l3-aside" data-testid="v2-l3-aside">
          {/* 伴随卡 1：观察者旁路摘要 */}
          <section className="v2-tile-dense v2-aside-card" data-testid="v2-l3-observer-card">
            <div className="v2-aside-title">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
                <Eye size={14} strokeWidth={1.6} />
                <span>{t('osV2.l3.observerTitle')}</span>
              </span>
              {observer.loading ? <Loader2 size={13} className="cs-spin" /> : null}
            </div>

            {obsState && obsState.status === 'unbound' ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', lineHeight: 1.5 }}>
                {t('osV2.l3.observerUnbound')}
              </div>
            ) : obsState &&
              (obsState.phase_goal || obsState.tail?.text || obsState.decision || recentHappened.length > 0) ? (
              <div>
                {obsState.phase_goal ? (
                  <div className="v2-obs-item">
                    <div className="v2-obs-label">{t('osV2.l3.phaseGoal')}</div>
                    <div>{obsState.phase_goal}</div>
                  </div>
                ) : null}

                {obsState.decision ? (
                  <div className="v2-obs-item">
                    <div className="v2-obs-label" style={{ color: 'var(--v2-amber)' }}>
                      {t('osV2.l3.decisionNeed')}
                    </div>
                    <div style={{ color: 'var(--text-primary)' }}>{obsState.decision}</div>
                  </div>
                ) : null}

                {obsState.tail?.text ? (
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

          {/* 伴随卡 3：同员工 / 同独立会话其他任务速切 */}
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
                  return (
                    <button
                      key={sib.session_id}
                      type="button"
                      className={`v2-sibling-row ${isCurrent ? 'active' : ''}`}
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
                        <span
                          className={`v2-dot ${
                            sib.need_decision
                              ? 'amber'
                              : isV2SessionRunning(sib)
                                ? 'green'
                                : 'muted'
                          }`}
                        />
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
                      <span style={{ fontSize: 11, color: 'var(--text-muted)', flexShrink: 0 }}>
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
