/**
 * useCallbackInbox — 异步回执只读收件箱状态（CallbackInbox）。
 *
 * 与人类 Next Task 队列物理分轨：拉取 `GET /api/workbench/sessions/{sid}/callback-inbox`，
 * 并在 WebSocket 推来会话更新/轮次结束/队列变更时自动刷新；必要时也可显式调用 `drain()`
 * 触发后端受控汇总。
 *
 * 测试或离线场景下如果后端接口尚未被 mock 或请求失败，静默回退到服务端列表行附带的
 * `initialSummary`（或空态 `{ count: 0, blocked_reason: null, items: [] }`），不打断主输入区。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { fetchSessionCallbackInbox, drainSessionCallbackInbox } from '@/api/client';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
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
  const [syncedSid, setSyncedSid] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const activeSidRef = useRef<string | null>(sessionId);
  activeSidRef.current = sessionId;
  const lastVisibilityReloadRef = useRef(0);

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
      // 保留 initialSummary 或空态回退，避免在无 mock 测试环境报错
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

  useEffect(() => {
    if (!sessionId) return;
    const sid = sessionId;
    const client = getWebSocketClient();

    const handleSessionEvent = (msg: WebSocketMessage) => {
      const data = msg.data as { session_id?: string; sid?: string } | undefined;
      const eventSid = data?.session_id ?? data?.sid;
      if (eventSid && eventSid !== sid) return;
      void reload(sid);
    };

    const unsubs: Array<() => void> = [
      client.on(MessageType.SESSION_TURN_DONE, handleSessionEvent),
      client.on(MessageType.SESSION_QUEUE_UPDATE, handleSessionEvent),
      client.on(MessageType.SESSION_UPDATED, handleSessionEvent),
      client.on(MessageType.SESSION_RECORDS_APPEND, handleSessionEvent),
    ];

    if (typeof client.onConnect === 'function') {
      unsubs.push(
        client.onConnect(() => {
          void reload(sid);
        })
      );
    }

    if (typeof document !== 'undefined') {
      const onVisibility = () => {
        if (document.visibilityState !== 'visible') return;
        const now = Date.now();
        if (now - lastVisibilityReloadRef.current < 2_000) return;
        lastVisibilityReloadRef.current = now;
        void reload(sid);
      };
      document.addEventListener('visibilitychange', onVisibility);
      unsubs.push(() => document.removeEventListener('visibilitychange', onVisibility));
    }

    return () => {
      for (const unsub of unsubs) unsub();
    };
  }, [sessionId, reload]);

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
