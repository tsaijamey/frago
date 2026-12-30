/**
 * Frago Client Session Ledger Ontology Runtime (PM-RELEASE-20261216-SESSION-LEDGER-3).
 *
 * 严格遵守单向零侵入红线：
 * - 仅依赖纯 TypeScript 与 client-ontology.json；
 * - 严禁导入 react / zustand / IndexedDB / fetch / window / document / @/stores / @/hooks / @/components / @/api；
 * - 严禁在本模块内硬编码面向用户的中文/英文 UI 提示文案（仅返回结构化状态枚举与错误码）；
 * - 全部动力学契约与六级互斥仲裁均为纯函数，所需状态由调用方显式参数注入。
 */

import clientOntologySchema from './client-ontology.json';
import {
  isSessionPlaceholderHandle,
  isSessionRunningProjection,
  isSessionSuspectStalled,
  normalizeSessionDispatchesProjection,
  type DispatchRunProjection,
  type SessionDispatchesProjection,
  type SessionLivenessTier,
} from './readonlyProjection';

export const CLIENT_ONTOLOGY_SCHEMA = clientOntologySchema;

export const RECORD_WINDOW_KINDS = [
  'partial_probe',
  'hydrated_tail',
  'full_tail',
] as const;
export type RecordWindowKind = (typeof RECORD_WINDOW_KINDS)[number];

const RECORD_WINDOW_RANK: Record<RecordWindowKind, number> = {
  partial_probe: 1,
  hydrated_tail: 2,
  full_tail: 3,
};

/**
 * 裁决记录窗口分级迁移纯函数：
 * - `reset: true` 时按 incoming 设定（缺省 `full_tail`）；
 * - 非 reset 合并时严格单调不降级（绝不允许 40 条 `partial_probe` 或 120 条 `hydrated_tail` 把已加载的 `full_tail` 降级）；
 * - 未指定 incoming 时：若当前已有明确分级则沿用，否则默认 `full_tail`（兼容直接入账完整快照的既有调用方）。
 */
export function resolveNextRecordWindowKind(
  current: RecordWindowKind | undefined,
  incoming: RecordWindowKind | undefined,
  options?: { reset?: boolean; currentLoaded?: boolean }
): RecordWindowKind {
  if (options?.reset) {
    return incoming ?? 'full_tail';
  }
  if (!incoming) {
    return options?.currentLoaded && current ? current : 'full_tail';
  }
  if (!options?.currentLoaded || !current) {
    return incoming;
  }
  return RECORD_WINDOW_RANK[incoming] >= RECORD_WINDOW_RANK[current] ? incoming : current;
}

/**
 * 保护既有完整尾页（full_tail）不被浮窗 40 条 partial_probe 覆写或混杂。
 */
export function shouldSkipPartialRecordOverwrite(
  currentKind: RecordWindowKind | undefined,
  currentLoaded: boolean,
  incomingKind: RecordWindowKind | undefined,
  reset: boolean
): boolean {
  return !reset && currentLoaded && currentKind === 'full_tail' && incomingKind === 'partial_probe';
}

export const PROJECTION_SYNC_STATES = [
  'hydrated',
  'syncing',
  'synced',
  'stale',
  'degraded_memory_only',
] as const;
export type ProjectionSyncState = (typeof PROJECTION_SYNC_STATES)[number];

export const CACHE_RETENTION_STATES = [
  'pinned_active',
  'today_hot',
  'viewed_today',
  'evictable',
] as const;
export type CacheRetentionState = (typeof CACHE_RETENTION_STATES)[number];

export const INTENT_LIFECYCLE_STATES = [
  'queued_local',
  'in_flight',
  'accepted_queued',
  'stalled_checkable',
  'settled',
  'superseded_or_aborted',
  'failed',
] as const;
export type IntentLifecycleState = (typeof INTENT_LIFECYCLE_STATES)[number];

export const TERMINAL_INTENT_LIFECYCLE_STATES: ReadonlySet<IntentLifecycleState> = new Set([
  'settled',
  'superseded_or_aborted',
  'failed',
]);

export const NOTICE_ARBITRATION_STATES = [
  'failed',
  'offline_reconciling',
  'decision_blocked',
  'stalled_checkable',
  'delivering',
  'idle',
] as const;
export type NoticeArbitrationState = (typeof NOTICE_ARBITRATION_STATES)[number];

export const QUEUE_CIRCUIT_BREAKER_BLOCK_REASONS = [
  'submit_view_drifted',
  'queue_retry_circuit_open',
] as const;
export type QueueCircuitBreakerBlockReason =
  (typeof QUEUE_CIRCUIT_BREAKER_BLOCK_REASONS)[number];

const QUEUE_CIRCUIT_BREAKER_BLOCK_REASON_SET: ReadonlySet<string> = new Set(
  QUEUE_CIRCUIT_BREAKER_BLOCK_REASONS
);

/** 只读识别后端权威本体定义的队列故障熔断阻断码（不复制业务实体，不改后端语义）。 */
export function isQueueCircuitBreakerBlockReason(
  reason: string | null | undefined
): reason is QueueCircuitBreakerBlockReason {
  return typeof reason === 'string' && QUEUE_CIRCUIT_BREAKER_BLOCK_REASON_SET.has(reason);
}

export type IntentErrorCode =
  | 'send_rejected'
  | 'session_not_found'
  | 'session_conflict'
  | 'session_busy'
  | 'terminal_view_drifted'
  | 'submit_unconfirmed'
  | 'session_record_missing'
  | 'startup_auth_or_trust_blocked'
  | 'startup_process_exited'
  | 'startup_onboarding_required'
  | 'startup_modal_blocked'
  | 'startup_single_writer_locked'
  | 'startup_quota_or_billing_blocked'
  | 'startup_not_ready'
  | 'kernel_unavailable'
  | 'server_unavailable'
  | 'network_error'
  | 'reconcile_unconfirmed'
  | 'queue_add_failed'
  | 'queue_delete_failed'
  | 'queue_reorder_failed'
  | 'queue_resume_failed'
  | 'decision_submit_failed'
  | 'unknown_error';

export const RECONCILE_MAX_BATCH_SESSIONS = 30;
export const LEDGER_MAX_SESSIONS = 200;
export const LEDGER_MAX_RECORD_TAILS = 40;
export const LEDGER_MAX_TAIL_RECORDS = 120;
export const MAX_LIVE_MEMORY_RECORDS = 5_000;
export const LEDGER_MAX_BYTES = 30 * 1024 * 1024;
export const LEDGER_TOOL_RESULT_MAX_BYTES = 32 * 1024;
/** 假死连接软阈值（45s）：正常慢后端 5–30s 期间持有存活锁恒定温和展示发送中，超过 45s 开放一键只读核对。 */
export const STALLED_SOFT_THRESHOLD_MS = 45_000;

export const ANSWER_PREFIX = '【answer】';
const ASYNC_CALLBACK_MARKER = '<frago-async-callback';
const RELAY_PREFIX = '【frago team】';

const ALLOWED_INTENT_TRANSITIONS: Record<
  IntentLifecycleState,
  ReadonlySet<IntentLifecycleState>
> = {
  queued_local: new Set([
    'in_flight',
    'accepted_queued',
    'stalled_checkable',
    'settled',
    'superseded_or_aborted',
    'failed',
  ]),
  in_flight: new Set([
    'accepted_queued',
    'stalled_checkable',
    'settled',
    'superseded_or_aborted',
    'failed',
  ]),
  accepted_queued: new Set([
    'stalled_checkable',
    'settled',
    'superseded_or_aborted',
    'failed',
  ]),
  stalled_checkable: new Set([
    'accepted_queued',
    'settled',
    'superseded_or_aborted',
    'failed',
  ]),
  settled: new Set(),
  superseded_or_aborted: new Set(),
  failed: new Set(),
};

export function canTransitionIntentLifecycle(
  from: IntentLifecycleState,
  to: IntentLifecycleState
): boolean {
  return ALLOWED_INTENT_TRANSITIONS[from].has(to);
}

export function getIntentLifecycleState(intent: OptimisticIntent): IntentLifecycleState {
  return intent.lifecycleState ?? 'queued_local';
}

export function isIntentTerminal(intent: OptimisticIntent): boolean {
  return TERMINAL_INTENT_LIFECYCLE_STATES.has(getIntentLifecycleState(intent));
}

export function isIntentActive(intent: OptimisticIntent): boolean {
  return !isIntentTerminal(intent);
}

export function normalizeIntentText(text: string): string {
  return text.replace(/\r\n/g, '\n').trim();
}

export interface SessionWatermark {
  serverBootId: string | null;
  turnSeq: number;
  abortEpoch: number;
  recordMaxSeq: number;
  recordTailId: string | null;
  queueRev: number;
  inboxRev: number;
  dispatchRev: number;
  lastSyncedAt: number;
}

export interface MinimalRecordLike {
  id: string;
  session_id?: string;
  seq: number;
  ts: number;
  kind: string;
  agent_path: string[];
  payload: Record<string, unknown>;
}

export interface MinimalQueueItemLike {
  id: string;
  text: string;
  created_at: number;
  optimistic?: boolean;
}

export interface MinimalInboxLike {
  count: number;
  blocked_reason: string | null;
  items: ReadonlyArray<unknown>;
  inbox_rev?: number;
}

export interface MinimalDispatchesLike {
  dispatch_rev?: number;
  active_count?: number;
  awaiting_decision_count?: number;
  stalled_count?: number;
  awaiting_delivery_count?: number;
  items: ReadonlyArray<Record<string, unknown> | DispatchRunProjection>;
}

export interface AuthoritativeDeltaInput<
  TRecord extends MinimalRecordLike = MinimalRecordLike,
  TQueueItem extends MinimalQueueItemLike = MinimalQueueItemLike,
  TInbox extends MinimalInboxLike = MinimalInboxLike,
  TRuntime = Record<string, unknown>,
> {
  targetSessionId?: string;
  sessionId?: string;
  serverBootId?: string | null;
  nowMs?: number;
  turnSeq?: number;
  abortEpoch?: number;
  queue?: {
    queueRev: number;
    abortEpoch?: number;
    items: TQueueItem[];
    queueSuspended?: boolean;
    blockReason?: string | null;
    effectiveBlockedByCard?: boolean;
    headIsCardAnswer?: boolean;
  };
  inbox?: TInbox & { inboxRev: number };
  dispatches?: MinimalDispatchesLike & { dispatchRev: number };
  records?: {
    items: TRecord[];
    reset?: boolean;
  };
  runtime?: TRuntime;
}

export interface ApplyDeltaOutcome<
  TRecord extends MinimalRecordLike = MinimalRecordLike,
  TQueueItem extends MinimalQueueItemLike = MinimalQueueItemLike,
  TInbox extends MinimalInboxLike = MinimalInboxLike,
  TRuntime = Record<string, unknown>,
> {
  watermark: SessionWatermark;
  bootReset: boolean;
  acceptedSlices: Array<'queue' | 'inbox' | 'dispatches' | 'records' | 'runtime'>;
  rejectedSlices: Array<'queue' | 'inbox' | 'dispatches' | 'records' | 'runtime'>;
  rejectedForeignRecordCount: number;
  rejectedForeignRecordIds: string[];
  rejectedForeignDispatchCount: number;
  queue?: {
    items: TQueueItem[];
    queueSuspended?: boolean;
    blockReason?: string | null;
    effectiveBlockedByCard?: boolean;
    headIsCardAnswer?: boolean;
  };
  inbox?: TInbox;
  dispatches?: SessionDispatchesProjection;
  records?: TRecord[];
  runtime?: TRuntime;
}

