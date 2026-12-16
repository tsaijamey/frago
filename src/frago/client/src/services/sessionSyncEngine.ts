/**
 * SessionSyncEngine — 前端五道确定性对账同步引擎（PM-RELEASE-20261216-SESSION-LEDGER-2 Phase 2）。
 *
 * - T1：统一消费 WebSocket 事件（CONNECTED server_boot_id / SESSION_QUEUE_UPDATE / SESSION_TURN_DONE）；
 * - T2：WebSocket 断线重连（onConnect）批量分片对账；
 * - T3：切回前台（visibilitychange -> visible）与网络恢复（online）2s 防抖批量对账；
 * - T4：跨切片因果核销（记录流新出现 user.say 且队列非空，或乐观意图 5s 超时）；
 * - T5：活跃态低频 5s 兜底（仅在存在非空队列或在途乐观项时激活，全空立刻停表）。
 */

import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import {
  RECONCILE_MAX_BATCH_SESSIONS,
  buildReconcileBatches,
  type ReconcileBatchCandidate,
} from '@/ontology/runtime';
import {
  useSessionLedgerStore,
  type LedgerQueuedItem,
  type SessionLedgerEntry,
} from '@/stores/sessionLedgerStore';
import type { CallbackInboxSummary } from '@/types/api';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';
const VISIBILITY_COOLDOWN_MS = 2_000;
const ACTIVE_POLL_INTERVAL_MS = 5_000;

export interface ReconcileSessionDelta {
  unchanged?: boolean;
  missing?: boolean;
  watermark?: {
    server_boot_id: string;
    turn_seq: number;
    abort_epoch: number;
    record_max_seq: number;
    record_tail_id: string | null;
    queue_rev: number;
    inbox_rev: number;
  };
  runtime?: {
    session_id: string;
    session_stopped?: boolean;
    stop_turn_id?: string | null;
    blocked_by_card?: boolean;
    effective_blocked_by_card?: boolean;
    queue_suspended?: boolean;
    block_reason?: string | null;
    turn_seq?: number;
    abort_epoch?: number;
  };
  queue?: {
    items: LedgerQueuedItem[];
    queue_rev: number;
    abort_epoch?: number;
    queue_suspended?: boolean;
    block_reason?: string | null;
    effective_blocked_by_card?: boolean;
    head_is_card_answer?: boolean;
  };
  inbox?: CallbackInboxSummary & { inbox_rev: number };
  records_delta?: WorkbenchRecord[];
  records_reset?: boolean;
}

export interface ReconcileApiResponse {
  server_boot_id: string;
  server_time_ms: number;
  results: Record<string, ReconcileSessionDelta>;
}

export class SessionSyncEngine {
  private started = false;
  private unsubscribers: Array<() => void> = [];
  private activeTimer: ReturnType<typeof setInterval> | null = null;
  private lastVisibilitySyncAt = 0;
  private inflightReconcile = false;

