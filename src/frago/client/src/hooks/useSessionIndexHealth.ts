/**
 * useSessionIndexHealth — Top-1 会话索引同步健康只读投影与停滞核实归档动作（PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1）。
 *
 * 严格遵循轻本体红线：
 * - 单调水标 (server_boot_id, sync_rev) 经 acceptMonotonicReadonlySnapshot 拦截乱序慢包，服务端重启自动重置；
 * - 零新增 setInterval：首屏只读读取一次 GET /api/workbench/index-health，增量靠 WS DATA_SESSION_INDEX_HEALTH_UPDATED；
 * - 「立即同步」与「单条/批量核实归档」一律走服务端确认 + 单飞防重入锁，绝不乐观假归档。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  getSessionIndexHealth,
  reconcileStalledSessions,
  triggerSessionIndexSync,
} from '@/api/client';
import { getWebSocketClient, MessageType } from '@/api/websocket';
import {
  acceptMonotonicReadonlySnapshot,
  emptyReadonlyWatermark,
  normalizeSessionIndexHealthSnapshot,
  projectSessionIndexHealth,
  type ReadonlySnapshotWatermark,
  type SessionIndexHealthSnapshot,
} from '@/ontology/runtime';
import { useAppStore } from '@/stores/appStore';

interface SharedIndexHealthStore {
  watermark: ReadonlySnapshotWatermark | null;
  rawSnapshot: SessionIndexHealthSnapshot | null;
  recovered: boolean;
  syncing: boolean;
  inFlightSync: Promise<void> | null;
  inFlightFetch: Promise<void> | null;
}

const sharedStore: SharedIndexHealthStore = {
  watermark: null,
  rawSnapshot: null,
  recovered: false,
  syncing: false,
  inFlightSync: null,
  inFlightFetch: null,
};

const listeners = new Set<() => void>();

function notifyListeners(): void {
  for (const listener of listeners) {
    listener();
  }
}

function applyIncomingSnapshot(raw: unknown, opts?: { fromManualSync?: boolean }): boolean {
  const normalized = normalizeSessionIndexHealthSnapshot(raw);
  if (!normalized) return false;
  const prevWasLagging =
    sharedStore.rawSnapshot !== null && sharedStore.rawSnapshot.status !== 'healthy';
  const decision = acceptMonotonicReadonlySnapshot(
    sharedStore.watermark,
    sharedStore.rawSnapshot,
    {
      serverBootId: normalized.server_boot_id,
      rev: normalized.sync_rev,
      payload: normalized,
    }
  );
  if (!decision.accepted) {
    return false;
  }
  sharedStore.watermark = decision.watermark;
  sharedStore.rawSnapshot = decision.payload;
  if (normalized.status === 'healthy') {
    sharedStore.syncing = false;
    if (prevWasLagging || opts?.fromManualSync) {
      sharedStore.recovered = true;
    }
  } else if (normalized.status === 'syncing') {
    sharedStore.syncing = true;
    sharedStore.recovered = false;
  } else {
    sharedStore.syncing = false;
    sharedStore.recovered = false;
  }
  notifyListeners();
  return true;
}

/** 供响应头快速探测（X-Frago-Index-Health-Status 非 healthy 时按需触发单飞快照补拉，零轮询）。 */
export function notifySessionIndexHealthHeaderHint(
  statusHeader: string | null | undefined
): void {
  if (!statusHeader) return;
  const normalized = statusHeader.trim().toLowerCase();
  if (!normalized || normalized === 'healthy') {
    if (sharedStore.rawSnapshot && sharedStore.rawSnapshot.status !== 'healthy') {
      void fetchSharedIndexHealth();
    }
    return;
  }
  if (!sharedStore.rawSnapshot || sharedStore.rawSnapshot.status === 'healthy') {
    void fetchSharedIndexHealth();
  }
}

async function fetchSharedIndexHealth(): Promise<void> {
  if (sharedStore.inFlightFetch) return sharedStore.inFlightFetch;
  let req: Promise<void> | null = null;
  req = (async () => {
    const snap = await getSessionIndexHealth();
    if (snap) {
      applyIncomingSnapshot(snap);
    }
  })()
    .catch(() => {
      // 旧后端无此端点或临时异常时静默降级，不打断主工作流
    })
    .finally(() => {
      if (sharedStore.inFlightFetch === req) {
        sharedStore.inFlightFetch = null;
      }
    });
  sharedStore.inFlightFetch = req;
  return req;
}

