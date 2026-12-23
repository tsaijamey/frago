/**
 * useSessionQueue — 会话工作台自有消息队列（Message Queue · 权威真源瘦身版）。
 *
 * 严格落实 PM-RELEASE-20261223-ARCH-PERF-OVERHAUL-1：
 * 1. 清退前端 530+ 行 Shell 分词 / 轮次切分双写队列门控副本，优先直接消费服务端下发的
 *    `effective_blocked_by_card` / `head_is_card_answer` / `stop_turn_id` 权威字段；
 * 2. 仅保留极简乐观核销与旧版服务端缺字段时的轻量兜底；
 * 3. 拆除 T4 同帧双发（同步引擎运行时仅走 POST /reconcile）；
 * 4. 删除与重排操作均走 L2 OptimisticIntent 网关，失败经 ComposerNotice 透出可恢复提示。
 */

import { useCallback, useEffect, useMemo, useRef } from 'react';
import {
  enqueueSessionMessageCommand,
  removeSessionQueueItemCommand,
  reorderSessionQueueCommand,
  resumeSessionQueueCommand,
} from '@/commands/sessionCommands';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import {
  extractHumanReplyText,
  isIntentActive,
  isQueueCircuitBreakerBlockReason,
} from '@/ontology/runtime';
import { getSessionSyncEngine } from '@/services/sessionSyncEngine';
import {
  selectEffectiveQueueItems,
  selectServerQueueItems,
  useSessionLedgerStore,
} from '@/stores/sessionLedgerStore';
import {
  isCardAnswer,
  parseUiComponentOutput,
  splitTrailingBlock,
} from '@/utils/decisionBlock';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

const BOOKKEEPING_KINDS = new Set([
  'call.envelope',
  'session.state',
  'todo.snapshot',
  'usage.tick',
]);

export interface QueuedMessageItem {
  id: string;
  text: string;
  skills: string[];
  employees?: string[];
  attachments: number;
  created_at: number;
  /** 仅在客户端提交尚在途、未收到服务端落盘确认时为 true。 */
  optimistic?: boolean;
}

export interface SessionQueueResponse {
  sid: string;
  items: QueuedMessageItem[];
  queue_rev?: number;
  server_boot_id?: string;
  session_stopped?: boolean;
  stop_turn_id?: string | null;
  blocked_by_card?: boolean;
  can_inject?: boolean;
  queue_suspended?: boolean;
  block_reason?: string | null;
  abort_epoch?: number;
  effective_blocked_by_card?: boolean;
  head_is_card_answer?: boolean;
}

export interface DrainQueueResponse {
  sid: string;
  injected: boolean;
  reason: string;
  item: QueuedMessageItem | null;
  items: QueuedMessageItem[];
  queue_rev?: number;
  server_boot_id?: string;
  queue_suspended?: boolean;
  block_reason?: string | null;
  abort_epoch?: number;
  effective_blocked_by_card?: boolean;
  head_is_card_answer?: boolean;
}

/** 极简兜底：仅当旧版服务端未返回 effective_blocked_by_card 时，检查末尾最后一条未回复主线记录是否含交互卡。 */
function fallbackHasTailStopCard(records: readonly WorkbenchRecord[]): boolean {
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const r = records[i];
    if (r.agent_path.length > 0 || BOOKKEEPING_KINDS.has(r.kind)) continue;
    if (extractHumanReplyText(r) !== null) return false;
    if (r.kind === 'agent.say') {
      const text = typeof r.payload.text === 'string' ? r.payload.text : '';
      if (!text.trim()) continue;
      if (splitTrailingBlock(text) !== null) return true;
      const parsed = parseUiComponentOutput(text);
      return Boolean(parsed?.ok);
    }
    if (r.kind === 'tool.result' && r.payload.status !== 'error') {
      const body = typeof r.payload.body === 'string' ? r.payload.body : '';
      if (body.includes('"frago_ui_component"')) {
        const parsed = parseUiComponentOutput(body);
        if (parsed?.ok) return true;
      }
    }
  }
  return false;
}

/** 极简兜底：仅当旧版服务端未返回 stop_turn_id 时，取末尾最后一条非空实质回复的 id。 */
function fallbackDetectStopTurnId(records: readonly WorkbenchRecord[]): string | null {
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const r = records[i];
    if (r.agent_path.length > 0 || BOOKKEEPING_KINDS.has(r.kind)) continue;
    if (r.kind === 'context.inject') {
      if (r.payload.channel === 'queued_command' && r.payload.queue_state === 'pending') {
        return r.id || 'stop';
      }
      continue;
    }
    if (r.kind === 'agent.say') {
      const text = typeof r.payload.text === 'string' ? r.payload.text : '';
      return text.trim() ? r.id || 'stop' : null;
    }
    if (r.kind === 'tool.result' && r.payload.status !== 'error') {
      const body = typeof r.payload.body === 'string' ? r.payload.body : '';
      if (body.includes('"frago_ui_component"') && parseUiComponentOutput(body)?.ok) {
        return r.id || 'stop';
      }
    }
    return null;
  }
  return null;
}

