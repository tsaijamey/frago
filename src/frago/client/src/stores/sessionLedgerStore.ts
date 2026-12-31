/**
 * useSessionLedgerStore — L3 前端统一结构化投影账本（PM-RELEASE-20261216-SESSION-LEDGER-3）。
 *
 * 严格落实 Rev.3 Gate 3 护栏：
 * - 所有权威切片写入（queue / inbox / records / runtime）强制经前端本体 `applyAuthoritativeDelta` 单调版本闸门与跨会话归属隔离；
 * - 所有在途意图严格遵循 7 态单调生命周期与终态不可逆（`submitOptimisticIntent`）；
 * - 所有跨切片因果核销严格经 `reconcileCausalInvariant`（含 R3-C3 `record.seq > baselineRecordMaxSeq` + FIFO 一对一核销）；
 * - 严格遵守 R3-C5：本模块及持久化模型彻底清零一切面向用户的中文/英文 UI 提示文案字符串，仅存结构化枚举与错误码。
 */

import { create } from 'zustand';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { CallbackInboxSummary, SessionDispatchesSummary } from '@/types/api';
import {
  LEDGER_MAX_SESSIONS,
  MAX_LIVE_MEMORY_RECORDS,
  STALLED_SOFT_THRESHOLD_MS,
  applyAuthoritativeDelta,
  applyReadOnlyReconcileCheckOutcome,
  classifyRetentionState,
  countInFlightDispatches,
  emptySessionDispatchesProjection,
  emptyWatermark,
  evaluateTrailingDecisionCardState,
  filterRecordsForSession,
  getIntentLifecycleState,
  isIntentActive,
  isSessionRunningProjection,
  reconcileCausalInvariant,
  resolveNextRecordWindowKind,
  shouldSkipPartialRecordOverwrite,
  submitOptimisticIntent,
  type CausalReconcileResult,
  type CacheRetentionState,
  type DispatchRunProjection,
  type IntentErrorCode,
  type IntentLifecycleState,
  type OptimisticIntent,
  type ProjectionSyncState,
  type ReadOnlyReconcileCheckResult,
  type RecordWindowKind,
  type SessionWatermark,
} from '@/ontology/runtime';

export interface LedgerQueuedItem {
  id: string;
  text: string;
  skills: string[];
  employees?: string[];
  attachments: number;
  created_at: number;
  optimistic?: boolean;
}

export interface LedgerRuntimeSlice {
  sessionId: string;
  sessionStopped?: boolean;
  stopTurnId?: string | null;
  running?: boolean;
  status?: string;
  hasRunningWorker?: boolean;
  needDecision?: boolean;
  callbackQueued?: boolean;
  queueCountHint?: number;
  queueSuspended?: boolean;
  blockReason?: string | null;
  blockedByCard?: boolean;
  effectiveBlockedByCard?: boolean;
  turnSeq?: number;
  abortEpoch?: number;
  /** 仅由实时通道（POST /reconcile、WS session_updated 或记录流核销落盘）推进的权威时间戳（ms）。 */
  realtimeUpdatedAtMs?: number;
}

export interface DecisionAnswerLandedEvent {
  sessionId: string;
  intentIds: string[];
}

const decisionAnswerLandedListeners = new Set<(event: DecisionAnswerLandedEvent) => void>();

/**
 * 订阅「记录流首次核销 decision_answer 落盘」事件（零循环依赖，供 L2 SessionSyncEngine 立即广播与对账）。
 */
export function subscribeDecisionAnswerLanded(
  listener: (event: DecisionAnswerLandedEvent) => void
): () => void {
  decisionAnswerLandedListeners.add(listener);
  return () => {
    decisionAnswerLandedListeners.delete(listener);
  };
}

function emitDecisionAnswerLanded(sessionId: string, intentIds: string[]): void {
  if (!sessionId || intentIds.length === 0 || decisionAnswerLandedListeners.size === 0) return;
  const event: DecisionAnswerLandedEvent = { sessionId, intentIds };
  for (const listener of decisionAnswerLandedListeners) {
    try {
      listener(event);
    } catch {
      /* ignore listener errors */
    }
  }
}

export interface SessionLedgerEntry {
  sessionId: string;
  dayKey: string;
  viewedDayKey: string | null;
  lastViewedAt: number;
  syncState: ProjectionSyncState;
  watermark: SessionWatermark;
  runtime: LedgerRuntimeSlice;
  records: {
    items: WorkbenchRecord[];
    hasOlder: boolean;
    loaded: boolean;
    windowKind?: RecordWindowKind | null;
  };
  queue: {
    items: LedgerQueuedItem[];
    queueSuspended: boolean;
    blockReason: string | null;
    effectiveBlockedByCard: boolean;
    headIsCardAnswer: boolean;
    hasAuthoritativeCardGate?: boolean;
    loaded: boolean;
  };
  inbox: CallbackInboxSummary & {
    inboxRev: number;
    loaded: boolean;
  };
  dispatches: SessionDispatchesSummary & {
    dispatchRev: number;
    loaded: boolean;
  };
  optimistic: OptimisticIntent[];
  lastObservedUserSeq: number;
  checkingStalled: boolean;
  hasDraft: boolean;
  pendingDraftPrefill: { text: string; seq: number; mode: 'replace' | 'if_empty' } | null;
}

export type PersistenceMode = 'indexeddb' | 'degraded_memory_only';