/** 仅供测试清理模块级共享快照。 */
export function resetSessionIndexHealthStoreForTest(): void {
  sharedStore.watermark = null;
  sharedStore.rawSnapshot = null;
  sharedStore.recovered = false;
  sharedStore.syncing = false;
  sharedStore.inFlightSync = null;
  sharedStore.inFlightFetch = null;
  notifyListeners();
}

export interface SessionIndexHealthState {
  /** 可见提示条投影（healthy 或旧后端缺省严格返回 null，双壳零渲染）。 */
  health: SessionIndexHealthSnapshot | null;
  /** 是否正处于同步中（单飞锁或后端 syncing 状态）。 */
  syncing: boolean;
  /** 是否刚从滞后恢复到健康（允许用户一键收起回归零噪音）。 */
  recovered: boolean;
  /** 单飞触发后端增量同步。 */
  triggerSync: (mode?: 'incremental' | 'full') => Promise<void>;
  /** 收起恢复确认条，回归零噪音。 */
  dismissRecovered: () => void;
}

export function useSessionIndexHealth(options?: {
  enabled?: boolean;
  onSynced?: () => void;
}): SessionIndexHealthState {
  const enabled = options?.enabled !== false;
  const onSyncedRef = useRef(options?.onSynced);
  onSyncedRef.current = options?.onSynced;

  const { t } = useTranslation();
  const showToast = useAppStore((s) => s.showToast);
  const [, setTick] = useState(0);

  useEffect(() => {
    const bump = () => setTick((v) => v + 1);
    listeners.add(bump);
    return () => {
      listeners.delete(bump);
    };
  }, []);

  useEffect(() => {
    if (!enabled) return;
    void fetchSharedIndexHealth();

    const ws = getWebSocketClient();
    const unsub = ws.on(MessageType.DATA_SESSION_INDEX_HEALTH_UPDATED, (msg) => {
      const payload = (msg.data ?? msg) as Record<string, unknown>;
      const candidate =
        payload.session_index_sync ?? payload.health ?? payload;
      const accepted = applyIncomingSnapshot(candidate);
      if (accepted && sharedStore.rawSnapshot?.status === 'healthy') {
        onSyncedRef.current?.();
      }
    });
    return () => {
      unsub();
    };
  }, [enabled]);

  const triggerSync = useCallback(
    async (mode: 'incremental' | 'full' = 'incremental') => {
      if (sharedStore.inFlightSync) return sharedStore.inFlightSync;
      sharedStore.syncing = true;
      sharedStore.recovered = false;
      notifyListeners();

      let req: Promise<void> | null = null;
      req = (async () => {
        try {
          const res = await triggerSessionIndexSync(mode);
          const rawSnap =
            res?.health ??
            res?.session_index_sync ??
            (res && 'status' in res ? res : null);
          const snap = normalizeSessionIndexHealthSnapshot(rawSnap);
          if (snap) {
            applyIncomingSnapshot(snap, { fromManualSync: true });
          } else {
            await fetchSharedIndexHealth();
          }
          if (sharedStore.rawSnapshot?.status === 'healthy') {
            sharedStore.recovered = true;
          } else {
            showToast(t('workbench.indexHealth.syncTriggered'), 'info');
          }
          onSyncedRef.current?.();
        } catch (err) {
          sharedStore.syncing = false;
          showToast(
            err instanceof Error && err.message
              ? err.message
              : t('workbench.indexHealth.syncFailed'),
            'error'
          );
        } finally {
          if (sharedStore.inFlightSync === req) {
            sharedStore.inFlightSync = null;
          }
          if (sharedStore.rawSnapshot?.status !== 'syncing') {
            sharedStore.syncing = false;
          }
          notifyListeners();
        }
      })();
      sharedStore.inFlightSync = req;
      return req;
    },
    [showToast, t]
  );

  const dismissRecovered = useCallback(() => {
    if (!sharedStore.recovered) return;
    sharedStore.recovered = false;
    notifyListeners();
  }, []);

  const health = projectSessionIndexHealth(sharedStore.rawSnapshot);
  const syncing = sharedStore.syncing || health?.status === 'syncing';

  return {
    health,
    syncing,
    recovered: sharedStore.recovered && health === null,
    triggerSync,
    dismissRecovered,
  };
}