export function emptyWatermark(): SessionWatermark {
  return {
    serverBootId: null,
    turnSeq: 0,
    abortEpoch: 0,
    recordMaxSeq: 0,
    recordTailId: null,
    queueRev: 0,
    inboxRev: 0,
    dispatchRev: 0,
    lastSyncedAt: 0,
  };
}

function isNonNegInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0;
}

function isAsyncCallbackText(text: string): boolean {
  return text.includes(ASYNC_CALLBACK_MARKER);
}

function isForeignRecord(record: MinimalRecordLike, targetSessionId?: string): boolean {
  if (!targetSessionId) return false;
  if (typeof record.session_id !== 'string') return false;
  const recSid = record.session_id.trim();
  return recSid.length > 0 && recSid !== targetSessionId;
}

/**
 * 跨会话记录归属隔离纯函数：拒绝任何携带了其它 session_id 的记录进入目标会话窗口或 DOM。
 */
export function filterRecordsForSession<T extends MinimalRecordLike>(
  records: readonly T[],
  targetSessionId?: string | null
): T[] {
  const sid = typeof targetSessionId === 'string' ? targetSessionId.trim() : '';
  if (!sid) return [...records];
  return records.filter((r) => !isForeignRecord(r, sid));
}

/**
 * 契约 1：apply_authoritative_delta
 * 单调版本闸门、跨会话记录归属隔离硬不变量与服务端重启重置门禁（纯函数，绝不让旧 HTTP 回包或异会话增量污染当前投影）。
 */
export function applyAuthoritativeDelta<
  TRecord extends MinimalRecordLike,
  TQueueItem extends MinimalQueueItemLike,
  TInbox extends MinimalInboxLike,
  TRuntime,
>(
  currentWatermark: SessionWatermark,
  currentRecords: readonly TRecord[],
  incoming: AuthoritativeDeltaInput<TRecord, TQueueItem, TInbox, TRuntime>,
  maxMemoryRecords = MAX_LIVE_MEMORY_RECORDS
): ApplyDeltaOutcome<TRecord, TQueueItem, TInbox, TRuntime> {
  const incomingBoot = incoming.serverBootId ?? null;
  const bootReset = Boolean(
    incomingBoot && currentWatermark.serverBootId && incomingBoot !== currentWatermark.serverBootId
  );
  const targetSid = (incoming.targetSessionId ?? incoming.sessionId)?.trim() || undefined;

  const nextWm: SessionWatermark = bootReset
    ? {
        ...emptyWatermark(),
        serverBootId: incomingBoot,
        lastSyncedAt: incoming.nowMs ?? currentWatermark.lastSyncedAt,
      }
    : {
        ...currentWatermark,
        serverBootId: incomingBoot ?? currentWatermark.serverBootId,
        lastSyncedAt: incoming.nowMs ?? currentWatermark.lastSyncedAt,
      };

  const acceptedSlices: Array<'queue' | 'inbox' | 'dispatches' | 'records' | 'runtime'> = [];
  const rejectedSlices: Array<'queue' | 'inbox' | 'dispatches' | 'records' | 'runtime'> = [];
  const rejectedForeignRecordIds: string[] = [];

  const out: ApplyDeltaOutcome<TRecord, TQueueItem, TInbox, TRuntime> = {
    watermark: nextWm,
    bootReset,
    acceptedSlices,
    rejectedSlices,
    rejectedForeignRecordCount: 0,
    rejectedForeignRecordIds,
    rejectedForeignDispatchCount: 0,
  };

  if (incoming.queue) {
    const qRev = incoming.queue.queueRev;
    if (!isNonNegInt(qRev) || (!bootReset && qRev < nextWm.queueRev)) {
      rejectedSlices.push('queue');
    } else {
      const sanitizedItems = incoming.queue.items.filter(
        (it) => typeof it.text !== 'string' || !isAsyncCallbackText(it.text)
      );
      nextWm.queueRev = qRev;
      if (isNonNegInt(incoming.queue.abortEpoch) && incoming.queue.abortEpoch >= nextWm.abortEpoch) {
        nextWm.abortEpoch = incoming.queue.abortEpoch;
      }
      out.queue = {
        items: sanitizedItems,
        queueSuspended: incoming.queue.queueSuspended,
        blockReason: incoming.queue.blockReason,
        effectiveBlockedByCard: incoming.queue.effectiveBlockedByCard,
        headIsCardAnswer: incoming.queue.headIsCardAnswer,
      };
      acceptedSlices.push('queue');
    }
  }

  if (incoming.inbox) {
    const iRev = incoming.inbox.inboxRev;
    if (!isNonNegInt(iRev) || (!bootReset && iRev < nextWm.inboxRev)) {
      rejectedSlices.push('inbox');
    } else {
      nextWm.inboxRev = iRev;
      out.inbox = incoming.inbox;
      acceptedSlices.push('inbox');
    }
  }

  if (incoming.dispatches) {
    const dRev = incoming.dispatches.dispatchRev;
    const prevDispatchRev = isNonNegInt(nextWm.dispatchRev) ? nextWm.dispatchRev : 0;
    if (!isNonNegInt(dRev) || (!bootReset && dRev < prevDispatchRev)) {
      rejectedSlices.push('dispatches');
    } else {
      const normalized = normalizeSessionDispatchesProjection(
        {
          ...incoming.dispatches,
          dispatch_rev: dRev,
        },
        targetSid
      );
      out.rejectedForeignDispatchCount = normalized.rejectedForeignCount;
      const allForeign =
        incoming.dispatches.items.length > 0 && normalized.projection.items.length === 0 && normalized.rejectedForeignCount > 0;
      if (allForeign && !bootReset) {
        rejectedSlices.push('dispatches');
      } else {
        nextWm.dispatchRev = dRev;
        out.dispatches = normalized.projection;
        acceptedSlices.push('dispatches');
      }
    }
  }

  if (incoming.records) {
    const validIncoming: TRecord[] = [];
    for (const r of incoming.records.items) {
      if (isForeignRecord(r, targetSid)) {
        rejectedForeignRecordIds.push(r.id);
      } else {
        validIncoming.push(r);
      }
    }
    out.rejectedForeignRecordCount = rejectedForeignRecordIds.length;

    const allIncomingRejectedAsForeign =
      incoming.records.items.length > 0 && validIncoming.length === 0;

    if (allIncomingRejectedAsForeign && !incoming.records.reset && !bootReset) {
      rejectedSlices.push('records');
    } else {
      const rawBase = bootReset || incoming.records.reset ? [] : currentRecords;
      const byId = new Map<string, TRecord>();
      for (const r of rawBase) {
        if (!isForeignRecord(r, targetSid)) {
          byId.set(r.id, r);
        }
      }
      for (const r of validIncoming) {
        byId.set(r.id, r);
      }
      const merged = [...byId.values()].sort((a, b) => a.seq - b.seq);
      const trimmed = merged.length > maxMemoryRecords ? merged.slice(-maxMemoryRecords) : merged;
      const maxSeq = trimmed.length > 0 ? trimmed[trimmed.length - 1].seq : 0;
      const tailId = trimmed.length > 0 ? trimmed[trimmed.length - 1].id : null;
      if (!bootReset && !incoming.records.reset && maxSeq < nextWm.recordMaxSeq) {
        rejectedSlices.push('records');
      } else {
        nextWm.recordMaxSeq = maxSeq;
        nextWm.recordTailId = tailId;
        out.records = trimmed;
        acceptedSlices.push('records');
      }
    }
  }

  if (incoming.runtime !== undefined) {
    const incTurn = isNonNegInt(incoming.turnSeq) ? incoming.turnSeq : nextWm.turnSeq;
    const incEpoch = isNonNegInt(incoming.abortEpoch) ? incoming.abortEpoch : nextWm.abortEpoch;
    if (!bootReset && (incTurn < nextWm.turnSeq || incEpoch < nextWm.abortEpoch)) {
      rejectedSlices.push('runtime');
    } else {
      nextWm.turnSeq = incTurn;
      nextWm.abortEpoch = incEpoch;
      out.runtime = incoming.runtime;
      acceptedSlices.push('runtime');
    }
  }

  return out;
}

export type OptimisticIntentKind =
  | 'outbound'
  | 'queue_add'
  | 'queue_delete'
  | 'queue_reorder'
  | 'queue_resume'
  | 'decision_answer';

export interface OptimisticIntent {
  clientIntentId: string;
  sessionId: string;
  kind: OptimisticIntentKind;
  text: string;
  lifecycleState?: IntentLifecycleState;
  baselineRecordMaxSeq?: number;
  baselineAbortEpoch?: number;
  baselineServerBootId?: string | null;
  acceptedQueueItemId?: string;
  errorCode?: IntentErrorCode | null;
  targetItemId?: string;
  reorderedItemIds?: string[];
  recordId?: string;
  source?: 'card' | 'modal' | 'composer' | 'recipe_overlay';
  skills?: string[];
  employees?: string[];
  attachments?: number;
  createdAt: number;
  updatedAt?: number;
}

export type OptimisticIntentAction =
  | { type: 'add'; intent: OptimisticIntent }
  | {
      type: 'transition';
      clientIntentId: string;
      to: IntentLifecycleState;
      nowMs: number;
      acceptedQueueItemId?: string;
      errorCode?: IntentErrorCode | null;
      recordId?: string;
    }
  | { type: 'ack'; clientIntentId: string; nowMs?: number }
  | { type: 'ack_by_target'; kind: OptimisticIntentKind; targetItemId: string; nowMs?: number }
  | { type: 'dismiss_failed'; sessionId?: string; clientIntentId?: string }
  | { type: 'prune_terminal'; maxRetained?: number; olderThanMs?: number; nowMs?: number }
  | { type: 'clear_session'; sessionId: string }
  | {
      type: 'sweep_stalled';
      nowMs: number;
      aliveIntentIds: ReadonlySet<string> | readonly string[];
      stallThresholdMs?: number;
    }
  | {
      type: 'abort_epoch_advanced';
      sessionId: string;
      abortEpoch: number;
      nowMs: number;
    }
  | {
      type: 'supersede_decision_answers';
      sessionId: string;
      nowMs: number;
      excludeClientIntentId?: string;
    };

export interface OptimisticIntentOutcome {
  intents: OptimisticIntent[];
  timedOut: OptimisticIntent[];
  stalled: OptimisticIntent[];
  orphaned: OptimisticIntent[];
  superseded: OptimisticIntent[];
  rejectedClientIntentIds: string[];
}

function emptyIntentOutcome(intents: OptimisticIntent[]): OptimisticIntentOutcome {
  return {
    intents,
    timedOut: [],
    stalled: [],
    orphaned: [],
    superseded: [],
    rejectedClientIntentIds: [],
  };
}

/**
 * 契约 2：submit_optimistic_intent
 * 隔离管理慢后端在途意图单调生命周期（终态严格不可逆、存活锁保护慢后端、45s 软阈值、主动中断、刷新冷接续、多标签页替代）。
 */
