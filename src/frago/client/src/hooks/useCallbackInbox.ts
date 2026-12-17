/**
 * useCallbackInbox — 异步回执只读收件箱状态（CallbackInbox · Gate 4B WS 收口版）。
 *
 * 与人类 Next Task 队列物理分轨：
 * - 物理移除 Hook 内独立 WebSocket 订阅（全局 WS 推送由 L2 SessionSyncEngine 统一消费）；
 * - 当账本中当前会话的记录水标、队列水标或回执版本号推进时自动校准刷新。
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
  const decisionInboxVersion = useSessionLedgerStore((state) => state.decisionInboxVersion);
  const [syncedSid, setSyncedSid] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const activeSidRef = useRef<string | null>(sessionId);
  activeSidRef.current = sessionId;

  const fallback = useMemo(() => normalizeSummary(initialSummary), [initialSummary]);

  const reload = useCallback(async (targetSid?: string | null) => {
    const sid = targetSid === undefined ? activeSidRef.current : targetSid;
    if (!sid) {
      setSyncedSid(null);
      return;
    }
    setLoading(true);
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
        if (activeSidRef.current === sid) {
          setSyncedSid(sid);
        }
      }
    } catch {
      // 静默回退到 initialSummary 或空态
    } finally {
      if (activeSidRef.current === sid) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    setSyncedSid(null);
    if (!sessionId) return;
    void reload(sessionId);
  }, [sessionId, reload]);

  // 当全局 L2 SessionSyncEngine 收到本会话记录/队列/轮次推进时，静默刷新只读异步回执收件箱
  const recordMaxSeq = entry?.watermark.recordMaxSeq ?? 0;
  const queueRev = entry?.watermark.queueRev ?? 0;
  const prevSignalRef = useRef<string>('');
  useEffect(() => {
    if (!sessionId) return;
    const sig = `${sessionId}:${recordMaxSeq}:${queueRev}:${decisionInboxVersion}`;
    if (!prevSignalRef.current || !prevSignalRef.current.startsWith(`${sessionId}:`)) {
      prevSignalRef.current = sig;
      return;
    }
    if (prevSignalRef.current === sig) return;
    prevSignalRef.current = sig;
    void reload(sessionId);
  }, [sessionId, recordMaxSeq, queueRev, decisionInboxVersion, reload]);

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
        if (activeSidRef.current === sid) {
          setSyncedSid(sid);
        }
      }
      return res ?? null;
    } catch {
      return null;
    }
  }, []);

  const inbox = useMemo<CallbackInboxSummary>(() => {
    if (sessionId && entry?.inbox.loaded && (syncedSid === sessionId || !initialSummary)) {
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
