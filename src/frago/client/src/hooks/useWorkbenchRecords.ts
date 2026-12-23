/**
 * useWorkbenchRecords — 会话工作台中栏记录流的薄 L3/L4 读适配与分页控制器（PM-RELEASE-20261216-SESSION-LEDGER-3 Gate 4A）。
 *
 * 严格落实四层垂直清退纪律：
 * - 物理清零模块级 `recordsCache` 影子缓存、1 秒抢跑轮询（FAST_POLL）、Hook 内独立 WS 监听、
 *   以及 `outbound` / `trails` / `awaitingSince` / `deliveredAt` 局部状态；
 * - 记录流唯一内存真源归 L3 `useSessionLedgerStore`，实时推送唯一入口归 L2 `SessionSyncEngine`；
 * - 渲染期同步对齐 `activeSession.current` 并逐层执行 `filterRecordsForSession` 跨会话归属隔离。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import i18n from '@/i18n';
import { filterRecordsForSession } from '@/ontology/runtime';
import {
  selectLatestDeliveredAt,
  selectOutboundEnvelopes,
  selectSendTrails,
} from '@/selectors/sessionWorkbenchSelectors';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

/** 一页拉多少条。服务端上限 500，这里取默认的 200。 */
export const PAGE_SIZE = 200;

/** 首屏自动向前补页的目标最小可见对话条数与最大自动补取页数。 */
export const MIN_TALK_RECORDS = 40;
export const MAX_BACKFILL_PAGES = 10;

/** 活会话断连兜底轮询周期（5 秒）。 */
export const POLL_INTERVAL_MS = 5_000;

/** 最后一次动静过后，多久还当这场会话是活的。 */
export const HOT_WINDOW_MS = 15 * 60_000;

/** 点开时一条记录都没取到，之后还接着问多久。 */
export const EMPTY_WAIT_MS = 2 * 60_000;

/** 发完话之后，最多等多久还认为"在等 agent 开口"。 */
export const AWAIT_REPLY_CEILING_MS = 180_000;

export type OutboundState = 'sent' | 'queued';

export interface OutboundMessage {
  id: string;
  text: string;
  attachments: number;
  skills?: string[];
  at: number;
  state: OutboundState;
}

export type SendStep =
  | 'on_its_way'
  | 'in_the_session'
  | 'queued'
  | 'picked_up'
  | 'folded_in'
  | 'answered'
  | 'failed';

export interface SendTrail {
  id: string;
  text: string;
  attachments: number;
  recordId: string | null;
  midTurn: boolean;
  steps: Partial<Record<SendStep, number>>;
  expired?: boolean;
}

/** 十六种形态。身份由形态直接表达，统一记录不设发言人字段。 */
export type RecordKind =
  | 'user.say'
  | 'agent.say'
  | 'agent.think'
  | 'tool.call'
  | 'tool.result'
  | 'subagent.dispatch'
  | 'context.inject'
  | 'media.attach'
  | 'todo.snapshot'
  | 'permission.outcome'
  | 'error'
  | 'interrupt'
  | 'context.compact'
  | 'session.state'
  | 'call.envelope'
  | 'usage.tick';

export const RECORD_KINDS: RecordKind[] = [
  'user.say',
  'agent.say',
  'agent.think',
  'tool.call',
  'tool.result',
  'subagent.dispatch',
  'context.inject',
  'media.attach',
  'todo.snapshot',
  'permission.outcome',
  'error',
  'interrupt',
  'context.compact',
  'session.state',
  'call.envelope',
  'usage.tick',
];

export type TruncationState = 'none' | 'clipped' | 'offloaded';

export interface WorkbenchRecord {
  id: string;
  session_id: string;
  group_id: string | null;
  seq: number;
  ts: number;
  kind: RecordKind;
  agent_path: string[];
  payload: Record<string, unknown>;
  raw_available: boolean;
}