export function submitOptimisticIntent(
  current: readonly OptimisticIntent[],
  action: OptimisticIntentAction
): OptimisticIntentOutcome {
  if (action.type === 'add') {
    const { intent } = action;
    if (
      !intent.clientIntentId.trim() ||
      !intent.sessionId.trim() ||
      !Number.isFinite(intent.createdAt)
    ) {
      throw new Error(
        'Invalid OptimisticIntent: clientIntentId, sessionId, and createdAt are required.'
      );
    }
    const existing = current.find((it) => it.clientIntentId === intent.clientIntentId);
    if (existing && isIntentTerminal(existing)) {
      return {
        ...emptyIntentOutcome([...current]),
        rejectedClientIntentIds: [intent.clientIntentId],
      };
    }
    const normalized: OptimisticIntent = {
      ...intent,
      lifecycleState: intent.lifecycleState ?? 'queued_local',
      updatedAt: intent.updatedAt ?? intent.createdAt,
    };
    const filtered = current.filter((it) => it.clientIntentId !== intent.clientIntentId);
    return emptyIntentOutcome([...filtered, normalized]);
  }

  if (action.type === 'transition') {
    const idx = current.findIndex((it) => it.clientIntentId === action.clientIntentId);
    if (idx < 0) {
      return {
        ...emptyIntentOutcome([...current]),
        rejectedClientIntentIds: [action.clientIntentId],
      };
    }
    const target = current[idx];
    const from = getIntentLifecycleState(target);
    if (from === action.to) {
      return emptyIntentOutcome([...current]);
    }
    if (!canTransitionIntentLifecycle(from, action.to)) {
      return {
        ...emptyIntentOutcome([...current]),
        rejectedClientIntentIds: [action.clientIntentId],
      };
    }
    const updated: OptimisticIntent = {
      ...target,
      lifecycleState: action.to,
      updatedAt: action.nowMs,
      acceptedQueueItemId: action.acceptedQueueItemId ?? target.acceptedQueueItemId,
      recordId: action.recordId ?? target.recordId,
      errorCode:
        action.to === 'failed'
          ? (action.errorCode ?? target.errorCode ?? 'unknown_error')
          : action.errorCode !== undefined
            ? action.errorCode
            : target.errorCode,
    };
    const next = [...current];
    next[idx] = updated;
    const outcome = emptyIntentOutcome(next);
    if (action.to === 'stalled_checkable') outcome.stalled.push(updated);
    if (action.to === 'superseded_or_aborted') outcome.superseded.push(updated);
    return outcome;
  }

  if (action.type === 'ack') {
    return emptyIntentOutcome(
      current.filter((it) => it.clientIntentId !== action.clientIntentId)
    );
  }

  if (action.type === 'ack_by_target') {
    return emptyIntentOutcome(
      current.filter(
        (it) => !(it.kind === action.kind && it.targetItemId === action.targetItemId)
      )
    );
  }

  if (action.type === 'dismiss_failed') {
    return emptyIntentOutcome(
      current.filter((it) => {
        if (getIntentLifecycleState(it) !== 'failed') return true;
        if (action.clientIntentId && it.clientIntentId !== action.clientIntentId) return true;
        if (action.sessionId && it.sessionId !== action.sessionId) return true;
        return false;
      })
    );
  }

  if (action.type === 'prune_terminal') {
    const maxRetained = Math.max(0, action.maxRetained ?? 24);
    const nowMs = action.nowMs ?? 0;
    const olderThanMs = action.olderThanMs ?? Number.POSITIVE_INFINITY;
    const activeOrFailed: OptimisticIntent[] = [];
    const settledOrSuperseded: OptimisticIntent[] = [];
    for (const it of current) {
      const state = getIntentLifecycleState(it);
      if (state === 'settled' || state === 'superseded_or_aborted') {
        const updated = it.updatedAt ?? it.createdAt;
        if (nowMs > 0 && nowMs - updated > olderThanMs) continue;
        settledOrSuperseded.push(it);
      } else {
        activeOrFailed.push(it);
      }
    }
    const keptTombstones =
      settledOrSuperseded.length > maxRetained
        ? settledOrSuperseded.slice(-maxRetained)
        : settledOrSuperseded;
    return emptyIntentOutcome([...activeOrFailed, ...keptTombstones]);
  }

  if (action.type === 'clear_session') {
    return emptyIntentOutcome(current.filter((it) => it.sessionId !== action.sessionId));
  }

  if (action.type === 'sweep_stalled') {
    const threshold = action.stallThresholdMs ?? STALLED_SOFT_THRESHOLD_MS;
    const aliveSet =
      action.aliveIntentIds instanceof Set
        ? action.aliveIntentIds
        : new Set(action.aliveIntentIds);
    const next: OptimisticIntent[] = [];
    const stalled: OptimisticIntent[] = [];
    const orphaned: OptimisticIntent[] = [];

    for (const it of current) {
      const state = getIntentLifecycleState(it);
      if (TERMINAL_INTENT_LIFECYCLE_STATES.has(state)) {
        next.push(it);
        continue;
      }
      // 已明确进入服务端人工队列的意图不再按 HTTP 假死处理，由 queue_rev 与记录流驱动核销
      if (state === 'accepted_queued') {
        next.push(it);
        continue;
      }
      const alive = aliveSet.has(it.clientIntentId);
      if (!alive) {
        orphaned.push(it);
        next.push(it);
        continue;
      }
      if (action.nowMs - it.createdAt >= threshold && state !== 'stalled_checkable') {
        const updated: OptimisticIntent = {
          ...it,
          lifecycleState: 'stalled_checkable',
          updatedAt: action.nowMs,
        };
        stalled.push(updated);
        next.push(updated);
      } else {
        next.push(it);
      }
    }
    return {
      intents: next,
      timedOut: [],
      stalled,
      orphaned,
      superseded: [],
      rejectedClientIntentIds: [],
    };
  }

  if (action.type === 'abort_epoch_advanced') {
    const next: OptimisticIntent[] = [];
    const superseded: OptimisticIntent[] = [];
    for (const it of current) {
      const state = getIntentLifecycleState(it);
      const shouldAbort =
        it.sessionId === action.sessionId &&
        !TERMINAL_INTENT_LIFECYCLE_STATES.has(state) &&
        (it.kind === 'outbound' || it.kind === 'decision_answer') &&
        (it.baselineAbortEpoch ?? 0) < action.abortEpoch;
      if (shouldAbort) {
        const updated: OptimisticIntent = {
          ...it,
          lifecycleState: 'superseded_or_aborted',
          updatedAt: action.nowMs,
        };
        superseded.push(updated);
        next.push(updated);
      } else {
        next.push(it);
      }
    }
    return {
      intents: next,
      timedOut: [],
      stalled: [],
      orphaned: [],
      superseded,
      rejectedClientIntentIds: [],
    };
  }

  if (action.type === 'supersede_decision_answers') {
    const next: OptimisticIntent[] = [];
    const superseded: OptimisticIntent[] = [];
    for (const it of current) {
      const state = getIntentLifecycleState(it);
      const shouldSupersede =
        it.sessionId === action.sessionId &&
        it.kind === 'decision_answer' &&
        !TERMINAL_INTENT_LIFECYCLE_STATES.has(state) &&
        it.clientIntentId !== action.excludeClientIntentId;
      if (shouldSupersede) {
        const updated: OptimisticIntent = {
          ...it,
          lifecycleState: 'superseded_or_aborted',
          updatedAt: action.nowMs,
        };
        superseded.push(updated);
        next.push(updated);
      } else {
        next.push(it);
      }
    }
    return {
      intents: next,
      timedOut: [],
      stalled: [],
      orphaned: [],
      superseded,
      rejectedClientIntentIds: [],
    };
  }

  return emptyIntentOutcome([...current]);
}

export type ReadOnlyReconcileCheckResult =
  | 'settled'
  | 'confirmed_missing'
  | 'reconcile_offline';

/**
 * R3-C2 一键只读核对三态落点纯函数：
 * 1. settled -> 转终态 settled 静默收口；
 * 2. confirmed_missing -> 转终态 failed (reconcile_unconfirmed)，保留草稿/解锁拍板卡；
 * 3. reconcile_offline -> 严禁谎报失败，维持当前态并由调用方升格 P2 offline_reconciling。
 */
export function applyReadOnlyReconcileCheckOutcome(
  current: readonly OptimisticIntent[],
  clientIntentIds: readonly string[],
  result: ReadOnlyReconcileCheckResult,
  nowMs: number
): {
  intents: OptimisticIntent[];
  escalateOfflineReconciling: boolean;
  rejectedClientIntentIds: string[];
} {
  if (result === 'reconcile_offline') {
    return {
      intents: [...current],
      escalateOfflineReconciling: true,
      rejectedClientIntentIds: [],
    };
  }
  let intents = [...current];
  const rejectedClientIntentIds: string[] = [];
  const targetState: IntentLifecycleState = result === 'settled' ? 'settled' : 'failed';
  for (const id of clientIntentIds) {
    const step = submitOptimisticIntent(intents, {
      type: 'transition',
      clientIntentId: id,
      to: targetState,
      nowMs,
      errorCode: result === 'confirmed_missing' ? 'reconcile_unconfirmed' : undefined,
    });
    intents = step.intents;
    rejectedClientIntentIds.push(...step.rejectedClientIntentIds);
  }
  return {
    intents,
    escalateOfflineReconciling: false,
    rejectedClientIntentIds,
  };
}

const LEADING_EMPLOYEE_BLOCK_RE =
  /^[ \t\r\n]*<frago-employee\s+[^>]*>[\s\S]*?<\/frago-employee>[ \t\r\n]*/;
const LEADING_SKILL_BLOCK_RE =
  /^[ \t\r\n]*<must-use-skill\s+[^>]*>[\s\S]*?<\/must-use-skill>[ \t\r\n]*/;
const LEADING_CALLBACK_BATCH_OPEN_RE = /^<frago-async-callbacks(?:\s+[^>]*)?>/i;
const LEADING_CALLBACK_SINGLE_OPEN_RE = /^<frago-async-callback(?:\s+[^>]*)?>/i;
const LEADING_STRAY_CALLBACK_CLOSE_RE =
  /^[ \t\r\n]*(?:<\/frago-async-callbacks?>[ \t\r\n]*)+/i;
const CALLBACK_FENCE_LINE_RE = /^[ \t]*(`{3,}|~{3,})/;

function skipInlineBackticks(line: string, start: number): number {
  let runEnd = start;
  while (runEnd < line.length && line[runEnd] === '`') runEnd += 1;
  const runLen = runEnd - start;
  let idx = runEnd;
  while (idx < line.length) {
    if (line[idx] === '`') {
      let closeEnd = idx;
      while (closeEnd < line.length && line[closeEnd] === '`') closeEnd += 1;
      if (closeEnd - idx === runLen) return closeEnd;
      idx = closeEnd;
    } else {
      idx += 1;
    }
  }
  return -1;
}

