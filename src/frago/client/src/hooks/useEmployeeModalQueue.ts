/**
 * useEmployeeModalQueue — 多员工交互浮窗 FIFO 排队状态机 Hook。
 *
 * - 基于真实 `/api/workbench/sessions/{id}/records?tail=true&limit=40` 按需检查归属员工及其关联
 *   Worker 的候选会话，通过 `extractModalTriggerFromRecords` 严守「最后一张 stop 交互卡 / 图片与流程图组件」边界；
 * - 严格实现 120 秒自减圆环倒计时、超时自动关窗排回队尾切下一位、决策后立即移出队列停表但绝不自动关窗、
 *   手动关窗后再弹出下一位、平滑切换过渡动画与防连点锁、`prefers-reduced-motion` 降级。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { hasOptimisticRunningProjection } from '@/ontology/runtime';
import { isCardAnswer, loadYaml, yamlNow } from '@/utils/decisionBlock';
import {
  EMQ_DEFAULT_DURATION_SEC,
  enqueueModalItem,
  extractModalTriggerFromRecords,
  hasExhaustedTimeoutRound,
  isSessionWaitingDecision,
  promoteEmployeeToHead,
  removeModalItem,
  removeModalItemsBySession,
  requeueItemToTail,
  resolveSessionEmployeeOwner,
  type EmployeeModalQueueItem,
} from '@/utils/employeeModalQueue';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

export type ModalTransitionPhase = 'idle' | 'leaving' | 'entering-init' | 'entering';

function isReducedMotionPreferred(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function formatHmClock(ts: number): string {
  const d = new Date(ts);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

async function fetchTailRecords(
  sessionId: string,
  signal: AbortSignal
): Promise<WorkbenchRecord[]> {
  const url = `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/records?tail=true&limit=40`;
  const res = await fetch(url, { signal });
  if (!res.ok) return [];
  const body = (await res.json()) as WorkbenchRecord[] | { records?: WorkbenchRecord[] };
  if (Array.isArray(body)) return body;
  return Array.isArray(body?.records) ? body.records : [];
}

export interface UseEmployeeModalQueueOptions {
  sessions: WorkbenchSession[];
  employeeTitles: Map<string, string>;
  enabled?: boolean;
  /** 默认 120 秒（2 分钟） */
  durationSec?: number;
}

