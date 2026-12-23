/**
 * useSessionDispatches — 会话派遣过程与运行中子会话清单状态 Hook（PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1）。
 *
 * 严格落实前端轻本体与零风暴纪律：
 * - 严禁在 Hook 或组件内私建 WebSocket 订阅，严禁监听 SESSION_RECORDS_APPEND；
 * - 仅响应 L2 SessionSyncEngine 消费 SESSION_UPDATED(reason="dispatch_updated"|"callback_inbox_delivered") /
 *   SESSION_TURN_DONE 后推进的 dispatchSignalBySession[sessionId]；
 * - 严格按 sessionId 单飞去重 + 300ms 防抖合并 + sessionId 代次校验防跨会话串台；
 * - 权威快照经 useSessionLedgerStore.applyDispatchesSnapshot 走单调水标 (server_boot_id, dispatch_rev) 入账。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { fetchSessionDispatches } from '@/api/client';
import { stopSessionRun, type StopRunResult } from '@/hooks/useStopSessionRun';
import i18n from '@/i18n';
import {
  emptySessionDispatchesProjection,
  type DispatchRunProjection,
} from '@/ontology/runtime';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useUIStore } from '@/stores/uiStore';
import type { SessionDispatchesSummary } from '@/types/api';

const EMPTY_DISPATCHES: SessionDispatchesSummary = emptySessionDispatchesProjection();

export const DISPATCHES_RELOAD_DEBOUNCE_MS = 300;

export interface SessionDispatchesState {
  dispatches: SessionDispatchesSummary;
  activeItems: DispatchRunProjection[];
  itemsByJobId: ReadonlyMap<string, DispatchRunProjection>;
  itemsByCallId: ReadonlyMap<string, DispatchRunProjection>;
  loading: boolean;
  reload: (sid?: string | null) => Promise<void>;
  stopChildSession: (targetSessionId: string) => Promise<StopRunResult | null>;
}

export function useSessionDispatches(
  sessionId: string | null,
  summaryDispatchRev?: number | null
): SessionDispatchesState {
  const entry = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId] : undefined
  );
  const dispatchSignal = useSessionLedgerStore((state) =>
    sessionId ? (state.dispatchSignalBySession[sessionId] ?? 0) : 0
  );
  const [loading, setLoading] = useState(false);
  const activeSidRef = useRef<string | null>(sessionId);
  activeSidRef.current = sessionId;
  const generationRef = useRef(0);
  const mountedRef = useRef(true);
  const inFlightBySidRef = useRef<Map<string, Promise<void>>>(new Map());
  const pendingFollowupRef = useRef<Set<string>>(new Set());
  const debounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearDebounceTimer = useCallback(() => {
    if (debounceTimerRef.current !== null) {
      clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
  }, []);

  const executeReload = useCallback(
    async (targetSid?: string | null, coalesceInFlight = false) => {
      const sid = targetSid === undefined ? activeSidRef.current : targetSid;
      if (!sid) return;

      const existingInFlight = inFlightBySidRef.current.get(sid);
      if (existingInFlight) {
        if (!coalesceInFlight) {
          pendingFollowupRef.current.add(sid);
        }
        return existingInFlight;
      }

      const requestGen = generationRef.current;
      if (mountedRef.current && activeSidRef.current === sid) {
        setLoading(true);
      }

      const task = (async () => {
        try {
          const res = await fetchSessionDispatches(sid);
          // 代次与目标会话校验：即便会话已切换也不得污染当前视图；仅当服务端返回精确匹配 sid 时写入该 sid 账本
          if (!res || typeof res !== 'object') return;
          const respSid =
            typeof res.session_id === 'string' && res.session_id.trim() ? res.session_id.trim() : sid;
          if (respSid !== sid) return;

          useSessionLedgerStore.getState().applyDispatchesSnapshot(sid, {
            dispatch_rev: typeof res.dispatch_rev === 'number' ? res.dispatch_rev : undefined,
            active_count: res.active_count,
            awaiting_decision_count: res.awaiting_decision_count,
            stalled_count: res.stalled_count,
            awaiting_delivery_count: res.awaiting_delivery_count,
            items: Array.isArray(res.items) ? res.items : [],
            serverBootId: res.server_boot_id ?? null,
            allowUnversioned: typeof res.dispatch_rev !== 'number',
          });
        } catch {
          // 静默容错：旧版后端未上线 /dispatches 接口或瞬时断网时不阻断主流程
        } finally {
          inFlightBySidRef.current.delete(sid);
          if (mountedRef.current && activeSidRef.current === sid && generationRef.current === requestGen) {
            setLoading(false);
          }
          if (
            mountedRef.current &&
            pendingFollowupRef.current.has(sid) &&
            activeSidRef.current === sid
          ) {
            pendingFollowupRef.current.delete(sid);
            clearDebounceTimer();
            debounceTimerRef.current = setTimeout(() => {
              debounceTimerRef.current = null;
              if (!mountedRef.current || activeSidRef.current !== sid) return;
              void executeReload(sid, true);
            }, DISPATCHES_RELOAD_DEBOUNCE_MS);
          } else {
            pendingFollowupRef.current.delete(sid);
          }
        }
      })();

      inFlightBySidRef.current.set(sid, task);
      return task;
    },
    [clearDebounceTimer]
  );

  const reload = useCallback(
    (targetSid?: string | null) => executeReload(targetSid, false),
    [executeReload]
  );

  const scheduleReload = useCallback(
    (sid: string) => {
      if (!sid) return;
      if (inFlightBySidRef.current.has(sid)) {
        pendingFollowupRef.current.add(sid);
        return;
      }
      clearDebounceTimer();
      debounceTimerRef.current = setTimeout(() => {
        debounceTimerRef.current = null;
        if (!mountedRef.current || activeSidRef.current !== sid) return;
        void executeReload(sid, true);
      }, DISPATCHES_RELOAD_DEBOUNCE_MS);
    },
    [clearDebounceTimer, executeReload]
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearDebounceTimer();
      pendingFollowupRef.current.clear();
    };
  }, [clearDebounceTimer]);

  // 切换会话立即递增代次，清除上一会话防抖，拉取目标会话权威派遣切片
  useEffect(() => {
    generationRef.current += 1;
    clearDebounceTimer();
    pendingFollowupRef.current.clear();
    setLoading(false);
    if (!sessionId) return;
    void reload(sessionId);
  }, [sessionId, reload, clearDebounceTimer]);

  // 仅响应本会话 dispatchSignal（来自 L2 SessionSyncEngine 的 SESSION_UPDATED/SESSION_TURN_DONE）
  // 或会话摘要中服务端 dispatch_rev 推进；严禁响应 SESSION_RECORDS_APPEND。
  const prevSignalRef = useRef<string>('');
  useEffect(() => {
    if (!sessionId) {
      prevSignalRef.current = '';
      return;
    }
    const revHint = typeof summaryDispatchRev === 'number' ? summaryDispatchRev : 0;
    const sig = `${sessionId}:${dispatchSignal}:${revHint}`;
    if (!prevSignalRef.current || !prevSignalRef.current.startsWith(`${sessionId}:`)) {
      prevSignalRef.current = sig;
      return;
    }
    if (prevSignalRef.current === sig) return;
    prevSignalRef.current = sig;
    scheduleReload(sessionId);
  }, [sessionId, dispatchSignal, summaryDispatchRev, scheduleReload]);

  const stopChildSession = useCallback(
    async (targetSessionId: string): Promise<StopRunResult | null> => {
      const childSid = targetSessionId.trim();
      if (!childSid) return null;
      try {
        // 底栏二次确认条已完成用户确认，此处直接发起强停（force=true）；若回报 busy 且未停住，再补发一次强停
        let res = await stopSessionRun(childSid, true);
        if (!res.stopped && res.busy) {
          res = await stopSessionRun(childSid, true);
        }
        const parentSid = activeSidRef.current;
        if (parentSid) {
          void executeReload(parentSid, false);
        }
        if (!res.stopped) {
          useUIStore
            .getState()
            .showToast(i18n.t('workbench.errors.stopChildFailed'), 'error');
        }
        return res;
      } catch {
        useUIStore
          .getState()
          .showToast(i18n.t('workbench.errors.stopChildFailed'), 'error');
        return null;
      }
    },
    [executeReload]
  );

  const dispatches = useMemo<SessionDispatchesSummary>(() => {
    if (sessionId && entry?.dispatches?.loaded) {
      return {
        dispatch_rev: entry.dispatches.dispatchRev,
        active_count: entry.dispatches.active_count,
        awaiting_decision_count: entry.dispatches.awaiting_decision_count,
        stalled_count: entry.dispatches.stalled_count,
        awaiting_delivery_count: entry.dispatches.awaiting_delivery_count,
        items: entry.dispatches.items,
      };
    }
    return EMPTY_DISPATCHES;
  }, [sessionId, entry]);

  const activeItems = useMemo(
    () => dispatches.items.filter((it) => it.awaiting_callback),
    [dispatches.items]
  );

  const itemsByJobId = useMemo(() => {
    const map = new Map<string, DispatchRunProjection>();
    for (const it of dispatches.items) {
      map.set(it.job_id, it);
    }
    return map;
  }, [dispatches.items]);

  const itemsByCallId = useMemo(() => {
    const map = new Map<string, DispatchRunProjection>();
    for (const it of dispatches.items) {
      if (it.caller_tool_call_id) {
        map.set(it.caller_tool_call_id, it);
      }
    }
    return map;
  }, [dispatches.items]);

  return {
    dispatches,
    activeItems,
    itemsByJobId,
    itemsByCallId,
    loading,
    reload,
    stopChildSession,
  };
}