  start(): void {
    if (this.started) return;
    this.started = true;

    const ws = getWebSocketClient();

    // T1: 统一 WS 事件消费
    this.unsubscribers.push(
      ws.on(MessageType.CONNECTED, (msg: WebSocketMessage) => {
        const bootId = typeof msg.data?.server_boot_id === 'string' ? msg.data.server_boot_id : '';
        if (bootId) {
          const changed = useSessionLedgerStore.getState().setServerBootId(bootId);
          if (changed) {
            void this.reconcileHotSessions();
          }
        }
      })
    );

    this.unsubscribers.push(
      ws.on(MessageType.SESSION_QUEUE_UPDATE, (msg: WebSocketMessage) => {
        const data = msg.data as
          | {
              session_id?: string;
              items?: LedgerQueuedItem[];
              queue_rev?: number;
              abort_epoch?: number;
              queue_suspended?: boolean;
              block_reason?: string | null;
              server_boot_id?: string;
            }
          | undefined;
        if (!data?.session_id || !Array.isArray(data.items)) return;
        useSessionLedgerStore.getState().applyQueueSnapshot(data.session_id, {
          items: data.items,
          queueRev: typeof data.queue_rev === 'number' ? data.queue_rev : undefined,
          abortEpoch: typeof data.abort_epoch === 'number' ? data.abort_epoch : undefined,
          queueSuspended: data.queue_suspended,
          blockReason: data.block_reason,
          serverBootId: data.server_boot_id ?? null,
          allowUnversioned: typeof data.queue_rev !== 'number',
        });
      })
    );

    this.unsubscribers.push(
      ws.on(MessageType.SESSION_TURN_DONE, (msg: WebSocketMessage) => {
        const data = msg.data as { session_id?: string; done?: boolean } | undefined;
        if (!data?.session_id || !data.done) return;
        void this.reconcileSessionIds([data.session_id]);
      })
    );

    // T2: WebSocket 断线重连全量热集对账
    if (typeof ws.onConnect === 'function') {
      this.unsubscribers.push(
        ws.onConnect(() => {
          void this.reconcileHotSessions();
        })
      );
    }

    // T3: 切回前台与网络恢复 2s 防抖对账
    if (typeof document !== 'undefined') {
      const onVisibility = () => {
        if (document.visibilityState !== 'visible') return;
        const now = Date.now();
        if (now - this.lastVisibilitySyncAt < VISIBILITY_COOLDOWN_MS) return;
        this.lastVisibilitySyncAt = now;
        void this.reconcileHotSessions();
      };
      document.addEventListener('visibilitychange', onVisibility);
      this.unsubscribers.push(() => document.removeEventListener('visibilitychange', onVisibility));
    }

    if (typeof window !== 'undefined') {
      const onOnline = () => {
        const now = Date.now();
        if (now - this.lastVisibilitySyncAt < VISIBILITY_COOLDOWN_MS) return;
        this.lastVisibilitySyncAt = now;
        void this.reconcileHotSessions();
      };
      window.addEventListener('online', onOnline);
      this.unsubscribers.push(() => window.removeEventListener('online', onOnline));
    }

    // T4/T5: 活跃会话低频兜底 + 5s 乐观超时巡检（无活跃队列/在途意图时不发网络请求）
    this.activeTimer = setInterval(() => {
      const store = useSessionLedgerStore.getState();
      const expired = store.sweepExpiredOptimistic(Date.now());
      const urgentSids = new Set<string>(expired.map((it) => it.sessionId));
      for (const entry of Object.values(store.sessionsById)) {
        if (entry.queue.items.length > 0 || entry.optimistic.length > 0 || entry.syncState === 'stale') {
          urgentSids.add(entry.sessionId);
        }
      }
      if (urgentSids.size > 0) {
        void this.reconcileSessionIds([...urgentSids]);
      }
    }, ACTIVE_POLL_INTERVAL_MS);
  }

  stop(): void {
    if (!this.started) return;
    this.started = false;
    for (const unsub of this.unsubscribers) {
      try {
        unsub();
      } catch {
        /* ignore cleanup errors */
      }
    }
    this.unsubscribers = [];
    if (this.activeTimer !== null) {
      clearInterval(this.activeTimer);
      this.activeTimer = null;
    }
  }

  async reconcileHotSessions(): Promise<void> {
    const store = useSessionLedgerStore.getState();
    const entries = Object.values(store.sessionsById);
    if (entries.length === 0) return;
    const candidates: ReconcileBatchCandidate[] = entries.map((e) => ({
      sessionId: e.sessionId,
      isActiveSession: e.sessionId === store.activeSessionId,
      running: Boolean(e.runtime.running),
      hasRunningWorker: Boolean(e.runtime.hasRunningWorker),
      needDecision: Boolean(e.runtime.needDecision),
      queueCount: e.queue.items.length,
      inboxCount: e.inbox.count,
      hasOptimistic: e.optimistic.length > 0,
      lastViewedAt: e.lastViewedAt,
    }));
    const batches = buildReconcileBatches(candidates, RECONCILE_MAX_BATCH_SESSIONS);
    for (const batch of batches) {
      await this.reconcileBatch(batch);
    }
  }

