/**
 * useSessionLedgerStore — 前端 L1 统一会话状态源（PM-RELEASE-20261216-SESSION-LEDGER-2 Phase 2）。
 *
 * 严格落实双层同构本体 Gate 3 同心圆护栏：
 * - 所有权威切片写入（queue / inbox / records / runtime）强制经前端本体 `applyAuthoritativeDelta` 单调版本闸门；
 * - 所有在途乐观意图（发送、入队、撤销、浮窗/卡片作答）强制经 `submitOptimisticIntent` 隔离管理；
 * - 所有跨切片因果校验（记录流核销队列、浮窗与会话选项卡同源锁态）强制经 `reconcileCausalInvariant` 纯函数派生；
 * - 日常同步状态流转与降级完全静默（仅乐观操作超时 5s 确认回滚时提供克制人话提示，绝不丢字）。
 */

import { create } from 'zustand';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { CallbackInboxSummary } from '@/types/api';
import {
  OPTIMISTIC_TIMEOUT_MS,
  applyAuthoritativeDelta,
  emptyWatermark,
  reconcileCausalInvariant,
  submitOptimisticIntent,
  type CausalReconcileResult,
  type OptimisticIntent,
  type ProjectionSyncState,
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
  hasRunningWorker?: boolean;
  needDecision?: boolean;
  queueSuspended?: boolean;
  blockReason?: string | null;
  blockedByCard?: boolean;
  effectiveBlockedByCard?: boolean;
  turnSeq?: number;
  abortEpoch?: number;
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
    loaded: boolean;
  };
  queue: {
    items: LedgerQueuedItem[];
    queueSuspended: boolean;
    blockReason: string | null;
    effectiveBlockedByCard: boolean;
    headIsCardAnswer: boolean;
    loaded: boolean;
  };
  inbox: CallbackInboxSummary & {
    inboxRev: number;
    loaded: boolean;
  };
  optimistic: OptimisticIntent[];
  lastObservedUserSeq: number;
  rollbackNotice: string | null;
  rollbackDraft: { text: string; at: number } | null;
}

export function localDayKey(ts = Date.now()): string {
  const d = new Date(ts);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function createEmptyEntry(sessionId: string, serverBootId: string | null, now = Date.now()): SessionLedgerEntry {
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
    records: { items: [], loaded: false },
    queue: {
      items: [],
      queueSuspended: false,
      blockReason: null,
      effectiveBlockedByCard: false,
      headIsCardAnswer: false,
      loaded: false,
    },
    inbox: {
      count: 0,
      blocked_reason: null,
      items: [],
      inboxRev: 0,
      loaded: false,
    },
    optimistic: [],
    lastObservedUserSeq: 0,
    rollbackNotice: null,
    rollbackDraft: null,
  };
}

const MAX_MEMORY_RECORD_SESSIONS = 20;

export interface SessionLedgerState {
  serverBootId: string | null;
  activeSessionId: string | null;
  sessionsById: Record<string, SessionLedgerEntry>;

  setActiveSession: (sessionId: string | null) => void;
  setServerBootId: (bootId: string) => boolean;
  markSessionSyncState: (sessionId: string, syncState: ProjectionSyncState) => void;
  markSessionMissing: (sessionId: string) => void;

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
      /** 兼容未返回 queue_rev 的单测 mock 响应：仅在服务端未传 queueRev 时按当前水标直接采纳。 */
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

  applyRecordsSnapshot: (
    sessionId: string,
    records: WorkbenchRecord[],
    options?: { reset?: boolean; serverBootId?: string | null }
  ) => { accepted: boolean; needsQueueReconcile: boolean };

  applyRuntimeSnapshot: (
    sessionId: string,
    runtime: Partial<LedgerRuntimeSlice>,
    options?: { turnSeq?: number; abortEpoch?: number; serverBootId?: string | null }
  ) => void;

