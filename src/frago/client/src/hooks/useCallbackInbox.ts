/**
 * useCallbackInbox — 异步回执只读收件箱状态（CallbackInbox · Gate 4B WS 收口 + P0-1 防风暴版）。
 *
 * 与人类 Next Task 队列物理分轨：
 * - 物理移除 Hook 内独立 WebSocket 订阅（全局 WS 推送由 L2 SessionSyncEngine 统一消费）；
 * - 严禁监听 SESSION_RECORDS_APPEND / recordMaxSeq 或跨会话全局信号，彻底切断流式输出每帧重拉风暴；
 * - 仅响应本会话的 SESSION_QUEUE_UPDATE（queueRev）与 SESSION_TURN_DONE / SESSION_UPDATED（callbackSignal），
 *   并按 sessionId 提供单飞去重与 300ms 防抖合并护栏。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { fetchSessionCallbackInbox, drainSessionCallbackInbox } from '@/api/client';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import type { CallbackInboxSummary, DrainCallbackInboxResponse } from '@/types/api';

const EMPTY_INBOX: CallbackInboxSummary = {
  count: 0,
  blocked_reason: null,
  items: [],
};

export const CALLBACK_INBOX_RELOAD_DEBOUNCE_MS = 300;

function normalizeSummary(summary?: CallbackInboxSummary | null): CallbackInboxSummary {
  if (!summary) return EMPTY_INBOX;
  return {
    count: typeof summary.count === 'number' ? summary.count : 0,
    blocked_reason: summary.blocked_reason ?? null,
    items: Array.isArray(summary.items) ? summary.items : [],
    ...(typeof summary.inbox_rev === 'number' ? { inbox_rev: summary.inbox_rev } : {}),
  };
}

export interface CallbackInboxState {
  inbox: CallbackInboxSummary;
  loading: boolean;
  reload: (sid?: string | null) => Promise<void>;
  drain: () => Promise<DrainCallbackInboxResponse | null>;
}

export function useCallbackInbox(
  sessionId: string | null,
  initialSummary?: CallbackInboxSummary | null
): CallbackInboxState {
  const entry = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId] : undefined
  );
  const callbackSignal = useSessionLedgerStore((state) =>
    sessionId ? (state.callbackSignalBySession[sessionId] ?? 0) : 0
  );
  const [syncedSid, setSyncedSid] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const activeSidRef = useRef<string | null>(sessionId);
  activeSidRef.current = sessionId;
  const mountedRef = useRef(true);
  const inFlightBySidRef = useRef<Map<string, Promise<void>>>(new Map());
  const pendingFollowupRef = useRef<Set<string>>(new Set());
  const debounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const fallback = useMemo(() => normalizeSummary(initialSummary), [initialSummary]);

  const clearDebounceTimer = useCallback(() => {
    if (debounceTimerRef.current !== null) {
      clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
  }, []);

  const executeReload = useCallback(
    async (targetSid?: string | null, coalesceInFlight = false) => {
      const sid = targetSid === undefined ? activeSidRef.current : targetSid;
      if (!sid) {
        if (mountedRef.current) setSyncedSid(null);
        return;
      }

      const existingInFlight = inFlightBySidRef.current.get(sid);
      if (existingInFlight) {
        // 切会话或外部显式触发命中在途请求时，登记尾部补刷确保飞行窗口结束拉取最新服务端状态
        if (!coalesceInFlight) {
          pendingFollowupRef.current.add(sid);
        }
        return existingInFlight;
      }

      if (mountedRef.current && activeSidRef.current === sid) {
        setLoading(true);
      }

      const task = (async () => {
        try {
          const res = await fetchSessionCallbackInbox(sid);
          if (res && typeof res.count === 'number') {
            useSessionLedgerStore.getState().applyInboxSnapshot(sid, {
              count: res.count,
              blocked_reason: res.blocked_reason ?? null,
              items: Array.isArray(res.items) ? res.items : [],
              inboxRev: typeof res.inbox_rev === 'number' ? res.inbox_rev : undefined,
              allowUnversioned: typeof res.inbox_rev !== 'number',
            });
            if (mountedRef.current && activeSidRef.current === sid) {
              setSyncedSid(sid);
            }
          }
        } catch {
          // 静默回退到 initialSummary 或空态
        } finally {
          inFlightBySidRef.current.delete(sid);
          if (mountedRef.current && activeSidRef.current === sid) {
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
            }, CALLBACK_INBOX_RELOAD_DEBOUNCE_MS);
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
      }, CALLBACK_INBOX_RELOAD_DEBOUNCE_MS);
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

  useEffect(() => {
    clearDebounceTimer();
    pendingFollowupRef.current.clear();
    setSyncedSid(null);
    if (!sessionId) return;
    void reload(sessionId);
  }, [sessionId, reload, clearDebounceTimer]);

  // 仅在本会话队列水标（SESSION_QUEUE_UPDATE）或本会话轮次/更新信号（SESSION_TURN_DONE / SESSION_UPDATED）推进时，
  // 经 300ms 防抖合并 + 单飞去重静默刷新；绝不响应 SESSION_RECORDS_APPEND（recordMaxSeq）或跨会话全局信号。
  const queueRev = entry?.watermark.queueRev ?? 0;
  const prevSignalRef = useRef<string>('');
  useEffect(() => {
    if (!sessionId) {
      prevSignalRef.current = '';
      return;
    }
    const sig = `${sessionId}:${queueRev}:${callbackSignal}`;
    if (!prevSignalRef.current || !prevSignalRef.current.startsWith(`${sessionId}:`)) {
      prevSignalRef.current = sig;
      return;
    }
    if (prevSignalRef.current === sig) return;
    prevSignalRef.current = sig;
    scheduleReload(sessionId);
  }, [sessionId, queueRev, callbackSignal, scheduleReload]);

  const drain = useCallback(async () => {
    const sid = activeSidRef.current;
    if (!sid) return null;
    try {
      const res = await drainSessionCallbackInbox(sid);
      if (res && typeof res.count === 'number') {
        useSessionLedgerStore.getState().applyInboxSnapshot(sid, {
          count: res.count,
          blocked_reason: res.blocked_reason ?? null,
          items: Array.isArray(res.items) ? res.items : [],
          inboxRev: typeof res.inbox_rev === 'number' ? res.inbox_rev : undefined,
          allowUnversioned: typeof res.inbox_rev !== 'number',
        });
        if (mountedRef.current && activeSidRef.current === sid) {
          setSyncedSid(sid);
        }
      }
      return res ?? null;
    } catch {
      return null;
    }
  }, []);

  const inbox = useMemo<CallbackInboxSummary>(() => {
    if (
      sessionId &&
      entry?.inbox.loaded &&
      (syncedSid === sessionId ||
        !initialSummary ||
        entry.inbox.inboxRev > (initialSummary.inbox_rev ?? 0))
    ) {
      return {
        count: entry.inbox.count,
        blocked_reason: entry.inbox.blocked_reason,
        items: entry.inbox.items,
        inbox_rev: entry.inbox.inboxRev,
      };
    }
    return fallback;
  }, [sessionId, entry, syncedSid, initialSummary, fallback]);

  return {
    inbox,
    loading,
    reload,
    drain,
  };
}