  async reconcileSessionIds(sessionIds: string[]): Promise<void> {
    const unique = [...new Set(sessionIds.map((s) => s.trim()).filter(Boolean))];
    if (unique.length === 0) return;
    for (let i = 0; i < unique.length; i += RECONCILE_MAX_BATCH_SESSIONS) {
      await this.reconcileBatch(unique.slice(i, i + RECONCILE_MAX_BATCH_SESSIONS));
    }
  }

  private async reconcileBatch(sessionIds: string[]): Promise<void> {
    if (sessionIds.length === 0 || this.inflightReconcile) return;
    this.inflightReconcile = true;
    const store = useSessionLedgerStore.getState();
    const sessionsPayload = sessionIds.map((sid) => {
      const entry: SessionLedgerEntry | undefined = store.sessionsById[sid];
      const wm = entry?.watermark;
      return {
        session_id: sid,
        record_max_seq: wm?.recordMaxSeq ?? 0,
        queue_rev: wm?.queueRev ?? 0,
        inbox_rev: wm?.inboxRev ?? 0,
        turn_seq: wm?.turnSeq ?? 0,
        abort_epoch: wm?.abortEpoch ?? 0,
      };
    });

    try {
      const res = await fetch(`${API_BASE_URL}/api/workbench/sessions/reconcile`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          client_boot_id: store.serverBootId,
          sessions: sessionsPayload,
        }),
      });
      if (!res.ok) return;
      const body = (await res.json()) as ReconcileApiResponse;
      if (!body || typeof body !== 'object' || !body.results) return;

      const latestStore = useSessionLedgerStore.getState();
      if (body.server_boot_id) {
        latestStore.setServerBootId(body.server_boot_id);
      }

      for (const [sid, delta] of Object.entries(body.results)) {
        if (!delta) continue;
        if (delta.missing) {
          latestStore.markSessionMissing(sid);
          continue;
        }
        if (delta.unchanged) {
          latestStore.markSessionSyncState(sid, 'synced');
          continue;
        }
        if (delta.runtime) {
          latestStore.applyRuntimeSnapshot(
            sid,
            {
              sessionStopped: delta.runtime.session_stopped,
              stopTurnId: delta.runtime.stop_turn_id,
              blockedByCard: delta.runtime.blocked_by_card,
              effectiveBlockedByCard: delta.runtime.effective_blocked_by_card,
              queueSuspended: delta.runtime.queue_suspended,
              blockReason: delta.runtime.block_reason,
              turnSeq: delta.runtime.turn_seq,
              abortEpoch: delta.runtime.abort_epoch,
            },
            {
              turnSeq: delta.watermark?.turn_seq,
              abortEpoch: delta.watermark?.abort_epoch,
              serverBootId: body.server_boot_id,
            }
          );
        }
        if (delta.queue) {
          latestStore.applyQueueSnapshot(sid, {
            items: delta.queue.items,
            queueRev: delta.queue.queue_rev,
            abortEpoch: delta.queue.abort_epoch,
            queueSuspended: delta.queue.queue_suspended,
            blockReason: delta.queue.block_reason,
            effectiveBlockedByCard: delta.queue.effective_blocked_by_card,
            headIsCardAnswer: delta.queue.head_is_card_answer,
            serverBootId: body.server_boot_id,
          });
        }
        if (delta.inbox) {
          latestStore.applyInboxSnapshot(sid, {
            count: delta.inbox.count,
            blocked_reason: delta.inbox.blocked_reason,
            items: delta.inbox.items,
            inboxRev: delta.inbox.inbox_rev,
            serverBootId: body.server_boot_id,
          });
        }
        if (Array.isArray(delta.records_delta)) {
          latestStore.applyRecordsSnapshot(sid, delta.records_delta, {
            reset: Boolean(delta.records_reset),
            serverBootId: body.server_boot_id,
          });
        }
      }
    } catch {
      /* 静默降级：对账失败不弹窗不打扰用户（PM-RELEASE-20261216-SESSION-LEDGER-2 C-3） */
    } finally {
      this.inflightReconcile = false;
    }
  }
}

let singletonEngine: SessionSyncEngine | null = null;

export function getSessionSyncEngine(): SessionSyncEngine {
  if (!singletonEngine) {
    singletonEngine = new SessionSyncEngine();
  }
  return singletonEngine;
}