export function localDayKey(ts = Date.now()): string {
  const d = new Date(ts);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

/**
 * 仅在权威队列尚未加载（queue.loaded === false）时，以列表汇总的 queueCountHint 兜底，
 * 确保凭 queue_count > 0 准入的历史会话在二次保留判定中保持一致。
 */
export function getEffectiveLedgerQueueCount(entry: SessionLedgerEntry): number {
  if (entry.queue.loaded) return entry.queue.items.length;
  return Math.max(entry.queue.items.length, entry.runtime.queueCountHint ?? 0);
}

/**
 * 复用前端本体纯函数 classifyRetentionState 对内存账本条目执行统一留存分层判定。
 */
export function classifyLedgerEntryRetention(
  entry: SessionLedgerEntry,
  activeSessionId: string | null,
  todayKey: string
): CacheRetentionState {
  return classifyRetentionState(
    {
      sessionId: entry.sessionId,
      dayKey: entry.dayKey,
      viewedDayKey: entry.viewedDayKey,
      lastViewedAt: entry.lastViewedAt,
      running: Boolean(entry.runtime.running),
      hasRunningWorker: Boolean(
        entry.runtime.hasRunningWorker || countInFlightDispatches(entry.dispatches) > 0
      ),
      needDecision: Boolean(entry.runtime.needDecision),
      queueCount: getEffectiveLedgerQueueCount(entry),
      inboxCount: Math.max(
        entry.inbox.count,
        entry.dispatches.awaiting_delivery_count ?? 0,
        entry.runtime.callbackQueued ? 1 : 0
      ),
      hasDraftOrOptimistic: Boolean(entry.hasDraft || entry.optimistic.some(isIntentActive)),
      isActiveSession: entry.sessionId === activeSessionId,
      hasRecordTail: entry.records.items.length > 0,
      tailBytes: 0,
    },
    todayKey
  );
}

function pruneCallbackSignals(
  signals: Record<string, number>,
  sessionsById: Record<string, SessionLedgerEntry>,
  activeSessionId: string | null
): Record<string, number> {
  const keys = Object.keys(signals);
  if (keys.length === 0) return signals;
  let hasStale = false;
  for (const sid of keys) {
    if (sid !== activeSessionId && !sessionsById[sid]) {
      hasStale = true;
      break;
    }
  }
  if (!hasStale) return signals;
  const next: Record<string, number> = {};
  for (const sid of keys) {
    if (sid === activeSessionId || Boolean(sessionsById[sid])) {
      next[sid] = signals[sid];
    }
  }
  return next;
}

export function createEmptyLedgerEntry(
  sessionId: string,
  serverBootId: string | null,
  now = Date.now()
): SessionLedgerEntry {
  return {
    sessionId,
    dayKey: localDayKey(now),
    viewedDayKey: null,
    lastViewedAt: now,
    syncState: 'hydrated',
    watermark: {
      ...emptyWatermark(),
      serverBootId,
    },
    runtime: { sessionId },
    records: { items: [], hasOlder: false, loaded: false, windowKind: null },
    queue: {
      items: [],
      queueSuspended: false,
      blockReason: null,
      effectiveBlockedByCard: false,
      headIsCardAnswer: false,
      hasAuthoritativeCardGate: false,
      loaded: false,
    },
    inbox: {
      count: 0,
      blocked_reason: null,
      items: [],
      inboxRev: 0,
      loaded: false,
    },
    dispatches: {
      ...emptySessionDispatchesProjection(),
      dispatchRev: 0,
      loaded: false,
    },
    optimistic: [],
    lastObservedUserSeq: 0,
    checkingStalled: false,
    hasDraft: false,
    pendingDraftPrefill: null,
  };
}

const MAX_MEMORY_RECORD_SESSIONS = 20;
let draftPrefillCounter = 0;

function settleAndPruneIntents(
  intents: readonly OptimisticIntent[],
  matchedIds: readonly string[],
  supersededIds: readonly string[],
  matchedRecordByIntentId: Record<string, { id: string; seq: number; ts: number }>,
  nowMs: number
): OptimisticIntent[] {
  let next = [...intents];
  for (const id of matchedIds) {
    next = submitOptimisticIntent(next, {
      type: 'transition',
      clientIntentId: id,
      to: 'settled',
      nowMs,
      recordId: matchedRecordByIntentId[id]?.id,
    }).intents;
  }
  for (const id of supersededIds) {
    next = submitOptimisticIntent(next, {
      type: 'transition',
      clientIntentId: id,
      to: 'superseded_or_aborted',
      nowMs,
    }).intents;
  }
  if (matchedIds.length > 0 || supersededIds.length > 0) {
    next = submitOptimisticIntent(next, {
      type: 'prune_terminal',
      maxRetained: 24,
      nowMs,
    }).intents;
  }
  return next;
}

export interface SessionLedgerState {
  serverBootId: string | null;
  activeSessionId: string | null;
  sessionsById: Record<string, SessionLedgerEntry>;
  /** 仅由本页签显式 markSessionMissing 登记的删除墓碑，供 L2 跨页签安全删除。 */
  tombstonedSessionIds: Record<string, number>;
  wsConnected: boolean;
  wsReconciling: boolean;
  reconcileOffline: boolean;
  persistenceMode: PersistenceMode;
  decisionInboxVersion: number;
  callbackInboxVersion: number;
  callbackSignalBySession: Record<string, number>;
  dispatchVersion: number;
  dispatchSignalBySession: Record<string, number>;

  setActiveSession: (sessionId: string | null) => void;
  setServerBootId: (bootId: string) => boolean;
  setTransportConnectivity: (patch: {
    wsConnected?: boolean;
    wsReconciling?: boolean;
    reconcileOffline?: boolean;
  }) => void;
  setPersistenceMode: (mode: PersistenceMode) => void;
  bumpDecisionInboxVersion: () => void;
  bumpSessionCallbackSignal: (sessionId: string) => void;
  bumpSessionDispatchSignal: (sessionId: string) => void;
  markSessionSyncState: (sessionId: string, syncState: ProjectionSyncState) => void;
  markSessionMissing: (sessionId: string) => void;
  ackSessionTombstones: (sessionIds: readonly string[]) => void;

  applyQueueSnapshot: (
    sessionId: string,
    payload: {
      items: LedgerQueuedItem[];
      queueRev?: number;
      abortEpoch?: number;
      queueSuspended?: boolean;
      blockReason?: string | null;
      effectiveBlockedByCard?: boolean;
      headIsCardAnswer?: boolean;
      serverBootId?: string | null;
      allowUnversioned?: boolean;
    }
  ) => { accepted: boolean; bootReset: boolean };

  applyInboxSnapshot: (
    sessionId: string,
    payload: CallbackInboxSummary & {
      inboxRev?: number;
      serverBootId?: string | null;
      allowUnversioned?: boolean;
    }
  ) => { accepted: boolean; bootReset: boolean };

  applyDispatchesSnapshot: (
    sessionId: string,
    payload: {
      dispatch_rev?: number;
      dispatchRev?: number;
      active_count?: number;
      awaiting_decision_count?: number;
      stalled_count?: number;
      awaiting_delivery_count?: number;
      items: ReadonlyArray<Record<string, unknown> | DispatchRunProjection>;
      serverBootId?: string | null;
      allowUnversioned?: boolean;
    }
  ) => { accepted: boolean; bootReset: boolean };

  applyRecordsSnapshot: (
    sessionId: string,
    records: WorkbenchRecord[],
    options?: {
      reset?: boolean;
      hasOlder?: boolean;
      serverBootId?: string | null;
      windowKind?: RecordWindowKind;
    }
  ) => { accepted: boolean; needsQueueReconcile: boolean; settledDecisionIntentIds: string[] };

  appendPushedRecords: (
    sessionId: string,
    records: WorkbenchRecord[],
    serverBootId?: string | null
  ) => {
    accepted: boolean;
    needsQueueReconcile: boolean;
    rejectedForeignCount: number;
    settledDecisionIntentIds: string[];
  };

  prependOlderRecords: (
    sessionId: string,
    olderRecords: WorkbenchRecord[],
    hasOlder: boolean
  ) => { accepted: boolean };

  applyRuntimeSnapshot: (
    sessionId: string,
    runtime: Partial<LedgerRuntimeSlice>,
    options?: { turnSeq?: number; abortEpoch?: number; serverBootId?: string | null }
  ) => void;

  addOptimisticIntent: (intent: OptimisticIntent) => void;
  transitionOptimisticIntent: (
    sessionId: string,
    clientIntentId: string,
    to: IntentLifecycleState,
    options?: {
      acceptedQueueItemId?: string;
      errorCode?: IntentErrorCode | null;
      recordId?: string;
      nowMs?: number;
    }
  ) => { accepted: boolean };
  ackOptimisticIntent: (sessionId: string, clientIntentId: string) => void;
  ackOptimisticByTarget: (
    sessionId: string,
    kind: OptimisticIntent['kind'],
    targetItemId: string
  ) => void;
  dismissFailedIntent: (sessionId: string, clientIntentId?: string) => void;
  sweepStalledIntents: (
    aliveIntentIds: ReadonlySet<string> | readonly string[],
    nowMs?: number,
    stallThresholdMs?: number
  ) => { stalled: OptimisticIntent[]; orphaned: OptimisticIntent[] };
  applyReconcileCheckResult: (
    sessionId: string,
    clientIntentIds: readonly string[],
    result: ReadOnlyReconcileCheckResult,
    nowMs?: number
  ) => void;
  supersedeDecisionAnswers: (
    sessionId: string,
    excludeClientIntentId?: string,
    nowMs?: number
  ) => void;
  setCheckingStalled: (sessionId: string, checking: boolean) => void;
  setSessionHasDraft: (sessionId: string, hasDraft: boolean) => void;
  queueDraftPrefill: (sessionId: string, text: string, mode?: 'replace' | 'if_empty') => void;
  consumeDraftPrefill: (
    sessionId: string
  ) => { text: string; mode: 'replace' | 'if_empty' } | null;
  evictRecordsWindow: (sessionId: string) => void;
  hydrateFromPersistence: (
    entries: readonly SessionLedgerEntry[],
    serverBootId?: string | null
  ) => void;
  applySessionListSummaries: (
    sessions: ReadonlyArray<{
      session_id: string;
      running?: boolean | null;
      status?: string;
      lifecycle_state?: string | null;
      tool_aborted?: boolean | null;
      alive?: boolean;
      need_decision?: boolean;
      has_running_worker?: boolean;
      running_worker_count?: number;
      running_collab_count?: number;
      running_dispatch_count?: number;
      dispatch_rev?: number;
      queue_count?: number;
      callback_queued?: boolean;
      callback_inbox?: CallbackInboxSummary | null;
      created_at?: number;
      last_active_at?: number;
      last_reply_at?: number | null;
      updated_at?: number;
    }>
  ) => void;
  reset: () => void;
}

function trimMemoryRecordWindows(
  sessionsById: Record<string, SessionLedgerEntry>,
  activeSessionId: string | null
): Record<string, SessionLedgerEntry> {
  const withRecords = Object.values(sessionsById).filter((e) => e.records.items.length > 0);
  if (withRecords.length <= MAX_MEMORY_RECORD_SESSIONS) return sessionsById;
  const victims = withRecords
    .filter(
      (e) =>
        e.sessionId !== activeSessionId &&
        !e.runtime.running &&
        !e.runtime.needDecision &&
        e.queue.items.length === 0 &&
        !e.optimistic.some(isIntentActive)
    )
    .sort((a, b) => a.lastViewedAt - b.lastViewedAt);
  let excess = withRecords.length - MAX_MEMORY_RECORD_SESSIONS;
  if (excess <= 0 || victims.length === 0) return sessionsById;
  const next = { ...sessionsById };
  for (const v of victims) {
    if (excess <= 0) break;
    next[v.sessionId] = {
      ...v,
      records: { items: [], hasOlder: false, loaded: false, windowKind: null },
    };
    excess -= 1;
  }
  return next;
}

export const useSessionLedgerStore = create<SessionLedgerState>((set, get) => ({
  serverBootId: null,
  activeSessionId: null,
  sessionsById: {},
  tombstonedSessionIds: {},
  wsConnected: true,
  wsReconciling: false,
  reconcileOffline: false,
  persistenceMode: 'indexeddb',
  decisionInboxVersion: 0,
  callbackInboxVersion: 0,
  callbackSignalBySession: {},
  dispatchVersion: 0,
  dispatchSignalBySession: {},

  setActiveSession: (sessionId) => {
    const now = Date.now();
    const today = localDayKey(now);
    set((state) => {
      if (!sessionId) {
        const nextSignals = pruneCallbackSignals(
          state.callbackSignalBySession,
          state.sessionsById,
          null
        );
        const nextDispatchSignals = pruneCallbackSignals(
          state.dispatchSignalBySession,
          state.sessionsById,
          null
        );
        return {
          activeSessionId: null,
          ...(nextSignals !== state.callbackSignalBySession
            ? { callbackSignalBySession: nextSignals }
            : {}),
          ...(nextDispatchSignals !== state.dispatchSignalBySession
            ? { dispatchSignalBySession: nextDispatchSignals }
            : {}),
        };
      }
      const existing =
        state.sessionsById[sessionId] ?? createEmptyLedgerEntry(sessionId, state.serverBootId, now);
      const updated: SessionLedgerEntry = {
        ...existing,
        viewedDayKey: today,
        lastViewedAt: now,
      };
      const nextMap = trimMemoryRecordWindows(
        { ...state.sessionsById, [sessionId]: updated },
        sessionId
      );
      const nextSignals = pruneCallbackSignals(state.callbackSignalBySession, nextMap, sessionId);
      const nextDispatchSignals = pruneCallbackSignals(
        state.dispatchSignalBySession,
        nextMap,
        sessionId
      );
      return {
        activeSessionId: sessionId,
        sessionsById: nextMap,
        ...(nextSignals !== state.callbackSignalBySession
          ? { callbackSignalBySession: nextSignals }
          : {}),
        ...(nextDispatchSignals !== state.dispatchSignalBySession
          ? { dispatchSignalBySession: nextDispatchSignals }
          : {}),
      };
    });
  },

  setServerBootId: (bootId) => {
    const clean = bootId.trim();
    if (!clean) return false;
    const prev = get().serverBootId;
    const changed = Boolean(prev && prev !== clean);
    const today = localDayKey(Date.now());
    set((state) => {
      if (!changed) {
        return prev === clean ? state : { serverBootId: clean };
      }
      const nextMap: Record<string, SessionLedgerEntry> = {};
      for (const [sid, entry] of Object.entries(state.sessionsById)) {
        // 服务端重启时直接裁剪滞留的 evictable 冷条目，仅将热集条目标记为 stale
        if (classifyLedgerEntryRetention(entry, state.activeSessionId, today) === 'evictable') {
          continue;
        }
        nextMap[sid] = {
          ...entry,
          syncState: 'stale',
        };
      }
      const nextSignals = pruneCallbackSignals(
        state.callbackSignalBySession,
        nextMap,
        state.activeSessionId
      );
      const nextDispatchSignals = pruneCallbackSignals(
        state.dispatchSignalBySession,
        nextMap,
        state.activeSessionId
      );
      return {
        serverBootId: clean,
        sessionsById: nextMap,
        callbackSignalBySession: nextSignals,
        dispatchSignalBySession: nextDispatchSignals,
      };
    });
    return changed;
  },

  setTransportConnectivity: (patch) => {
    set((state) => {
      const nextConnected = patch.wsConnected ?? state.wsConnected;
      const nextReconciling = patch.wsReconciling ?? state.wsReconciling;
      const nextOffline = patch.reconcileOffline ?? state.reconcileOffline;
      if (
        nextConnected === state.wsConnected &&
        nextReconciling === state.wsReconciling &&
        nextOffline === state.reconcileOffline
      ) {
        return state;
      }
      return {
        wsConnected: nextConnected,
        wsReconciling: nextReconciling,
        reconcileOffline: nextOffline,
      };
    });
  },

  setPersistenceMode: (mode) => {
    set((state) => (state.persistenceMode === mode ? state : { persistenceMode: mode }));
  },

  bumpDecisionInboxVersion: () => {
    set((state) => ({ decisionInboxVersion: state.decisionInboxVersion + 1 }));
  },

  bumpSessionCallbackSignal: (sessionId) => {
    const sid = sessionId.trim();
    if (!sid) return;
    set((state) => {
      const pruned = pruneCallbackSignals(
        state.callbackSignalBySession,
        state.sessionsById,
        state.activeSessionId
      );
      if (state.activeSessionId !== sid && !state.sessionsById[sid]) {
        return pruned === state.callbackSignalBySession
          ? state
          : { callbackSignalBySession: pruned };
      }
      return {
        callbackSignalBySession: {
          ...pruned,
          [sid]: (pruned[sid] ?? 0) + 1,
        },
      };
    });
  },

  bumpSessionDispatchSignal: (sessionId) => {
    const sid = sessionId.trim();
    if (!sid) return;
    set((state) => {
      const pruned = pruneCallbackSignals(
        state.dispatchSignalBySession,
        state.sessionsById,
        state.activeSessionId
      );
      if (state.activeSessionId !== sid && !state.sessionsById[sid]) {
        return pruned === state.dispatchSignalBySession
          ? state
          : { dispatchSignalBySession: pruned };
      }
      return {
        dispatchSignalBySession: {
          ...pruned,
          [sid]: (pruned[sid] ?? 0) + 1,
        },
      };
    });
  },

  markSessionSyncState: (sessionId, syncState) => {
    if (!sessionId) return;
    set((state) => {
      const existing = state.sessionsById[sessionId];
      if (!existing || existing.syncState === syncState) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...existing, syncState },
        },
      };
    });
  },

  markSessionMissing: (sessionId) => {
    if (!sessionId) return;
    const now = Date.now();
    set((state) => {
      const hasSession = Boolean(state.sessionsById[sessionId]);
      const hasSignal = sessionId in state.callbackSignalBySession;
      const hasDispatchSignal = sessionId in state.dispatchSignalBySession;
      const alreadyTombstoned = sessionId in state.tombstonedSessionIds;
      if (!hasSession && !hasSignal && !hasDispatchSignal && alreadyTombstoned) return state;
      const next = hasSession ? { ...state.sessionsById } : state.sessionsById;
      if (hasSession) delete next[sessionId];
      const nextSignals = hasSignal
        ? { ...state.callbackSignalBySession }
        : state.callbackSignalBySession;
      if (hasSignal) delete nextSignals[sessionId];
      const nextDispatchSignals = hasDispatchSignal
        ? { ...state.dispatchSignalBySession }
        : state.dispatchSignalBySession;
      if (hasDispatchSignal) delete nextDispatchSignals[sessionId];
      return {
        sessionsById: next,
        tombstonedSessionIds: {
          ...state.tombstonedSessionIds,
          [sessionId]: now,
        },
        callbackSignalBySession: nextSignals,
        dispatchSignalBySession: nextDispatchSignals,
      };
    });
  },

  ackSessionTombstones: (sessionIds) => {
    if (!sessionIds.length) return;
    set((state) => {
      let changed = false;
      const next = { ...state.tombstonedSessionIds };
      for (const sid of sessionIds) {
        if (sid in next) {
          delete next[sid];
          changed = true;
        }
      }
      return changed ? { tombstonedSessionIds: next } : state;
    });
  },

  applyQueueSnapshot: (sessionId, payload) => {
    if (!sessionId) return { accepted: false, bootReset: false };
    const now = Date.now();
    let accepted = false;
    let bootReset = false;

    set((state) => {
      const entry =
        state.sessionsById[sessionId] ?? createEmptyLedgerEntry(sessionId, state.serverBootId, now);
      const effectiveBootId = payload.serverBootId ?? state.serverBootId;
      const incomingQueueRev =
        typeof payload.queueRev === 'number'
          ? payload.queueRev
          : payload.allowUnversioned
            ? entry.watermark.queueRev
            : -1;

      const outcome = applyAuthoritativeDelta(
        entry.watermark,
        entry.records.items,
        {
          targetSessionId: sessionId,
          serverBootId: effectiveBootId,
          nowMs: now,
          queue: {
            queueRev: incomingQueueRev,
            abortEpoch: payload.abortEpoch,
            items: payload.items,
            queueSuspended: payload.queueSuspended,
            blockReason: payload.blockReason,
            effectiveBlockedByCard: payload.effectiveBlockedByCard,
            headIsCardAnswer: payload.headIsCardAnswer,
          },
        },
        MAX_LIVE_MEMORY_RECORDS
      );

      bootReset = outcome.bootReset;
      if (!outcome.queue) {
        accepted = false;
        return state;
      }
      accepted = true;

      const causal = reconcileCausalInvariant({
        records: entry.records.items,
        queueItems: outcome.queue.items,
        optimisticIntents: entry.optimistic,
        hasPendingCard: entry.runtime.blockedByCard ?? false,
        lastObservedUserSeq: entry.lastObservedUserSeq,
        serverBootId: outcome.watermark.serverBootId,
        abortEpoch: outcome.watermark.abortEpoch,
        queueLoaded: true,
      });

      const nextOptimistic = settleAndPruneIntents(
        entry.optimistic,
        causal.matchedIntentIds,
        causal.supersededIntentIds,
        causal.matchedRecordByIntentId,
        now
      );

      const nextRuntime =
        entry.runtime.queueCountHint !== undefined
          ? { ...entry.runtime, queueCountHint: undefined }
          : entry.runtime;

      const nextEntry: SessionLedgerEntry = {
        ...entry,
        dayKey: localDayKey(now),
        syncState: 'synced',
        watermark: outcome.watermark,
        runtime: nextRuntime,
        queue: {
          items: outcome.queue.items,
          queueSuspended:
            typeof outcome.queue.queueSuspended === 'boolean'
              ? outcome.queue.queueSuspended
              : entry.queue.queueSuspended,
          blockReason:
            outcome.queue.blockReason !== undefined
              ? outcome.queue.blockReason
              : entry.queue.blockReason,
          effectiveBlockedByCard:
            typeof outcome.queue.effectiveBlockedByCard === 'boolean'
              ? outcome.queue.effectiveBlockedByCard
              : entry.queue.effectiveBlockedByCard,
          headIsCardAnswer:
            typeof outcome.queue.headIsCardAnswer === 'boolean'
              ? outcome.queue.headIsCardAnswer
              : entry.queue.headIsCardAnswer,
          hasAuthoritativeCardGate:
            typeof outcome.queue.effectiveBlockedByCard === 'boolean'
              ? true
              : Boolean(entry.queue.hasAuthoritativeCardGate),
          loaded: true,
        },
        optimistic: nextOptimistic,
      };

      return {
        serverBootId: outcome.watermark.serverBootId ?? state.serverBootId,
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: nextEntry,
        },
      };
    });

    return { accepted, bootReset };
  },

  applyInboxSnapshot: (sessionId, payload) => {
    if (!sessionId) return { accepted: false, bootReset: false };
    const now = Date.now();
    let accepted = false;
    let bootReset = false;

    set((state) => {
      const entry =
        state.sessionsById[sessionId] ?? createEmptyLedgerEntry(sessionId, state.serverBootId, now);
      const incomingRev =
        typeof payload.inboxRev === 'number'
          ? payload.inboxRev
          : payload.allowUnversioned
            ? entry.watermark.inboxRev
            : -1;

      const outcome = applyAuthoritativeDelta(
        entry.watermark,
        entry.records.items,
        {
          targetSessionId: sessionId,
          serverBootId: payload.serverBootId ?? state.serverBootId,
          nowMs: now,
          inbox: {
            count: payload.count,
            blocked_reason: payload.blocked_reason,
            items: payload.items,
            inboxRev: incomingRev,
          },
        },
        MAX_LIVE_MEMORY_RECORDS
      );

      bootReset = outcome.bootReset;
      if (!outcome.inbox) {
        accepted = false;
        return state;
      }
      accepted = true;

      return {
        serverBootId: outcome.watermark.serverBootId ?? state.serverBootId,
        callbackInboxVersion: state.callbackInboxVersion + 1,
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            watermark: outcome.watermark,
            inbox: {
              count: outcome.inbox.count,
              blocked_reason: outcome.inbox.blocked_reason,
              items: outcome.inbox.items,
              inboxRev: outcome.watermark.inboxRev,
              loaded: true,
            },
          },
        },
      };
    });

    return { accepted, bootReset };
  },

  applyDispatchesSnapshot: (sessionId, payload) => {
    if (!sessionId) return { accepted: false, bootReset: false };
    const now = Date.now();
    let accepted = false;
    let bootReset = false;

    set((state) => {
      const entry =
        state.sessionsById[sessionId] ?? createEmptyLedgerEntry(sessionId, state.serverBootId, now);
      const rawRev =
        typeof payload.dispatchRev === 'number'
          ? payload.dispatchRev
          : typeof payload.dispatch_rev === 'number'
            ? payload.dispatch_rev
            : undefined;
      const incomingRev =
        typeof rawRev === 'number'
          ? rawRev
          : payload.allowUnversioned
            ? entry.watermark.dispatchRev
            : -1;

      const outcome = applyAuthoritativeDelta(
        entry.watermark,
        entry.records.items,
        {
          targetSessionId: sessionId,
          serverBootId: payload.serverBootId ?? state.serverBootId,
          nowMs: now,
          dispatches: {
            dispatchRev: incomingRev,
            active_count: payload.active_count,
            awaiting_decision_count: payload.awaiting_decision_count,
            stalled_count: payload.stalled_count,
            awaiting_delivery_count: payload.awaiting_delivery_count,
            items: Array.isArray(payload.items) ? payload.items : [],
          },
        },
        MAX_LIVE_MEMORY_RECORDS
      );

      bootReset = outcome.bootReset;
      if (!outcome.dispatches) {
        accepted = false;
        return state;
      }
      accepted = true;

      return {
        serverBootId: outcome.watermark.serverBootId ?? state.serverBootId,
        dispatchVersion: state.dispatchVersion + 1,
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            watermark: outcome.watermark,
            dispatches: {
              ...outcome.dispatches,
              dispatchRev: outcome.watermark.dispatchRev,
              loaded: true,
            },
          },
        },
      };
    });

    return { accepted, bootReset };
  },

  applyRecordsSnapshot: (sessionId, records, options) => {
    if (!sessionId) {
      return { accepted: false, needsQueueReconcile: false, settledDecisionIntentIds: [] };
    }
    const scopedIncoming = filterRecordsForSession(records, sessionId);
    if (records.length > 0 && scopedIncoming.length === 0 && !options?.reset) {
      return { accepted: false, needsQueueReconcile: false, settledDecisionIntentIds: [] };
    }
    const now = Date.now();
    let accepted = false;
    let needsQueueReconcile = false;
    let settledDecisionIntentIds: string[] = [];

    set((state) => {
      const entry =
        state.sessionsById[sessionId] ?? createEmptyLedgerEntry(sessionId, state.serverBootId, now);
      const isReset = Boolean(options?.reset);
      // 浮窗 40 条 partial_probe 绝不覆写或降级已加载的 full_tail 完整尾页窗口
      if (
        shouldSkipPartialRecordOverwrite(
          entry.records.windowKind ?? undefined,
          entry.records.loaded,
          options?.windowKind,
          isReset
        )
      ) {
        accepted = false;
        return state;
      }
      const nextWindowKind = resolveNextRecordWindowKind(
        entry.records.windowKind ?? undefined,
        options?.windowKind,
        { reset: isReset, currentLoaded: entry.records.loaded }
      );
      const prevItems = filterRecordsForSession(entry.records.items, sessionId);
      const incomingTail = scopedIncoming[scopedIncoming.length - 1];
      const prevTail = prevItems[prevItems.length - 1];
      const nextHasOlder =
        options?.hasOlder !== undefined ? options.hasOlder : entry.records.hasOlder;
      const prevHasTruncated = prevItems.some((r) => Boolean(r.payload?._cache_truncated));
      const sameWindow =
        !isReset &&
        !prevHasTruncated &&
        entry.records.loaded &&
        entry.records.windowKind === nextWindowKind &&
        nextHasOlder === entry.records.hasOlder &&
        prevItems.length === entry.records.items.length &&
        scopedIncoming.length === prevItems.length &&
        (scopedIncoming.length === 0 ||
          (scopedIncoming[0]?.id === prevItems[0]?.id &&
            incomingTail?.id === prevTail?.id &&
            incomingTail?.seq === prevTail?.seq));
      if (sameWindow) {
        const causalCheck = reconcileCausalInvariant({
          records: prevItems,
          queueItems: entry.queue.items,
          optimisticIntents: entry.optimistic,
          hasPendingCard: entry.runtime.blockedByCard ?? false,
          lastObservedUserSeq: entry.lastObservedUserSeq,
          serverBootId: entry.watermark.serverBootId,
          abortEpoch: entry.watermark.abortEpoch,
          queueLoaded: entry.queue.loaded,
        });
        needsQueueReconcile = causalCheck.needsQueueReconcile;
        accepted = true;
        if (
          causalCheck.matchedIntentIds.length === 0 &&
          causalCheck.supersededIntentIds.length === 0
        ) {
          return state;
        }
        const matchedDecisionIds = causalCheck.matchedIntentIds.filter((id) => {
          const matchedIntent = entry.optimistic.find((it) => it.clientIntentId === id);
          return matchedIntent?.kind === 'decision_answer';
        });
        if (matchedDecisionIds.length > 0) {
          settledDecisionIntentIds = matchedDecisionIds;
        }
        const nextOptimistic = settleAndPruneIntents(
          entry.optimistic,
          causalCheck.matchedIntentIds,
          causalCheck.supersededIntentIds,
          causalCheck.matchedRecordByIntentId,
          now
        );
        const cardEval =
          matchedDecisionIds.length > 0
            ? evaluateTrailingDecisionCardState(prevItems, nextWindowKind)
            : null;
        const nextRuntime =
          matchedDecisionIds.length > 0 && (!cardEval?.trustworthy || !cardEval.hasTrailingUnansweredCard)
            ? {
                ...entry.runtime,
                needDecision: false,
                blockedByCard: false,
                realtimeUpdatedAtMs: Math.max(entry.runtime.realtimeUpdatedAtMs ?? 0, now),
              }
            : entry.runtime;
        return {
          ...(matchedDecisionIds.length > 0
            ? { decisionInboxVersion: state.decisionInboxVersion + 1 }
            : {}),
          sessionsById: {
            ...state.sessionsById,
            [sessionId]: { ...entry, runtime: nextRuntime, optimistic: nextOptimistic },
          },
        };
      }

      const outcome = applyAuthoritativeDelta(
        entry.watermark,
        prevItems,
        {
          targetSessionId: sessionId,
          serverBootId: options?.serverBootId ?? state.serverBootId,
          nowMs: now,
          records: {
            items: scopedIncoming,
            reset: isReset,
          },
        },
        MAX_LIVE_MEMORY_RECORDS
      );

      if (!outcome.records) {
        accepted = false;
        return state;
      }
      accepted = true;

      const causal = reconcileCausalInvariant({
        records: outcome.records,
        queueItems: entry.queue.items,
        optimisticIntents: entry.optimistic,
        hasPendingCard: entry.runtime.blockedByCard ?? false,
        lastObservedUserSeq: entry.lastObservedUserSeq,
        serverBootId: outcome.watermark.serverBootId,
        abortEpoch: outcome.watermark.abortEpoch,
        queueLoaded: entry.queue.loaded,
      });
      needsQueueReconcile = causal.needsQueueReconcile;

      const matchedDecisionIds = causal.matchedIntentIds.filter((id) => {
        const matchedIntent = entry.optimistic.find((it) => it.clientIntentId === id);
        return matchedIntent?.kind === 'decision_answer';
      });
      if (matchedDecisionIds.length > 0) {
        settledDecisionIntentIds = matchedDecisionIds;
      }

      const nextOptimistic = settleAndPruneIntents(
        entry.optimistic,
        causal.matchedIntentIds,
        causal.supersededIntentIds,
        causal.matchedRecordByIntentId,
        now
      );

      const cardEval =
        matchedDecisionIds.length > 0
          ? evaluateTrailingDecisionCardState(outcome.records, nextWindowKind)
          : null;
      const nextRuntime =
        matchedDecisionIds.length > 0 && (!cardEval?.trustworthy || !cardEval.hasTrailingUnansweredCard)
          ? {
              ...entry.runtime,
              needDecision: false,
              blockedByCard: false,
              realtimeUpdatedAtMs: Math.max(entry.runtime.realtimeUpdatedAtMs ?? 0, now),
            }
          : entry.runtime;

      const nextEntry: SessionLedgerEntry = {
        ...entry,
        dayKey: localDayKey(now),
        syncState: causal.needsQueueReconcile ? 'stale' : entry.syncState,
        watermark: outcome.watermark,
        runtime: nextRuntime,
        records: {
          items: outcome.records as WorkbenchRecord[],
          hasOlder: nextHasOlder,
          loaded: true,
          windowKind: nextWindowKind,
        },
        optimistic: nextOptimistic,
        lastObservedUserSeq: Math.max(entry.lastObservedUserSeq, causal.latestUserSeq),
      };

      const nextMap = trimMemoryRecordWindows(
        { ...state.sessionsById, [sessionId]: nextEntry },
        state.activeSessionId
      );

      return {
        serverBootId: outcome.watermark.serverBootId ?? state.serverBootId,
        ...(matchedDecisionIds.length > 0
          ? { decisionInboxVersion: state.decisionInboxVersion + 1 }
          : {}),
        sessionsById: nextMap,
      };
    });

    if (settledDecisionIntentIds.length > 0) {
      emitDecisionAnswerLanded(sessionId, settledDecisionIntentIds);
    }

    return { accepted, needsQueueReconcile, settledDecisionIntentIds };
  },

  appendPushedRecords: (sessionId, records, serverBootId) => {
    if (!sessionId || records.length === 0) {
      return {
        accepted: false,
        needsQueueReconcile: false,
        rejectedForeignCount: 0,
        settledDecisionIntentIds: [],
      };
    }
    const scoped = filterRecordsForSession(records, sessionId);
    const rejectedForeignCount = records.length - scoped.length;
    if (scoped.length === 0) {
      return {
        accepted: false,
        needsQueueReconcile: false,
        rejectedForeignCount,
        settledDecisionIntentIds: [],
      };
    }
    const existing = get().sessionsById[sessionId];
    // 未加载过首屏窗口的会话不直接把零散 WS 碎片当作完整窗口，交由下次切换首拉或对账补齐，
    // 但仍允许已加载窗口或活跃会话即时合并实时推送。
    if (!existing?.records.loaded && get().activeSessionId !== sessionId) {
      return {
        accepted: false,
        needsQueueReconcile: false,
        rejectedForeignCount,
        settledDecisionIntentIds: [],
      };
    }
    // 窗口下界护栏：当当前会话已有尾部窗口时，丢弃比窗口首条 seq 更早的整场历史重推帧，严禁旧历史倒灌窗尾
    const prevItems = existing ? filterRecordsForSession(existing.records.items, sessionId) : [];
    const windowStart = prevItems.length > 0 ? prevItems[0].seq : Number.NEGATIVE_INFINITY;
    const held = new Set(prevItems.map((r) => r.id));
    const inWindow = scoped.filter((r) => !held.has(r.id) && r.seq >= windowStart);
    if (inWindow.length === 0) {
      return {
        accepted: false,
        needsQueueReconcile: false,
        rejectedForeignCount,
        settledDecisionIntentIds: [],
      };
    }
    const res = get().applyRecordsSnapshot(sessionId, inWindow, {
      reset: false,
      serverBootId: serverBootId ?? null,
    });
    return { ...res, rejectedForeignCount };
  },

  prependOlderRecords: (sessionId, olderRecords, hasOlder) => {
    if (!sessionId) return { accepted: false };
    const scoped = filterRecordsForSession(olderRecords, sessionId);
    let accepted = false;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const byId = new Map<string, WorkbenchRecord>();
      for (const r of scoped) byId.set(r.id, r);
      for (const r of filterRecordsForSession(entry.records.items, sessionId)) {
        byId.set(r.id, r);
      }
      const merged = [...byId.values()].sort((a, b) => a.seq - b.seq);
      const trimmed =
        merged.length > MAX_LIVE_MEMORY_RECORDS
          ? merged.slice(-MAX_LIVE_MEMORY_RECORDS)
          : merged;
      accepted = true;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            records: {
              items: trimmed,
              hasOlder,
              loaded: true,
              windowKind: entry.records.windowKind ?? 'full_tail',
            },
          },
        },
      };
    });
    return { accepted };
  },

  applyRuntimeSnapshot: (sessionId, runtime, options) => {
    if (!sessionId) return;
    const now = Date.now();
    set((state) => {
      const entry =
        state.sessionsById[sessionId] ?? createEmptyLedgerEntry(sessionId, state.serverBootId, now);
      const existingRuntime = entry.runtime;
      const incomingRealtimeTs =
        typeof runtime.realtimeUpdatedAtMs === 'number' && runtime.realtimeUpdatedAtMs > 0
          ? runtime.realtimeUpdatedAtMs
          : undefined;
      const prevRealtimeTs = existingRuntime.realtimeUpdatedAtMs ?? 0;
      const bootChanged = Boolean(
        options?.serverBootId &&
          entry.watermark.serverBootId &&
          options.serverBootId !== entry.watermark.serverBootId
      );
      // 同一 bootId 下忽略时间戳严格更旧的乱序实时切片
      if (!bootChanged && incomingRealtimeTs !== undefined && prevRealtimeTs > 0 && incomingRealtimeTs < prevRealtimeTs) {
        return state;
      }
      const nextRuntimePatch: Partial<LedgerRuntimeSlice> = {
        ...runtime,
        ...(incomingRealtimeTs !== undefined
          ? { realtimeUpdatedAtMs: Math.max(bootChanged ? 0 : prevRealtimeTs, incomingRealtimeTs) }
          : {}),
      };
      const hasRuntimeChange = Object.entries(nextRuntimePatch).some(
        ([k, v]) => existingRuntime[k as keyof LedgerRuntimeSlice] !== v
      );
      if (
        !hasRuntimeChange &&
        options?.turnSeq === undefined &&
        options?.abortEpoch === undefined &&
        (options?.serverBootId === undefined || options.serverBootId === entry.watermark.serverBootId)
      ) {
        return state;
      }
      const prevAbortEpoch = entry.watermark.abortEpoch;
      const outcome = applyAuthoritativeDelta(
        entry.watermark,
        entry.records.items,
        {
          targetSessionId: sessionId,
          serverBootId: options?.serverBootId ?? state.serverBootId,
          nowMs: now,
          turnSeq: options?.turnSeq,
          abortEpoch: options?.abortEpoch,
          runtime: { ...entry.runtime, ...nextRuntimePatch, sessionId },
        },
        MAX_LIVE_MEMORY_RECORDS
      );
      if (!outcome.runtime) return state;

      let nextOptimistic = entry.optimistic;
      if (outcome.watermark.abortEpoch > prevAbortEpoch && entry.optimistic.length > 0) {
        nextOptimistic = submitOptimisticIntent(entry.optimistic, {
          type: 'abort_epoch_advanced',
          sessionId,
          abortEpoch: outcome.watermark.abortEpoch,
          nowMs: now,
        }).intents;
      }

      return {
        serverBootId: outcome.watermark.serverBootId ?? state.serverBootId,
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            watermark: outcome.watermark,
            runtime: outcome.runtime,
            optimistic: nextOptimistic,
          },
        },
      };
    });
  },

  addOptimisticIntent: (intent) => {
    const now = Date.now();
    set((state) => {
      const entry =
        state.sessionsById[intent.sessionId] ??
        createEmptyLedgerEntry(intent.sessionId, state.serverBootId, now);
      // 发起新提交时清理同会话已读失败旧意图，避免 P1 失败态与新发送叠撞
      const cleaned = submitOptimisticIntent(entry.optimistic, {
        type: 'dismiss_failed',
        sessionId: intent.sessionId,
      }).intents;
      const { intents } = submitOptimisticIntent(cleaned, { type: 'add', intent });
      return {
        sessionsById: {
          ...state.sessionsById,
          [intent.sessionId]: {
            ...entry,
            optimistic: intents,
          },
        },
      };
    });
  },

  transitionOptimisticIntent: (sessionId, clientIntentId, to, options) => {
    let accepted = false;
    const nowMs = options?.nowMs ?? Date.now();
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const res = submitOptimisticIntent(entry.optimistic, {
        type: 'transition',
        clientIntentId,
        to,
        nowMs,
        acceptedQueueItemId: options?.acceptedQueueItemId,
        errorCode: options?.errorCode,
        recordId: options?.recordId,
      });
      if (res.rejectedClientIntentIds.includes(clientIntentId)) {
        accepted = false;
        return state;
      }
      accepted = true;
      const pruned =
        to === 'settled' || to === 'superseded_or_aborted'
          ? submitOptimisticIntent(res.intents, {
              type: 'prune_terminal',
              maxRetained: 24,
              nowMs,
            }).intents
          : res.intents;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, optimistic: pruned },
        },
      };
    });
    return { accepted };
  },

  ackOptimisticIntent: (sessionId, clientIntentId) => {
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const nowMs = Date.now();
      const res = submitOptimisticIntent(entry.optimistic, {
        type: 'transition',
        clientIntentId,
        to: 'settled',
        nowMs,
      });
      const intents = submitOptimisticIntent(res.intents, {
        type: 'prune_terminal',
        maxRetained: 24,
        nowMs,
      }).intents;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, optimistic: intents },
        },
      };
    });
  },

  ackOptimisticByTarget: (sessionId, kind, targetItemId) => {
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const { intents } = submitOptimisticIntent(entry.optimistic, {
        type: 'ack_by_target',
        kind,
        targetItemId,
      });
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, optimistic: intents },
        },
      };
    });
  },

  dismissFailedIntent: (sessionId, clientIntentId) => {
    if (!sessionId) return;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const { intents } = submitOptimisticIntent(entry.optimistic, {
        type: 'dismiss_failed',
        sessionId,
        clientIntentId,
      });
      if (intents.length === entry.optimistic.length) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, optimistic: intents },
        },
      };
    });
  },

  sweepStalledIntents: (
    aliveIntentIds,
    nowMs = Date.now(),
    stallThresholdMs = STALLED_SOFT_THRESHOLD_MS
  ) => {
    const allStalled: OptimisticIntent[] = [];
    const allOrphaned: OptimisticIntent[] = [];
    set((state) => {
      let changed = false;
      const nextMap = { ...state.sessionsById };
      for (const [sid, entry] of Object.entries(state.sessionsById)) {
        if (!entry.optimistic.some(isIntentActive)) continue;
        const res = submitOptimisticIntent(entry.optimistic, {
          type: 'sweep_stalled',
          nowMs,
          aliveIntentIds,
          stallThresholdMs,
        });
        if (res.stalled.length > 0) {
          changed = true;
          allStalled.push(...res.stalled);
          nextMap[sid] = {
            ...entry,
            optimistic: res.intents,
          };
        }
        if (res.orphaned.length > 0) {
          allOrphaned.push(...res.orphaned);
        }
      }
      return changed ? { sessionsById: nextMap } : state;
    });
    return { stalled: allStalled, orphaned: allOrphaned };
  },

  applyReconcileCheckResult: (sessionId, clientIntentIds, result, nowMs = Date.now()) => {
    if (!sessionId || clientIntentIds.length === 0) return;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const outcome = applyReadOnlyReconcileCheckOutcome(
        entry.optimistic,
        clientIntentIds,
        result,
        nowMs
      );
      return {
        reconcileOffline: outcome.escalateOfflineReconciling ? true : state.reconcileOffline,
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            optimistic: outcome.intents,
            checkingStalled: false,
          },
        },
      };
    });
  },

  supersedeDecisionAnswers: (sessionId, excludeClientIntentId, nowMs = Date.now()) => {
    if (!sessionId) return;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const res = submitOptimisticIntent(entry.optimistic, {
        type: 'supersede_decision_answers',
        sessionId,
        nowMs,
        excludeClientIntentId,
      });
      if (res.superseded.length === 0) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, optimistic: res.intents },
        },
      };
    });
  },

  setCheckingStalled: (sessionId, checking) => {
    if (!sessionId) return;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry || entry.checkingStalled === checking) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, checkingStalled: checking },
        },
      };
    });
  },

  setSessionHasDraft: (sessionId, hasDraft) => {
    if (!sessionId) return;
    set((state) => {
      const existing = state.sessionsById[sessionId];
      if (!existing && !hasDraft) return state;
      const entry = existing ?? createEmptyLedgerEntry(sessionId, state.serverBootId, Date.now());
      if (entry.hasDraft === hasDraft) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, hasDraft },
        },
      };
    });
  },

  queueDraftPrefill: (sessionId, text, mode = 'if_empty') => {
    if (!sessionId || !text.trim()) return;
    draftPrefillCounter += 1;
    const seq = draftPrefillCounter;
    set((state) => {
      const entry =
        state.sessionsById[sessionId] ??
        createEmptyLedgerEntry(sessionId, state.serverBootId, Date.now());
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            pendingDraftPrefill: { text, seq, mode },
          },
        },
      };
    });
  },

  consumeDraftPrefill: (sessionId) => {
    if (!sessionId) return null;
    const current = get().sessionsById[sessionId]?.pendingDraftPrefill;
    if (!current) return null;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry || !entry.pendingDraftPrefill) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, pendingDraftPrefill: null },
        },
      };
    });
    return { text: current.text, mode: current.mode };
  },

  evictRecordsWindow: (sessionId) => {
    if (!sessionId) return;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry || (!entry.records.loaded && entry.records.items.length === 0)) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            records: { items: [], hasOlder: false, loaded: false, windowKind: null },
          },
        },
      };
    });
  },

  hydrateFromPersistence: (entries, serverBootId) => {
    if (!entries.length) return;
    set((state) => {
      const nextMap = { ...state.sessionsById };
      for (const persisted of entries) {
        if (!persisted?.sessionId) continue;
        const sid = persisted.sessionId;
        const scopedPersistedRecords = filterRecordsForSession(persisted.records.items, sid);
        const persistedHasRecords = scopedPersistedRecords.length > 0;
        const persistedWindowKind: RecordWindowKind | null = persistedHasRecords
          ? (persisted.records.windowKind ?? 'hydrated_tail')
          : null;

        const live = nextMap[sid];
        if (!live) {
          nextMap[sid] = {
            ...persisted,
            syncState: 'hydrated',
            checkingStalled: false,
            pendingDraftPrefill: null,
            records: {
              items: scopedPersistedRecords,
              hasOlder: Boolean(persisted.records.hasOlder),
              loaded: persistedHasRecords,
              windowKind: persistedWindowKind,
            },
          };
          continue;
        }

        // 若内存已切至新的 server_boot_id，丢弃旧实例持久化冷快照
        if (
          live.watermark.serverBootId &&
          persisted.watermark.serverBootId &&
          live.watermark.serverBootId !== persisted.watermark.serverBootId
        ) {
          continue;
        }

        // 按切片水标精细合并：绝不整条目覆写内存中刚写入的 optimistic 意图或更新的权威切片
        const adoptQueue =
          !live.queue.loaded &&
          persisted.queue.loaded &&
          persisted.watermark.queueRev >= live.watermark.queueRev;
        const adoptInbox =
          !live.inbox.loaded &&
          persisted.inbox.loaded &&
          persisted.watermark.inboxRev >= live.watermark.inboxRev;
        const adoptDispatches =
          !live.dispatches.loaded &&
          persisted.dispatches.loaded &&
          (persisted.watermark.dispatchRev ?? 0) >= (live.watermark.dispatchRev ?? 0);
        const adoptRecords =
          !live.records.loaded &&
          persistedHasRecords &&
          persisted.watermark.recordMaxSeq >= live.watermark.recordMaxSeq;
        const adoptRuntime =
          persisted.watermark.lastSyncedAt > live.watermark.lastSyncedAt &&
          persisted.watermark.turnSeq >= live.watermark.turnSeq &&
          persisted.watermark.abortEpoch >= live.watermark.abortEpoch;

        // 严格保留内存中的所有 optimistic 意图（含终态与刚写入的活跃意图），仅补入内存中不存在的持久化活跃意图
        const liveIntentIds = new Set(live.optimistic.map((it) => it.clientIntentId));
        const persistedExtraActive = (persisted.optimistic ?? []).filter(
          (it) => isIntentActive(it) && !liveIntentIds.has(it.clientIntentId)
        );
        const mergedOptimistic =
          persistedExtraActive.length > 0
            ? [...live.optimistic, ...persistedExtraActive]
            : live.optimistic;

        const mergedWatermark: SessionWatermark = {
          serverBootId: live.watermark.serverBootId ?? persisted.watermark.serverBootId,
          turnSeq: Math.max(live.watermark.turnSeq, persisted.watermark.turnSeq),
          abortEpoch: Math.max(live.watermark.abortEpoch, persisted.watermark.abortEpoch),
          recordMaxSeq: adoptRecords
            ? Math.max(live.watermark.recordMaxSeq, persisted.watermark.recordMaxSeq)
            : live.watermark.recordMaxSeq,
          recordTailId: adoptRecords
            ? persisted.watermark.recordTailId
            : live.watermark.recordTailId,
          queueRev: adoptQueue
            ? Math.max(live.watermark.queueRev, persisted.watermark.queueRev)
            : live.watermark.queueRev,
          inboxRev: adoptInbox
            ? Math.max(live.watermark.inboxRev, persisted.watermark.inboxRev)
            : live.watermark.inboxRev,
          dispatchRev: adoptDispatches
            ? Math.max(live.watermark.dispatchRev ?? 0, persisted.watermark.dispatchRev ?? 0)
            : (live.watermark.dispatchRev ?? 0),
          lastSyncedAt: Math.max(live.watermark.lastSyncedAt, persisted.watermark.lastSyncedAt),
        };

        nextMap[sid] = {
          ...live,
          dayKey: persisted.dayKey > live.dayKey ? persisted.dayKey : live.dayKey,
          viewedDayKey:
            live.viewedDayKey && persisted.viewedDayKey
              ? persisted.viewedDayKey > live.viewedDayKey
                ? persisted.viewedDayKey
                : live.viewedDayKey
              : (live.viewedDayKey ?? persisted.viewedDayKey),
          lastViewedAt: Math.max(live.lastViewedAt, persisted.lastViewedAt),
          watermark: mergedWatermark,
          runtime: adoptRuntime
            ? { ...persisted.runtime, ...live.runtime, sessionId: sid }
            : live.runtime,
          records: adoptRecords
            ? {
                items: scopedPersistedRecords,
                hasOlder: Boolean(persisted.records.hasOlder),
                loaded: true,
                windowKind: persistedWindowKind ?? 'hydrated_tail',
              }
            : live.records,
          queue: adoptQueue ? persisted.queue : live.queue,
          inbox: adoptInbox ? persisted.inbox : live.inbox,
          dispatches: adoptDispatches ? persisted.dispatches : live.dispatches,
          optimistic: mergedOptimistic,
          lastObservedUserSeq: Math.max(
            live.lastObservedUserSeq,
            persisted.lastObservedUserSeq ?? 0
          ),
          hasDraft: live.hasDraft || Boolean(persisted.hasDraft),
        };
      }
      return {
        serverBootId: state.serverBootId ?? serverBootId ?? null,
        sessionsById: nextMap,
      };
    });
  },

  applySessionListSummaries: (sessions) => {
    if (!sessions.length) return;
    const now = Date.now();
    const today = localDayKey(now);
    set((state) => {
      let changed = false;
      const nextMap = { ...state.sessionsById };
      const pendingTodayAdds: Array<{
        sid: string;
        latestTs: number;
        summaryDayKey: string;
        running: boolean;
        needDecision: boolean;
        hasRunningWorker: boolean;
        queueCount: number;
        callbackQueued: boolean;
        cb: CallbackInboxSummary | null | undefined;
      }> = [];

      const createAdmittedEntry = (params: {
        sid: string;
        latestTs: number | null;
        summaryDayKey: string;
        running: boolean;
        needDecision: boolean;
        hasRunningWorker: boolean;
        queueCount: number;
        callbackQueued: boolean;
        cb: CallbackInboxSummary | null | undefined;
      }): SessionLedgerEntry => {
        const fresh = createEmptyLedgerEntry(params.sid, state.serverBootId, now);
        fresh.dayKey = params.summaryDayKey || today;
        fresh.viewedDayKey = params.sid === state.activeSessionId ? today : null;
        fresh.lastViewedAt = params.latestTs ?? now;
        fresh.runtime = {
          ...fresh.runtime,
          running: params.running,
          needDecision: params.needDecision,
          hasRunningWorker: params.hasRunningWorker,
          callbackQueued: params.callbackQueued,
          ...(params.queueCount > 0 ? { queueCountHint: params.queueCount } : {}),
        };
        if (params.cb && typeof params.cb.count === 'number') {
          const incomingRev = typeof params.cb.inbox_rev === 'number' ? params.cb.inbox_rev : 0;
          const delta = applyAuthoritativeDelta(
            fresh.watermark,
            fresh.records.items,
            {
              targetSessionId: params.sid,
              serverBootId: state.serverBootId,
              nowMs: now,
              inbox: {
                count: params.cb.count,
                blocked_reason: params.cb.blocked_reason ?? null,
                items: Array.isArray(params.cb.items) ? params.cb.items : [],
                inboxRev: incomingRev,
              },
            },
            MAX_LIVE_MEMORY_RECORDS
          );
          if (delta.inbox) {
            fresh.watermark = delta.watermark;
            fresh.inbox = {
              count: delta.inbox.count,
              blocked_reason: delta.inbox.blocked_reason,
              items: delta.inbox.items,
              inboxRev: delta.watermark.inboxRev,
              loaded: true,
            };
          }
        }
        return fresh;
      };

      for (const s of sessions) {
        const sid = s.session_id;
        if (!sid) continue;
        const existing = nextMap[sid];
        const running = isSessionRunningProjection(s);
        const needDecision = Boolean(s.need_decision);
        // 严格对齐后端四信号（running_dispatch_count 仅含执行中 pending/running，不含已完工待回传 delivering）
        const hasRunningWorker = Boolean(
          s.has_running_worker ||
            (typeof s.running_worker_count === 'number' && s.running_worker_count > 0) ||
            (typeof s.running_collab_count === 'number' && s.running_collab_count > 0) ||
            (typeof s.running_dispatch_count === 'number' && s.running_dispatch_count > 0)
        );
        const queueCount =
          typeof s.queue_count === 'number' && Number.isFinite(s.queue_count) ? s.queue_count : 0;
        const callbackQueued = Boolean(s.callback_queued);
        const cb = s.callback_inbox;
        const inboxCount =
          typeof cb?.count === 'number' && Number.isFinite(cb.count) ? cb.count : 0;

        const tsCandidates = [s.last_active_at, s.last_reply_at, s.created_at, s.updated_at].filter(
          (v): v is number => typeof v === 'number' && Number.isFinite(v) && v > 0
        );
        const latestTs = tsCandidates.length > 0 ? Math.max(...tsCandidates) : null;
        const summaryDayKey = latestTs !== null ? localDayKey(latestTs) : '';

        if (!existing) {
          // 严格对齐前端本体 CacheRetentionState 与 design.md §4.3 热集准入规则：
          // 仅收纳 (a) 已在 sessionsById 中的条目、(b) 当前激活会话、(c) 保活活跃会话、(d) 当天活跃/创建的会话；
          // 绝不将历史冷会话灌入 sessionsById。
          const retention = classifyRetentionState(
            {
              sessionId: sid,
              dayKey: summaryDayKey,
              viewedDayKey: null,
              lastViewedAt: latestTs ?? now,
              running,
              hasRunningWorker,
              needDecision,
              queueCount,
              inboxCount: inboxCount > 0 ? inboxCount : callbackQueued ? 1 : 0,
              hasDraftOrOptimistic: false,
              isActiveSession: sid === state.activeSessionId,
              hasRecordTail: false,
              tailBytes: 0,
            },
            today
          );
          if (retention === 'evictable') {
            continue;
          }
          if (retention === 'pinned_active') {
            nextMap[sid] = createAdmittedEntry({
              sid,
              latestTs,
              summaryDayKey,
              running,
              needDecision,
              hasRunningWorker,
              queueCount,
              callbackQueued,
              cb,
            });
            changed = true;
          } else {
            pendingTodayAdds.push({
              sid,
              latestTs: latestTs ?? now,
              summaryDayKey,
              running,
              needDecision,
              hasRunningWorker,
              queueCount,
              callbackQueued,
              cb,
            });
          }
          continue;
        }

        const bootChanged = Boolean(
          state.serverBootId &&
            existing.watermark.serverBootId &&
            state.serverBootId !== existing.watermark.serverBootId
        );
        // 保护由 POST /reconcile 或 WS session_updated 写入的新鲜实时态，防止陈旧的 15s 列表轮询倒盖
        const existingRealtimeTs = existing.runtime.realtimeUpdatedAtMs ?? 0;
        const preserveFreshRealtime =
          !bootChanged &&
          existingRealtimeTs > 0 &&
          (latestTs === null || latestTs < existingRealtimeTs);
        const effectiveRunning = preserveFreshRealtime
          ? existing.runtime.running ?? running
          : running;
        const effectiveNeedDecision = preserveFreshRealtime
          ? existing.runtime.needDecision ?? needDecision
          : needDecision;

        const nextQueueCountHint = !existing.queue.loaded
          ? queueCount > 0
            ? queueCount
            : undefined
          : existing.runtime.queueCountHint;
        const runtimeChanged =
          existing.runtime.running !== effectiveRunning ||
          existing.runtime.needDecision !== effectiveNeedDecision ||
          existing.runtime.hasRunningWorker !== hasRunningWorker ||
          Boolean(existing.runtime.callbackQueued) !== callbackQueued ||
          (!existing.queue.loaded && existing.runtime.queueCountHint !== nextQueueCountHint);
        const dayKeyAdvanced = Boolean(summaryDayKey && summaryDayKey > existing.dayKey);
        const incomingRev = typeof cb?.inbox_rev === 'number' ? cb.inbox_rev : null;
        const shouldAdoptInbox =
          Boolean(cb && typeof cb.count === 'number') &&
          (!existing.inbox.loaded ||
            bootChanged ||
            (incomingRev !== null && incomingRev > existing.watermark.inboxRev));

        if (!runtimeChanged && !dayKeyAdvanced && !shouldAdoptInbox) continue;

        let nextEntry = existing;
        if (dayKeyAdvanced) {
          nextEntry = {
            ...nextEntry,
            dayKey: summaryDayKey,
          };
        }
        if (runtimeChanged) {
          nextEntry = {
            ...nextEntry,
            runtime: {
              ...nextEntry.runtime,
              running: effectiveRunning,
              needDecision: effectiveNeedDecision,
              hasRunningWorker,
              callbackQueued,
              ...(!existing.queue.loaded ? { queueCountHint: nextQueueCountHint } : {}),
            },
          };
        }
        if (shouldAdoptInbox && cb) {
          const delta = applyAuthoritativeDelta(
            nextEntry.watermark,
            nextEntry.records.items,
            {
              targetSessionId: sid,
              serverBootId: state.serverBootId,
              nowMs: now,
              inbox: {
                count: cb.count,
                blocked_reason: cb.blocked_reason ?? null,
                items: Array.isArray(cb.items) ? cb.items : [],
                inboxRev: incomingRev ?? nextEntry.watermark.inboxRev,
              },
            },
            MAX_LIVE_MEMORY_RECORDS
          );
          if (delta.inbox) {
            nextEntry = {
              ...nextEntry,
              watermark: delta.watermark,
              inbox: {
                count: delta.inbox.count,
                blocked_reason: delta.inbox.blocked_reason,
                items: delta.inbox.items,
                inboxRev: delta.watermark.inboxRev,
                loaded: true,
              },
            };
          }
        }
        nextMap[sid] = nextEntry;
        changed = true;
      }

      // 跨日内存热集清仓：统计配额前先从内存 nextMap 淘汰 evictable 历史冷会话，
      // 防止跨午夜滞留冷会话占满 LEDGER_MAX_SESSIONS 配额而拒收当天新会话。
      for (const [sid, entry] of Object.entries(nextMap)) {
        if (classifyLedgerEntryRetention(entry, state.activeSessionId, today) === 'evictable') {
          delete nextMap[sid];
          changed = true;
        }
      }

      if (pendingTodayAdds.length > 0) {
        const currentCount = Object.keys(nextMap).length;
        const remainingQuota = Math.max(0, LEDGER_MAX_SESSIONS - currentCount);
        if (remainingQuota > 0) {
          const orderedAdds =
            pendingTodayAdds.length > remainingQuota
              ? pendingTodayAdds
                  .slice()
                  .sort((a, b) => b.latestTs - a.latestTs)
                  .slice(0, remainingQuota)
              : pendingTodayAdds;
          for (const item of orderedAdds) {
            if (nextMap[item.sid]) continue;
            nextMap[item.sid] = createAdmittedEntry(item);
            changed = true;
          }
        }
      }

      const nextSignals = pruneCallbackSignals(
        state.callbackSignalBySession,
        nextMap,
        state.activeSessionId
      );
      const nextDispatchSignals = pruneCallbackSignals(
        state.dispatchSignalBySession,
        nextMap,
        state.activeSessionId
      );
      if (
        !changed &&
        nextSignals === state.callbackSignalBySession &&
        nextDispatchSignals === state.dispatchSignalBySession
      ) {
        return state;
      }
      return {
        ...(changed ? { sessionsById: nextMap } : {}),
        ...(nextSignals !== state.callbackSignalBySession
          ? { callbackSignalBySession: nextSignals }
          : {}),
        ...(nextDispatchSignals !== state.dispatchSignalBySession
          ? { dispatchSignalBySession: nextDispatchSignals }
          : {}),
      };
    });
  },

  reset: () =>
    set({
      serverBootId: null,
      activeSessionId: null,
      sessionsById: {},
      tombstonedSessionIds: {},
      wsConnected: true,
      wsReconciling: false,
      reconcileOffline: false,
      persistenceMode: 'indexeddb',
      decisionInboxVersion: 0,
      callbackInboxVersion: 0,
      callbackSignalBySession: {},
      dispatchVersion: 0,
      dispatchSignalBySession: {},
    }),
}));

