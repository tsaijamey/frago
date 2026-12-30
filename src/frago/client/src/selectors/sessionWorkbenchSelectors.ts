/**
 * L4 语义投影与静默仲裁层（Pure TypeScript — 零 React / Zustand / DOM / fetch 导入）。
 *
 * 职责：
 * - 单一真源派生输入区六级互斥提示裁决（arbitrateWorkbenchNotice），严禁产生任何 UI 文案字符串；
 * - 静默吸收门控（Stability Gate）：后台心跳、例行对账与重复帧下保持输出引用严格稳定（===）；
 * - 单源派生发送信封列表、发送中状态、等待回复态、卡片锁态与待重试失败草稿。
 */

import {
  arbitrateWorkbenchNotice,
  evaluateTrailingDecisionCardState,
  extractHumanReplyText,
  getIntentLifecycleState,
  hasDecisionCardBlock,
  isIntentActive,
  reconcileCausalInvariant,
  type CausalReconcileResult,
  type MinimalRecordLike,
  type NoticeArbitrationDecision,
  type OptimisticIntent,
  type OptimisticIntentKind,
  type SessionLedgerOverlaySlice,
} from '@/ontology/runtime';
import type { SessionLedgerEntry } from '@/stores/sessionLedgerStore';
import { AWAIT_REPLY_CEILING_MS, type SendTrail } from '@/hooks/useWorkbenchRecords';

export interface OutboundEnvelopeProjection {
  id: string;
  text: string;
  attachments: number;
  skills?: string[];
  at: number;
  state: 'sent' | 'queued';
  stalled: boolean;
}

function isMainlineAgentActivityKind(kind: string): boolean {
  return (
    kind === 'agent.say' ||
    kind === 'agent.think' ||
    kind === 'tool.call' ||
    kind === 'tool.result' ||
    kind === 'subagent.dispatch' ||
    kind === 'error'
  );
}

/**
 * 拆解 `settled`（用户发言已落盘）与 `steps.answered`（Agent 已完成回复）的语义混用：
 * - `settled` 仅代表 `steps.in_the_session`；
 * - 根据落盘记录之后的后续主线记录派生 `steps.picked_up` 与 `steps.answered`；
 * - 避免 `user.say` 落盘瞬间提前亮 `✓ Answered` 并导致 `inFlight` 早死。
 */