export interface WorkbenchRecordsState {
  records: WorkbenchRecord[];
  recordsSessionId: string | null;
  loading: boolean;
  loadingOlder: boolean;
  hasOlder: boolean;
  error: string | null;
  loadOlder: () => Promise<void>;
  reload: () => Promise<void>;
  awaitingAgent: boolean;
  outbound: OutboundMessage[];
  deliveredAt: number | null;
  trails: SendTrail[];
}

export const AGENT_ACTIVITY: ReadonlySet<RecordKind> = new Set<RecordKind>([
  'agent.say',
  'agent.think',
  'tool.call',
  'tool.result',
  'subagent.dispatch',
  'error',
]);

/** 清空前端 L3 统一账本缓存（供测试隔离使用）。 */
export function clearWorkbenchRecordsCache(): void {
  useSessionLedgerStore.getState().reset();
}

function isAbortError(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false;
  return (err as { name?: unknown }).name === 'AbortError';
}

/** 判断记录是否属于外部生命周期协调器/人工叫停写入的中止通知。 */
export function isLifecycleStopRecord(r: WorkbenchRecord): boolean {
  if (r.kind === 'context.inject' && r.payload.channel === 'lifecycle-stop') {
    return true;
  }
  if (
    r.kind === 'error' &&
    r.payload.code === 'informational' &&
    typeof r.payload.message === 'string' &&
    r.payload.message.includes('停下')
  ) {
    return true;
  }
  return false;
}

export function trailSettled(trail: SendTrail): boolean {
  return trail.steps.answered !== undefined || trail.steps.failed !== undefined;
}

/** 插话队列那一行做了什么、带着哪句话。不是那一类记录返回 null。 */
export function queueOpOf(r: WorkbenchRecord): { op: string; content: string } | null {
  if (r.kind !== 'session.state' || r.payload.field !== 'queue-operation') return null;
  const op = typeof r.payload.operation === 'string' ? r.payload.operation : '';
  if (op) {
    const content = typeof r.payload.content === 'string' ? r.payload.content : '';
    return { op, content: content.trim() };
  }
  const to = typeof r.payload.to === 'string' ? r.payload.to : '';
  const cut = to.indexOf(' ');
  return cut < 0
    ? { op: to, content: '' }
    : { op: to.slice(0, cut), content: to.slice(cut + 1).trim() };
}

export type QueueOutcome = 'pending' | 'absorbed' | 'submitted';

export function queueOutcomes(records: WorkbenchRecord[]): Map<string, QueueOutcome> {
  const out = new Map<string, QueueOutcome>();
  const waiting: { id: string; content: string }[] = [];
  for (const r of records) {
    const q = queueOpOf(r);
    if (!q) continue;
    if (q.op === 'enqueue') {
      waiting.push({ id: r.id, content: q.content });
      out.set(r.id, 'pending');
    } else if (q.op === 'remove') {
      const at = q.content ? waiting.findIndex((w) => w.content === q.content) : 0;
      if (at >= 0 && waiting[at]) {
        out.set(waiting[at].id, 'absorbed');
        waiting.splice(at, 1);
      }
    } else if (q.op === 'dequeue') {
      const head = waiting.shift();
      if (head) out.set(head.id, 'submitted');
    }
  }
  return out;
}

export function isTalkRecord(record: WorkbenchRecord): boolean {
  if (record.kind === 'user.say' || record.kind === 'agent.say') {
    return true;
  }
  if (record.kind === 'context.inject') {
    return (
      record.payload.channel === 'queued_command' ||
      record.payload.source === 'task-notification'
    );
  }
  const q = queueOpOf(record);
  if (
    q?.op === 'enqueue' &&
    record.payload.queue_state === 'pending' &&
    !q.content.startsWith('<task-notification>')
  ) {
    return true;
  }
  return false;
}

