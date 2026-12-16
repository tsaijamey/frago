/**
 * Frago Client Session Ledger Ontology Runtime (PM-RELEASE-20261216-SESSION-LEDGER-2).
 *
 * 严格遵守单向零侵入红线：
 * - 仅依赖纯 TypeScript 与 client-ontology.json；
 * - 严禁导入 react / zustand / IndexedDB / fetch / window / document / @/stores / @/hooks / @/components / @/api；
 * - 全部 4 条动力学契约均为纯函数，所需状态由调用方显式参数注入。
 */

import clientOntologySchema from './client-ontology.json';

export const CLIENT_ONTOLOGY_SCHEMA = clientOntologySchema;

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

export const RECONCILE_MAX_BATCH_SESSIONS = 30;
export const LEDGER_MAX_SESSIONS = 200;
export const LEDGER_MAX_RECORD_TAILS = 40;
export const LEDGER_MAX_TAIL_RECORDS = 120;
export const LEDGER_MAX_BYTES = 30 * 1024 * 1024;
export const LEDGER_TOOL_RESULT_MAX_BYTES = 32 * 1024;
export const OPTIMISTIC_TIMEOUT_MS = 5_000;

export const ANSWER_PREFIX = '【answer】';
const ASYNC_CALLBACK_MARKER = '<frago-async-callback';
const RELAY_PREFIX = '【frago team】';

export interface SessionWatermark {
  serverBootId: string | null;
  turnSeq: number;
  abortEpoch: number;
  recordMaxSeq: number;
  recordTailId: string | null;
  queueRev: number;
  inboxRev: number;
  lastSyncedAt: number;
}

export interface MinimalRecordLike {
  id: string;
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

export interface AuthoritativeDeltaInput<
  TRecord extends MinimalRecordLike = MinimalRecordLike,
  TQueueItem extends MinimalQueueItemLike = MinimalQueueItemLike,
  TInbox extends MinimalInboxLike = MinimalInboxLike,
  TRuntime = Record<string, unknown>,
> {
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
  acceptedSlices: Array<'queue' | 'inbox' | 'records' | 'runtime'>;
  rejectedSlices: Array<'queue' | 'inbox' | 'records' | 'runtime'>;
  queue?: {
    items: TQueueItem[];
    queueSuspended?: boolean;
    blockReason?: string | null;
    effectiveBlockedByCard?: boolean;
    headIsCardAnswer?: boolean;
  };
  inbox?: TInbox;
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
    lastSyncedAt: 0,
  };
}

function isNonNegInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0;
}

function isAsyncCallbackText(text: string): boolean {
  return text.includes(ASYNC_CALLBACK_MARKER);
}

/**
 * 契约 1：apply_authoritative_delta
 * 单调版本闸门与服务端重启重置门禁（纯函数，绝不让旧 HTTP 回包倒盖新 WS 推送）。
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
  maxMemoryRecords = 200
): ApplyDeltaOutcome<TRecord, TQueueItem, TInbox, TRuntime> {
  const incomingBoot = incoming.serverBootId ?? null;
  const bootReset = Boolean(
    incomingBoot && currentWatermark.serverBootId && incomingBoot !== currentWatermark.serverBootId
  );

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

  const acceptedSlices: Array<'queue' | 'inbox' | 'records' | 'runtime'> = [];
  const rejectedSlices: Array<'queue' | 'inbox' | 'records' | 'runtime'> = [];
  const out: ApplyDeltaOutcome<TRecord, TQueueItem, TInbox, TRuntime> = {
    watermark: nextWm,
    bootReset,
    acceptedSlices,
    rejectedSlices,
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

  if (incoming.records) {
    const base = bootReset || incoming.records.reset ? [] : [...currentRecords];
    const byId = new Map<string, TRecord>();
    for (const r of base) byId.set(r.id, r);
    for (const r of incoming.records.items) byId.set(r.id, r);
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

export type OptimisticIntentKind = 'outbound' | 'queue_add' | 'queue_delete' | 'decision_answer';

export interface OptimisticIntent {
  clientIntentId: string;
  sessionId: string;
  kind: OptimisticIntentKind;
  text: string;
  targetItemId?: string;
  recordId?: string;
  source?: 'card' | 'modal' | 'composer';
  skills?: string[];
  employees?: string[];
  attachments?: number;
  createdAt: number;
}

export type OptimisticIntentAction =
  | { type: 'add'; intent: OptimisticIntent }
  | { type: 'ack'; clientIntentId: string }
  | { type: 'ack_by_target'; kind: OptimisticIntentKind; targetItemId: string }
  | { type: 'clear_session'; sessionId: string }
  | { type: 'sweep_timeouts'; nowMs: number; timeoutMs?: number };

export interface OptimisticIntentOutcome {
  intents: OptimisticIntent[];
  timedOut: OptimisticIntent[];
}

/**
 * 契约 2：submit_optimistic_intent
 * 隔离管理浏览器在途意图（入账、核销、5s 超时识别），绝不直接篡改后端权威水标。
 */