  addOptimisticIntent: (intent: OptimisticIntent) => void;
  ackOptimisticIntent: (sessionId: string, clientIntentId: string) => void;
  ackOptimisticByTarget: (
    sessionId: string,
    kind: OptimisticIntent['kind'],
    targetItemId: string
  ) => void;
  sweepExpiredOptimistic: (nowMs?: number) => OptimisticIntent[];
  setRollbackNotice: (sessionId: string, notice: string | null) => void;
  clearRollbackNotice: (sessionId: string) => void;
  evictRecordsWindow: (sessionId: string) => void;
  applySessionListSummaries: (
    sessions: ReadonlyArray<{
      session_id: string;
      status?: string;
      alive?: boolean;
      need_decision?: boolean;
      has_running_worker?: boolean;
      callback_inbox?: CallbackInboxSummary | null;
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
    .filter((e) => e.sessionId !== activeSessionId && !e.runtime.running && e.queue.items.length === 0)
    .sort((a, b) => a.lastViewedAt - b.lastViewedAt);
  let excess = withRecords.length - MAX_MEMORY_RECORD_SESSIONS;
  if (excess <= 0 || victims.length === 0) return sessionsById;
  const next = { ...sessionsById };
  for (const v of victims) {
    if (excess <= 0) break;
    next[v.sessionId] = {
      ...v,
      records: { items: [], loaded: false },
    };
    excess -= 1;
  }
  return next;
}

export const useSessionLedgerStore = create<SessionLedgerState>((set, get) => ({
  serverBootId: null,
  activeSessionId: null,
  sessionsById: {},

  setActiveSession: (sessionId) => {
    const now = Date.now();
    const today = localDayKey(now);
    set((state) => {
      if (!sessionId) {
        return { activeSessionId: null };
      }
      const existing = state.sessionsById[sessionId] ?? createEmptyEntry(sessionId, state.serverBootId, now);
      const updated: SessionLedgerEntry = {
        ...existing,
        viewedDayKey: today,
        lastViewedAt: now,
      };
      const nextMap = trimMemoryRecordWindows(
        { ...state.sessionsById, [sessionId]: updated },
        sessionId
      );
      return {
        activeSessionId: sessionId,
        sessionsById: nextMap,
      };
    });
  },

  setServerBootId: (bootId) => {
    const clean = bootId.trim();
    if (!clean) return false;
    const prev = get().serverBootId;
    const changed = Boolean(prev && prev !== clean);
    set((state) => {
      if (!changed) {
        return prev === clean ? state : { serverBootId: clean };
      }
      const nextMap: Record<string, SessionLedgerEntry> = {};
      for (const [sid, entry] of Object.entries(state.sessionsById)) {
        nextMap[sid] = {
          ...entry,
          syncState: 'stale',
        };
      }
      return { serverBootId: clean, sessionsById: nextMap };
    });
    return changed;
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
    set((state) => {
      if (!state.sessionsById[sessionId]) return state;
      const next = { ...state.sessionsById };
      delete next[sessionId];
      return { sessionsById: next };
    });
  },

  applyQueueSnapshot: (sessionId, payload) => {
    if (!sessionId) return { accepted: false, bootReset: false };
    const now = Date.now();
    let accepted = false;
    let bootReset = false;

    set((state) => {
      const entry = state.sessionsById[sessionId] ?? createEmptyEntry(sessionId, state.serverBootId, now);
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
        }
      );

      bootReset = outcome.bootReset;
      if (!outcome.queue) {
        accepted = false;
        return state;
      }
      accepted = true;

      // 当权威队列已接收新快照时，自动核销匹配的新增占位/决策答复与已不存在的撤销墓碑
      const liveIds = new Set(outcome.queue.items.map((it) => it.id));
      const nextOptimistic = entry.optimistic.filter((opt) => {
        if (opt.kind === 'queue_delete' && opt.targetItemId && !liveIds.has(opt.targetItemId)) {
          return false;
        }
        if (opt.kind === 'decision_answer') {
          const matchedInQueue = outcome.queue!.items.some(
            (q) => q.text.trim() === opt.text.trim()
          );
          if (matchedInQueue) return false;
        }
        return true;
      });

      const nextEntry: SessionLedgerEntry = {
        ...entry,
        dayKey: localDayKey(now),
        syncState: 'synced',
        watermark: outcome.watermark,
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
          loaded: true,
        },
        optimistic: nextOptimistic,
        // 被动只读 GET /queue 或 reconcile 对账快照不得抹除尚未被用户读完的超时回滚提示（R2-02）
        rollbackNotice: entry.rollbackNotice,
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
      const entry = state.sessionsById[sessionId] ?? createEmptyEntry(sessionId, state.serverBootId, now);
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
          serverBootId: payload.serverBootId ?? state.serverBootId,
          nowMs: now,
          inbox: {
            count: payload.count,
            blocked_reason: payload.blocked_reason,
            items: payload.items,
            inboxRev: incomingRev,
          },
        }
      );

      bootReset = outcome.bootReset;
      if (!outcome.inbox) {
        accepted = false;
        return state;
      }
      accepted = true;

      return {
        serverBootId: outcome.watermark.serverBootId ?? state.serverBootId,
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

  applyRecordsSnapshot: (sessionId, records, options) => {
    if (!sessionId) return { accepted: false, needsQueueReconcile: false };
    const now = Date.now();
    let accepted = false;
    let needsQueueReconcile = false;

    set((state) => {
      const entry = state.sessionsById[sessionId] ?? createEmptyEntry(sessionId, state.serverBootId, now);
      const prevItems = entry.records.items;
      const incomingTail = records[records.length - 1];
      const prevTail = prevItems[prevItems.length - 1];
      const sameWindow =
        !options?.reset &&
        entry.records.loaded &&
        records.length === prevItems.length &&
        (records.length === 0 ||
          (records[0]?.id === prevItems[0]?.id &&
            incomingTail?.id === prevTail?.id &&
            incomingTail?.seq === prevTail?.seq));
      if (sameWindow) {
        const causalCheck = reconcileCausalInvariant({
          records: prevItems,
          queueItems: entry.queue.items,
          optimisticIntents: entry.optimistic,
          hasPendingCard: entry.runtime.blockedByCard ?? false,
          lastObservedUserSeq: entry.lastObservedUserSeq,
        });
        needsQueueReconcile = causalCheck.needsQueueReconcile;
        accepted = true;
        return state;
      }

      const outcome = applyAuthoritativeDelta(
        entry.watermark,
        entry.records.items,
        {
          serverBootId: options?.serverBootId ?? state.serverBootId,
          nowMs: now,
          records: {
            items: records,
            reset: options?.reset ?? false,
          },
        }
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
      });
      needsQueueReconcile = causal.needsQueueReconcile;

      // 若在途 decision_answer 已真正落进记录流，立即核销乐观锁
      const nextOptimistic = entry.optimistic.filter((opt) => {
        if (opt.kind !== 'decision_answer') return true;
        return causal.unansweredHostIds.length > 0;
      });

      const nextEntry: SessionLedgerEntry = {
        ...entry,
        dayKey: localDayKey(now),
        syncState: causal.needsQueueReconcile ? 'stale' : entry.syncState,
        watermark: outcome.watermark,
        records: {
          items: outcome.records,
          loaded: true,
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
        sessionsById: nextMap,
      };
    });

    return { accepted, needsQueueReconcile };
  },

  applyRuntimeSnapshot: (sessionId, runtime, options) => {
    if (!sessionId) return;
    const now = Date.now();
    set((state) => {
      const entry = state.sessionsById[sessionId] ?? createEmptyEntry(sessionId, state.serverBootId, now);
      const existingRuntime = entry.runtime;
      const hasRuntimeChange = Object.entries(runtime).some(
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
      const outcome = applyAuthoritativeDelta(
        entry.watermark,
        entry.records.items,
        {
          serverBootId: options?.serverBootId ?? state.serverBootId,
          nowMs: now,
          turnSeq: options?.turnSeq,
          abortEpoch: options?.abortEpoch,
          runtime: { ...entry.runtime, ...runtime, sessionId },
        }
      );
      if (!outcome.runtime) return state;
      return {
        serverBootId: outcome.watermark.serverBootId ?? state.serverBootId,
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: {
            ...entry,
            watermark: outcome.watermark,
            runtime: outcome.runtime,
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
        createEmptyEntry(intent.sessionId, state.serverBootId, now);
      const { intents } = submitOptimisticIntent(entry.optimistic, { type: 'add', intent });
      return {
        sessionsById: {
          ...state.sessionsById,
          [intent.sessionId]: {
            ...entry,
            optimistic: intents,
            rollbackNotice: null,
          },
        },
      };
    });
  },

  ackOptimisticIntent: (sessionId, clientIntentId) => {
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      const { intents } = submitOptimisticIntent(entry.optimistic, {
        type: 'ack',
        clientIntentId,
      });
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

  sweepExpiredOptimistic: (nowMs = Date.now()) => {
    const allExpired: OptimisticIntent[] = [];
    set((state) => {
      let changed = false;
      const nextMap = { ...state.sessionsById };
      for (const [sid, entry] of Object.entries(state.sessionsById)) {
        if (!entry.optimistic.length) continue;
        const { intents, timedOut } = submitOptimisticIntent(entry.optimistic, {
          type: 'sweep_timeouts',
          nowMs,
          timeoutMs: OPTIMISTIC_TIMEOUT_MS,
        });
        if (timedOut.length > 0) {
          changed = true;
          allExpired.push(...timedOut);
          const timedOutText = timedOut.find(
            (it) => (it.kind === 'queue_add' || it.kind === 'outbound') && it.text.trim()
          )?.text.trim();
          nextMap[sid] = {
            ...entry,
            optimistic: intents,
            syncState: 'stale',
            rollbackNotice: '刚才的提交尚未确认，已保留内容可重试',
            rollbackDraft: timedOutText
              ? { text: timedOutText, at: nowMs }
              : entry.rollbackDraft,
          };
        }
      }
      return changed ? { sessionsById: nextMap } : state;
    });
    return allExpired;
  },

  setRollbackNotice: (sessionId, notice) => {
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, rollbackNotice: notice },
        },
      };
    });
  },

  clearRollbackNotice: (sessionId) => {
    if (!sessionId) return;
    set((state) => {
      const entry = state.sessionsById[sessionId];
      if (!entry || (entry.rollbackNotice === null && entry.rollbackDraft === null)) return state;
      return {
        sessionsById: {
          ...state.sessionsById,
          [sessionId]: { ...entry, rollbackNotice: null, rollbackDraft: null },
        },
      };
    });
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
            records: { items: [], loaded: false },
          },
        },
      };
    });
  },

  applySessionListSummaries: (sessions) => {
    if (!sessions.length) return;
    const now = Date.now();
    set((state) => {
      let changed = false;
      const nextMap = { ...state.sessionsById };
      for (const s of sessions) {
        const sid = s.session_id;
        if (!sid) continue;
        const existing = nextMap[sid];
        const running = s.status === 'running';
        const needDecision = Boolean(s.need_decision);
        const hasRunningWorker = Boolean(s.has_running_worker);
        const cb = s.callback_inbox;

        if (!existing) {
          const fresh = createEmptyEntry(sid, state.serverBootId, now);
          fresh.runtime = {
            ...fresh.runtime,
            running,
            needDecision,
            hasRunningWorker,
          };
          if (cb && typeof cb.count === 'number') {
            fresh.inbox = {
              count: cb.count,
              blocked_reason: cb.blocked_reason ?? null,
              items: Array.isArray(cb.items) ? cb.items : [],
              inboxRev: typeof cb.inbox_rev === 'number' ? cb.inbox_rev : 0,
              loaded: true,
            };
            if (typeof cb.inbox_rev === 'number' && cb.inbox_rev > fresh.watermark.inboxRev) {
              fresh.watermark = { ...fresh.watermark, inboxRev: cb.inbox_rev };
            }
          }
          nextMap[sid] = fresh;
          changed = true;
          continue;
        }

        const runtimeChanged =
          existing.runtime.running !== running ||
          existing.runtime.needDecision !== needDecision ||
          existing.runtime.hasRunningWorker !== hasRunningWorker;
        const incomingRev = typeof cb?.inbox_rev === 'number' ? cb.inbox_rev : null;
        const shouldAdoptInbox =
          Boolean(cb && typeof cb.count === 'number') &&
          (!existing.inbox.loaded ||
            (incomingRev !== null && incomingRev > existing.watermark.inboxRev));

        if (!runtimeChanged && !shouldAdoptInbox) continue;

        let nextEntry = existing;
        if (runtimeChanged) {
          nextEntry = {
            ...nextEntry,
            runtime: {
              ...nextEntry.runtime,
              running,
              needDecision,
              hasRunningWorker,
            },
          };
        }
        if (shouldAdoptInbox && cb) {
          nextEntry = {
            ...nextEntry,
            watermark:
              incomingRev !== null && incomingRev > nextEntry.watermark.inboxRev
                ? { ...nextEntry.watermark, inboxRev: incomingRev }
                : nextEntry.watermark,
            inbox: {
              count: cb.count,
              blocked_reason: cb.blocked_reason ?? null,
              items: Array.isArray(cb.items) ? cb.items : [],
              inboxRev: incomingRev ?? nextEntry.watermark.inboxRev,
              loaded: true,
            },
          };
        }
        nextMap[sid] = nextEntry;
        changed = true;
      }
      return changed ? { sessionsById: nextMap } : state;
    });
  },

  reset: () => set({ serverBootId: null, activeSessionId: null, sessionsById: {} }),
}));