function findLeadingCallbackClosingTag(
  text: string,
  contentStart: number,
  tagName: 'frago-async-callbacks' | 'frago-async-callback'
): { closeStart: number; closeEnd: number } | null {
  const openPrefix = `<${tagName}`;
  const closeTag = `</${tagName}>`;
  let pos = contentStart;
  let fenceChar = '';
  let fenceLen = 0;
  let depth = 1;

  while (pos < text.length) {
    const nl = text.indexOf('\n', pos);
    const lineEnd = nl === -1 ? text.length : nl;
    const rawLine = text.slice(pos, lineEnd);
    const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;

    const fm = CALLBACK_FENCE_LINE_RE.exec(line);
    if (fm) {
      const marker = fm[1];
      if (!fenceChar) {
        fenceChar = marker[0];
        fenceLen = marker.length;
      } else if (marker[0] === fenceChar && marker.length >= fenceLen) {
        fenceChar = '';
        fenceLen = 0;
      }
      pos = nl === -1 ? text.length : nl + 1;
      continue;
    }

    if (!fenceChar) {
      const lower = line.toLowerCase();
      let col = 0;
      while (col < line.length) {
        if (line[col] === '`') {
          const nextCol = skipInlineBackticks(line, col);
          if (nextCol !== -1) {
            col = nextCol;
            continue;
          }
        }
        if (lower.startsWith(openPrefix, col)) {
          const after = line[col + openPrefix.length];
          if (after === '>' || after === ' ' || after === '\t' || after === '\r' || after === undefined) {
            const gt = line.indexOf('>', col + openPrefix.length);
            if (gt !== -1) {
              depth += 1;
              col = gt + 1;
              continue;
            }
          }
        }
        if (lower.startsWith(closeTag, col)) {
          depth -= 1;
          if (depth === 0) {
            return {
              closeStart: pos + col,
              closeEnd: pos + col + closeTag.length,
            };
          }
          col += closeTag.length;
          continue;
        }
        col += 1;
      }
    }
    pos = nl === -1 ? text.length : nl + 1;
  }

  return null;
}

function stripLeadingAsyncCallbackBlocks(rawText: string): {
  text: string;
  strippedCount: number;
} {
  let cursor = 0;
  let strippedCount = 0;
  const len = rawText.length;

  while (cursor < len) {
    let ws = cursor;
    while (ws < len && /\s/.test(rawText[ws])) ws += 1;
    const slice = rawText.slice(ws);

    const batchOpen = LEADING_CALLBACK_BATCH_OPEN_RE.exec(slice);
    if (batchOpen) {
      const contentStart = ws + batchOpen[0].length;
      const close = findLeadingCallbackClosingTag(rawText, contentStart, 'frago-async-callbacks');
      strippedCount += 1;
      cursor = close ? close.closeEnd : len;
      const stray = LEADING_STRAY_CALLBACK_CLOSE_RE.exec(rawText.slice(cursor));
      if (stray) cursor += stray[0].length;
      continue;
    }

    const singleOpen = LEADING_CALLBACK_SINGLE_OPEN_RE.exec(slice);
    if (singleOpen) {
      const contentStart = ws + singleOpen[0].length;
      const close = findLeadingCallbackClosingTag(rawText, contentStart, 'frago-async-callback');
      strippedCount += 1;
      cursor = close ? close.closeEnd : len;
      const stray = LEADING_STRAY_CALLBACK_CLOSE_RE.exec(rawText.slice(cursor));
      if (stray) cursor += stray[0].length;
      continue;
    }

    break;
  }

  if (strippedCount === 0) {
    return { text: rawText, strippedCount: 0 };
  }
  const remaining = rawText.slice(cursor).replace(/^(?:[ \t]*\r?\n)+|^[ \t]+/, '');
  return { text: remaining, strippedCount };
}

/**
 * 全站唯一人类回复正文提取纯函数（收口 useDecisionCards.humanReplyText 与 ontology/runtime.extractHumanReplyText）：
 * 1. 循环剥离全部前导 `<frago-employee>`、`<must-use-skill>`、`<frago-async-callback(s)>` 块；
 * 2. 若仅包含异步回调块而无剩余正文，返回 null；
 * 3. 对剥离后的有效正文检测 `【frago team】` 中继前缀，命中则返回 null；
 * 4. 返回剥离后的纯人话正文。
 */
export function extractHumanReplyText(record: MinimalRecordLike): string | null {
  if (record.agent_path.length > 0) return null;
  const p = record.payload;
  let text: unknown = null;
  if (record.kind === 'user.say') {
    if (typeof p.command === 'string' && p.command) return null;
    text = p.text;
  } else if (record.kind === 'context.inject' && p.channel === 'queued_command') {
    text = p.body;
  }
  if (typeof text !== 'string' || !text.trim()) return null;

  let current = text;
  let totalCallbacks = 0;
  for (let pass = 0; pass < 6; pass += 1) {
    let progressed = false;
    const empMatch = LEADING_EMPLOYEE_BLOCK_RE.exec(current);
    if (empMatch) {
      current = current.slice(empMatch[0].length);
      progressed = true;
    }
    const skillMatch = LEADING_SKILL_BLOCK_RE.exec(current);
    if (skillMatch) {
      current = current.slice(skillMatch[0].length);
      progressed = true;
    }
    const cbRes = stripLeadingAsyncCallbackBlocks(current);
    if (cbRes.strippedCount > 0) {
      totalCallbacks += cbRes.strippedCount;
      current = cbRes.text;
      progressed = true;
    }
    if (!progressed) break;
  }

  if (totalCallbacks > 0 && !current.trim()) return null;
  const effective = current.trim() ? current : text;
  if (effective.trimStart().startsWith(RELAY_PREFIX)) return null;
  return effective;
}

function extractSlashCommandText(record: MinimalRecordLike): string | null {
  if (record.agent_path.length > 0) return null;
  if (record.kind === 'user.say' && typeof record.payload.command === 'string' && record.payload.command) {
    const raw = typeof record.payload.text === 'string' && record.payload.text.trim()
      ? record.payload.text
      : record.payload.command;
    return raw;
  }
  return null;
}

function canHostDecisionCard(record: MinimalRecordLike): boolean {
  if (record.agent_path.length > 0) return false;
  if (record.kind === 'agent.say') return true;
  if (record.kind === 'tool.result' && record.payload.status !== 'error') {
    const body = typeof record.payload.body === 'string' ? record.payload.body : '';
    return body.includes('"frago_ui_component"');
  }
  return false;
}

function directIntentMatchesRecordText(intent: OptimisticIntent, recordText: string): boolean {
  const recNorm = normalizeIntentText(recordText);
  const intentNorm = normalizeIntentText(intent.text);
  if (!intentNorm) {
    // 纯附件消息：记录文本可能含附件占位块，只要存在附件标记即视作候选
    return Boolean(intent.attachments && intent.attachments > 0 && recNorm.length > 0);
  }
  if (recNorm === intentNorm) return true;
  if (intent.kind === 'decision_answer') {
    const strippedIntent = intentNorm.startsWith(ANSWER_PREFIX)
      ? intentNorm
      : `${ANSWER_PREFIX}${intentNorm}`;
    if (recNorm === strippedIntent) return true;
  }
  // 附带附件或 skill 注入前缀时，记录流正文仍包含规范化原句
  if (
    (intent.attachments && intent.attachments > 0) ||
    (intent.skills && intent.skills.length > 0) ||
    (intent.employees && intent.employees.length > 0)
  ) {
    return recNorm.includes(intentNorm);
  }
  return false;
}

export interface CausalReconcileInput {
  records: readonly MinimalRecordLike[];
  queueItems: readonly MinimalQueueItemLike[];
  optimisticIntents: readonly OptimisticIntent[];
  hasPendingCard: boolean;
  lastObservedUserSeq: number;
  serverBootId?: string | null;
  abortEpoch?: number;
  /** 权威队列是否已至少同步加载过一次：用于识别直发转排队（accepted_queued）条目被人工撤销后的清理。 */
  queueLoaded?: boolean;
}

export interface CausalReconcileResult {
  headIsCardAnswer: boolean;
  effectiveBlockedByCard: boolean;
  needsQueueReconcile: boolean;
  latestUserSeq: number;
  matchedQueueItemIds: string[];
  matchedIntentIds: string[];
  matchedRecordByIntentId: Record<string, { id: string; seq: number; ts: number }>;
  supersededIntentIds: string[];
  needsReconcileIntentIds: string[];
  unansweredHostIds: string[];
  pendingDecisionAnswer: { text: string; at: number } | null;
}

/**
 * 契约 3：reconcile_causal_invariant
 * 跨切片因果核销纯函数：
 * 1. 人工队列通道：以服务端 item_id + 单调 queue_rev 精确核销；
 * 2. 直发与拍板通道（R3-C3）：必须满足 record.seq > intent.baselineRecordMaxSeq 且同文 FIFO 一对一核销；
 * 3. 识别 abort_epoch 推进或他处已答导致的 supersededIntentIds，以及 server_boot_id 变更导致的重对账候选；
 * 4. 队列队首为【answer】放行卡片阻塞，并单源派生未决卡片锁态。
 */