export function countTalkRecords(records: WorkbenchRecord[]): number {
  const outcomes = queueOutcomes(records);
  let count = 0;
  for (const r of records) {
    const state = outcomes.get(r.id);
    const effective =
      state && r.payload.queue_state !== state
        ? { ...r, payload: { ...r.payload, queue_state: state } }
        : r;
    if (isTalkRecord(effective)) count += 1;
  }
  return count;
}

/**
 * 实时推送或增量记录合并纯函数（强制跨会话归属隔离 + 序号归位 + 窗前历史丢弃）。
 */
export function mergePushed(
  prev: WorkbenchRecord[],
  batch: WorkbenchRecord[],
  sessionId?: string | null
): WorkbenchRecord[] {
  const base = sessionId ? filterRecordsForSession(prev, sessionId) : prev;
  const incoming = sessionId ? filterRecordsForSession(batch, sessionId) : batch;
  const held = new Set(base.map((r) => r.id));
  const windowStart = base.length ? base[0].seq : Number.NEGATIVE_INFINITY;
  const fresh = incoming
    .filter((r) => !held.has(r.id) && r.seq >= windowStart)
    .sort((a, b) => a.seq - b.seq);
  if (!fresh.length) return base;
  const tail = base.length ? base[base.length - 1].seq : Number.NEGATIVE_INFINITY;
  if (fresh[0].seq >= tail) return [...base, ...fresh];
  const merged: WorkbenchRecord[] = [];
  let i = 0;
  for (const r of base) {
    while (i < fresh.length && fresh[i].seq < r.seq) merged.push(fresh[i++]);
    merged.push(r);
  }
  while (i < fresh.length) merged.push(fresh[i++]);
  return merged;
}

export async function fetchWorkbenchRecords(
  sessionId: string,
  opts: { after?: number; limit?: number; tail?: boolean; signal?: AbortSignal } = {}
): Promise<WorkbenchRecord[]> {
  const { after = 0, limit = PAGE_SIZE, tail = false, signal } = opts;
  const query = tail ? `tail=true&limit=${limit}` : `after=${after}&limit=${limit}`;
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/records?${query}`,
    signal ? { signal } : undefined
  );
  if (!res.ok) {
    throw new Error(i18n.t('workbench.errors.recordsFetchFailed', { status: res.status }));
  }
  const rows = (await res.json()) as WorkbenchRecord[];
  return filterRecordsForSession(rows, sessionId);
}

export async function fetchWorkbenchRaw(
  sessionId: string,
  recordId: string
): Promise<unknown> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/records/${encodeURIComponent(recordId)}/raw` +
      `?session_id=${encodeURIComponent(sessionId)}`
  );
  if (!res.ok) {
    throw new Error(i18n.t('workbench.errors.rawWithheld', { status: res.status }));
  }
  return res.json();
}

const EMPTY_RECORDS: WorkbenchRecord[] = [];