export function submitOptimisticIntent(
  current: readonly OptimisticIntent[],
  action: OptimisticIntentAction
): OptimisticIntentOutcome {
  if (action.type === 'add') {
    const { intent } = action;
    if (!intent.clientIntentId.trim() || !intent.sessionId.trim() || !Number.isFinite(intent.createdAt)) {
      throw new Error('Invalid OptimisticIntent: clientIntentId, sessionId, and createdAt are required.');
    }
    const filtered = current.filter((it) => it.clientIntentId !== intent.clientIntentId);
    return { intents: [...filtered, intent], timedOut: [] };
  }
  if (action.type === 'ack') {
    return {
      intents: current.filter((it) => it.clientIntentId !== action.clientIntentId),
      timedOut: [],
    };
  }
  if (action.type === 'ack_by_target') {
    return {
      intents: current.filter(
        (it) => !(it.kind === action.kind && it.targetItemId === action.targetItemId)
      ),
      timedOut: [],
    };
  }
  if (action.type === 'clear_session') {
    return {
      intents: current.filter((it) => it.sessionId !== action.sessionId),
      timedOut: [],
    };
  }
  const threshold = action.timeoutMs ?? OPTIMISTIC_TIMEOUT_MS;
  const kept: OptimisticIntent[] = [];
  const timedOut: OptimisticIntent[] = [];
  for (const it of current) {
    if (action.nowMs - it.createdAt >= threshold) {
      timedOut.push(it);
    } else {
      kept.push(it);
    }
  }
  return { intents: kept, timedOut };
}

function extractHumanReplyText(record: MinimalRecordLike): string | null {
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
  const trimmed = text.trimStart();
  if (trimmed.startsWith(RELAY_PREFIX)) return null;
  if (trimmed.startsWith(ASYNC_CALLBACK_MARKER) && !trimmed.replace(/<frago-async-callbacks?[\s\S]*?<\/frago-async-callbacks?>/g, '').trim()) {
    return null;
  }
  return text;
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

export interface CausalReconcileInput {
  records: readonly MinimalRecordLike[];
  queueItems: readonly MinimalQueueItemLike[];
  optimisticIntents: readonly OptimisticIntent[];
  hasPendingCard: boolean;
  lastObservedUserSeq: number;
}

export interface CausalReconcileResult {
  headIsCardAnswer: boolean;
  effectiveBlockedByCard: boolean;
  needsQueueReconcile: boolean;
  latestUserSeq: number;
  matchedQueueItemIds: string[];
  unansweredHostIds: string[];
  pendingDecisionAnswer: { text: string; at: number } | null;
}

/**
 * 契约 3：reconcile_causal_invariant
 * 跨切片因果核销纯函数：
 * 1. 记录流新落盘 user.say 且本地队列非空 → 触发即时队列对账，并标出文本匹配的幽灵队列项；
 * 2. 队列队首为【answer】→ 放行卡片阻塞（effectiveBlockedByCard = false）；
 * 3. 单源派生未决卡片锁态（乐观 pending > 队列中【answer】），消除浮窗与会话选项卡分裂。
 */
export function reconcileCausalInvariant(input: CausalReconcileInput): CausalReconcileResult {
  const { records, queueItems, optimisticIntents, hasPendingCard, lastObservedUserSeq } = input;

  let latestUserSeq = 0;
  const recentHumanReplies: Array<{ seq: number; ts: number; text: string }> = [];
  const waitingHosts = new Set<string>();

  for (const r of records) {
    if (canHostDecisionCard(r)) {
      waitingHosts.add(r.id);
    } else {
      const reply = extractHumanReplyText(r);
      if (reply !== null) {
        if (r.seq > latestUserSeq) latestUserSeq = r.seq;
        recentHumanReplies.push({ seq: r.seq, ts: r.ts, text: reply.trim() });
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
  if (queueItems.length > 0 && recentHumanReplies.length > 0) {
    const tailReplies = recentHumanReplies.slice(-6);
    for (const q of queueItems) {
      const qNorm = q.text.trim();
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

  let pendingDecisionAnswer: { text: string; at: number } | null = null;
  const optAnswer = optimisticIntents.find((it) => it.kind === 'decision_answer');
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
    unansweredHostIds: [...waitingHosts],
    pendingDecisionAnswer,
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

  // 会话头硬上限（默认 200）：优先淘汰非 pinned_active 中最旧查看的条目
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