/**
 * 纯派生 Selector：仅返回已落盘的服务端权威队列项（扣除在途活跃撤销墓碑），供自动 drain 闸门使用。
 */
export function selectServerQueueItems(entry: SessionLedgerEntry | undefined): LedgerQueuedItem[] {
  if (!entry || entry.queue.items.length === 0) return [];
  const deleteIds = new Set(
    entry.optimistic
      .filter((o) => o.kind === 'queue_delete' && isIntentActive(o) && o.targetItemId)
      .map((o) => o.targetItemId as string)
  );
  if (deleteIds.size === 0) return entry.queue.items;
  return entry.queue.items.filter((it) => !deleteIds.has(it.id));
}

/**
 * 纯派生 Selector：合并权威队列与活跃在途入队意图，扣除活跃撤销墓碑与已在记录流落盘的幽灵项。
 */
export function selectEffectiveQueueItems(
  entry: SessionLedgerEntry | undefined,
  externalRecords?: readonly WorkbenchRecord[]
): LedgerQueuedItem[] {
  if (!entry) return [];
  const rawServer = selectServerQueueItems(entry);

  // 若存在在途活跃重排意图（queue_reorder），仅在展示投影侧按 reorderedItemIds 排序，严禁直写权威切片
  let baseServer = rawServer;
  for (let i = entry.optimistic.length - 1; i >= 0; i -= 1) {
    const opt = entry.optimistic[i];
    if (
      opt.kind === 'queue_reorder' &&
      isIntentActive(opt) &&
      Array.isArray(opt.reorderedItemIds) &&
      opt.reorderedItemIds.length > 0
    ) {
      const byId = new Map<string, LedgerQueuedItem>();
      for (const item of rawServer) byId.set(item.id, item);
      const ordered: LedgerQueuedItem[] = [];
      const placed = new Set<string>();
      for (const id of opt.reorderedItemIds) {
        const hit = byId.get(id);
        if (hit && !placed.has(id)) {
          ordered.push(hit);
          placed.add(id);
        }
      }
      for (const item of rawServer) {
        if (!placed.has(item.id)) ordered.push(item);
      }
      baseServer = ordered;
      break;
    }
  }

  const optimisticAdds: LedgerQueuedItem[] = [];
  const matchedIdx = new Set<number>();
  for (const opt of entry.optimistic) {
    if (opt.kind !== 'queue_add' || !isIntentActive(opt)) continue;
    const optText = opt.text.trim();
    const optSkills = (opt.skills || []).join('\0');
    const optAttachments = opt.attachments ?? 0;
    const idx = baseServer.findIndex((srv, i) => {
      if (matchedIdx.has(i)) return false;
      if (opt.acceptedQueueItemId && srv.id === opt.acceptedQueueItemId) return true;
      if (srv.created_at + 5_000 < opt.createdAt) return false;
      return (
        srv.text.trim() === optText &&
        srv.attachments === optAttachments &&
        (srv.skills || []).join('\0') === optSkills
      );
    });
    if (idx >= 0) {
      matchedIdx.add(idx);
    } else {
      optimisticAdds.push({
        id: opt.clientIntentId,
        text: optText,
        skills: [...(opt.skills ?? [])],
        ...(opt.employees?.length ? { employees: [...opt.employees] } : {}),
        attachments: optAttachments,
        created_at: opt.createdAt,
        optimistic: true,
      });
    }
  }

  const combined = optimisticAdds.length > 0 ? [...baseServer, ...optimisticAdds] : baseServer;
  const records =
    externalRecords && externalRecords.length > 0 ? externalRecords : entry.records.items;
  if (combined.length === 0 || records.length === 0) return combined;

  const causal = reconcileCausalInvariant({
    records,
    queueItems: combined,
    optimisticIntents: entry.optimistic,
    hasPendingCard: false,
    lastObservedUserSeq: entry.lastObservedUserSeq,
    serverBootId: entry.watermark.serverBootId,
    abortEpoch: entry.watermark.abortEpoch,
  });
  if (causal.matchedQueueItemIds.length === 0) return combined;
  const landedSet = new Set(causal.matchedQueueItemIds);
  return combined.filter((it) => !landedSet.has(it.id));
}

export function selectSessionCausalState(
  entry: SessionLedgerEntry | undefined,
  records: readonly WorkbenchRecord[],
  hasPendingCard: boolean
): CausalReconcileResult {
  const queueItems = selectEffectiveQueueItems(entry, records);
  return reconcileCausalInvariant({
    records,
    queueItems,
    optimisticIntents: entry?.optimistic ?? [],
    hasPendingCard,
    lastObservedUserSeq: entry?.lastObservedUserSeq ?? 0,
    serverBootId: entry?.watermark.serverBootId ?? null,
    abortEpoch: entry?.watermark.abortEpoch ?? 0,
  });
}

export function selectHasActiveIntents(entry: SessionLedgerEntry | undefined): boolean {
  if (!entry || entry.optimistic.length === 0) return false;
  return entry.optimistic.some((it) => {
    const st = getIntentLifecycleState(it);
    return (
      st === 'queued_local' ||
      st === 'in_flight' ||
      st === 'accepted_queued' ||
      st === 'stalled_checkable'
    );
  });
}