export function useEmployeeModalQueue({
  sessions,
  employeeTitles,
  enabled = true,
  durationSec = EMQ_DEFAULT_DURATION_SEC,
}: UseEmployeeModalQueueOptions) {
  const [queue, setQueue] = useState<EmployeeModalQueueItem[]>([]);
  const [activeItem, setActiveItem] = useState<EmployeeModalQueueItem | null>(null);
  const [decided, setDecided] = useState(false);
  const [decisionSummary, setDecisionSummary] = useState('');
  const [decidedAt, setDecidedAt] = useState('');
  const [notice, setNotice] = useState('');
  const [toast, setToast] = useState('');
  const [remainingMs, setRemainingMs] = useState(durationSec * 1000);
  const [transitionPhase, setTransitionPhase] = useState<ModalTransitionPhase>('idle');
  const [timerPaused, setTimerPausedState] = useState(false);

  const queueRef = useRef<EmployeeModalQueueItem[]>([]);
  queueRef.current = queue;
  const activeRef = useRef<EmployeeModalQueueItem | null>(null);
  activeRef.current = activeItem;
  const decidedRef = useRef(false);
  decidedRef.current = decided;
  const timerPausedRef = useRef(false);
  timerPausedRef.current = timerPaused;
  const remainingMsRef = useRef(durationSec * 1000);
  remainingMsRef.current = remainingMs;
  const isTransitioningRef = useRef(false);
  const durationSecRef = useRef(durationSec);
  durationSecRef.current = durationSec;

  const handledIdsRef = useRef<Set<string>>(new Set());
  const checkedSignatureRef = useRef<Map<string, string>>(new Map());
  const deadlineMsRef = useRef<number>(0);
  const rafIdRef = useRef<number | null>(null);
  const intervalIdRef = useRef<number | null>(null);
  const transitionTimerRef = useRef<number | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const titlesRef = useRef(employeeTitles);
  titlesRef.current = employeeTitles;

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    toastTimerRef.current = window.setTimeout(() => {
      setToast('');
      toastTimerRef.current = null;
    }, 3800);
  }, []);

  const stopTimer = useCallback(() => {
    if (rafIdRef.current !== null) {
      window.cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = null;
    }
    if (intervalIdRef.current !== null) {
      window.clearInterval(intervalIdRef.current);
      intervalIdRef.current = null;
    }
  }, []);

  const clearTransitionTimer = useCallback(() => {
    if (transitionTimerRef.current !== null) {
      window.clearTimeout(transitionTimerRef.current);
      transitionTimerRef.current = null;
    }
    isTransitioningRef.current = false;
  }, []);

  const openHeadImmediate = useCallback(
    (nextQueue: EmployeeModalQueueItem[], noticeText = '', animateEnter = false) => {
      stopTimer();
      if (!nextQueue.length) {
        setActiveItem(null);
        activeRef.current = null;
        setDecided(false);
        decidedRef.current = false;
        setDecisionSummary('');
        setDecidedAt('');
        setNotice('');
        setTransitionPhase('idle');
        return;
      }
      const head = nextQueue[0];
      const totalMs = Math.max(1000, durationSecRef.current * 1000);
      setActiveItem(head);
      activeRef.current = head;
      setDecided(false);
      decidedRef.current = false;
      setTimerPausedState(false);
      timerPausedRef.current = false;
      setDecisionSummary('');
      setDecidedAt('');
      setNotice(noticeText);
      remainingMsRef.current = totalMs;
      setRemainingMs(totalMs);
      deadlineMsRef.current = performance.now() + totalMs;

      if (animateEnter) {
        setTransitionPhase('entering-init');
        window.requestAnimationFrame(() => {
          window.requestAnimationFrame(() => {
            setTransitionPhase('entering');
          });
        });
      } else {
        setTransitionPhase('idle');
      }
    },
    [stopTimer]
  );

  const runTransitionToNext = useCallback(
    (prepareNext: () => { nextQueue: EmployeeModalQueueItem[]; noticeText: string } | null) => {
      if (isTransitioningRef.current) return;
      if (!activeRef.current) {
        const res = prepareNext();
        if (res) {
          queueRef.current = res.nextQueue;
          setQueue(res.nextQueue);
          openHeadImmediate(res.nextQueue, res.noticeText, false);
        }
        return;
      }

      isTransitioningRef.current = true;
      stopTimer();
      setTransitionPhase('leaving');

      const reduced = isReducedMotionPreferred();
      const leaveMs = reduced ? 120 : 200;
      const enterMs = reduced ? 140 : 240;

      transitionTimerRef.current = window.setTimeout(() => {
        transitionTimerRef.current = null;
        const res = prepareNext();
        if (!res || !res.nextQueue.length) {
          isTransitioningRef.current = false;
          setTransitionPhase('idle');
          return;
        }
        queueRef.current = res.nextQueue;
        setQueue(res.nextQueue);
        openHeadImmediate(res.nextQueue, res.noticeText, true);

        transitionTimerRef.current = window.setTimeout(() => {
          transitionTimerRef.current = null;
          setTransitionPhase('idle');
          isTransitioningRef.current = false;
        }, enterMs + 32);
      }, leaveMs);
    },
    [openHeadImmediate, stopTimer]
  );

  const setTimerPaused = useCallback((paused: boolean) => {
    timerPausedRef.current = paused;
    setTimerPausedState(paused);
    if (!paused && activeRef.current && !decidedRef.current) {
      const keepMs = Math.max(1000, remainingMsRef.current);
      deadlineMsRef.current = performance.now() + keepMs;
    }
  }, []);

  const handleTimeoutRef = useRef<() => void>(() => {});

  const handleTimeout = useCallback(() => {
    if (isTransitioningRef.current || timerPausedRef.current) return;
    stopTimer();
    const cur = activeRef.current;
    if (!cur || decidedRef.current) return;
    const empTitle = titlesRef.current.get(cur.employeeId) || cur.employeeId;
    const curQueue = queueRef.current;
    const nextQueue = requeueItemToTail(curQueue, cur.id);

    // 每条最多自动超时重排 1 次：全员超时一轮仍未决策即收起至顶部胶囊，终止循环
    if (curQueue.length > 1 && !hasExhaustedTimeoutRound(nextQueue)) {
      runTransitionToNext(() => ({
        nextQueue,
        noticeText: `「${empTitle}」倒计时结束仍未决策，已自动关闭并排回队尾，现已切换下一位员工。`,
      }));
    } else {
      queueRef.current = nextQueue;
      setQueue(nextQueue);
      setActiveItem(null);
      activeRef.current = null;
      setDecided(false);
      decidedRef.current = false;
      setTimerPausedState(false);
      timerPausedRef.current = false;
      setNotice('');
      setTransitionPhase('idle');
      showToast(
        curQueue.length > 1
          ? '本轮待拍板员工均已超时未决策，已自动收起至顶部待拍板队列，点击胶囊可随时重新打开'
          : `「${empTitle}」超时未决策，已收起至顶部待拍板队列，点击胶囊可随时重新打开`
      );
    }
  }, [runTransitionToNext, showToast, stopTimer]);

  handleTimeoutRef.current = handleTimeout;

  // 驱动平滑自减 SVG 圆环倒计时（rAF + 250ms 后台兜底；提交在途暂停倒计时）
  useEffect(() => {
    if (!activeItem || decided || timerPaused || transitionPhase === 'leaving') {
      stopTimer();
      return;
    }
    const totalMs = Math.max(1000, durationSec * 1000);
    if (deadlineMsRef.current <= performance.now()) {
      deadlineMsRef.current = performance.now() + totalMs;
    }

    const tick = () => {
      if (!activeRef.current || decidedRef.current || timerPausedRef.current || isTransitioningRef.current) {
        stopTimer();
        return;
      }
      const left = Math.max(0, deadlineMsRef.current - performance.now());
      remainingMsRef.current = left;
      setRemainingMs(left);
      if (left <= 0) {
        handleTimeoutRef.current();
        return;
      }
      rafIdRef.current = window.requestAnimationFrame(tick);
    };

    rafIdRef.current = window.requestAnimationFrame(tick);
    intervalIdRef.current = window.setInterval(() => {
      if (!activeRef.current || decidedRef.current || timerPausedRef.current || isTransitioningRef.current) {
        stopTimer();
        return;
      }
      const left = Math.max(0, deadlineMsRef.current - performance.now());
      remainingMsRef.current = left;
      setRemainingMs(left);
      if (left <= 0) {
        handleTimeoutRef.current();
      }
    }, 250);

    return () => {
      stopTimer();
    };
  }, [activeItem, decided, timerPaused, durationSec, transitionPhase, stopTimer]);

  // 卸载清理所有定时器
  useEffect(() => {
    return () => {
      stopTimer();
      clearTransitionTimer();
      if (toastTimerRef.current !== null) {
        window.clearTimeout(toastTimerRef.current);
      }
    };
  }, [stopTimer, clearTransitionTimer]);

  /**
   * 同步清理已被外部（会话内直接回复、其它标签页、CLI 等）解决的会话条目：
   * - 移出队列并按需将旧条目 ID 记入已处理集合（防竞态回弹）；
   * - 若当前正打开的浮窗对应已解决会话且尚未在浮窗内标为 `decided`（避免打断浮窗内已决策复核态），
   *   自动切至队列下一位或收起浮窗并给轻提示。
   */
  const evictResolvedSessions = useCallback(
    (sessionIds: Set<string>, opts?: { markHandled?: boolean; silent?: boolean }) => {
      if (!sessionIds.size) return;
      const curQueue = queueRef.current;
      const removedFromQueue = curQueue.filter((item) => sessionIds.has(item.sessionId));
      const curActive = activeRef.current;
      const activeIsStale = Boolean(
        curActive && !decidedRef.current && sessionIds.has(curActive.sessionId)
      );

      if (!removedFromQueue.length && !activeIsStale) return;

      if (opts?.markHandled) {
        for (const item of removedFromQueue) {
          handledIdsRef.current.add(item.id);
        }
        if (activeIsStale && curActive) {
          handledIdsRef.current.add(curActive.id);
        }
      }

      const nextQueue = curQueue.filter((item) => !sessionIds.has(item.sessionId));
      queueRef.current = nextQueue;
      setQueue(nextQueue);

      if (!activeIsStale || !curActive) return;

      clearTransitionTimer();
      stopTimer();
      const empTitle = titlesRef.current.get(curActive.employeeId) || curActive.employeeId;

      if (nextQueue.length > 0) {
        openHeadImmediate(
          nextQueue,
          opts?.silent ? '' : `「${empTitle}」已在会话中完成决策，已自动移出队列并切换下一位。`,
          false
        );
      } else {
        setActiveItem(null);
        activeRef.current = null;
        setDecided(false);
        decidedRef.current = false;
        setTimerPausedState(false);
        timerPausedRef.current = false;
        setDecisionSummary('');
        setDecidedAt('');
        setNotice('');
        setTransitionPhase('idle');
        if (!opts?.silent) {
          showToast(`「${empTitle}」已在会话中完成决策，已自动移出待拍板队列`);
        }
      }
    },
    [clearTransitionTimer, openHeadImmediate, showToast, stopTimer]
  );

  // 按需扫描候选员工会话及关联 Worker 会话，严格按本体触发条件入队并回收已解决条目
  useEffect(() => {
    if (!enabled || !sessions.length) return;
    const byId = new Map<string, WorkbenchSession>();
    for (const s of sessions) {
      byId.set(s.session_id, s);
    }

    // 1. 先与最新会话真源对账：离开待拍板态或已消失的会话立即从队列回收，避免残留旧卡
    const staleSessionIds = new Set<string>();
    for (const item of queueRef.current) {
      const liveSession = byId.get(item.sessionId);
      if (!liveSession || !isSessionWaitingDecision(liveSession)) {
        staleSessionIds.add(item.sessionId);
      }
    }
    const curActive = activeRef.current;
    if (curActive && !decidedRef.current) {
      const liveActive = byId.get(curActive.sessionId);
      if (!liveActive || !isSessionWaitingDecision(liveActive)) {
        staleSessionIds.add(curActive.sessionId);
      }
    }
    if (staleSessionIds.size > 0) {
      for (const sid of staleSessionIds) {
        checkedSignatureRef.current.delete(sid);
      }
      evictResolvedSessions(staleSessionIds);
    }

    const candidates: Array<{
      session: WorkbenchSession;
      owner: NonNullable<ReturnType<typeof resolveSessionEmployeeOwner>>;
      sig: string;
    }> = [];

    for (const s of sessions) {
      // 只检查停驻等待拍板的会话（严格以 need_decision === true 为唯一真源），避免对全量历史会话发风暴请求
      if (!isSessionWaitingDecision(s)) {
        checkedSignatureRef.current.delete(s.session_id);
        continue;
      }
      const owner = resolveSessionEmployeeOwner(s, byId);
      if (!owner) continue;
      // 与 L1 统一状态层同源校验：若该会话在轻本体中存在活跃或收敛保护窗内的作答/发信意图，或队列中已有【answer】，跳过重复弹窗
      const ledgerEntry = useSessionLedgerStore.getState().sessionsById[s.session_id];
      const snapTs = Math.max(s.last_active_at || 0, s.last_reply_at || 0);
      const rtTs = ledgerEntry?.runtime.realtimeUpdatedAtMs ?? 0;
      const clearedByRealtime =
        rtTs > 0 &&
        rtTs >= snapTs &&
        (ledgerEntry?.runtime.running === true || ledgerEntry?.runtime.needDecision === false);
      const alreadyAnsweredInLedger = Boolean(
        clearedByRealtime ||
          hasOptimisticRunningProjection(ledgerEntry?.optimistic, snapTs, Date.now(), undefined, {
            needDecision: s.need_decision,
          }) ||
          ledgerEntry?.queue.items.some(
            (q) => typeof q.text === 'string' && isCardAnswer(q.text.trimStart())
          )
      );
      if (alreadyAnsweredInLedger) continue;
      const sig = `${s.last_reply_at ?? ''}::${s.last_active_at ?? ''}::${s.need_decision ? '1' : '0'}::${s.lifecycle_state ?? ''}`;
      if (checkedSignatureRef.current.get(s.session_id) === sig) continue;
      candidates.push({ session: s, owner, sig });
    }

    if (!candidates.length) return;

    const controller = new AbortController();
    let cancelled = false;

    const scan = async () => {
      const yaml = yamlNow() ?? (await loadYaml().catch(() => null));
      if (cancelled || controller.signal.aborted) return;

      for (const { session, owner, sig } of candidates.slice(0, 6)) {
        if (cancelled || controller.signal.aborted) return;
        try {
          const records = await fetchTailRecords(session.session_id, controller.signal);
          if (cancelled || controller.signal.aborted) return;
          useSessionLedgerStore.getState().applyRecordsSnapshot(session.session_id, records, {
            windowKind: 'partial_probe',
          });
          checkedSignatureRef.current.set(session.session_id, sig);

          const trigger = extractModalTriggerFromRecords({
            session,
            owner,
            records,
            yaml,
          });
          if (!trigger) {
            // 尾部记录已无未决交互卡（例如已被人类回复或被后续对话/工具覆盖）→ 立即回收该会话旧条目
            evictResolvedSessions(new Set([session.session_id]));
            continue;
          }
          if (handledIdsRef.current.has(trigger.id)) continue;

          // 若同会话已有更早的旧卡条目，先替换为最新 stop_card 再入队
          const baseQueue = queueRef.current.some(
            (q) => q.sessionId === session.session_id && q.id !== trigger.id
          )
            ? removeModalItemsBySession(queueRef.current, session.session_id)
            : queueRef.current;
          const nextQueue = enqueueModalItem(baseQueue, trigger);
          if (nextQueue !== queueRef.current) {
            queueRef.current = nextQueue;
            setQueue(nextQueue);
            if (!activeRef.current && !isTransitioningRef.current) {
              openHeadImmediate(nextQueue, '', false);
            }
          }
        } catch {
          // 单条拉取失败或中止静默忽略
        }
      }
    };

    void scan();

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [enabled, sessions, openHeadImmediate, evictResolvedSessions]);

  // 订阅 L1 统一状态层：当会话页内嵌交互卡或队列已对该会话提交【answer】时，即时回收陈旧待拍板浮窗（Gate 4 浮窗队列通道切流）
  useEffect(() => {
    if (!enabled) return;
    return useSessionLedgerStore.subscribe((state) => {
      const resolvedIds = new Set<string>();
      const checkSession = (sid: string) => {
        const entry = state.sessionsById[sid];
        if (!entry) return;
        const hasInlineCardAnswer = entry.optimistic.some(
          (opt) => opt.kind === 'decision_answer' && opt.source === 'card'
        );
        const hasQueuedAnswer = entry.queue.items.some(
          (q) => typeof q.text === 'string' && isCardAnswer(q.text.trimStart())
        );
        if (hasInlineCardAnswer || hasQueuedAnswer) {
          resolvedIds.add(sid);
        }
      };
      for (const item of queueRef.current) {
        checkSession(item.sessionId);
      }
      if (activeRef.current && !decidedRef.current) {
        checkSession(activeRef.current.sessionId);
      }
      if (resolvedIds.size > 0) {
        for (const sid of resolvedIds) {
          checkedSignatureRef.current.delete(sid);
        }
        evictResolvedSessions(resolvedIds, { markHandled: true });
      }
    });
  }, [enabled, evictResolvedSessions]);

  /** 供内嵌会话面板在用户直接答复后即时清理对应会话的队列条目 */
  const clearBySessionId = useCallback(
    (sessionId: string) => {
      if (!sessionId) return;
      checkedSignatureRef.current.delete(sessionId);
      evictResolvedSessions(new Set([sessionId]), { markHandled: true, silent: true });
    },
    [evictResolvedSessions]
  );

  /** 手动注入/入队（供测试或外部事件触发） */
  const enqueue = useCallback(
    (item: EmployeeModalQueueItem, autoOpen = true) => {
      if (handledIdsRef.current.has(item.id)) return false;
      const nextQueue = enqueueModalItem(queueRef.current, item);
      if (nextQueue === queueRef.current) return false;
      queueRef.current = nextQueue;
      setQueue(nextQueue);
      if (autoOpen && !activeRef.current && !isTransitioningRef.current) {
        openHeadImmediate(nextQueue, '', false);
      }
      return true;
    },
    [openHeadImmediate]
  );

  /** 打开队首浮窗 */
  const openHead = useCallback(() => {
    if (isTransitioningRef.current || !queueRef.current.length) return;
    if (activeRef.current) return;
    openHeadImmediate(queueRef.current, '', false);
  }, [openHeadImmediate]);

  /** 优先检视某位员工的待拍板项 */
  const openByEmployeeId = useCallback(
    (employeeId: string) => {
      if (isTransitioningRef.current) return;
      const idx = queueRef.current.findIndex((item) => item.employeeId === employeeId);
      if (idx === -1) return;
      if (activeRef.current?.employeeId === employeeId) return;
      const nextQueue = promoteEmployeeToHead(queueRef.current, employeeId);
      if (activeRef.current) {
        runTransitionToNext(() => ({ nextQueue, noticeText: '' }));
      } else {
        queueRef.current = nextQueue;
        setQueue(nextQueue);
        openHeadImmediate(nextQueue, '', false);
      }
    },
    [openHeadImmediate, runTransitionToNext]
  );

  /**
   * 标记当前条目已决策：
   * 立即移出队列 + 停止倒计时 + 记录已处理，但**绝不自动关闭窗口**！
   * 若传入 `expectedItemId` 且当前展示窗口已切走，仅静默移出该条目，绝不错标当前窗口。
   */
  const markDecided = useCallback(
    (summary: string, expectedItemId?: string) => {
      const cur = activeRef.current;
      const targetId = expectedItemId || cur?.id;
      if (!targetId) return;

      handledIdsRef.current.add(targetId);
      const nextQueue = removeModalItem(queueRef.current, targetId);
      queueRef.current = nextQueue;
      setQueue(nextQueue);

      if (!cur || cur.id !== targetId || decidedRef.current || isTransitioningRef.current) {
        return;
      }
      stopTimer();
      setTimerPausedState(false);
      timerPausedRef.current = false;
      setDecided(true);
      decidedRef.current = true;
      setDecisionSummary(summary);
      setDecidedAt(formatHmClock(Date.now()));
      setNotice('');
    },
    [stopTimer]
  );

  /**
   * 关闭当前浮窗：
   * - 若已决策：已移出队列，此刻关闭后若队列仍有下一位（且非 Esc 直接收起）则平滑切换至下一位；
   * - 若未决策：排回队尾，若队列有多位（且非 Esc 收起）则平滑切下一位；否则收起至顶部胶囊并轻提示。
   */
  const closeModal = useCallback(
    (dismissToCapsule = false) => {
      if (isTransitioningRef.current) return;
      const cur = activeRef.current;
      if (!cur) return;

      if (decidedRef.current) {
        if (!dismissToCapsule && queueRef.current.length > 0) {
          runTransitionToNext(() => ({
            nextQueue: queueRef.current,
            noticeText: '',
          }));
        } else {
          stopTimer();
          setActiveItem(null);
          activeRef.current = null;
          setDecided(false);
          decidedRef.current = false;
          setDecisionSummary('');
          setDecidedAt('');
          setNotice('');
          setTransitionPhase('idle');
        }
        return;
      }

      const empTitle = titlesRef.current.get(cur.employeeId) || cur.employeeId;

      if (dismissToCapsule) {
        stopTimer();
        setActiveItem(null);
        activeRef.current = null;
        setDecided(false);
        decidedRef.current = false;
        setTimerPausedState(false);
        timerPausedRef.current = false;
        setNotice('');
        setTransitionPhase('idle');
        showToast(`已收起至顶部待拍板队列（余 ${queueRef.current.length} 位）`);
        return;
      }

      const nextQueue = requeueItemToTail(queueRef.current, cur.id);

      if (queueRef.current.length > 1) {
        runTransitionToNext(() => ({
          nextQueue,
          noticeText: `「${empTitle}」暂不拍板，已排回队尾，现展示队列下一位。`,
        }));
      } else {
        stopTimer();
        queueRef.current = nextQueue;
        setQueue(nextQueue);
        setActiveItem(null);
        activeRef.current = null;
        setDecided(false);
        decidedRef.current = false;
        setTimerPausedState(false);
        timerPausedRef.current = false;
        setNotice('');
        setTransitionPhase('idle');
        showToast(`「${empTitle}」未决策关闭，已收起至顶部待拍板队列`);
      }
    },
    [runTransitionToNext, showToast, stopTimer]
  );

  const getQueueIndexForEmployee = useCallback(
    (employeeId: string) => queue.findIndex((item) => item.employeeId === employeeId),
    [queue]
  );

  return {
    queue,
    activeItem,
    decided,
    decisionSummary,
    decidedAt,
    notice,
    toast,
    remainingMs,
    durationSec,
    transitionPhase,
    enqueue,
    openHead,
    openByEmployeeId,
    markDecided,
    clearBySessionId,
    closeModal,
    setTimerPaused,
    getQueueIndexForEmployee,
  };
}
