/**
 * useOptimisticSessionProjection — 列表与看板的轻本体只读乐观态展示投影 Hook。
 *
 * 严格遵守 PM-RELEASE-20261216-SESSION-LEDGER-3 与 PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1：
 * - 仅订阅 `useSessionLedgerStore` 中与会话列表相关的 `decision_answer` / `outbound` 意图（带 Stability Gate），
 *   高频记录流推送与后台心跳下引用严格恒等，零多余重渲染；
 * - 仅在展示边界做只读投影 Overlay，绝不回写或篡改服务端权威快照与水标；
 * - 仅当存在处于短收敛保护窗内的 `settled` 意图时安排单次到期唤醒定时器，到期即确定性撤回。
 */

import { useEffect, useMemo, useState } from 'react';
import {
  OPTIMISTIC_LIST_SETTLE_GUARD_MS,
  getNextOptimisticProjectionExpiryMs,
  projectSessionsWithOptimistic,
  type OptimisticIntent,
  type SessionListSnapshotLike,
} from '@/ontology/runtime';
import { createStableOptimisticIntentsMapSelector } from '@/selectors/sessionWorkbenchSelectors';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

export interface OptimisticSessionProjectionClock {
  intentsBySession: Readonly<Record<string, readonly OptimisticIntent[]>>;
  nowMs: number;
}

export function useOptimisticSessionIntents(
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): OptimisticSessionProjectionClock {
  const selector = useMemo(() => createStableOptimisticIntentsMapSelector(), []);
  const intentsBySession = useSessionLedgerStore((state) => selector(state.sessionsById));
  const [expiryTick, setExpiryTick] = useState(0);

  const nowMs = useMemo(() => {
    void expiryTick;
    return Date.now();
  }, [intentsBySession, expiryTick]);

  useEffect(() => {
    const nextExpiryMs = getNextOptimisticProjectionExpiryMs(
      intentsBySession,
      Date.now(),
      settleGuardMs
    );
    if (nextExpiryMs === null) return;
    const delay = Math.max(20, nextExpiryMs + 25);
    const timer = window.setTimeout(() => {
      setExpiryTick((n) => n + 1);
    }, delay);
    return () => window.clearTimeout(timer);
  }, [intentsBySession, expiryTick, settleGuardMs]);

  return { intentsBySession, nowMs };
}

export function useProjectedSessionList<T extends SessionListSnapshotLike>(
  sessions: readonly T[],
  settleGuardMs = OPTIMISTIC_LIST_SETTLE_GUARD_MS
): T[] {
  const { intentsBySession, nowMs } = useOptimisticSessionIntents(settleGuardMs);
  return useMemo(
    () => projectSessionsWithOptimistic(sessions, intentsBySession, nowMs, settleGuardMs),
    [sessions, intentsBySession, nowMs, settleGuardMs]
  );
}