export interface StalledReconcileState {
  reconcilingBatch: boolean;
  reconcilingIds: ReadonlySet<string>;
  reconcileOne: (sessionId: string) => Promise<void>;
  reconcileAll: (sessionIds: string[]) => Promise<void>;
}

/**
 * 停滞会话服务端二次活体核验 + 单飞防重入锁 Hook（严禁乐观假归档）。
 */
export function useStalledReconcile(onReconciled?: () => void): StalledReconcileState {
  const { t } = useTranslation();
  const showToast = useAppStore((s) => s.showToast);
  const [reconcilingBatch, setReconcilingBatch] = useState(false);
  const [reconcilingIds, setReconcilingIds] = useState<Set<string>>(() => new Set());
  const inFlightBatchRef = useRef(false);
  const inFlightIdsRef = useRef<Set<string>>(new Set());
  const onReconciledRef = useRef(onReconciled);
  onReconciledRef.current = onReconciled;

  const reportOutcome = useCallback(
    (
      requestedCount: number,
      res: Awaited<ReturnType<typeof reconcileStalledSessions>>
    ) => {
      const archived =
        typeof res.reconciled_count === 'number'
          ? res.reconciled_count
          : Array.isArray(res.reconciled_ids)
            ? res.reconciled_ids.length
            : 0;
      const aliveCount = res.still_alive_count ?? res.still_live_count;
      const aliveIds = res.still_alive_ids ?? res.still_live_ids;
      const alive =
        typeof aliveCount === 'number'
          ? aliveCount
          : Array.isArray(aliveIds)
            ? aliveIds.length
            : 0;
      if (archived > 0 && alive > 0) {
        showToast(t('workbench.stalled.reconcileMixed', { archived, alive }), 'info');
      } else if (alive > 0) {
        showToast(t('workbench.stalled.reconcileStillAlive', { count: alive }), 'info');
      } else if (requestedCount === 1) {
        showToast(t('workbench.stalled.reconcileDoneOne'), 'success');
      } else {
        showToast(
          t('workbench.stalled.reconcileDone', { count: archived || requestedCount }),
          'success'
        );
      }
    },
    [showToast, t]
  );

  const reconcileOne = useCallback(
    async (sessionId: string) => {
      const sid = sessionId.trim();
      if (!sid || inFlightIdsRef.current.has(sid) || inFlightBatchRef.current) return;
      inFlightIdsRef.current.add(sid);
      setReconcilingIds(new Set(inFlightIdsRef.current));
      try {
        const res = await reconcileStalledSessions([sid]);
        reportOutcome(1, res);
        onReconciledRef.current?.();
      } catch (err) {
        showToast(
          err instanceof Error && err.message
            ? err.message
            : t('workbench.stalled.reconcileFailed'),
          'error'
        );
      } finally {
        inFlightIdsRef.current.delete(sid);
        setReconcilingIds(new Set(inFlightIdsRef.current));
      }
    },
    [reportOutcome, showToast, t]
  );

  const reconcileAll = useCallback(
    async (sessionIds: string[]) => {
      const unique = Array.from(new Set(sessionIds.map((s) => s.trim()).filter(Boolean)));
      if (unique.length === 0 || inFlightBatchRef.current) return;
      inFlightBatchRef.current = true;
      setReconcilingBatch(true);
      try {
        const res = await reconcileStalledSessions(unique);
        reportOutcome(unique.length, res);
        onReconciledRef.current?.();
      } catch (err) {
        showToast(
          err instanceof Error && err.message
            ? err.message
            : t('workbench.stalled.reconcileFailed'),
          'error'
        );
      } finally {
        inFlightBatchRef.current = false;
        setReconcilingBatch(false);
      }
    },
    [reportOutcome, showToast, t]
  );

  return {
    reconcilingBatch,
    reconcilingIds,
    reconcileOne,
    reconcileAll,
  };
}

export { emptyReadonlyWatermark };