export async function fetchSessionQueue(sessionId: string): Promise<SessionQueueResponse> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue`
  );
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}`);
  }
  return (await res.json()) as SessionQueueResponse;
}

export async function enqueueSessionMessage(
  sessionId: string,
  text: string,
  images: string[] = [],
  documents: { name: string; data: string }[] = [],
  skills: string[] = [],
  employees: string[] = []
): Promise<{
  sid: string;
  item: QueuedMessageItem;
  items: QueuedMessageItem[];
  queue_rev?: number;
  server_boot_id?: string;
  queue_suspended?: boolean;
  block_reason?: string | null;
  abort_epoch?: number;
}> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        images,
        documents,
        skills,
        ...(employees.length ? { employees } : {}),
      }),
    }
  );
  if (!res.ok) {
    let detail = '';
    try {
      const body = (await res.json()) as { detail?: unknown };
      if (typeof body.detail === 'string' && body.detail.trim()) detail = body.detail.trim();
    } catch {
      /* ignore */
    }
    throw new Error(
      detail && !/\bHTTP\s*\d{3}\b/i.test(detail)
        ? detail
        : '暂时无法加入排队，已保留你的内容，请稍后重试'
    );
  }
  return (await res.json()) as {
    sid: string;
    item: QueuedMessageItem;
    items: QueuedMessageItem[];
    queue_rev?: number;
    server_boot_id?: string;
    queue_suspended?: boolean;
    block_reason?: string | null;
    abort_epoch?: number;
  };
}

interface QueueMutationResponse {
  items?: QueuedMessageItem[];
  queue_rev?: number;
  abort_epoch?: number;
  queue_suspended?: boolean;
  block_reason?: string | null;
  server_boot_id?: string;
}

async function deleteSessionQueueItemRaw(
  sessionId: string,
  itemId: string
): Promise<QueueMutationResponse> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue/${encodeURIComponent(itemId)}`,
    { method: 'DELETE' }
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as QueueMutationResponse;
}

export async function deleteSessionQueueItem(
  sessionId: string,
  itemId: string
): Promise<QueuedMessageItem[]> {
  const data = await deleteSessionQueueItemRaw(sessionId, itemId);
  return data.items ?? [];
}

async function reorderSessionQueueRaw(
  sessionId: string,
  itemIds: string[]
): Promise<QueueMutationResponse> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ item_ids: itemIds }),
    }
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as QueueMutationResponse;
}

export async function reorderSessionQueue(
  sessionId: string,
  itemIds: string[]
): Promise<QueuedMessageItem[]> {
  const data = await reorderSessionQueueRaw(sessionId, itemIds);
  return data.items ?? [];
}

export async function drainSessionQueue(sessionId: string): Promise<DrainQueueResponse> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue/drain`,
    { method: 'POST' }
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as DrainQueueResponse;
}

export interface UseSessionQueueOptions {
  records: WorkbenchRecord[];
  recordsSessionId: string | null;
  running: boolean;
  onInjected?: (item: QueuedMessageItem) => void;
}