export function reconcileCausalInvariant(input: CausalReconcileInput): CausalReconcileResult {
  const {
    records,
    queueItems,
    optimisticIntents,
    hasPendingCard,
    lastObservedUserSeq,
    serverBootId,
    abortEpoch,
    queueLoaded = false,
  } = input;

  let latestUserSeq = 0;
  const allHumanReplies: Array<{ id: string; seq: number; ts: number; text: string }> = [];
  const allSlashReplies: Array<{ id: string; seq: number; ts: number; text: string }> = [];
  const waitingHosts = new Set<string>();

  for (const r of records) {
    if (canHostDecisionCard(r)) {
      waitingHosts.add(r.id);
    } else {
      const slash = extractSlashCommandText(r);
      if (slash !== null) {
        allSlashReplies.push({ id: r.id, seq: r.seq, ts: r.ts, text: slash });
        continue;
      }
      const reply = extractHumanReplyText(r);
      if (reply !== null) {
        if (r.seq > latestUserSeq) latestUserSeq = r.seq;
        allHumanReplies.push({ id: r.id, seq: r.seq, ts: r.ts, text: reply.trim() });
        waitingHosts.clear();
      }
    }
  }

  const head = queueItems[0];
  const headIsCardAnswer = Boolean(
    head && typeof head.text === 'string' && head.text.trimStart().startsWith(ANSWER_PREFIX)
  );
  const effectiveBlockedByCard = hasPendingCard && !headIsCardAnswer;

  const matchedQueueItemIds: string[] = [];
  if (queueItems.length > 0 && allHumanReplies.length > 0) {
    const tailReplies = allHumanReplies.slice(-6);
    for (const q of queueItems) {
      const qNorm = normalizeIntentText(q.text);
      if (!qNorm) continue;
      const matched = tailReplies.some((rep) => {
        const tsMatches = q.optimistic
          ? rep.ts >= q.created_at
          : rep.ts + 1_000 >= q.created_at;
        return tsMatches && (rep.text === qNorm || rep.text.includes(qNorm));
      });
      if (matched) matchedQueueItemIds.push(q.id);
    }
  }

  const needsQueueReconcile =
    queueItems.length > 0 &&
    (latestUserSeq > lastObservedUserSeq || matchedQueueItemIds.length > 0);

  // 分通道意图核销（严格 FIFO 一对一）
  const activeIntents = optimisticIntents
    .filter(isIntentActive)
    .slice()
    .sort((a, b) => a.createdAt - b.createdAt);

  const matchedIntentIds: string[] = [];
  const matchedRecordByIntentId: Record<string, { id: string; seq: number; ts: number }> = {};
  const supersededIntentIds: string[] = [];
  const needsReconcileIntentIds: string[] = [];

  const consumedRecordSeqs = new Set<number>();
  const consumedQueueIds = new Set<string>();
  const authoritativeQueueItems = queueItems.filter((q) => !q.optimistic);
  const authoritativeQueueIdSet = new Set(authoritativeQueueItems.map((q) => q.id));

  const candidateDirectReplies = [...allHumanReplies, ...allSlashReplies].sort(
    (a, b) => a.seq - b.seq
  );

  for (const intent of activeIntents) {
    // 边界 2：用户主动中断（abort_epoch 推进）
    if (
      typeof abortEpoch === 'number' &&
      (intent.kind === 'outbound' || intent.kind === 'decision_answer') &&
      abortEpoch > (intent.baselineAbortEpoch ?? 0)
    ) {
      supersededIntentIds.push(intent.clientIntentId);
      continue;
    }

    // 边界 5：服务实例重启（server_boot_id 变更）需触发只读重对账
    if (
      serverBootId &&
      intent.baselineServerBootId &&
      intent.baselineServerBootId !== serverBootId
    ) {
      needsReconcileIntentIds.push(intent.clientIntentId);
    }

    if (intent.kind === 'queue_add') {
      const exactId = intent.acceptedQueueItemId ?? intent.targetItemId;
      if (exactId && authoritativeQueueIdSet.has(exactId) && !consumedQueueIds.has(exactId)) {
        consumedQueueIds.add(exactId);
        matchedIntentIds.push(intent.clientIntentId);
        continue;
      }
      const norm = normalizeIntentText(intent.text);
      const qMatch = authoritativeQueueItems.find(
        (q) =>
          !consumedQueueIds.has(q.id) &&
          normalizeIntentText(q.text) === norm &&
          q.created_at + 5_000 >= intent.createdAt
      );
      if (qMatch) {
        consumedQueueIds.add(qMatch.id);
        matchedIntentIds.push(intent.clientIntentId);
      }
      continue;
    }

    if (intent.kind === 'queue_delete') {
      if (intent.targetItemId && !authoritativeQueueIdSet.has(intent.targetItemId)) {
        matchedIntentIds.push(intent.clientIntentId);
      }
      continue;
    }

    if (intent.kind === 'queue_resume' || intent.kind === 'queue_reorder') {
      continue;
    }

    // 直发与拍板通道：R3-C3 强制 record.seq > baselineRecordMaxSeq 且 FIFO 一对一核销
    const baselineSeq = intent.baselineRecordMaxSeq ?? 0;
    const hit = candidateDirectReplies.find(
      (rep) =>
        !consumedRecordSeqs.has(rep.seq) &&
        rep.seq > baselineSeq &&
        directIntentMatchesRecordText(intent, rep.text)
    );
    if (hit) {
      consumedRecordSeqs.add(hit.seq);
      matchedIntentIds.push(intent.clientIntentId);
      matchedRecordByIntentId[intent.clientIntentId] = {
        id: hit.id,
        seq: hit.seq,
        ts: hit.ts,
      };
      continue;
    }

    // 直发转排队（accepted_queued）：若权威队列已加载且绑定的 acceptedQueueItemId 已被人工撤销移除，
    // 则自动收口为 superseded_or_aborted，杜绝永久残留僵尸信封与无限对账（P1-5）。
    if (
      intent.kind === 'outbound' &&
      getIntentLifecycleState(intent) === 'accepted_queued' &&
      intent.acceptedQueueItemId &&
      queueLoaded &&
      !authoritativeQueueIdSet.has(intent.acceptedQueueItemId)
    ) {
      supersededIntentIds.push(intent.clientIntentId);
      continue;
    }

    // 拍板答复被后端转入队列（队首或队中已出现对应 item_id 或同文【answer】）
    if (intent.kind === 'decision_answer') {
      const exactQueueId = intent.acceptedQueueItemId;
      if (exactQueueId && authoritativeQueueIdSet.has(exactQueueId)) {
        matchedIntentIds.push(intent.clientIntentId);
        continue;
      }
      // 边界 4：卡片已在他处/另一标签页答复关闭且未匹配到本意图自身记录
      if (!hasPendingCard && waitingHosts.size === 0 && latestUserSeq > baselineSeq) {
        supersededIntentIds.push(intent.clientIntentId);
      }
    }
  }

  let pendingDecisionAnswer: { text: string; at: number } | null = null;
  const matchedSet = new Set(matchedIntentIds);
  const supersededSet = new Set(supersededIntentIds);
  const optAnswer = activeIntents.find(
    (it) =>
      it.kind === 'decision_answer' &&
      !matchedSet.has(it.clientIntentId) &&
      !supersededSet.has(it.clientIntentId)
  );
  if (optAnswer) {
    pendingDecisionAnswer = { text: optAnswer.text, at: optAnswer.createdAt };
  } else {
    const queuedAns = queueItems.find(
      (it) => typeof it.text === 'string' && it.text.trimStart().startsWith(ANSWER_PREFIX)
    );
    if (queuedAns) {
      pendingDecisionAnswer = {
        text: queuedAns.text.trimStart(),
        at: queuedAns.created_at,
      };
    }
  }

  return {
    headIsCardAnswer,
    effectiveBlockedByCard,
    needsQueueReconcile,
    latestUserSeq,
    matchedQueueItemIds,
    matchedIntentIds,
    matchedRecordByIntentId,
    supersededIntentIds,
    needsReconcileIntentIds,
    unansweredHostIds: [...waitingHosts],
    pendingDecisionAnswer,
  };
}

export interface NoticeArbitrationInput {
  intents: readonly OptimisticIntent[];
  wsConnected: boolean;
  wsReconciling: boolean;
  reconcileOffline?: boolean;
  effectiveBlockedByCard: boolean;
  hasActiveDecisionAnswer: boolean;
  checkingStalled: boolean;
}

export interface NoticeArbitrationDecision {
  state: NoticeArbitrationState;
  /** ComposerNotice 渲染档位：P5 delivering 与 P6 idle 严禁占 ComposerNotice 槽位（R3-C1）。 */
  composerSlot: 'error' | 'plain' | 'none';
  /** 是否压过输入区既有分支会话通知（branchNotice）：仅 P1 failed 与 P2 offline_reconciling 为 true（R3-C1）。 */
  overridesBranchNotice: boolean;
  failedIntentId: string | null;
  failedIntentKind: OptimisticIntentKind | null;
  errorCode: IntentErrorCode | null;
  stalledIntentIds: string[];
  checkingStalled: boolean;
  deliveringCount: number;
}

/**
 * 六级互斥提示仲裁纯函数（arbitrate_workbench_notice · R3-C1 / R3-C2 / R3-C5）：
 * P1 failed > P2 offline_reconciling > P3 decision_blocked > P4 stalled_checkable > P5 delivering > P6 idle。
 * 严禁返回任何 UI 文案字符串；仅输出结构化裁决枚举与元数据，由展示边界做双语大白话映射。
 */
export function arbitrateWorkbenchNotice(
  input: NoticeArbitrationInput
): NoticeArbitrationDecision {
  const failedIntents: OptimisticIntent[] = [];
  const stalledIntents: OptimisticIntent[] = [];
  const deliveringIntents: OptimisticIntent[] = [];

  for (const it of input.intents) {
    const state = getIntentLifecycleState(it);
    if (state === 'failed') {
      failedIntents.push(it);
    } else if (state === 'stalled_checkable') {
      stalledIntents.push(it);
    } else if (state === 'queued_local' || state === 'in_flight') {
      deliveringIntents.push(it);
    }
  }

  // P1: 明确失败
  if (failedIntents.length > 0) {
    const latest = failedIntents[failedIntents.length - 1];
    return {
      state: 'failed',
      composerSlot: 'error',
      overridesBranchNotice: true,
      failedIntentId: latest.clientIntentId,
      failedIntentKind: latest.kind,
      errorCode: latest.errorCode ?? 'unknown_error',
      stalledIntentIds: [],
      checkingStalled: false,
      deliveringCount: deliveringIntents.length,
    };
  }

  // P2: 断线重连或只读核对断连
  if (!input.wsConnected || input.wsReconciling || input.reconcileOffline) {
    return {
      state: 'offline_reconciling',
      composerSlot: 'plain',
      overridesBranchNotice: true,
      failedIntentId: null,
      failedIntentKind: null,
      errorCode: null,
      stalledIntentIds: [],
      checkingStalled: false,
      deliveringCount: deliveringIntents.length,
    };
  }

  // P3: 待拍板阻塞（存在未作答决策卡且无在途拍板答复）
  if (input.effectiveBlockedByCard && !input.hasActiveDecisionAnswer) {
    return {
      state: 'decision_blocked',
      composerSlot: 'plain',
      overridesBranchNotice: false,
      failedIntentId: null,
      failedIntentKind: null,
      errorCode: null,
      stalledIntentIds: [],
      checkingStalled: false,
      deliveringCount: deliveringIntents.length,
    };
  }

  // P4: 长耗时可核对（>= 45s 未落盘，开放只读核对出口）
  if (stalledIntents.length > 0) {
    return {
      state: 'stalled_checkable',
      composerSlot: 'plain',
      overridesBranchNotice: false,
      failedIntentId: null,
      failedIntentKind: null,
      errorCode: null,
      stalledIntentIds: stalledIntents.map((it) => it.clientIntentId),
      checkingStalled: input.checkingStalled,
      deliveringCount: deliveringIntents.length,
    };
  }

  // P5: 正常投递中（仅走既有发送信封容器，严禁在 ComposerNotice 叠出第二条文案）
  if (deliveringIntents.length > 0) {
    return {
      state: 'delivering',
      composerSlot: 'none',
      overridesBranchNotice: false,
      failedIntentId: null,
      failedIntentKind: null,
      errorCode: null,
      stalledIntentIds: [],
      checkingStalled: false,
      deliveringCount: deliveringIntents.length,
    };
  }

  // P6: 静默空闲
  return {
    state: 'idle',
    composerSlot: 'none',
    overridesBranchNotice: false,
    failedIntentId: null,
    failedIntentKind: null,
    errorCode: null,
    stalledIntentIds: [],
    checkingStalled: false,
    deliveringCount: 0,
  };
}

export interface LedgerGcCandidate {
  sessionId: string;
  dayKey: string;
  viewedDayKey: string | null;
  lastViewedAt: number;
  running: boolean;
  hasRunningWorker: boolean;
  needDecision: boolean;
  queueCount: number;
  inboxCount: number;
  hasDraftOrOptimistic: boolean;
  isActiveSession: boolean;
  hasRecordTail: boolean;
  tailBytes: number;
}

export interface LedgerGcPlan {
  retentionBySession: Record<string, CacheRetentionState>;
  deleteSessionIds: string[];
  evictTailSessionIds: string[];
  keptSessionCount: number;
  keptTailCount: number;
  keptTailBytes: number;
}

export function classifyRetentionState(
  c: LedgerGcCandidate,
  todayKey: string
): CacheRetentionState {
  if (
    c.running ||
    c.hasRunningWorker ||
    c.needDecision ||
    c.queueCount > 0 ||
    c.inboxCount > 0 ||
    c.hasDraftOrOptimistic ||
    c.isActiveSession
  ) {
    return 'pinned_active';
  }
  if (c.dayKey >= todayKey) return 'today_hot';
  if (c.viewedDayKey && c.viewedDayKey >= todayKey) return 'viewed_today';
  return 'evictable';
}

/**
 * 契约 4：evict_ledger_gc
 * 浏览器数据库四道生命周期回收纯函数：跨日清仓 + 200 会话头 / 40 尾部 / 30MB LRU 硬闸 + 保活豁免。
 */
