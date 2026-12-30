/**
 * SessionSyncEngine — L2 全局唯一实时推送、多标签页协同与确定性对账同步引擎（PM-RELEASE-20261216-SESSION-LEDGER-3）。
 *
 * 职责：
 * - T1：全局唯一消费 WebSocket 事件（CONNECTED server_boot_id / SESSION_RECORDS_APPEND / SESSION_QUEUE_UPDATE / SESSION_TURN_DONE / DECISION_INBOX_UPDATE）；
 * - T2：WebSocket 断线（onDisconnect）与重连（onConnect）自动更新连接态并触发热集对账；
 * - T3：切回前台（visibilitychange -> visible）与网络恢复（online）2s 防抖批量对账；
 * - T4/T5：存活锁感知巡检（正常慢后端 < 45s 绝不误报失败；>= 45s 转 stalled_checkable；冷接续 orphaned 走只读对账裁决）；
 * - 多标签页协同（BroadcastChannel）：同浏览器多页签已答复决策卡时即时替代本地在途拍板意图（R3-C4 边界 ④）。
 */

import { ackRecipeAppShow } from '@/api/client';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { inFlightRegistry } from '@/commands/inFlightRegistry';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import {
  LEDGER_MAX_SESSIONS,
  RECONCILE_MAX_BATCH_SESSIONS,
  STALLED_SOFT_THRESHOLD_MS,
  buildReconcileBatches,
  classifyRetentionState,
  countInFlightDispatches,
  isIntentActive,
  type ReconcileBatchCandidate,
} from '@/ontology/runtime';
import { usePageStore } from '@/stores/pageStore';
import { recipeAppId, useRecipeAppPins } from '@/stores/recipeAppPins';
import {
  classifyLedgerEntryRetention,
  getEffectiveLedgerQueueCount,
  localDayKey,
  subscribeDecisionAnswerLanded,
  useSessionLedgerStore,
  type LedgerQueuedItem,
  type SessionLedgerEntry,
} from '@/stores/sessionLedgerStore';
import type { CallbackInboxSummary, SessionDispatchesSummary } from '@/types/api';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';
const VISIBILITY_COOLDOWN_MS = 2_000;
const ACTIVE_POLL_INTERVAL_MS = 5_000;
const QUEUE_RECONCILE_COALESCE_MS = 250;
const CONNECT_RECONCILE_FALLBACK_MS = 300;
const MULTITAB_CHANNEL_NAME = 'frago_session_ledger_sync_v1';

export type MultiTabLedgerEvent =
  | {
      type: 'decision_answered';
      sessionId: string;
      excludeClientIntentId?: string;
      senderTabId: string;
    }
  | {
      type: 'queue_updated' | 'records_settled';
      sessionId: string;
      senderTabId: string;
    };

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
    dispatch_rev?: number;
  };
  runtime?: {
    session_id: string;
    running?: boolean;
    need_decision?: boolean;
    has_running_worker?: boolean;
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
  dispatches?: SessionDispatchesSummary & {
    session_id?: string;
    server_boot_id?: string | null;
  };
  records_delta?: WorkbenchRecord[];
  records_reset?: boolean;
}

export interface RecipeAppOpenEvent {
  name: string;
  slot: string;
  requestId?: string;
  sourceSessionId?: string;
  resourceId?: string;
  serverBootId?: string;
}

export interface RecipeStateChangedEvent {
  recipe: string;
  slot: string;
  recipeRev: number;
  serverBootId: string | null;
  mode?: string;
  executionId?: string;
  sourceSessionId?: string;
  resourceId?: string;
  updatedAt?: string;
}

export interface RecipeUiActionStep {
  op: 'cursor' | 'click' | 'scroll' | 'type' | 'overlay' | 'abort';
  selector?: string;
  x?: number;
  y?: number;
  width?: number;
  height?: number;
  text?: string;
  label?: string;
  clear?: boolean;
  delayMs?: number;
}

export interface RecipeUiActionEvent {
  recipe: string;
  slot: string;
  sessionId?: string;
  batchId: string;
  actions: RecipeUiActionStep[];
  serverBootId: string | null;
}

export type RecipeAppOpenHandler = (event: RecipeAppOpenEvent) => boolean | void;
export type RecipeStateChangedHandler = (event: RecipeStateChangedEvent) => void;
export type RecipeUiActionHandler = (event: RecipeUiActionEvent) => void;

export interface ReconcileApiResponse {
  server_boot_id: string;
  server_time_ms: number;
  results: Record<string, ReconcileSessionDelta>;
}

