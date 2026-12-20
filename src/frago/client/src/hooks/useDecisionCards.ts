/**
 * useDecisionCards — 决定卡片单源状态适配层（PM-RELEASE-20261216-SESSION-LEDGER-3 Gate 4B）。
 *
 * 严格单源：
 * - 物理移除局部 `pending` 双轨状态，卡片锁态统一由 L3 `useSessionLedgerStore` 中活跃的
 *   `decision_answer` 意图、权威排队【answer】及已落盘 `repliesAfter(records)` 单源派生；
 * - 生产工作台走 L2 `submitDecisionCard` 直发，确保存活锁、45s 软核对与失败解锁三端（内嵌卡/浮窗/队列条）完全同源；
 * - 发送失败后按账本该卡最新一笔 `decision_answer` 意图的行内失败态提示，重新作答即清除。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { submitDecisionCard } from '@/commands/sessionCommands';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { DecisionAnswer, DecisionCardHost } from '@/components/sessionWorkbench/DecisionCard';
import { getIntentLifecycleState, isIntentActive } from '@/ontology/runtime';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { splitAllLeadingBlocks } from '@/utils/asyncCallbackBlocks';
import { isCardAnswer } from '@/utils/decisionBlock';

const RELAY_PREFIX = '【frago team】';

export function humanReplyText(r: WorkbenchRecord): string | null {
  if (r.agent_path.length) return null;
  const p = r.payload;
  let text: unknown = null;
  if (r.kind === 'user.say') {
    if (typeof p.command === 'string' && p.command) return null;
    text = p.text;
  } else if (r.kind === 'context.inject' && p.channel === 'queued_command') {
    text = p.body;
  }
  if (typeof text !== 'string' || !text.trim()) return null;
  const { text: withoutBlocks, callbacks } = splitAllLeadingBlocks(text);
  if (callbacks.length > 0 && !withoutBlocks.trim()) return null;
  const effective = withoutBlocks.trim() ? withoutBlocks : text;
  if (effective.startsWith(RELAY_PREFIX)) return null;
  return effective;
}

function canHostDecisionCard(r: WorkbenchRecord): boolean {
  if (r.agent_path.length) return false;
  if (r.kind === 'agent.say') return true;
  if (r.kind === 'tool.result' && r.payload.status !== 'error') {
    const body = typeof r.payload.body === 'string' ? r.payload.body : '';
    return body.includes('"frago_ui_component"');
  }
  return false;
}

export function repliesAfter(records: WorkbenchRecord[]): Map<string, WorkbenchRecord> {
  const out = new Map<string, WorkbenchRecord>();
  let waiting: string[] = [];
  for (const r of records) {
    if (canHostDecisionCard(r)) {
      waiting.push(r.id);
    } else if (waiting.length && humanReplyText(r) !== null) {
      for (const id of waiting) out.set(id, r);
      waiting = [];
    }
  }
  return out;
}

export interface UseDecisionCardsOptions {
  sessionId: string | null;
  records: WorkbenchRecord[];
  blockedReason: string | null;
  queuedItems?: ReadonlyArray<{ text?: string; created_at?: number }>;
  /** 启用 L2 submitDecisionCard 直发（生产页面默认 true；旧单测传入 onSendStart 桥接时自动兼容）。 */
  directSubmit?: boolean;
  onAnswerSubmitted?: (sessionId: string, outcome: string) => void;
  onSendStart?: (
    text: string,
    attachments: number,
    skills?: string[],
    clientIntentId?: string
  ) => string | void;
  onSendFailed?: (outboundId?: string) => void;
}

export interface DecisionCardsState {
  host: DecisionCardHost;
  answer: { text: string; at: number } | null;
  onSendStart: (
    text: string,
    attachments: number,
    skills?: string[],
    clientIntentId?: string
  ) => string | void;
  onSendFailed: (outboundId?: string) => void;
}