export function useWorkbenchRecords(
  sessionId: string | null,
  opts: { live?: boolean } = {}
): WorkbenchRecordsState {
  const { live = false } = opts;
  const ledgerEntry = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId] : undefined
  );

  // 渲染期立即同步活动会话标识，杜绝切换瞬间旧会话异步回调串写新会话
  const activeSession = useRef<string | null>(sessionId);
  activeSession.current = sessionId;

  const records = useMemo(() => {
    if (!sessionId || !ledgerEntry?.records.items.length) return EMPTY_RECORDS;
    return filterRecordsForSession(ledgerEntry.records.items, sessionId);
  }, [sessionId, ledgerEntry?.records.items]);

  const hasOlder = Boolean(sessionId && ledgerEntry?.records.hasOlder);
  const loadedInLedger = Boolean(sessionId && ledgerEntry?.records.loaded);
  const recordsSessionId = sessionId && records.length > 0 ? sessionId : null;

  const [loading, setLoading] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [settledFor, setSettledFor] = useState<string | null>(() =>
    loadedInLedger ? sessionId : null
  );

  const inflightNewer = useRef<string | null>(null);
  const inflightOlder = useRef<string | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const hotUntil = useRef(0);
  const liveRef = useRef(live);
  liveRef.current = live;

  const getScopedCurrentRecords = useCallback((sid: string): WorkbenchRecord[] => {
    const entry = useSessionLedgerStore.getState().sessionsById[sid];
    if (!entry?.records.items.length) return [];
    return filterRecordsForSession(entry.records.items, sid);
  }, []);

  const backfillOlderPages = useCallback(
    async (sid: string, signal?: AbortSignal) => {
      if (inflightOlder.current === sid) return;
      inflightOlder.current = sid;
      if (activeSession.current === sid) setLoadingOlder(true);
      try {
        let backfillPages = 0;
        while (backfillPages < MAX_BACKFILL_PAGES) {
          if (activeSession.current !== sid || signal?.aborted) return;
          const current = getScopedCurrentRecords(sid);
          if (
            !current.length ||
            current[0].seq <= 0 ||
            countTalkRecords(current) >= MIN_TALK_RECORDS
          ) {
            break;
          }
          const firstSeq = current[0].seq;
          const start = Math.max(0, firstSeq - PAGE_SIZE);
          const count = firstSeq - start;
          if (count <= 0) break;

          const olderBatch = await fetchWorkbenchRecords(sid, {
            after: start,
            limit: count,
            signal,
          });
          if (activeSession.current !== sid || signal?.aborted) return;

          const latest = getScopedCurrentRecords(sid);
          const ceiling = latest.length ? latest[0].seq : Number.POSITIVE_INFINITY;
          const older = filterRecordsForSession(olderBatch, sid).filter((r) => r.seq < ceiling);
          if (!older.length) {
            useSessionLedgerStore.getState().prependOlderRecords(sid, [], false);
            break;
          }
          const nextHasOlder = older[0].seq > 0;
          useSessionLedgerStore.getState().prependOlderRecords(sid, older, nextHasOlder);
          backfillPages += 1;
        }
      } catch (e) {
        if (isAbortError(e) || signal?.aborted || activeSession.current !== sid) return;
      } finally {
        if (inflightOlder.current === sid) inflightOlder.current = null;
        if (activeSession.current === sid) setLoadingOlder(false);
      }
    },
    [getScopedCurrentRecords]
  );

  const loadTail = useCallback(
    async (sid: string, options: { silent?: boolean; signal?: AbortSignal } = {}) => {
      if (inflightNewer.current === sid) return;
      const { silent = false, signal = abortControllerRef.current?.signal } = options;
      inflightNewer.current = sid;
      if (!silent && activeSession.current === sid) {
        setLoading(true);
        setError(null);
      }
      let shouldBackfill = false;
      try {
        const firstBatch = await fetchWorkbenchRecords(sid, {
          tail: true,
          limit: PAGE_SIZE,
          signal,
        });
        if (activeSession.current !== sid || signal?.aborted) return;
        const nextHasOlder = firstBatch.length > 0 && firstBatch[0].seq > 0;
        useSessionLedgerStore.getState().applyRecordsSnapshot(sid, firstBatch, {
          reset: true,
          hasOlder: nextHasOlder,
          windowKind: 'full_tail',
        });
        if (!firstBatch.length) {
          hotUntil.current = Math.max(hotUntil.current, Date.now() + EMPTY_WAIT_MS);
        }
        shouldBackfill =
          firstBatch.length > 0 &&
          nextHasOlder &&
          countTalkRecords(firstBatch) < MIN_TALK_RECORDS;
      } catch (e) {
        if (isAbortError(e) || signal?.aborted || activeSession.current !== sid) return;
        if (!silent) {
          setError(e instanceof Error ? e.message : String(e));
        }
      } finally {
        if (inflightNewer.current === sid) inflightNewer.current = null;
        if (activeSession.current === sid && !signal?.aborted) {
          setLoading(false);
          setSettledFor(sid);
        }
      }

      if (shouldBackfill && activeSession.current === sid && !signal?.aborted) {
        void backfillOlderPages(sid, signal);
      }
    },
    [backfillOlderPages]
  );

  const pickUpTail = useCallback(async (sid: string): Promise<number> => {
    if (inflightNewer.current === sid) return 0;
    const signal = abortControllerRef.current?.signal;
    inflightNewer.current = sid;
    try {
      const batch = await fetchWorkbenchRecords(sid, { tail: true, limit: PAGE_SIZE, signal });
      if (activeSession.current !== sid || signal?.aborted || !batch.length) return 0;
      const nextHasOlder = batch[0].seq > 0;
      useSessionLedgerStore.getState().applyRecordsSnapshot(sid, batch, {
        reset: true,
        hasOlder: nextHasOlder,
        windowKind: 'full_tail',
      });
      hotUntil.current = Date.now() + HOT_WINDOW_MS;
      return batch.length;
    } catch {
      return 0;
    } finally {
      if (inflightNewer.current === sid) inflightNewer.current = null;
    }
  }, []);

  const appendNewer = useCallback(
    async (sid: string): Promise<number> => {
      if (inflightNewer.current === sid) return 0;
      const current = getScopedCurrentRecords(sid);
      const last = current[current.length - 1];
      if (!last) return pickUpTail(sid);

      const signal = abortControllerRef.current?.signal;
      let renumbered = false;
      let taken = 0;
      inflightNewer.current = sid;
      try {
        const batch = await fetchWorkbenchRecords(sid, {
          after: last.seq,
          limit: PAGE_SIZE,
          signal,
        });
        if (activeSession.current !== sid || signal?.aborted) return 0;
        if (!batch.length || batch[0].id !== last.id) {
          renumbered = true;
        } else {
          const latest = getScopedCurrentRecords(sid);
          const merged = mergePushed(latest, batch, sid);
          if (merged !== latest) {
            useSessionLedgerStore.getState().applyRecordsSnapshot(sid, merged, { reset: false });
          }
          taken = batch.length - 1;
          if (taken > 0) hotUntil.current = Date.now() + HOT_WINDOW_MS;
        }
      } catch {
        return 0;
      } finally {
        if (inflightNewer.current === sid) inflightNewer.current = null;
      }
      return renumbered ? await pickUpTail(sid) : taken;
    },
    [getScopedCurrentRecords, pickUpTail]
  );

  const reload = useCallback(async () => {
    if (!sessionId) return;
    hotUntil.current = Date.now() + HOT_WINDOW_MS;
    await loadTail(sessionId);
  }, [sessionId, loadTail]);

  useEffect(() => {
    abortControllerRef.current?.abort();
    const controller = sessionId ? new AbortController() : null;
    abortControllerRef.current = controller;

    activeSession.current = sessionId;
    hotUntil.current = 0;
    setError(null);
    setLoadingOlder(false);

    if (!sessionId) {
      setLoading(false);
      return () => {
        controller?.abort();
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null;
        }
      };
    }

    useSessionLedgerStore.getState().setActiveSession(sessionId);
    const existing = useSessionLedgerStore.getState().sessionsById[sessionId];
    const hasWarm = Boolean(existing?.records.loaded);
    const isFullTail = existing?.records.windowKind === 'full_tail';

    if (hasWarm) {
      setLoading(false);
      setSettledFor(sessionId);
      const hasTruncatedPreview = existing.records.items.some((r) =>
        Boolean(r.payload?._cache_truncated)
      );
      if (isFullTail && existing.records.items.length > 0 && !hasTruncatedPreview) {
        void appendNewer(sessionId);
      } else {
        // partial_probe（浮窗 40 条）/ hydrated_tail（L2 120 条）/ 含 32KB 裁剪预览：
        // 秒显已有预览，但仍后台静默拉取完整 200 条尾页并按需 backfillOlderPages，升级为 full_tail。
        void loadTail(sessionId, { silent: true, signal: controller?.signal });
      }
    } else {
      void loadTail(sessionId, { signal: controller?.signal });
    }

    return () => {
      controller?.abort();
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null;
      }
      if (inflightNewer.current === sessionId) inflightNewer.current = null;
      if (inflightOlder.current === sessionId) inflightOlder.current = null;
    };
  }, [sessionId, loadTail, appendNewer]);

  useEffect(() => {
    if (!sessionId || !live) return;
    if (getScopedCurrentRecords(sessionId).length > 0) return;
    void pickUpTail(sessionId);
  }, [sessionId, live, getScopedCurrentRecords, pickUpTail]);

  const loadOlder = useCallback(async () => {
    if (!sessionId || !hasOlder || loadingOlder || inflightOlder.current === sessionId) return;
    const signal = abortControllerRef.current?.signal;
    inflightOlder.current = sessionId;
    setLoadingOlder(true);
    try {
      const current = getScopedCurrentRecords(sessionId);
      const first = current[0];
      if (!first || activeSession.current !== sessionId) return;
      const start = Math.max(0, first.seq - PAGE_SIZE);
      const count = first.seq - start;
      if (count <= 0) {
        useSessionLedgerStore.getState().prependOlderRecords(sessionId, [], false);
        return;
      }
      const batch = await fetchWorkbenchRecords(sessionId, { after: start, limit: count, signal });
      if (activeSession.current !== sessionId || signal?.aborted) return;
      const latest = getScopedCurrentRecords(sessionId);
      const ceiling = latest.length ? latest[0].seq : Number.POSITIVE_INFINITY;
      const older = filterRecordsForSession(batch, sessionId).filter((r) => r.seq < ceiling);
      const nextHasOlder = start > 0;
      useSessionLedgerStore.getState().prependOlderRecords(sessionId, older, nextHasOlder);
    } catch (e) {
      if (isAbortError(e) || signal?.aborted || activeSession.current !== sessionId) return;
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (inflightOlder.current === sessionId) inflightOlder.current = null;
      if (activeSession.current === sessionId) setLoadingOlder(false);
    }
  }, [sessionId, hasOlder, loadingOlder, getScopedCurrentRecords]);

  // 单一 5 秒断连兜底轮询（物理移除 1 秒抢跑快轮询；WS 实时增量已统一由 SessionSyncEngine 写入 L3）
  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;

    const schedule = () => {
      timer = setTimeout(tick, POLL_INTERVAL_MS);
    };

    const tick = async () => {
      if (cancelled) return;
      const visible =
        typeof document === 'undefined' || document.visibilityState === 'visible';
      const awake = liveRef.current || hotUntil.current >= Date.now();
      if (visible && awake) {
        await appendNewer(sessionId);
      }
      if (!cancelled) schedule();
    };

    schedule();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [sessionId, appendNewer]);

  const outbound = useMemo<OutboundMessage[]>(() => {
    const envelopes = selectOutboundEnvelopes(ledgerEntry);
    return envelopes.map((env) => ({
      id: env.id,
      text: env.text,
      attachments: env.attachments,
      ...(env.skills ? { skills: env.skills } : {}),
      at: env.at,
      state: env.state,
    }));
  }, [ledgerEntry]);

  const trails = useMemo<SendTrail[]>(() => selectSendTrails(ledgerEntry), [ledgerEntry]);
  const deliveredAt = useMemo<number | null>(
    () => selectLatestDeliveredAt(ledgerEntry),
    [ledgerEntry]
  );
  const awaitingAgent = outbound.length > 0;

  return {
    records,
    recordsSessionId,
    loading: loading || (sessionId !== null && !loadedInLedger && settledFor !== sessionId),
    loadingOlder,
    hasOlder,
    error,
    loadOlder,
    reload,
    awaitingAgent,
    outbound,
    deliveredAt,
    trails,
  };
}