export function evictLedgerGc(
  candidates: readonly LedgerGcCandidate[],
  options: {
    todayKey: string;
    maxSessions?: number;
    maxRecordTails?: number;
    maxTailBytes?: number;
    quotaPressureHigh?: boolean;
  }
): LedgerGcPlan {
  const {
    todayKey,
    maxSessions = LEDGER_MAX_SESSIONS,
    maxRecordTails = options.quotaPressureHigh ? 10 : LEDGER_MAX_RECORD_TAILS,
    maxTailBytes = LEDGER_MAX_BYTES,
  } = options;

  const retentionBySession: Record<string, CacheRetentionState> = {};
  const deleteSet = new Set<string>();
  const evictTailSet = new Set<string>();

  const surviving: LedgerGcCandidate[] = [];
  for (const c of candidates) {
    const state = classifyRetentionState(c, todayKey);
    retentionBySession[c.sessionId] = state;
    if (state === 'evictable') {
      deleteSet.add(c.sessionId);
    } else {
      surviving.push(c);
    }
  }

  if (surviving.length > maxSessions) {
    const evictableNonPinned = surviving
      .filter((c) => retentionBySession[c.sessionId] !== 'pinned_active')
      .sort((a, b) => a.lastViewedAt - b.lastViewedAt);
    let excess = surviving.length - maxSessions;
    for (const c of evictableNonPinned) {
      if (excess <= 0) break;
      deleteSet.add(c.sessionId);
      excess -= 1;
    }
  }

  const remaining = surviving.filter((c) => !deleteSet.has(c.sessionId));
  const withTails = remaining.filter((c) => c.hasRecordTail);
  let tailBytes = withTails.reduce((acc, c) => acc + Math.max(0, c.tailBytes), 0);
  let tailCount = withTails.length;

  if (tailCount > maxRecordTails || tailBytes > maxTailBytes) {
    const tailOrder = withTails
      .filter((c) => retentionBySession[c.sessionId] !== 'pinned_active')
      .sort((a, b) => a.lastViewedAt - b.lastViewedAt);
    for (const c of tailOrder) {
      if (tailCount <= maxRecordTails && tailBytes <= maxTailBytes) break;
      evictTailSet.add(c.sessionId);
      tailCount -= 1;
      tailBytes -= Math.max(0, c.tailBytes);
    }
  }

  return {
    retentionBySession,
    deleteSessionIds: [...deleteSet],
    evictTailSessionIds: [...evictTailSet],
    keptSessionCount: remaining.length,
    keptTailCount: tailCount,
    keptTailBytes: Math.max(0, tailBytes),
  };
}

/**
 * 裁剪禁区护栏：仅允许裁剪超过 32KB 的 `tool.result.body`（工具原始输出），
 * 严禁裁剪人类发言（user.say）、助手正文（agent.say）或待拍板卡片（stop_card）。
 */
export function sanitizeRecordForCache<T extends MinimalRecordLike>(
  record: T,
  maxToolResultBytes = LEDGER_TOOL_RESULT_MAX_BYTES
): T {
  if (record.kind !== 'tool.result') return record;
  const body = record.payload.body;
  if (typeof body !== 'string') return record;
  if (body.includes('"frago_ui_component"')) return record;
  const byteLen = new TextEncoder().encode(body).byteLength;
  if (byteLen <= maxToolResultBytes) return record;
  const headChars = Math.min(body.length, 4096);
  const tailChars = Math.min(Math.max(0, body.length - headChars), 1024);
  const preview = `${body.slice(0, headChars)}\n...[cached preview truncated]...\n${body.slice(body.length - tailChars)}`;
  return {
    ...record,
    payload: {
      ...record.payload,
      body: preview,
      _cache_truncated: true,
      _cache_original_bytes: byteLen,
    },
  };
}

export interface ReconcileBatchCandidate {
  sessionId: string;
  isActiveSession: boolean;
  running: boolean;
  hasRunningWorker: boolean;
  needDecision: boolean;
  queueCount: number;
  inboxCount: number;
  hasOptimistic: boolean;
  lastViewedAt: number;
}

/**
 * C-1 优先级分片对账：超过 30 场时按「P0 当前选中 → P1 运行/待拍板/队列回执/在途乐观 → P2 当天最近查看」
 * 切分为每批 <= 30 场的有序批次，严禁静默丢弃第 31 场之后。
 */
export function buildReconcileBatches(
  candidates: readonly ReconcileBatchCandidate[],
  batchSize = RECONCILE_MAX_BATCH_SESSIONS
): string[][] {
  const cap = Math.max(1, Math.min(batchSize, RECONCILE_MAX_BATCH_SESSIONS));
  const priorityOf = (c: ReconcileBatchCandidate): number => {
    if (c.isActiveSession) return 0;
    if (
      c.running ||
      c.hasRunningWorker ||
      c.needDecision ||
      c.queueCount > 0 ||
      c.inboxCount > 0 ||
      c.hasOptimistic
    ) {
      return 1;
    }
    return 2;
  };
  const dedup = new Map<string, ReconcileBatchCandidate>();
  for (const c of candidates) {
    if (c.sessionId.trim()) dedup.set(c.sessionId.trim(), c);
  }
  const ordered = [...dedup.values()].sort((a, b) => {
    const pa = priorityOf(a);
    const pb = priorityOf(b);
    if (pa !== pb) return pa - pb;
    return b.lastViewedAt - a.lastViewedAt;
  });
  const batches: string[][] = [];
  for (let i = 0; i < ordered.length; i += cap) {
    batches.push(ordered.slice(i, i + cap).map((c) => c.sessionId));
  }
  return batches;
}

import type {
  EmployeeActiveTaskProjection,
  EmployeeWorkSummaryProjection,
  RightAsideDecisionItemLike,
} from './readonlyProjection';
import {
  deriveEmployeeActivityState,
  resolveDecisionCardCreatedAtMs,
} from './readonlyProjection';

export const OPTIMISTIC_LIST_SETTLE_GUARD_MS = 30_000;
export const OPTIMISTIC_ANSWERED_CARD_GUARD_MS = 180_000;