export function useSessionQueue(
  sessionId: string | null,
  { records, recordsSessionId, running, onInjected }: UseSessionQueueOptions
) {
  const entry = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId] : undefined
  );
  const recordsMatchSession = Boolean(sessionId && recordsSessionId === sessionId);

  const serverItems = useMemo(() => selectServerQueueItems(entry), [entry]);
  const items = useMemo(
    () => selectEffectiveQueueItems(entry, recordsMatchSession ? records : undefined),
    [entry, recordsMatchSession, records]
  );
  const queueSuspended = entry?.queue.queueSuspended ?? false;
  const blockReason = entry?.queue.blockReason ?? null;
  const abortEpoch = entry?.watermark.abortEpoch ?? 0;
  const resuming = useMemo(
    () =>
      Boolean(entry?.optimistic.some((it) => it.kind === 'queue_resume' && isIntentActive(it))),
    [entry]
  );

  const activeSessionRef = useRef<string | null>(sessionId);
  activeSessionRef.current = sessionId;
  const abortEpochRef = useRef(0);
  abortEpochRef.current = abortEpoch;
  const onInjectedRef = useRef(onInjected);
  onInjectedRef.current = onInjected;
  const drainingRef = useRef(false);
  const lastDrainedTurnRef = useRef<string | null>(null);

  const reload = useCallback(async (sid: string | null = activeSessionRef.current) => {
    if (!sid) return;
    try {
      const data = await fetchSessionQueue(sid);
      const store = useSessionLedgerStore.getState();
      store.applyQueueSnapshot(sid, {
        items: data.items ?? [],
        queueRev: typeof data.queue_rev === 'number' ? data.queue_rev : undefined,
        abortEpoch: typeof data.abort_epoch === 'number' ? data.abort_epoch : undefined,
        queueSuspended: data.queue_suspended ?? false,
        blockReason: data.block_reason ?? null,
        effectiveBlockedByCard: data.effective_blocked_by_card,
        headIsCardAnswer: data.head_is_card_answer,
        serverBootId: data.server_boot_id ?? null,
        allowUnversioned: typeof data.queue_rev !== 'number',
      });
      if (
        typeof data.session_stopped === 'boolean' ||
        data.stop_turn_id !== undefined ||
        typeof data.blocked_by_card === 'boolean' ||
        typeof data.effective_blocked_by_card === 'boolean'
      ) {
        store.applyRuntimeSnapshot(
          sid,
          {
            ...(typeof data.session_stopped === 'boolean'
              ? { sessionStopped: data.session_stopped }
              : {}),
            ...(data.stop_turn_id !== undefined ? { stopTurnId: data.stop_turn_id } : {}),
            ...(typeof data.blocked_by_card === 'boolean'
              ? { blockedByCard: data.blocked_by_card }
              : {}),
            ...(typeof data.effective_blocked_by_card === 'boolean'
              ? { effectiveBlockedByCard: data.effective_blocked_by_card }
              : {}),
          },
          { abortEpoch: data.abort_epoch, serverBootId: data.server_boot_id ?? null }
        );
      }
    } catch {
      /* 静默降级：保留 L1 账本上次权威快照，避免瞬时网络抖动清空用户排队视图 */
    }
  }, []);

  useEffect(() => {
    useSessionLedgerStore.getState().setActiveSession(sessionId);
    drainingRef.current = false;
    lastDrainedTurnRef.current = null;
    if (!sessionId) return;
    void reload(sessionId);
  }, [sessionId, reload]);

  const recordsRef = useRef(records);
  recordsRef.current = records;
  const lastRecord = records.length > 0 ? records[records.length - 1] : null;
  const recordsSig = recordsMatchSession
    ? `${records.length}:${records[0]?.id ?? ''}:${lastRecord?.id ?? ''}:${lastRecord?.seq ?? 0}`
    : '';

  // 同步记录流切片到前端统一账本并执行 T4 跨切片因果对账：
  // 拆除同帧双发：L2 SessionSyncEngine 已启动时仅发单次 POST /reconcile（含最新 queue 切片），
  // 仅在引擎未启动的隔离环境才退回 reload(sessionId)。
  useEffect(() => {
    if (!sessionId || !recordsMatchSession || recordsRef.current.length === 0) return;
    const { needsQueueReconcile } = useSessionLedgerStore
      .getState()
      .applyRecordsSnapshot(sessionId, recordsRef.current);
    if (needsQueueReconcile) {
      const engine = getSessionSyncEngine();
      if (engine.isStarted()) {
        void engine.reconcileSessionIds([sessionId]);
      } else {
        void reload(sessionId);
      }
    }
  }, [sessionId, recordsMatchSession, recordsSig, reload]);

  // 同步运行态标志到账本，供优先级分片对账与 GC 保护识别
  useEffect(() => {
    if (!sessionId) return;
    useSessionLedgerStore.getState().applyRuntimeSnapshot(sessionId, { running });
  }, [sessionId, running]);

  // 优先直接消费后端权威下发的 effective_blocked_by_card / head_is_card_answer / stop_turn_id；
  // 仅在旧回包缺字段时使用极简兜底，彻底清退 530 行双写队列门控。
  const headIsCardAnswer = useMemo(() => {
    const head = serverItems[0] ?? items[0];
    if (head && typeof head.text === 'string') {
      return isCardAnswer(head.text.trimStart());
    }
    return Boolean(entry?.queue.headIsCardAnswer);
  }, [serverItems, items, entry?.queue.headIsCardAnswer]);

  const blockedByCard = useMemo(() => {
    if (headIsCardAnswer) return false;
    if (entry?.queue.hasAuthoritativeCardGate) {
      return entry.queue.effectiveBlockedByCard;
    }
    if (typeof entry?.runtime.effectiveBlockedByCard === 'boolean') {
      return entry.runtime.effectiveBlockedByCard;
    }
    if (typeof entry?.runtime.blockedByCard === 'boolean') {
      return entry.runtime.blockedByCard;
    }
    return recordsMatchSession ? fallbackHasTailStopCard(records) : false;
  }, [
    headIsCardAnswer,
    entry?.queue.hasAuthoritativeCardGate,
    entry?.queue.effectiveBlockedByCard,
    entry?.runtime.effectiveBlockedByCard,
    entry?.runtime.blockedByCard,
    recordsMatchSession,
    records,
  ]);

  const stopTurnId = useMemo(() => {
    if (entry?.runtime.stopTurnId !== undefined) {
      return entry.runtime.stopTurnId;
    }
    return recordsMatchSession ? fallbackDetectStopTurnId(records) : null;
  }, [entry?.runtime.stopTurnId, recordsMatchSession, records]);

  const enqueue = useCallback(
    async (
      text: string,
      images: string[] = [],
      documents: { name: string; data: string }[] = [],
      skills: string[] = [],
      employees: string[] = []
    ) => {
      if (!sessionId) return null;
      return enqueueSessionMessageCommand({
        sessionId,
        text,
        images,
        documents,
        skills,
        employees,
      });
    },
    [sessionId]
  );

  const remove = useCallback(
    async (itemId: string): Promise<boolean> => {
      if (!sessionId) return false;
      const ok = await removeSessionQueueItemCommand(sessionId, itemId);
      if (!ok) {
        // 失败意图已写入账本并由 ComposerNotice 透出可恢复提示，同时后台同步权威队列顺序
        void reload(sessionId);
      }
      return ok;
    },
    [sessionId, reload]
  );

  const move = useCallback(
    async (itemId: string, direction: 'up' | 'down'): Promise<boolean> => {
      if (!sessionId) return false;
      if (itemId.startsWith('optimistic-')) return false;
      const idx = serverItems.findIndex((it) => it.id === itemId);
      if (idx < 0) return false;
      const targetIdx = direction === 'up' ? idx - 1 : idx + 1;
      if (targetIdx < 0 || targetIdx >= serverItems.length) return false;
      const next = [...serverItems];
      const [moved] = next.splice(idx, 1);
      next.splice(targetIdx, 0, moved);
      const ok = await reorderSessionQueueCommand(sessionId, next);
      if (!ok) {
        // 失败意图已写入账本并由 ComposerNotice 透出可恢复提示，同时后台同步权威队列顺序
        void reload(sessionId);
      }
      return ok;
    },
    [sessionId, serverItems, reload]
  );

  const resume = useCallback(async (): Promise<boolean> => {
    if (!sessionId) return false;
    return resumeSessionQueueCommand(sessionId);
  }, [sessionId]);

  // 当且仅当会话已收尾、检测到可注入轮次、非挂起态、且末尾无交互卡时，触发自动注入最早一条已落盘消息
  useEffect(() => {
    if (!sessionId || !recordsMatchSession) return;
    if (serverItems.length === 0) return;
    if (running) return;
    if (!stopTurnId) return;
    if (blockedByCard) return;
    if (
      queueSuspended ||
      blockReason === 'queue_suspended' ||
      isQueueCircuitBreakerBlockReason(blockReason)
    ) {
      return;
    }

    const expectedEpoch = abortEpoch;
    const turnKey = `${sessionId}:${stopTurnId}:${expectedEpoch}`;
    if (drainingRef.current || lastDrainedTurnRef.current === turnKey) return;

    drainingRef.current = true;
    const timer = setTimeout(async () => {
      try {
        if (activeSessionRef.current !== sessionId || abortEpochRef.current !== expectedEpoch) {
          return;
        }
        const res = await drainSessionQueue(sessionId);
        useSessionLedgerStore.getState().applyQueueSnapshot(sessionId, {
          items: res.items ?? [],
          queueRev: typeof res.queue_rev === 'number' ? res.queue_rev : undefined,
          abortEpoch: typeof res.abort_epoch === 'number' ? res.abort_epoch : undefined,
          queueSuspended: res.queue_suspended,
          blockReason: res.block_reason,
          effectiveBlockedByCard: res.effective_blocked_by_card,
          headIsCardAnswer: res.head_is_card_answer,
          serverBootId: res.server_boot_id ?? null,
          allowUnversioned: typeof res.queue_rev !== 'number',
        });
        if (activeSessionRef.current !== sessionId) return;
        if (res.injected && res.item) {
          lastDrainedTurnRef.current = turnKey;
          onInjectedRef.current?.(res.item);
        }
      } catch {
        /* ignore drain transient failure */
      } finally {
        drainingRef.current = false;
      }
    }, 350);

    return () => {
      clearTimeout(timer);
      drainingRef.current = false;
    };
  }, [
    sessionId,
    recordsMatchSession,
    serverItems.length,
    running,
    stopTurnId,
    blockedByCard,
    queueSuspended,
    blockReason,
    abortEpoch,
  ]);

  return {
    items,
    blockedByCard,
    stopTurnId,
    queueSuspended,
    blockReason,
    abortEpoch,
    resuming,
    enqueue,
    remove,
    move,
    resume,
    reload,
  };
}