export function selectSendTrails(
  entry: SessionLedgerEntry | undefined,
  nowMs = Date.now()
): SendTrail[] {
  if (!entry || entry.optimistic.length === 0) return [];
  const records = entry.records.items;
  const trails: SendTrail[] = [];
  for (const it of entry.optimistic) {
    if (it.kind !== 'outbound' && it.kind !== 'decision_answer') continue;
    const state = getIntentLifecycleState(it);
    if (state === 'superseded_or_aborted') continue;
    const updated = it.updatedAt ?? it.createdAt;
    const steps: SendTrail['steps'] = { on_its_way: it.createdAt };
    let midTurn = false;
    let expired: boolean | undefined;
    if (state === 'accepted_queued') {
      midTurn = true;
      steps.queued = updated;
    } else if (state === 'settled') {
      let landedSeq = it.baselineRecordMaxSeq ?? 0;
      let landedTs = updated;
      if (it.recordId && records.length > 0) {
        const landedRec = records.find((r) => r.id === it.recordId);
        if (landedRec) {
          landedSeq = landedRec.seq;
          if (typeof landedRec.ts === 'number' && landedRec.ts > 0) {
            landedTs = Math.max(it.createdAt, landedRec.ts);
          }
        }
      }
      steps.in_the_session = landedTs;

      let firstActivityTs: number | null = null;
      let lastTerminalTs: number | null = null;
      let hasActivityAfterTerminal = false;
      let hasNextHumanTurn = false;

      for (const r of records) {
        if (r.agent_path.length > 0 || r.seq <= landedSeq) continue;
        if (extractHumanReplyText(r) !== null) {
          hasNextHumanTurn = true;
          break;
        }
        if (isMainlineAgentActivityKind(r.kind) && firstActivityTs === null) {
          firstActivityTs = r.ts;
        }
        if (r.kind === 'agent.say') {
          const text = typeof r.payload.text === 'string' ? r.payload.text.trim() : '';
          if (text.length > 0 || hasDecisionCardBlock(r)) {
            lastTerminalTs = r.ts;
            hasActivityAfterTerminal = false;
          }
        } else if (
          r.kind === 'tool.result' &&
          r.payload.status !== 'error' &&
          hasDecisionCardBlock(r)
        ) {
          lastTerminalTs = r.ts;
          hasActivityAfterTerminal = false;
        } else if (r.kind === 'error' || r.kind === 'interrupt') {
          lastTerminalTs = r.ts;
          hasActivityAfterTerminal = false;
        } else if (
          r.kind === 'tool.call' ||
          r.kind === 'agent.think' ||
          r.kind === 'subagent.dispatch'
        ) {
          hasActivityAfterTerminal = true;
        }
      }

      if (firstActivityTs !== null) {
        steps.picked_up = Math.max(landedTs, firstActivityTs);
      }

      if (hasNextHumanTurn) {
        steps.answered = Math.max(
          steps.picked_up ?? landedTs,
          lastTerminalTs ?? landedTs
        );
      } else if (
        lastTerminalTs !== null &&
        (!hasActivityAfterTerminal || entry.runtime.running === false)
      ) {
        steps.answered = Math.max(steps.picked_up ?? landedTs, lastTerminalTs);
      } else if (
        entry.runtime.running === false &&
        (entry.runtime.sessionStopped === true ||
          (nowMs - updated > AWAIT_REPLY_CEILING_MS && firstActivityTs === null))
      ) {
        expired = true;
      } else if (
        entry.runtime.running !== true &&
        nowMs - updated > AWAIT_REPLY_CEILING_MS &&
        firstActivityTs === null
      ) {
        expired = true;
      }
    } else if (state === 'failed') {
      steps.failed = updated;
    }
    trails.push({
      id: it.clientIntentId,
      text: it.text,
      attachments: it.attachments ?? 0,
      recordId: it.recordId ?? null,
      midTurn,
      steps,
      ...(expired ? { expired: true } : {}),
    });
  }
  return trails;
}

export function selectLatestDeliveredAt(entry: SessionLedgerEntry | undefined): number | null {
  if (!entry || entry.optimistic.length === 0) return null;
  let latest: number | null = null;
  for (const it of entry.optimistic) {
    if (it.kind !== 'outbound' && it.kind !== 'decision_answer') continue;
    if (getIntentLifecycleState(it) !== 'settled') continue;
    const ts = it.updatedAt ?? it.createdAt;
    if (latest === null || ts > latest) latest = ts;
  }
  return latest;
}

export interface FailedIntentDraftProjection {
  clientIntentId: string;
  kind: OptimisticIntentKind;
  text: string;
  errorCode: string;
  createdAt: number;
}

export interface WorkbenchNoticeSelectorInput {
  entry: SessionLedgerEntry | undefined;
  wsConnected: boolean;
  wsReconciling: boolean;
  reconcileOffline?: boolean;
  effectiveBlockedByCard: boolean;
  hasActiveDecisionAnswer?: boolean;
}

/**
 * 纯函数派生六级互斥输入区提示裁决（委托前端本体 arbitrateWorkbenchNotice）。
 */
export function selectWorkbenchNotice(
  input: WorkbenchNoticeSelectorInput
): NoticeArbitrationDecision {
  const intents = input.entry?.optimistic ?? [];
  const hasActiveDecisionAnswer =
    input.hasActiveDecisionAnswer ??
    intents.some((it) => it.kind === 'decision_answer' && isIntentActive(it));

  return arbitrateWorkbenchNotice({
    intents,
    wsConnected: input.wsConnected,
    wsReconciling: input.wsReconciling,
    reconcileOffline: input.reconcileOffline,
    effectiveBlockedByCard: input.effectiveBlockedByCard,
    hasActiveDecisionAnswer,
    checkingStalled: Boolean(input.entry?.checkingStalled),
  });
}