const ANSWER_CARD_FENCE_RE = /```answer-needed-by-human\b/;

/**
 * 判断一条主线记录是否承载待拍板决策卡（纯函数，与 decisionBlock / 后端提取口径对齐）。
 */
export function hasDecisionCardBlock(record: MinimalRecordLike): boolean {
  if (!record || record.agent_path.length > 0) return false;
  if (record.kind === 'agent.say') {
    const text = typeof record.payload.text === 'string' ? record.payload.text : '';
    return text.length > 0 && ANSWER_CARD_FENCE_RE.test(text);
  }
  if (record.kind === 'tool.result' && record.payload.status !== 'error') {
    const body = typeof record.payload.body === 'string' ? record.payload.body : '';
    if (!body || !body.includes('"frago_ui_component"')) return false;
    return body.includes('"decision-card"') || !body.includes('"image-grid"');
  }
  return false;
}

export interface TrailingDecisionCardEvaluation {
  /** 仅当记录窗口为完整尾页（full_tail）且非空时可信。 */
  trustworthy: boolean;
  /** 尾轮是否仍有未答决策卡。 */
  hasTrailingUnansweredCard: boolean;
  /** 窗口内是否存在决策卡且已被其后的人类回复答复。 */
  answeredAfterCard: boolean;
  /** 已被其后人类回复核销的决策卡 record.id 列表。 */
  answeredCardRecordIds: string[];
  /** 最近一张决策卡的 record.id。 */
  lastCardRecordId: string | null;
  /** 最近一张决策卡的时间戳（ms）。 */
  lastCardTsMs: number;
  /** 最近一次答复卡片的人类回复时间戳（ms）。 */
  lastHumanReplyTsMs: number;
}

/**
 * 基于完整尾页记录流（full_tail）计算末轮决策卡是否已答的硬护栏（纯函数、零副作用）。
 */
export function evaluateTrailingDecisionCardState(
  records: readonly MinimalRecordLike[],
  windowKind?: RecordWindowKind | null
): TrailingDecisionCardEvaluation {
  if (windowKind !== 'full_tail' || records.length === 0) {
    return {
      trustworthy: false,
      hasTrailingUnansweredCard: false,
      answeredAfterCard: false,
      answeredCardRecordIds: [],
      lastCardRecordId: null,
      lastCardTsMs: 0,
      lastHumanReplyTsMs: 0,
    };
  }

  const pendingCards: Array<{ id: string; ts: number }> = [];
  const answeredCardRecordIds: string[] = [];
  let answeredAfterCard = false;
  let lastCardRecordId: string | null = null;
  let lastCardTsMs = 0;
  let lastHumanReplyTsMs = 0;

  for (const r of records) {
    if (r.agent_path.length > 0) continue;
    if (hasDecisionCardBlock(r)) {
      const tsMs = normalizeSnapshotTsMs(r.ts);
      pendingCards.push({ id: r.id, ts: tsMs });
      lastCardRecordId = r.id;
      if (tsMs > lastCardTsMs) lastCardTsMs = tsMs;
      continue;
    }
    if (extractHumanReplyText(r) !== null) {
      const replyTsMs = normalizeSnapshotTsMs(r.ts);
      if (pendingCards.length > 0) {
        for (const card of pendingCards) {
          answeredCardRecordIds.push(card.id);
        }
        pendingCards.length = 0;
        answeredAfterCard = true;
      }
      if (replyTsMs > lastHumanReplyTsMs) {
        lastHumanReplyTsMs = replyTsMs;
      }
    }
  }

  return {
    trustworthy: true,
    hasTrailingUnansweredCard: pendingCards.length > 0,
    answeredAfterCard,
    answeredCardRecordIds,
    lastCardRecordId,
    lastCardTsMs,
    lastHumanReplyTsMs,
  };
}

export interface SessionListSnapshotLike {
  session_id: string;
  status: string;
  running?: boolean | null;
  lifecycle_state?: string | null;
  need_decision?: boolean;
  waiting_reason?: string | null;
  last_active_at?: number | null;
  last_reply_at?: number | null;
  liveness_tier?: SessionLivenessTier | string | null;
  is_placeholder_handle?: boolean | null;
}

export interface SessionLedgerRuntimeOverlay {
  running?: boolean;
  needDecision?: boolean;
  blockedByCard?: boolean;
  status?: string;
  hasRunningWorker?: boolean;
  /** 仅由实时通道（POST /reconcile 或 WS session_updated）推进的权威时间戳（ms）。 */
  realtimeUpdatedAtMs?: number;
}

export interface SessionLedgerRecordsOverlay {
  items: readonly MinimalRecordLike[];
  loaded?: boolean;
  windowKind?: RecordWindowKind | null;
}

export interface SessionLedgerOverlaySlice {
  optimistic?: readonly OptimisticIntent[] | null;
  runtime?: SessionLedgerRuntimeOverlay | null;
  records?: SessionLedgerRecordsOverlay | null;
  watermarkLastSyncedAt?: number;
}

export interface OptimisticProjectionMatchOptions {
  /** 快照当前是否仍处于 need_decision === true。 */
  needDecision?: boolean;
  /** 目标卡片记录 ID（用于严格锚定「已答的那一张卡」）。 */
  cardRecordId?: string | null;
  /** 目标卡片真实发起时间（ms，用于识别旧卡防回弹与新卡即时放行）。 */
  cardCreatedAtMs?: number | null;
  /** 已锚定同一张旧卡时的最大防回弹保护窗（默认 180s）。 */
  answeredCardGuardMs?: number;
}

export interface ExtraEmployeeSessionProjectionLike extends SessionListSnapshotLike {
  running?: boolean | null;
  tool_aborted?: boolean | null;
  has_running_worker?: boolean;
  running_worker_count?: number;
  running_collab_count?: number;
  running_dispatch_count?: number;
}

function normalizeSnapshotTsMs(ts: number | null | undefined): number {
  if (typeof ts !== 'number' || !Number.isFinite(ts) || ts <= 0) return 0;
  return ts;
}

function snapshotActivityTsMs(session: SessionListSnapshotLike): number {
  return Math.max(
    normalizeSnapshotTsMs(session.last_active_at),
    normalizeSnapshotTsMs(session.last_reply_at)
  );
}

function isListProjectionIntent(intent: OptimisticIntent): boolean {
  return intent.kind === 'decision_answer' || intent.kind === 'outbound';
}

function isSnapshotRunningOrSubActive(
  session: Pick<
    ExtraEmployeeSessionProjectionLike,
    | 'running'
    | 'status'
    | 'lifecycle_state'
    | 'tool_aborted'
    | 'liveness_tier'
    | 'is_placeholder_handle'
    | 'has_running_worker'
    | 'running_worker_count'
    | 'running_collab_count'
    | 'running_dispatch_count'
  >
): boolean {
  return isSessionRunningProjection(session);
}

/**
 * 纯函数展示投影 Overlay（PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1 / PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2）：
 * 仅复用既有 SessionProjection + OptimisticIntent，不扩 +R、不覆写后端权威水标。
 *
 * 判定规则：
 * 1. 若会话存在任意活跃的 `decision_answer` / `outbound` 意图（queued_local / in_flight / accepted_queued / stalled_checkable），
 *    列表/看板立即投影为运转中（非待拍板）；
 * 2. 若无活跃意图，取最近一条 `decision_answer` / `outbound` 意图：
 *    - 若为 `failed` 或 `superseded_or_aborted`，无条件撤回（以服务端真源为准）；
 *    - 若为已 `settled` 的 `decision_answer`：
 *      a) 当传入 `cardRecordId` / `cardCreatedAtMs` 明确指向新一轮更新卡片时，立即撤回绝不误消新卡；
 *      b) 当明确锚定同一张已答旧卡且快照仍为待拍板时，在 `answeredCardGuardMs`（默认 180s）内维持消退，
 *         不受 `last_active_at` 被 USER_INPUT 推高导致的 `submittedAt <= snapTs` 提前误撤回与 30s 回弹影响；
 *      c) 若快照无卡片锚点但仍滞留 `need_decision === true`，在 `settleGuardMs`（30s）内也不因 `submittedAt <= snapTs` 误撤回；
 *      d) 一旦快照真正清除待拍板（`need_decision === false` 且 `last_active_at >= createdAt`）或超窗，立即无条件撤回；
 *    - 其余 `outbound` 意图维持原短收敛保护窗规则（`submittedAt > snapTs && elapsed <= settleGuardMs`）。
 */
export function hasOptimisticRunningProjection(
  intents: readonly OptimisticIntent[] | null | undefined,
  snapshotLastActiveAt: number | null | undefined,
  nowMs = Date.now(),
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS,
  options?: OptimisticProjectionMatchOptions
): boolean {
  if (!intents || intents.length === 0) return false;

  let latestRelevant: OptimisticIntent | null = null;
  for (const it of intents) {
    if (!isListProjectionIntent(it)) continue;
    if (isIntentActive(it)) {
      return true;
    }
    if (
      !latestRelevant ||
      it.createdAt > latestRelevant.createdAt ||
      (it.createdAt === latestRelevant.createdAt &&
        (it.updatedAt ?? it.createdAt) >= (latestRelevant.updatedAt ?? latestRelevant.createdAt))
    ) {
      latestRelevant = it;
    }
  }

  if (!latestRelevant) return false;
  if (getIntentLifecycleState(latestRelevant) !== 'settled') {
    return false;
  }

  const submittedAt = latestRelevant.createdAt;
  const settledAt = latestRelevant.updatedAt ?? latestRelevant.createdAt;
  const snapTs = normalizeSnapshotTsMs(snapshotLastActiveAt);
  const elapsed = Math.max(0, nowMs - settledAt);

  if (latestRelevant.kind === 'decision_answer') {
    const cardCreatedAtMs = normalizeSnapshotTsMs(options?.cardCreatedAtMs);
    const targetCardId = (options?.cardRecordId ?? '').trim();
    const answeredCardId = (latestRelevant.recordId ?? '').trim();

    const isNewerCardByTs = cardCreatedAtMs > 0 && cardCreatedAtMs > submittedAt;
    const isNewerCardById =
      Boolean(targetCardId && answeredCardId && targetCardId !== answeredCardId) &&
      !(cardCreatedAtMs > 0 && cardCreatedAtMs <= submittedAt);
    if (isNewerCardByTs || isNewerCardById) {
      return false;
    }

    const anchoredSameCard =
      Boolean(targetCardId && answeredCardId && targetCardId === answeredCardId) ||
      (cardCreatedAtMs > 0 && cardCreatedAtMs <= submittedAt);

    if (anchoredSameCard) {
      if (options?.needDecision === false) {
        return false;
      }
      const guardMs = Math.max(
        0,
        options?.answeredCardGuardMs ?? OPTIMISTIC_ANSWERED_CARD_GUARD_MS
      );
      return elapsed <= guardMs;
    }

    if (options?.needDecision === true) {
      return elapsed <= Math.max(0, settleGuardMs);
    }
  }

  if (submittedAt <= snapTs) {
    return false;
  }
  return elapsed <= Math.max(0, settleGuardMs);
}

/**
 * 计算所有会话中最早到期的 `settled` 收敛保护窗剩余毫秒数（供展示层单一定时器按需唤醒，零空转轮询）。
 */
export function getNextOptimisticProjectionExpiryMs(
  intentsBySessionId: Readonly<Record<string, readonly OptimisticIntent[] | undefined>>,
  nowMs = Date.now(),
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): number | null {
  let earliestRemaining: number | null = null;
  const guardMs = Math.max(0, settleGuardMs);

  for (const intents of Object.values(intentsBySessionId)) {
    if (!intents || intents.length === 0) continue;
    let hasActive = false;
    let latestRelevant: OptimisticIntent | null = null;
    for (const it of intents) {
      if (!isListProjectionIntent(it)) continue;
      if (isIntentActive(it)) {
        hasActive = true;
        break;
      }
      if (
        !latestRelevant ||
        it.createdAt > latestRelevant.createdAt ||
        (it.createdAt === latestRelevant.createdAt &&
          (it.updatedAt ?? it.createdAt) >= (latestRelevant.updatedAt ?? latestRelevant.createdAt))
      ) {
        latestRelevant = it;
      }
    }
    if (hasActive || !latestRelevant) continue;
    if (getIntentLifecycleState(latestRelevant) !== 'settled') continue;

    const settledAt = latestRelevant.updatedAt ?? latestRelevant.createdAt;
    const remaining = settledAt + guardMs - nowMs;
    if (remaining >= 0) {
      if (earliestRemaining === null || remaining < earliestRemaining) {
        earliestRemaining = remaining;
      }
    }
  }

  return earliestRemaining;
}

/**
 * 单条会话快照的只读乐观态展示投影（无命中时严格原引用返回）。
 */
export function projectSessionWithOptimistic<T extends SessionListSnapshotLike>(
  session: T,
  intents: readonly OptimisticIntent[] | null | undefined,
  nowMs = Date.now(),
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): T {
  const snapTs = snapshotActivityTsMs(session);
  if (
    !hasOptimisticRunningProjection(intents, snapTs, nowMs, settleGuardMs, {
      needDecision: session.need_decision,
    })
  ) {
    return session;
  }
  if (
    session.status === 'running' &&
    session.lifecycle_state === 'running' &&
    session.need_decision === false &&
    !isSessionSuspectStalled(session) &&
    !isSessionPlaceholderHandle(session)
  ) {
    return session;
  }
  return {
    ...session,
    status: 'running',
    lifecycle_state: 'running',
    need_decision: false,
    ...(isSessionSuspectStalled(session) ? { liveness_tier: 'active_running' as const } : {}),
  };
}

/**
 * 全站唯一会话实时状态投影纯函数（PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2）：
 * 统一服务于 L3 顶栏徽标、右侧待确认决策公共区、顶栏/Dock 计数、L1/L2 员工卡与左侧班底视野轨。
 *
 * 三级只读叠加（严格不造第二真源、无变化时原引用返回）：
 * 1. 消费账本实时切片 `overlay.runtime`（来自 POST /reconcile 与 WS `session_updated` 轻量权威字段），
 *    仅在 `realtimeUpdatedAtMs >= snapTs` 时修正陈旧的 15s 列表快照；
 * 2. 完整尾页（`full_tail`）流内已答硬护栏：末轮卡片已被人类回复核销且无新未答卡时，
 *    硬压制陈旧快照的 `need_decision: true`；
 * 3. 叠加锚定版乐观意图投影 `hasOptimisticRunningProjection`。
 */
export function projectSessionWithRealtimeOverlay<T extends SessionListSnapshotLike>(
  session: T,
  overlay: SessionLedgerOverlaySlice | null | undefined,
  nowMs = Date.now(),
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): T {
  if (!overlay) return session;

  const snapTs = snapshotActivityTsMs(session);
  let nextStatus = session.status;
  let nextRunning = session.running;
  let nextLifecycle = session.lifecycle_state;
  let nextNeedDecision = session.need_decision;
  let nextLivenessTier = session.liveness_tier;

  // 1. 账本实时切片（POST /reconcile 与 WS session_updated）
  const rt = overlay.runtime;
  const rtTs = normalizeSnapshotTsMs(rt?.realtimeUpdatedAtMs);
  if (rt && rtTs > 0 && rtTs >= snapTs) {
    if (rt.running === true) {
      nextStatus = 'running';
      nextRunning = true;
      nextLifecycle = 'running';
      nextNeedDecision = false;
    } else {
      if (rt.needDecision === false && nextNeedDecision === true) {
        nextNeedDecision = false;
        if (rt.status && rt.status.trim()) {
          nextStatus = rt.status.trim();
        }
        if (nextStatus === 'running') {
          nextRunning = true;
          nextLifecycle = 'running';
        }
      } else if (rt.needDecision === true && rt.running === false) {
        nextNeedDecision = true;
        nextRunning = false;
        if (rt.status && rt.status.trim()) {
          nextStatus = rt.status.trim();
        } else if (nextStatus === 'running') {
          nextStatus = 'done';
        }
        nextLifecycle = 'awaiting_input';
      } else if (rt.running === false) {
        nextRunning = false;
        if (rt.status && rt.status.trim()) {
          nextStatus = rt.status.trim();
        } else if (nextStatus === 'running') {
          nextStatus = 'done';
        }
        if (nextLifecycle === 'running') {
          nextLifecycle = nextNeedDecision ? 'awaiting_input' : 'completed';
        }
      }
    }
  }

  // 2. 完整尾页（full_tail）流内已答硬护栏
  if (
    nextNeedDecision === true &&
    overlay.records?.loaded &&
    overlay.records.windowKind === 'full_tail' &&
    overlay.records.items.length > 0
  ) {
    const cardEval = evaluateTrailingDecisionCardState(overlay.records.items, 'full_tail');
    if (cardEval.trustworthy && !cardEval.hasTrailingUnansweredCard && cardEval.answeredAfterCard) {
      nextNeedDecision = false;
    }
  }

  // 3. 乐观意图投影（支持卡片锚定防 30s 回弹与防 USER_INPUT 误撤回；并允许显式在途意图临时覆盖 suspect_stalled）
  if (
    hasOptimisticRunningProjection(overlay.optimistic, snapTs, nowMs, settleGuardMs, {
      needDecision: nextNeedDecision,
    })
  ) {
    nextStatus = 'running';
    nextRunning = true;
    nextLifecycle = 'running';
    nextNeedDecision = false;
    if (isSessionSuspectStalled(session)) {
      nextLivenessTier = 'active_running';
    }
  }

  if (
    nextStatus === session.status &&
    nextRunning === session.running &&
    nextLifecycle === session.lifecycle_state &&
    nextNeedDecision === session.need_decision &&
    nextLivenessTier === session.liveness_tier
  ) {
    return session;
  }

  return {
    ...session,
    status: nextStatus,
    ...(nextRunning !== undefined ? { running: nextRunning } : {}),
    lifecycle_state: nextLifecycle,
    need_decision: nextNeedDecision,
    ...(nextLivenessTier !== session.liveness_tier ? { liveness_tier: nextLivenessTier } : {}),
  };
}

/**
 * 批量会话列表实时状态投影（无任何变更时严格原数组引用返回）。
 */
export function projectSessionsWithRealtimeOverlay<T extends SessionListSnapshotLike>(
  sessions: readonly T[],
  overlaysBySessionId: Readonly<Record<string, SessionLedgerOverlaySlice | undefined>>,
  nowMs = Date.now(),
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): T[] {
  if (sessions.length === 0) return sessions as T[];
  let changed = false;
  const out = new Array<T>(sessions.length);
  for (let i = 0; i < sessions.length; i += 1) {
    const s = sessions[i];
    const projected = projectSessionWithRealtimeOverlay(
      s,
      overlaysBySessionId[s.session_id],
      nowMs,
      settleGuardMs
    );
    out[i] = projected;
    if (projected !== s) changed = true;
  }
  return changed ? out : (sessions as T[]);
}

/**
 * 判断某条待确认决策项（右侧公共区 / 全站收件箱计数共用）是否已被本地实时态或已答事实消退。
 * 同样完整支持近 7 天历史会话（不在 24h rawSession 列表内时依然凭实时切片/流内记录/锚定意图即时消退）。
 */
export function isDecisionItemClearedByOverlay(
  item: RightAsideDecisionItemLike,
  overlay: SessionLedgerOverlaySlice | null | undefined,
  rawSession?: SessionListSnapshotLike | null,
  nowMs = Date.now(),
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): boolean {
  if (!overlay) return false;
  const cardCreatedAtMs = resolveDecisionCardCreatedAtMs(item);
  const cardRecordId = (item.card_record_id ?? '').trim() || null;

  // 1. 实时切片（session_updated / reconcile）：晚于或等于卡片发起时刻且已转为 running 或 needDecision === false
  const rt = overlay.runtime;
  const rtTs = normalizeSnapshotTsMs(rt?.realtimeUpdatedAtMs);
  if (rt && rtTs > 0 && (cardCreatedAtMs <= 0 || rtTs >= cardCreatedAtMs)) {
    if (rt.running === true || rt.needDecision === false) {
      return true;
    }
  }

  // 2. 完整尾页（full_tail）流内已答硬护栏
  if (
    overlay.records?.loaded &&
    overlay.records.windowKind === 'full_tail' &&
    overlay.records.items.length > 0
  ) {
    const cardEval = evaluateTrailingDecisionCardState(overlay.records.items, 'full_tail');
    if (cardEval.trustworthy && !cardEval.hasTrailingUnansweredCard) {
      if (cardRecordId && cardEval.answeredCardRecordIds.includes(cardRecordId)) {
        return true;
      }
      if (
        cardEval.answeredAfterCard &&
        (cardCreatedAtMs <= 0 || cardEval.lastHumanReplyTsMs >= cardCreatedAtMs)
      ) {
        return true;
      }
    }
  }

  // 3. 锚定卡片的乐观意图投影
  const snapTs = rawSession ? snapshotActivityTsMs(rawSession) : cardCreatedAtMs;
  return hasOptimisticRunningProjection(overlay.optimistic, snapTs, nowMs, settleGuardMs, {
    needDecision: true,
    cardRecordId,
    cardCreatedAtMs,
  });
}

/**
 * 会话列表只读乐观态展示投影（无任何变更时严格原数组引用返回，保证零多余重渲染）。
 */
export function projectSessionsWithOptimistic<T extends SessionListSnapshotLike>(
  sessions: readonly T[],
  intentsBySessionId: Readonly<Record<string, readonly OptimisticIntent[] | undefined>>,
  nowMs = Date.now(),
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): T[] {
  if (sessions.length === 0) return sessions as T[];
  let changed = false;
  const out = new Array<T>(sessions.length);
  for (let i = 0; i < sessions.length; i += 1) {
    const s = sessions[i];
    const projected = projectSessionWithOptimistic(
      s,
      intentsBySessionId[s.session_id],
      nowMs,
      settleGuardMs
    );
    out[i] = projected;
    if (projected !== s) changed = true;
  }
  return changed ? out : (sessions as T[]);
}

/**
 * 员工 L1 `work_summary` 只读乐观态展示投影：
 * 当员工名下某条待拍板或空闲任务在本地已点选作答/发信且处于活跃或短收敛保护窗内时，
 * 立即在展示层将其投影为运转中、扣减 `pending_decision_count` 并通过 `deriveEmployeeActivityState` 重算互斥活跃态；
 * 无命中或后端新快照到达/意图失败时无条件返回原始 `work_summary` 引用。
 */
export function projectEmployeeWorkSummaryWithOptimistic(
  summary: EmployeeWorkSummaryProjection,
  intentsBySessionId: Readonly<Record<string, readonly OptimisticIntent[] | undefined>>,
  options?: {
    extraSessions?: readonly ExtraEmployeeSessionProjectionLike[];
    overlaysBySessionId?: Readonly<Record<string, SessionLedgerOverlaySlice | undefined>>;
    nowMs?: number;
    settleGuardMs?: number;
  }
): EmployeeWorkSummaryProjection {
  const nowMs = options?.nowMs ?? Date.now();
  const settleGuardMs = options?.settleGuardMs ?? OPTIMISTIC_LIST_SETTLE_GUARD_MS;
  const overlays = options?.overlaysBySessionId;

  const handledSessionIds = new Set<string>();
  let clearedDecisionCount = 0;
  let droppedStalledCount = 0;
  let tasksChanged = false;
  const nextTasks: EmployeeActiveTaskProjection[] = [];

  for (const task of summary.active_tasks) {
    handledSessionIds.add(task.session_id);
    const intents = intentsBySessionId[task.session_id];
    const overlay = overlays?.[task.session_id];
    const effectiveOverlay: SessionLedgerOverlaySlice | null =
      overlay ?? (intents && intents.length > 0 ? { optimistic: intents } : null);
    const hasOptimistic = hasOptimisticRunningProjection(
      effectiveOverlay?.optimistic ?? intents,
      task.last_active_at,
      nowMs,
      settleGuardMs,
      { needDecision: task.need_decision }
    );
    const stalledOrPlaceholder =
      isSessionSuspectStalled(task) || isSessionPlaceholderHandle(task);

    if (stalledOrPlaceholder && !hasOptimistic) {
      droppedStalledCount += 1;
      tasksChanged = true;
      continue;
    }

    if (!effectiveOverlay) {
      nextTasks.push(task);
      continue;
    }

    const projected = projectSessionWithRealtimeOverlay(
      {
        session_id: task.session_id,
        status: task.status,
        lifecycle_state: task.lifecycle_state ?? null,
        need_decision: task.need_decision,
        last_active_at: task.last_active_at,
        liveness_tier: task.liveness_tier,
        is_placeholder_handle: task.is_placeholder_handle,
      },
      effectiveOverlay,
      nowMs,
      settleGuardMs
    );

    const wasWaiting = task.need_decision === true && !isSnapshotRunningOrSubActive(task);
    const nowWaiting =
      projected.need_decision === true &&
      !isSnapshotRunningOrSubActive({
        ...task,
        status: projected.status,
        lifecycle_state: projected.lifecycle_state,
        liveness_tier: projected.liveness_tier,
      });
    if (wasWaiting && !nowWaiting) {
      clearedDecisionCount += 1;
    }

    if (
      projected.status === task.status &&
      projected.lifecycle_state === (task.lifecycle_state ?? null) &&
      projected.need_decision === task.need_decision &&
      projected.liveness_tier === task.liveness_tier &&
      !stalledOrPlaceholder
    ) {
      nextTasks.push(task);
      continue;
    }
    tasksChanged = true;
    nextTasks.push({
      ...task,
      status: projected.status,
      lifecycle_state: projected.lifecycle_state ?? task.lifecycle_state,
      need_decision: Boolean(projected.need_decision),
      ...(projected.liveness_tier !== undefined ? { liveness_tier: projected.liveness_tier } : {}),
    });
  }

  let addedRunningCount = 0;
  if (options?.extraSessions && options.extraSessions.length > 0) {
    for (const s of options.extraSessions) {
      if (handledSessionIds.has(s.session_id)) continue;
      handledSessionIds.add(s.session_id);
      const intents = intentsBySessionId[s.session_id];
      const overlay = overlays?.[s.session_id];
      const effectiveOverlay: SessionLedgerOverlaySlice | null =
        overlay ?? (intents && intents.length > 0 ? { optimistic: intents } : null);
      if (!effectiveOverlay) continue;

      const projected = projectSessionWithRealtimeOverlay(s, effectiveOverlay, nowMs, settleGuardMs);
      if (projected === s) continue;

      const wasRunning = isSnapshotRunningOrSubActive(s);
      const wasWaiting = !wasRunning && s.need_decision === true;
      const nowRunning = isSnapshotRunningOrSubActive(projected);
      const nowWaiting = !nowRunning && projected.need_decision === true;
      if (wasWaiting && !nowWaiting) {
        clearedDecisionCount += 1;
      } else if (!wasRunning && nowRunning) {
        addedRunningCount += 1;
      }
    }
  }

  if (
    !tasksChanged &&
    clearedDecisionCount === 0 &&
    addedRunningCount === 0 &&
    droppedStalledCount === 0
  ) {
    return summary;
  }

  const nextPendingDecisionCount = Math.max(0, summary.pending_decision_count - clearedDecisionCount);
  const adjustedBaseActive = Math.max(0, summary.active_task_count - droppedStalledCount);
  const nextActiveTaskCount = Math.max(
    adjustedBaseActive + addedRunningCount,
    nextTasks.length
  );
  const nextTotalSessionCount = Math.max(summary.total_session_count, nextActiveTaskCount);
  const nextActivityState = deriveEmployeeActivityState({
    pendingDecisionCount: nextPendingDecisionCount,
    activeTaskCount: nextActiveTaskCount,
    totalSessionCount: nextTotalSessionCount,
  });

  return {
    ...summary,
    activity_state: nextActivityState,
    active_task_count: nextActiveTaskCount,
    pending_decision_count: nextPendingDecisionCount,
    total_session_count: nextTotalSessionCount,
    active_tasks: tasksChanged ? nextTasks : summary.active_tasks,
  };
}

export * from './readonlyProjection';