/**
 * 纯派生 Selector：仅返回已落盘的服务端权威队列项（扣除在途撤销墓碑），供自动 drain 闸门使用。
 */
export function selectServerQueueItems(entry: SessionLedgerEntry | undefined): LedgerQueuedItem[] {
  if (!entry || entry.queue.items.length === 0) return [];
  const deleteIds = new Set(
    entry.optimistic
      .filter((o) => o.kind === 'queue_delete' && o.targetItemId)
      .map((o) => o.targetItemId as string)
  );
  if (deleteIds.size === 0) return entry.queue.items;
  return entry.queue.items.filter((it) => !deleteIds.has(it.id));
}

/**
 * 纯派生 Selector：合并权威队列与在途乐观项，扣除撤销墓碑与已在记录流中确认落盘的幽灵项。
 */
export function selectEffectiveQueueItems(
  entry: SessionLedgerEntry | undefined,
  externalRecords?: readonly WorkbenchRecord[]
): LedgerQueuedItem[] {
  if (!entry) return [];
  const baseServer = selectServerQueueItems(entry);

  const optimisticAdds: LedgerQueuedItem[] = [];
  const matchedIdx = new Set<number>();
  for (const opt of entry.optimistic) {
    if (opt.kind !== 'queue_add') continue;
    const optText = opt.text.trim();
    const optSkills = (opt.skills || []).join('\0');
    const optAttachments = opt.attachments ?? 0;
    const idx = baseServer.findIndex((srv, i) => {
      if (matchedIdx.has(i)) return false;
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
  const records = externalRecords && externalRecords.length > 0 ? externalRecords : entry.records.items;
  if (combined.length === 0 || records.length === 0) return combined;

  const causal = reconcileCausalInvariant({
    records,
    queueItems: combined,
    optimisticIntents: entry.optimistic,
    hasPendingCard: false,
    lastObservedUserSeq: entry.lastObservedUserSeq,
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
  });
}