const TAB_ID = `tab-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

export class SessionSyncEngine {
  private started = false;
  private unsubscribers: Array<() => void> = [];
  private activeTimer: ReturnType<typeof setInterval> | null = null;
  private lastVisibilitySyncAt = 0;
  private activeReconcile: {
    sessionIds: Set<string>;
    promise: Promise<{ status: 'ok' | 'offline'; coveredIds: Set<string> }>;
  } | null = null;
  private followupPendingIds = new Set<string>();
  private pendingFollowupPromise: Promise<{ status: 'ok' | 'offline'; coveredIds: Set<string> }> | null =
    null;
  private connectReconcileTimer: ReturnType<typeof setTimeout> | null = null;
  private pendingConnectReconcile = false;
  private reconcileChain: Promise<void> = Promise.resolve();
  private queueReconcileTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private decisionLandedReconcileTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private broadcastChannel: BroadcastChannel | null = null;
  private recipeAppOpenListeners = new Set<RecipeAppOpenHandler>();
  private recipeStateChangedListeners = new Set<RecipeStateChangedHandler>();
  private recipeUiActionListeners = new Set<RecipeUiActionHandler>();
  private recipeRevWatermarks = new Map<string, { serverBootId: string | null; rev: number }>();

  onRecipeAppOpen(handler: RecipeAppOpenHandler): () => void {
    this.recipeAppOpenListeners.add(handler);
    return () => {
      this.recipeAppOpenListeners.delete(handler);
    };
  }

  onRecipeStateChanged(handler: RecipeStateChangedHandler): () => void {
    this.recipeStateChangedListeners.add(handler);
    return () => {
      this.recipeStateChangedListeners.delete(handler);
    };
  }

  onRecipeUiAction(handler: RecipeUiActionHandler): () => void {
    this.recipeUiActionListeners.add(handler);
    return () => {
      this.recipeUiActionListeners.delete(handler);
    };
  }

  isStarted(): boolean {
    return this.started;
  }

  start(): void {
    if (this.started) return;
    this.started = true;

    const ws = getWebSocketClient();

    // T1: 全局唯一 WS 事件消费
    this.unsubscribers.push(
      ws.on(MessageType.CONNECTED, (msg: WebSocketMessage) => {
        const store = useSessionLedgerStore.getState();
        store.setTransportConnectivity({ wsConnected: true, reconcileOffline: false });
        if (this.connectReconcileTimer !== null) {
          clearTimeout(this.connectReconcileTimer);
          this.connectReconcileTimer = null;
        }
        const hadPendingConnect = this.pendingConnectReconcile;
        this.pendingConnectReconcile = false;
        const bootId = typeof msg.data?.server_boot_id === 'string' ? msg.data.server_boot_id : '';
        const changed = bootId ? store.setServerBootId(bootId) : false;
        if (changed || hadPendingConnect) {
          void this.reconcileHotSessions();
        }
      })
    );

    this.unsubscribers.push(
      ws.on(MessageType.SESSION_RECORDS_APPEND, (msg: WebSocketMessage) => {
        const data = msg.data as
          | {
              session_id?: string;
              records?: WorkbenchRecord[];
              server_boot_id?: string;
            }
          | undefined;
        if (!data?.session_id || !Array.isArray(data.records) || data.records.length === 0) return;
        const res = useSessionLedgerStore
          .getState()
          .appendPushedRecords(data.session_id, data.records, data.server_boot_id ?? null);
        if (res.needsQueueReconcile) {
          this.scheduleQueueReconcile(data.session_id);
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
              effective_blocked_by_card?: boolean;
              head_is_card_answer?: boolean;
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
          effectiveBlockedByCard: data.effective_blocked_by_card,
          headIsCardAnswer: data.head_is_card_answer,
          serverBootId: data.server_boot_id ?? null,
          allowUnversioned: typeof data.queue_rev !== 'number',
        });
      })
    );

    this.unsubscribers.push(
      ws.on(MessageType.SESSION_TURN_DONE, (msg: WebSocketMessage) => {
        const data = msg.data as { session_id?: string; done?: boolean } | undefined;
        const store = useSessionLedgerStore.getState();
        store.bumpDecisionInboxVersion();
        const sid = typeof data?.session_id === 'string' ? data.session_id.trim() : '';
        if (!sid) return;
        const isTracked = sid === store.activeSessionId || Boolean(store.sessionsById[sid]);
        if (!isTracked) return;
        if (data?.done) {
          // POST /reconcile 已一次性携带 inbox 与 dispatches 切片，严禁同帧再重复触发单查风暴
          void this.reconcileSessionIds([sid]);
          return;
        }
        store.bumpSessionCallbackSignal(sid);
        store.bumpSessionDispatchSignal(sid);
      })
    );

    this.unsubscribers.push(
      ws.on(MessageType.SESSION_UPDATED, (msg: WebSocketMessage) => {
        const data = msg.data as
          | {
              session_id?: string;
              sid?: string;
              reason?: string;
              job_id?: string;
              inbox_rev?: number;
              dispatch_rev?: number;
              need_decision?: boolean;
              running?: boolean;
              status?: string;
              updated_at?: number;
              server_boot_id?: string;
            }
          | undefined;
        const rawSid =
          typeof data?.session_id === 'string' && data.session_id.trim()
            ? data.session_id
            : typeof data?.sid === 'string'
              ? data.sid
              : '';
        const sid = rawSid.trim();
        if (!sid) return;
        const store = useSessionLedgerStore.getState();
        if (typeof data?.server_boot_id === 'string' && data.server_boot_id.trim()) {
          store.setServerBootId(data.server_boot_id);
        }

        // 阶段二契约：消费 session_updated 轻量权威状态字段（含近 7 天历史会话与跨员工会话），毫秒级同步运行/待决态
        const hasRealtimeStatusFields =
          typeof data?.need_decision === 'boolean' ||
          typeof data?.running === 'boolean' ||
          (typeof data?.status === 'string' && data.status.trim().length > 0);
        if (hasRealtimeStatusFields) {
          const rawUpdated =
            typeof data?.updated_at === 'number' && Number.isFinite(data.updated_at) && data.updated_at > 0
              ? data.updated_at < 1e12
                ? Math.round(data.updated_at * 1000)
                : Math.round(data.updated_at)
              : Date.now();
          const runtimePatch: {
            running?: boolean;
            needDecision?: boolean;
            blockedByCard?: boolean;
            status?: string;
            realtimeUpdatedAtMs: number;
          } = {
            realtimeUpdatedAtMs: rawUpdated,
          };
          if (typeof data?.running === 'boolean') runtimePatch.running = data.running;
          if (typeof data?.need_decision === 'boolean') {
            runtimePatch.needDecision = data.need_decision;
            runtimePatch.blockedByCard = data.need_decision;
          }
          if (typeof data?.status === 'string' && data.status.trim()) {
            runtimePatch.status = data.status.trim();
          }
          store.applyRuntimeSnapshot(sid, runtimePatch, {
            serverBootId: data?.server_boot_id ?? null,
          });
          if (
            typeof data?.need_decision === 'boolean' ||
            data?.reason === 'session_reply' ||
            data?.reason === 'session_reply_recorded' ||
            data?.reason === 'session_card_created' ||
            data?.reason === 'session_interrupt_reply'
          ) {
            store.bumpDecisionInboxVersion();
          }
        }

        const isTracked = sid === store.activeSessionId || Boolean(store.sessionsById[sid]);
        if (!isTracked) return;
        if (
          data?.reason === 'dispatch_updated' ||
          data?.reason === 'callback_inbox_delivered' ||
          typeof data?.dispatch_rev === 'number'
        ) {
          store.bumpSessionDispatchSignal(sid);
        }
        if (data?.reason !== 'dispatch_updated') {
          store.bumpSessionCallbackSignal(sid);
        }
      })
    );

    // 当记录流（无论经 WS 还是 HTTP 轮询）首次将 decision_answer 意图核销落盘时，
    // 立刻广播跨标签页消退并去重触发单场对账，不再干等 180s 发送响应返回。
    this.unsubscribers.push(
      subscribeDecisionAnswerLanded(({ sessionId, intentIds }) => {
        if (!this.started || !sessionId) return;
        this.broadcastEvent({
          type: 'decision_answered',
          sessionId,
          excludeClientIntentId: intentIds[0],
        });
        this.scheduleDecisionLandedReconcile(sessionId);
      })
    );

    this.unsubscribers.push(
      ws.on(MessageType.DECISION_INBOX_UPDATE, () => {
        useSessionLedgerStore.getState().bumpDecisionInboxVersion();
      })
    );

    // 阶段 1 单口收口：统一消费 RECIPE_APP_OPEN（清退 useRecipeAppOpen.ts 独立 WS 订阅）
    this.unsubscribers.push(
      ws.on(MessageType.RECIPE_APP_OPEN, (msg: WebSocketMessage) => {
        const data = msg.data as
          | {
              name?: string;
              slot?: string | null;
              request_id?: string;
              source_session_id?: string;
              resource_id?: string;
              server_boot_id?: string;
            }
          | undefined;
        if (!data?.name) return;

        const slot = (data.slot || 'default').trim() || 'default';
        const event: RecipeAppOpenEvent = {
          name: data.name,
          slot,
          requestId: data.request_id,
          sourceSessionId:
            typeof data.source_session_id === 'string' && data.source_session_id.trim()
              ? data.source_session_id.trim()
              : undefined,
          resourceId:
            typeof data.resource_id === 'string' && data.resource_id.trim()
              ? data.resource_id.trim()
              : undefined,
          serverBootId:
            typeof data.server_boot_id === 'string' && data.server_boot_id.trim()
              ? data.server_boot_id.trim()
              : undefined,
        };

        if (event.name === 'agent_os') {
          usePageStore.getState().switchPage('desktop');
        } else {
          let handledBySessionOverlay = false;
          for (const listener of this.recipeAppOpenListeners) {
            try {
              if (listener(event) === true) {
                handledBySessionOverlay = true;
              }
            } catch {
              /* ignore handler errors */
            }
          }
          if (!handledBySessionOverlay) {
            const id = useRecipeAppPins.getState().pin(recipeAppId(event.name, data.slot));
            usePageStore.getState().switchPage('recipe_app', id);
          }
        }

        if (event.requestId) {
          ackRecipeAppShow(event.requestId).catch(() => {
            // 回话丢了，服务端会再开一个浏览器标签——多一个标签，不丢页面
          });
        }
      })
    );

    // 阶段 1 单口收口：统一消费 RECIPE_STATE_CHANGED 并执行单调 recipe_rev 乱序门禁
    this.unsubscribers.push(
      ws.on(MessageType.RECIPE_STATE_CHANGED, (msg: WebSocketMessage) => {
        const data = msg.data as
          | {
              recipe?: string;
              slot?: string | null;
              recipe_rev?: number;
              server_boot_id?: string;
              mode?: string;
              execution_id?: string;
              source_session_id?: string;
              resource_id?: string;
              updated_at?: string;
            }
          | undefined;
        const recipe = typeof data?.recipe === 'string' ? data.recipe.trim() : '';
        if (!recipe) return;
        const slot = (typeof data?.slot === 'string' ? data.slot.trim() : '') || 'default';
        const rev = typeof data?.recipe_rev === 'number' && Number.isFinite(data.recipe_rev)
          ? data.recipe_rev
          : 0;
        const bootId =
          typeof data?.server_boot_id === 'string' && data.server_boot_id.trim()
            ? data.server_boot_id.trim()
            : null;

        const key = `${recipe}::${slot}`;
        const prev = this.recipeRevWatermarks.get(key);
        if (rev > 0 && prev && prev.serverBootId === bootId && rev <= prev.rev) {
          return;
        }
        if (rev > 0) {
          this.recipeRevWatermarks.set(key, { serverBootId: bootId, rev });
        }

        const event: RecipeStateChangedEvent = {
          recipe,
          slot,
          recipeRev: rev,
          serverBootId: bootId,
          mode: typeof data?.mode === 'string' ? data.mode : undefined,
          executionId: typeof data?.execution_id === 'string' ? data.execution_id : undefined,
          sourceSessionId:
            typeof data?.source_session_id === 'string' ? data.source_session_id : undefined,
          resourceId: typeof data?.resource_id === 'string' ? data.resource_id : undefined,
          updatedAt: typeof data?.updated_at === 'string' ? data.updated_at : undefined,
        };

        for (const listener of this.recipeStateChangedListeners) {
          try {
            listener(event);
          } catch {
            /* ignore handler errors */
          }
        }
      })
    );

    // 阶段 4 单口收口：统一消费 RECIPE_UI_ACTION 动作批次，严禁在浮层私建 WS 订阅
    this.unsubscribers.push(
      ws.on(MessageType.RECIPE_UI_ACTION, (msg: WebSocketMessage) => {
        const data = msg.data as
          | {
              recipe?: string;
              slot?: string | null;
              session_id?: string;
              batch_id?: string;
              actions?: RecipeUiActionStep[];
              server_boot_id?: string;
            }
          | undefined;
        const recipe = typeof data?.recipe === 'string' ? data.recipe.trim() : '';
        if (!recipe || !Array.isArray(data?.actions) || data.actions.length === 0) return;
        const event: RecipeUiActionEvent = {
          recipe,
          slot: (typeof data?.slot === 'string' ? data.slot.trim() : '') || 'default',
          sessionId:
            typeof data?.session_id === 'string' && data.session_id.trim()
              ? data.session_id.trim()
              : undefined,
          batchId:
            typeof data?.batch_id === 'string' && data.batch_id.trim()
              ? data.batch_id.trim()
              : `batch-${Date.now()}`,
          actions: data.actions,
          serverBootId:
            typeof data?.server_boot_id === 'string' && data.server_boot_id.trim()
              ? data.server_boot_id.trim()
              : null,
        };
        for (const listener of this.recipeUiActionListeners) {
          try {
            listener(event);
          } catch {
            /* ignore handler errors */
          }
        }
      })
    );

    // T2: WebSocket 断线与重连通知
    // 延迟对账至 CONNECTED 帧落地 server_boot_id 后一次性触发，避免冷重连连续双发；
    // 若旧版后端未发 CONNECTED 帧，300ms 兜底定时器自动接管执行一次对账。
    if (typeof ws.onConnect === 'function') {
      this.unsubscribers.push(
        ws.onConnect(() => {
          useSessionLedgerStore.getState().setTransportConnectivity({
            wsConnected: true,
            reconcileOffline: false,
          });
          this.pendingConnectReconcile = true;
          if (this.connectReconcileTimer !== null) {
            clearTimeout(this.connectReconcileTimer);
          }
          this.connectReconcileTimer = setTimeout(() => {
            this.connectReconcileTimer = null;
            if (!this.started || !this.pendingConnectReconcile) return;
            this.pendingConnectReconcile = false;
            void this.reconcileHotSessions();
          }, CONNECT_RECONCILE_FALLBACK_MS);
        })
      );
    }

    if (typeof ws.onDisconnect === 'function') {
      this.unsubscribers.push(
        ws.onDisconnect(() => {
          useSessionLedgerStore.getState().setTransportConnectivity({
            wsConnected: false,
          });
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
        useSessionLedgerStore.getState().setTransportConnectivity({
          reconcileOffline: false,
        });
        const now = Date.now();
        if (now - this.lastVisibilitySyncAt < VISIBILITY_COOLDOWN_MS) return;
        this.lastVisibilitySyncAt = now;
        void this.reconcileHotSessions();
      };
      window.addEventListener('online', onOnline);
      this.unsubscribers.push(() => window.removeEventListener('online', onOnline));
    }

    // 多标签页协同（R3-C4 边界 ④）
    if (typeof BroadcastChannel !== 'undefined') {
      try {
        const channel = new BroadcastChannel(MULTITAB_CHANNEL_NAME);
        channel.onmessage = (ev: MessageEvent<MultiTabLedgerEvent>) => {
          const msg = ev.data;
          if (!msg || msg.senderTabId === TAB_ID || !msg.sessionId) return;
          if (msg.type === 'decision_answered') {
            useSessionLedgerStore
              .getState()
              .supersedeDecisionAnswers(msg.sessionId, msg.excludeClientIntentId);
          }
          void this.reconcileSessionIds([msg.sessionId]);
        };
        this.broadcastChannel = channel;
        this.unsubscribers.push(() => {
          try {
            channel.close();
          } catch {
            /* ignore close errors */
          }
          this.broadcastChannel = null;
        });
      } catch {
        /* BroadcastChannel unavailable in restricted contexts */
      }
    }

    // T4/T5: 存活锁感知巡检（绝不误杀正常慢后端；45s 软阈值转 stalled_checkable；冷接续 orphaned 走只读对账）
    this.activeTimer = setInterval(() => {
      void this.runPeriodicSweep(Date.now());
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
    for (const timer of this.queueReconcileTimers.values()) {
      clearTimeout(timer);
    }
    this.queueReconcileTimers.clear();
    for (const timer of this.decisionLandedReconcileTimers.values()) {
      clearTimeout(timer);
    }
    this.decisionLandedReconcileTimers.clear();
    if (this.connectReconcileTimer !== null) {
      clearTimeout(this.connectReconcileTimer);
      this.connectReconcileTimer = null;
    }
    this.pendingConnectReconcile = false;
    this.activeReconcile = null;
    this.followupPendingIds.clear();
    this.pendingFollowupPromise = null;
    this.reconcileChain = Promise.resolve();
    this.recipeRevWatermarks.clear();
  }

  broadcastEvent(
    event:
      | { type: 'decision_answered'; sessionId: string; excludeClientIntentId?: string }
      | { type: 'queue_updated' | 'records_settled'; sessionId: string }
  ): void {
    if (!this.broadcastChannel) return;
    try {
      this.broadcastChannel.postMessage({
        ...event,
        senderTabId: TAB_ID,
      } satisfies MultiTabLedgerEvent);
    } catch {
      /* ignore broadcast errors */
    }
  }

  async runPeriodicSweep(
    nowMs = Date.now(),
    stallThresholdMs = STALLED_SOFT_THRESHOLD_MS
  ): Promise<void> {
    const store = useSessionLedgerStore.getState();
    const aliveIds = inFlightRegistry.getAliveIntentIds();
    const { stalled, orphaned } = store.sweepStalledIntents(aliveIds, nowMs, stallThresholdMs);

    const urgentSids = new Set<string>();
    for (const it of stalled) urgentSids.add(it.sessionId);
    for (const it of orphaned) urgentSids.add(it.sessionId);

    const today = localDayKey(nowMs);
    for (const entry of Object.values(store.sessionsById)) {
      if (entry.queue.items.length > 0 || entry.optimistic.some(isIntentActive)) {
        urgentSids.add(entry.sessionId);
        continue;
      }
      if (
        entry.queue.blockReason === 'inject_locked' ||
        entry.runtime.blockReason === 'inject_locked' ||
        entry.runtime.running === true
      ) {
        if (
          entry.sessionId === store.activeSessionId ||
          classifyLedgerEntryRetention(entry, store.activeSessionId, today) !== 'evictable'
        ) {
          urgentSids.add(entry.sessionId);
          continue;
        }
      }
      if (entry.syncState === 'stale') {
        if (classifyLedgerEntryRetention(entry, store.activeSessionId, today) === 'evictable') {
          continue;
        }
        urgentSids.add(entry.sessionId);
      }
    }
    if (urgentSids.size === 0) return;

    const status = await this.reconcileSessionIdsWithStatus([...urgentSids]);

    // 针对页面刷新冷接续（存活锁已丢失的 orphaned 意图）完成 R3-C2 三态裁决
    if (orphaned.length > 0) {
      const orphanedBySession = new Map<string, string[]>();
      for (const it of orphaned) {
        const list = orphanedBySession.get(it.sessionId) ?? [];
        list.push(it.clientIntentId);
        orphanedBySession.set(it.sessionId, list);
      }
      const latest = useSessionLedgerStore.getState();
      for (const [sid, ids] of orphanedBySession.entries()) {
        const entry = latest.sessionsById[sid];
        if (!entry) continue;
        const stillActive = ids.filter((id) => {
          const found = entry.optimistic.find((it) => it.clientIntentId === id);
          return Boolean(found && isIntentActive(found));
        });
        if (stillActive.length === 0) continue;
        latest.applyReconcileCheckResult(
          sid,
          stillActive,
          status === 'ok' ? 'confirmed_missing' : 'reconcile_offline',
          Date.now()
        );
      }
    }
  }

  private scheduleQueueReconcile(sessionId: string): void {
    const sid = sessionId.trim();
    if (!sid || this.queueReconcileTimers.has(sid)) return;
    const timer = setTimeout(() => {
      this.queueReconcileTimers.delete(sid);
      if (!this.started) return;
      void this.reconcileSessionIds([sid]);
    }, QUEUE_RECONCILE_COALESCE_MS);
    this.queueReconcileTimers.set(sid, timer);
  }

  private scheduleDecisionLandedReconcile(sessionId: string): void {
    const sid = sessionId.trim();
    if (!sid || this.decisionLandedReconcileTimers.has(sid)) return;
    const timer = setTimeout(() => {
      this.decisionLandedReconcileTimers.delete(sid);
      if (!this.started) return;
      void this.reconcileSessionIds([sid]);
    }, QUEUE_RECONCILE_COALESCE_MS);
    this.decisionLandedReconcileTimers.set(sid, timer);
  }

  async reconcileHotSessions(): Promise<'ok' | 'offline'> {
    const store = useSessionLedgerStore.getState();
    const entries = Object.values(store.sessionsById);
    if (entries.length === 0) return 'ok';
    const today = localDayKey(Date.now());
    const pinnedCandidates: ReconcileBatchCandidate[] = [];
    const hotNormalCandidates: ReconcileBatchCandidate[] = [];

    for (const e of entries) {
      const isActiveSession = e.sessionId === store.activeSessionId;
      const running = Boolean(e.runtime.running);
      const hasRunningWorker = Boolean(
        e.runtime.hasRunningWorker || countInFlightDispatches(e.dispatches) > 0
      );
      const needDecision = Boolean(e.runtime.needDecision);
      const queueCount = getEffectiveLedgerQueueCount(e);
      const inboxCount = Math.max(
        e.inbox.count,
        e.dispatches?.awaiting_delivery_count ?? 0,
        e.runtime.callbackQueued ? 1 : 0
      );
      const hasOptimistic = e.optimistic.some(isIntentActive);
      const retention = classifyRetentionState(
        {
          sessionId: e.sessionId,
          dayKey: e.dayKey,
          viewedDayKey: e.viewedDayKey,
          lastViewedAt: e.lastViewedAt,
          running,
          hasRunningWorker,
          needDecision,
          queueCount,
          inboxCount,
          hasDraftOrOptimistic: Boolean(e.hasDraft || hasOptimistic),
          isActiveSession,
          hasRecordTail: e.records.items.length > 0,
          tailBytes: 0,
        },
        today
      );
      // 严禁对历史冷会话（evictable）发出全量 POST /reconcile
      if (retention === 'evictable') continue;
      const candidate: ReconcileBatchCandidate = {
        sessionId: e.sessionId,
        isActiveSession,
        running,
        hasRunningWorker,
        needDecision,
        queueCount,
        inboxCount,
        hasOptimistic,
        lastViewedAt: e.lastViewedAt,
      };
      if (retention === 'pinned_active') {
        pinnedCandidates.push(candidate);
      } else {
        hotNormalCandidates.push(candidate);
      }
    }

    const remainingQuota = Math.max(0, LEDGER_MAX_SESSIONS - pinnedCandidates.length);
    const boundedNormal =
      hotNormalCandidates.length > remainingQuota
        ? hotNormalCandidates
            .slice()
            .sort((a, b) => b.lastViewedAt - a.lastViewedAt)
            .slice(0, remainingQuota)
        : hotNormalCandidates;
    const candidates = [...pinnedCandidates, ...boundedNormal];
    if (candidates.length === 0) return 'ok';

    const batches = buildReconcileBatches(candidates, RECONCILE_MAX_BATCH_SESSIONS);
    let overall: 'ok' | 'offline' = 'ok';
    for (const batch of batches) {
      const res = await this.reconcileBatch(batch);
      if (res === 'offline') overall = 'offline';
    }
    return overall;
  }

  async reconcileSessionIds(sessionIds: string[]): Promise<void> {
    await this.reconcileSessionIdsWithStatus(sessionIds);
  }

  async reconcileSessionIdsWithStatus(sessionIds: string[]): Promise<'ok' | 'offline'> {
    const unique = [...new Set(sessionIds.map((s) => s.trim()).filter(Boolean))];
    if (unique.length === 0) return 'ok';
    let overall: 'ok' | 'offline' = 'ok';
    for (let i = 0; i < unique.length; i += RECONCILE_MAX_BATCH_SESSIONS) {
      const res = await this.reconcileBatch(unique.slice(i, i + RECONCILE_MAX_BATCH_SESSIONS));
      if (res === 'offline') overall = 'offline';
    }
    return overall;
  }

  /**
   * 串行排队 + 在飞期尾部补跑（followupPendingIds）：
   * - 当目标 sessionId 已在当前飞行中的对账批次里再次收到新触发（如 SESSION_TURN_DONE）时，
   *   严禁直接复用可能持有旧快照的在飞请求并吞掉新事件！改为登记进 followupPendingIds，
   *   当前批次结束后自动合并补跑一轮增量对账；
   * - 在飞期间同一批新触发全部合并到同一个 followupPendingIds，既零漏单又防雪崩。
   */
  private async reconcileBatch(sessionIds: string[]): Promise<'ok' | 'offline'> {
    if (sessionIds.length === 0) return 'ok';

    const active = this.activeReconcile;
    if (active && sessionIds.some((id) => active.sessionIds.has(id))) {
      for (const id of sessionIds) {
        this.followupPendingIds.add(id);
      }
      if (!this.pendingFollowupPromise) {
        const followupRun = this.reconcileChain.then(async () => {
          this.pendingFollowupPromise = null;
          const pending = [...this.followupPendingIds];
          this.followupPendingIds.clear();
          if (pending.length === 0) {
            return { status: 'ok' as const, coveredIds: new Set<string>() };
          }
          const combinedCovered = new Set<string>();
          let overallStatus: 'ok' | 'offline' = 'ok';
          for (let i = 0; i < pending.length; i += RECONCILE_MAX_BATCH_SESSIONS) {
            const chunk = pending.slice(i, i + RECONCILE_MAX_BATCH_SESSIONS);
            const batchSet = new Set(chunk);
            const execPromise = this.executeReconcileRequest(chunk);
            this.activeReconcile = { sessionIds: batchSet, promise: execPromise };
            try {
              const outcome = await execPromise;
              if (outcome.status !== 'ok') overallStatus = 'offline';
              for (const cid of outcome.coveredIds) combinedCovered.add(cid);
            } finally {
              if (this.activeReconcile?.promise === execPromise) {
                this.activeReconcile = null;
              }
            }
          }
          return { status: overallStatus, coveredIds: combinedCovered };
        });
        this.pendingFollowupPromise = followupRun;
        this.reconcileChain = followupRun.then(
          () => undefined,
          () => undefined
        );
      }
      const outcome = await this.pendingFollowupPromise;
      return outcome.status === 'ok' && sessionIds.every((id) => outcome.coveredIds.has(id))
        ? 'ok'
        : 'offline';
    }

    let result: 'ok' | 'offline' = 'offline';
    const nextRun = this.reconcileChain.then(async () => {
      const batchSet = new Set(sessionIds);
      const execPromise = this.executeReconcileRequest(sessionIds);
      this.activeReconcile = { sessionIds: batchSet, promise: execPromise };
      try {
        const outcome = await execPromise;
        result =
          outcome.status === 'ok' && sessionIds.every((id) => outcome.coveredIds.has(id))
            ? 'ok'
            : 'offline';
      } finally {
        if (this.activeReconcile?.promise === execPromise) {
          this.activeReconcile = null;
        }
      }
    });
    this.reconcileChain = nextRun.catch(() => {});
    await nextRun;
    return result;
  }

  private async executeReconcileRequest(
    sessionIds: string[]
  ): Promise<{ status: 'ok' | 'offline'; coveredIds: Set<string> }> {
    const coveredIds = new Set<string>();
    const store = useSessionLedgerStore.getState();
    const sessionsPayload = sessionIds.map((sid) => {
      const entry: SessionLedgerEntry | undefined = store.sessionsById[sid];
      const wm = entry?.watermark;
      return {
        session_id: sid,
        record_max_seq: wm?.recordMaxSeq ?? 0,
        queue_rev: wm?.queueRev ?? 0,
        inbox_rev: wm?.inboxRev ?? 0,
        dispatch_rev: wm?.dispatchRev ?? 0,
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
      if (!res.ok) return { status: 'offline', coveredIds };
      const body = (await res.json()) as ReconcileApiResponse;
      if (!body || typeof body !== 'object' || !body.results) {
        return { status: 'offline', coveredIds };
      }

      const latestStore = useSessionLedgerStore.getState();
      latestStore.setTransportConnectivity({ reconcileOffline: false });
      if (body.server_boot_id) {
        latestStore.setServerBootId(body.server_boot_id);
      }

      for (const [sid, delta] of Object.entries(body.results)) {
        if (!delta) continue;
        coveredIds.add(sid);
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
              ...(typeof delta.runtime.running === 'boolean'
                ? { running: delta.runtime.running }
                : {}),
              ...(typeof delta.runtime.need_decision === 'boolean'
                ? { needDecision: delta.runtime.need_decision }
                : {}),
              ...(typeof delta.runtime.has_running_worker === 'boolean'
                ? { hasRunningWorker: delta.runtime.has_running_worker }
                : {}),
              sessionStopped: delta.runtime.session_stopped,
              stopTurnId: delta.runtime.stop_turn_id,
              blockedByCard: delta.runtime.blocked_by_card,
              effectiveBlockedByCard: delta.runtime.effective_blocked_by_card,
              queueSuspended: delta.runtime.queue_suspended,
              blockReason: delta.runtime.block_reason,
              turnSeq: delta.runtime.turn_seq,
              abortEpoch: delta.runtime.abort_epoch,
              realtimeUpdatedAtMs: Date.now(),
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
        if (delta.dispatches) {
          latestStore.applyDispatchesSnapshot(sid, {
            dispatch_rev: delta.dispatches.dispatch_rev,
            active_count: delta.dispatches.active_count,
            awaiting_decision_count: delta.dispatches.awaiting_decision_count,
            stalled_count: delta.dispatches.stalled_count,
            awaiting_delivery_count: delta.dispatches.awaiting_delivery_count,
            items: delta.dispatches.items,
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
      return { status: 'ok', coveredIds };
    } catch {
      return { status: 'offline', coveredIds };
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

export function resetSessionSyncEngine(): void {
  if (singletonEngine) {
    singletonEngine.stop();
    singletonEngine = null;
  }
}