export function useDecisionCards({
  sessionId,
  records,
  blockedReason,
  queuedItems,
  directSubmit = false,
  onAnswerSubmitted,
  onSendStart,
  onSendFailed,
}: UseDecisionCardsOptions): DecisionCardsState {
  const [answerState, setAnswerState] = useState<{
    sessionId: string | null;
    text: string;
    at: number;
  } | null>(null);
  const seq = useRef(0);
  const outboundToIntentRef = useRef<Map<string, string>>(new Map());
  const latestCardIntentRef = useRef<{ recordId: string; intentId: string; text: string } | null>(
    null
  );

  useEffect(() => {
    setAnswerState(null);
    outboundToIntentRef.current.clear();
    latestCardIntentRef.current = null;
  }, [sessionId]);

  const replies = useMemo(() => repliesAfter(records), [records]);

  const ledgerEntry = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId] : undefined
  );

  const activeLedgerAnswer = useMemo(() => {
    const opt = ledgerEntry?.optimistic.find(
      (it) => it.kind === 'decision_answer' && isIntentActive(it)
    );
    if (!opt) return null;
    return {
      text: opt.text.trimStart(),
      at: opt.createdAt,
      recordId: opt.recordId,
    };
  }, [ledgerEntry]);

  const effectiveQueuedItems =
    queuedItems !== undefined ? queuedItems : ledgerEntry?.queue.items;

  const queuedCardAnswer = useMemo(() => {
    if (!effectiveQueuedItems?.length) return null;
    for (const item of effectiveQueuedItems) {
      if (typeof item.text === 'string' && isCardAnswer(item.text.trimStart())) {
        return { text: item.text.trimStart(), at: item.created_at || Date.now() };
      }
    }
    return null;
  }, [effectiveQueuedItems]);

  const unansweredHostIds = useMemo(() => {
    const waiting = new Set<string>();
    for (const r of records) {
      if (canHostDecisionCard(r)) {
        waiting.add(r.id);
      } else if (waiting.size && humanReplyText(r) !== null) {
        waiting.clear();
      }
    }
    return waiting;
  }, [records]);

  const answerOf = useCallback(
    (recordId: string): DecisionAnswer | null => {
      const r = replies.get(recordId);
      if (r) {
        const text = humanReplyText(r) ?? '';
        return { kind: isCardAnswer(text) ? 'card' : 'own-words', text, at: r.ts };
      }
      if (
        activeLedgerAnswer &&
        (activeLedgerAnswer.recordId === recordId || unansweredHostIds.has(recordId))
      ) {
        return {
          kind: 'pending',
          text: activeLedgerAnswer.text,
          at: activeLedgerAnswer.at,
        };
      }
      if (queuedCardAnswer && unansweredHostIds.has(recordId)) {
        return { kind: 'pending', text: queuedCardAnswer.text, at: queuedCardAnswer.at };
      }
      return null;
    },
    [replies, activeLedgerAnswer, queuedCardAnswer, unansweredHostIds]
  );

  const deliveryFailed = useCallback(
    (recordId: string) => {
      if (replies.has(recordId) || !ledgerEntry) return false;
      for (let i = ledgerEntry.optimistic.length - 1; i >= 0; i -= 1) {
        const it = ledgerEntry.optimistic[i];
        if (it.kind !== 'decision_answer' || it.recordId !== recordId) continue;
        return getIntentLifecycleState(it) === 'failed';
      }
      return false;
    },
    [replies, ledgerEntry]
  );

  const onAnswerSubmittedRef = useRef(onAnswerSubmitted);
  onAnswerSubmittedRef.current = onAnswerSubmitted;
  const startRef = useRef(onSendStart);
  startRef.current = onSendStart;

  const recordOwnerById = useMemo(() => {
    const map = new Map<string, string>();
    for (const r of records) {
      if (r.id && r.session_id) {
        map.set(r.id, r.session_id);
      }
    }
    return map;
  }, [records]);

  const answerCard = useCallback(
    (recordId: string, text: string, recordSessionId?: string | null) => {
      if (!sessionId) return;
      const declaredSid = (recordSessionId ?? '').trim() || recordOwnerById.get(recordId) || null;
      // 跨会话硬校验：卡片来源会话与当前目标会话不一致时立即拦截，绝不投递到错误会话
      if (declaredSid && declaredSid !== sessionId) {
        return;
      }
      const boundCardSessionId = declaredSid ?? sessionId;
      if (directSubmit) {
        startRef.current?.(text, 0);
        void submitDecisionCard({
          sessionId,
          text,
          source: 'card',
          recordId,
          cardSessionId: boundCardSessionId,
        }).then((res) => {
          onAnswerSubmittedRef.current?.(sessionId, res.outcome);
        });
        return;
      }

      const now = Date.now();
      seq.current += 1;
      const intentId = `card-decision-${recordId}-${seq.current}`;
      latestCardIntentRef.current = { recordId, intentId, text };
      const existing = useSessionLedgerStore.getState().sessionsById[sessionId];
      useSessionLedgerStore.getState().addOptimisticIntent({
        clientIntentId: intentId,
        sessionId,
        kind: 'decision_answer',
        text,
        lifecycleState: 'in_flight',
        baselineRecordMaxSeq: existing?.watermark.recordMaxSeq ?? 0,
        recordId,
        source: 'card',
        createdAt: now,
        updatedAt: now,
      });
      setAnswerState({ sessionId, text, at: seq.current });
    },
    [sessionId, directSubmit, recordOwnerById]
  );

  const wrappedStart = useCallback(
    (text: string, attachments: number, skills?: string[], clientIntentId?: string) => {
      const id =
        startRef.current?.(text, attachments, skills, clientIntentId) ||
        clientIntentId ||
        undefined;
      if (id && latestCardIntentRef.current && latestCardIntentRef.current.text === text) {
        outboundToIntentRef.current.set(id, latestCardIntentRef.current.intentId);
      }
      return id;
    },
    []
  );

  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  const failedRef = useRef(onSendFailed);
  failedRef.current = onSendFailed;
  const wrappedFailed = useCallback((outboundId?: string) => {
    failedRef.current?.(outboundId);
    if (!outboundId || !sessionIdRef.current) return;
    const mappedIntentId = outboundToIntentRef.current.get(outboundId);
    if (mappedIntentId) {
      outboundToIntentRef.current.delete(outboundId);
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sessionIdRef.current, mappedIntentId, 'failed', {
          errorCode: 'decision_submit_failed',
        });
    }
  }, []);

  const host = useMemo<DecisionCardHost>(
    () => ({ canAnswer: !blockedReason, blockedReason, answerOf, deliveryFailed, answer: answerCard }),
    [blockedReason, answerOf, deliveryFailed, answerCard]
  );

  const answer =
    !directSubmit && answerState && answerState.sessionId === sessionId
      ? { text: answerState.text, at: answerState.at }
      : null;

  return { host, answer, onSendStart: wrappedStart, onSendFailed: wrappedFailed };
}