function sameStringArray(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

export function areNoticeDecisionsEqual(
  prev: NoticeArbitrationDecision | null,
  next: NoticeArbitrationDecision
): boolean {
  if (!prev) return false;
  return (
    prev.state === next.state &&
    prev.composerSlot === next.composerSlot &&
    prev.overridesBranchNotice === next.overridesBranchNotice &&
    prev.failedIntentId === next.failedIntentId &&
    prev.failedIntentKind === next.failedIntentKind &&
    prev.errorCode === next.errorCode &&
    prev.checkingStalled === next.checkingStalled &&
    prev.deliveringCount === next.deliveringCount &&
    sameStringArray(prev.stalledIntentIds, next.stalledIntentIds)
  );
}

/**
 * 静默吸收门控（Stability Gate）：
 * 只要语义裁决结果与上一帧等价，严格返回上一帧对象引用（===），确保后台心跳/重复帧零闪烁、零重渲染。
 */
export function createStableWorkbenchNoticeSelector(): (
  input: WorkbenchNoticeSelectorInput
) => NoticeArbitrationDecision {
  let prev: NoticeArbitrationDecision | null = null;
  return (input: WorkbenchNoticeSelectorInput): NoticeArbitrationDecision => {
    const next = selectWorkbenchNotice(input);
    if (areNoticeDecisionsEqual(prev, next) && prev) {
      return prev;
    }
    prev = next;
    return next;
  };
}

/**
 * 从 L3 账本在途意图单源派生发送信封（P5 delivering 与 P4 stalled_checkable 共用既有信封容器）。
 * 终态（settled / superseded_or_aborted / failed）与人工队列增删意图不进入发送信封。
 */
export function selectOutboundEnvelopes(
  entry: SessionLedgerEntry | undefined
): OutboundEnvelopeProjection[] {
  if (!entry || entry.optimistic.length === 0) return [];
  const envelopes: OutboundEnvelopeProjection[] = [];
  for (const it of entry.optimistic) {
    if (it.kind !== 'outbound' && it.kind !== 'decision_answer') continue;
    if (!isIntentActive(it)) continue;
    const state = getIntentLifecycleState(it);
    envelopes.push({
      id: it.clientIntentId,
      text: it.text,
      attachments: it.attachments ?? 0,
      ...(it.skills?.length ? { skills: it.skills } : {}),
      at: it.createdAt,
      state: state === 'accepted_queued' ? 'queued' : 'sent',
      stalled: state === 'stalled_checkable',
    });
  }
  return envelopes;
}

export function selectSessionSending(entry: SessionLedgerEntry | undefined): boolean {
  if (!entry || entry.optimistic.length === 0) return false;
  return entry.optimistic.some((it) => {
    if (it.kind !== 'outbound') return false;
    const state = getIntentLifecycleState(it);
    return state === 'queued_local' || state === 'in_flight' || state === 'stalled_checkable';
  });
}

export function selectLatestFailedIntent(
  entry: SessionLedgerEntry | undefined
): OptimisticIntent | null {
  if (!entry || entry.optimistic.length === 0) return null;
  for (let i = entry.optimistic.length - 1; i >= 0; i -= 1) {
    const it = entry.optimistic[i];
    if (getIntentLifecycleState(it) === 'failed') {
      return it;
    }
  }
  return null;
}

export function selectFailedIntentDraft(
  entry: SessionLedgerEntry | undefined
): FailedIntentDraftProjection | null {
  const failed = selectLatestFailedIntent(entry);
  if (!failed) return null;
  return {
    clientIntentId: failed.clientIntentId,
    kind: failed.kind,
    text: failed.text,
    errorCode: failed.errorCode ?? 'unknown_error',
    createdAt: failed.createdAt,
  };
}

export function selectDecisionAnswerState(
  entry: SessionLedgerEntry | undefined,
  records: readonly MinimalRecordLike[],
  hasPendingCard: boolean
): CausalReconcileResult {
  const queueItems = entry?.queue.items ?? [];
  return reconcileCausalInvariant({
    records,
    queueItems,
    optimisticIntents: entry?.optimistic ?? [],
    hasPendingCard,
    lastObservedUserSeq: entry?.lastObservedUserSeq ?? 0,
    serverBootId: entry?.watermark.serverBootId ?? null,
    abortEpoch: entry?.watermark.abortEpoch ?? 0,
  });
}

const EMPTY_OPTIMISTIC_INTENTS_MAP: Readonly<Record<string, readonly OptimisticIntent[]>> =
  Object.freeze({});

/**
 * 静默吸收门控（Stability Gate）for 列表/看板乐观态投影：
 * 仅当某个会话携带 `decision_answer` / `outbound` 意图且其 `optimistic` 数组引用发生变化时才返回新映射，
 * 确保记录流高频增量推送、心跳与后台对账下引用严格恒等（===），零多余重渲染。
 */
export function createStableOptimisticIntentsMapSelector(): (
  sessionsById: Record<string, SessionLedgerEntry>
) => Readonly<Record<string, readonly OptimisticIntent[]>> {
  let prevMap: Readonly<Record<string, readonly OptimisticIntent[]>> =
    EMPTY_OPTIMISTIC_INTENTS_MAP;
  let prevKeyCount = 0;

  return (
    sessionsById: Record<string, SessionLedgerEntry>
  ): Readonly<Record<string, readonly OptimisticIntent[]>> => {
    let matchedCount = 0;
    let same = true;
    let draft: Record<string, readonly OptimisticIntent[]> | null = null;

    for (const [sid, entry] of Object.entries(sessionsById)) {
      const opt = entry?.optimistic;
      if (!opt || opt.length === 0) continue;
      let hasRelevant = false;
      for (let i = 0; i < opt.length; i += 1) {
        const k = opt[i].kind;
        if (k === 'decision_answer' || k === 'outbound') {
          hasRelevant = true;
          break;
        }
      }
      if (!hasRelevant) continue;
      matchedCount += 1;
      if (same && prevMap[sid] !== opt) {
        same = false;
      }
      if (!draft) draft = {};
      draft[sid] = opt;
    }

    if (matchedCount === 0) {
      if (prevKeyCount === 0) return prevMap;
      prevMap = EMPTY_OPTIMISTIC_INTENTS_MAP;
      prevKeyCount = 0;
      return prevMap;
    }

    if (same && matchedCount === prevKeyCount) {
      return prevMap;
    }

    prevMap = draft!;
    prevKeyCount = matchedCount;
    return prevMap;
  };
}

const EMPTY_REALTIME_OVERLAYS_MAP: Readonly<Record<string, SessionLedgerOverlaySlice>> =
  Object.freeze({});

interface CachedRealtimeOverlayEntry {
  optRef: readonly OptimisticIntent[] | null;
  rtRunning: boolean | undefined;
  rtNeedDecision: boolean | undefined;
  rtStatus: string | undefined;
  rtTs: number | undefined;
  hasFullTailAnswered: boolean;
  hasFullTailUnanswered: boolean;
  answeredIdsKey: string;
  lastReplyTs: number;
  slice: SessionLedgerOverlaySlice;
}

/**
 * 静默吸收门控（Stability Gate）for 全站统一实时状态投影：
 * 合并 `optimistic`、`runtime`（来自 reconcile / session_updated）与 `full_tail` 流内已答硬护栏；
 * 仅当相关实时信号实际变更时返回新映射，高频记录流心跳下引用严格恒等（===）。
 */
export function createStableRealtimeOverlaysMapSelector(): (
  sessionsById: Record<string, SessionLedgerEntry>
) => Readonly<Record<string, SessionLedgerOverlaySlice>> {
  let prevMap: Readonly<Record<string, SessionLedgerOverlaySlice>> = EMPTY_REALTIME_OVERLAYS_MAP;
  let prevKeyCount = 0;
  let cacheBySid: Record<string, CachedRealtimeOverlayEntry> = {};

  return (
    sessionsById: Record<string, SessionLedgerEntry>
  ): Readonly<Record<string, SessionLedgerOverlaySlice>> => {
    let matchedCount = 0;
    let same = true;
    let draft: Record<string, SessionLedgerOverlaySlice> | null = null;
    const nextCache: Record<string, CachedRealtimeOverlayEntry> = {};

    for (const [sid, entry] of Object.entries(sessionsById)) {
      if (!entry) continue;

      let hasRelevantOpt = false;
      const opt = entry.optimistic;
      if (opt && opt.length > 0) {
        for (let i = 0; i < opt.length; i += 1) {
          const k = opt[i].kind;
          if (k === 'decision_answer' || k === 'outbound') {
            hasRelevantOpt = true;
            break;
          }
        }
      }

      const rt = entry.runtime;
      const rtTs =
        typeof rt?.realtimeUpdatedAtMs === 'number' && rt.realtimeUpdatedAtMs > 0
          ? rt.realtimeUpdatedAtMs
          : undefined;
      const hasRealtimeRt = rtTs !== undefined;

      const isFullTail =
        Boolean(entry.records.loaded) &&
        entry.records.windowKind === 'full_tail' &&
        entry.records.items.length > 0;
      let hasFullTailAnswered = false;
      let hasFullTailUnanswered = false;
      let answeredIdsKey = '';
      let lastReplyTs = 0;
      if (isFullTail) {
        const evalRes = evaluateTrailingDecisionCardState(entry.records.items, 'full_tail');
        hasFullTailAnswered = evalRes.answeredAfterCard;
        hasFullTailUnanswered = evalRes.hasTrailingUnansweredCard;
        answeredIdsKey = evalRes.answeredCardRecordIds.join(',');
        lastReplyTs = evalRes.lastHumanReplyTsMs;
      }
      const hasRelevantRecords = isFullTail && hasFullTailAnswered && !hasFullTailUnanswered;

      if (!hasRelevantOpt && !hasRealtimeRt && !hasRelevantRecords) {
        continue;
      }

      matchedCount += 1;
      const optRef = hasRelevantOpt ? opt : null;
      const prevCached = cacheBySid[sid];

      let slice: SessionLedgerOverlaySlice;
      if (
        prevCached &&
        prevCached.optRef === optRef &&
        prevCached.rtRunning === rt?.running &&
        prevCached.rtNeedDecision === rt?.needDecision &&
        prevCached.rtStatus === rt?.status &&
        prevCached.rtTs === rtTs &&
        prevCached.hasFullTailAnswered === hasFullTailAnswered &&
        prevCached.hasFullTailUnanswered === hasFullTailUnanswered &&
        prevCached.answeredIdsKey === answeredIdsKey &&
        prevCached.lastReplyTs === lastReplyTs
      ) {
        slice = prevCached.slice;
        nextCache[sid] = prevCached;
      } else {
        slice = {
          ...(optRef ? { optimistic: optRef } : {}),
          ...(hasRealtimeRt
            ? {
                runtime: {
                  running: rt.running,
                  needDecision: rt.needDecision,
                  blockedByCard: rt.blockedByCard,
                  status: rt.status,
                  hasRunningWorker: rt.hasRunningWorker,
                  realtimeUpdatedAtMs: rtTs,
                },
              }
            : {}),
          ...(hasRelevantRecords
            ? {
                records: {
                  items: entry.records.items,
                  loaded: true,
                  windowKind: 'full_tail',
                },
              }
            : {}),
        };
        nextCache[sid] = {
          optRef,
          rtRunning: rt?.running,
          rtNeedDecision: rt?.needDecision,
          rtStatus: rt?.status,
          rtTs,
          hasFullTailAnswered,
          hasFullTailUnanswered,
          answeredIdsKey,
          lastReplyTs,
          slice,
        };
      }

      if (same && prevMap[sid] !== slice) {
        same = false;
      }
      if (!draft) draft = {};
      draft[sid] = slice;
    }

    cacheBySid = nextCache;

    if (matchedCount === 0) {
      if (prevKeyCount === 0) return prevMap;
      prevMap = EMPTY_REALTIME_OVERLAYS_MAP;
      prevKeyCount = 0;
      return prevMap;
    }

    if (same && matchedCount === prevKeyCount) {
      return prevMap;
    }

    prevMap = draft!;
    prevKeyCount = matchedCount;
    return prevMap;
  };
}
