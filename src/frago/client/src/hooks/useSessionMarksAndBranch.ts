/**
 * useSessionMarksAndBranch — 1.0 与 OS 2.0 共享的会话标注（quote / stack / branch）状态机与跨会话交接账。
 *
 * 严格遵循「后端唯一真源 + 前端轻投影」原则（零新增前端本体 `+R` 刚性实体）：
 * - 标注与分支关系账唯一真源在服务端（`workbench-marks.json` + `session_origin`）；
 * - 1.0（`SessionWorkbenchPage`）与 2.0（`OsV2TaskFocusCanvas`）共用本 Hook，杜绝双份实现漂移；
 * - OS 2.0 L3 采用 `key={nav.sessionId}` 强制隔离会话，本模块托管两类天生跨会话存活的交接账：
 *   1) 发信封在途结算账（`ridingStack` / `ridingQuotes` / `ridingBranch`），并监听 `useSessionLedgerStore`
 *      意图终态，即使发出后立刻切走卸载画布也能稳定完成引用留痕、暂存核销与分支收口；
 *   2) 「带回主线」跨会话交接槽（`pendingBringBack`），从分支子会话切回父主线时无损灌入引用卡并挂起待收口。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import i18n from '@/i18n';
import {
  closeBranch,
  getSessionMarks,
  putSessionMarks,
  startBranch,
} from '@/api';
import { fetchPending, waitForSession } from '@/hooks/useAgentClients';
import {
  newMarkId,
  useSessionMarks,
  type NewMark,
  type SessionMarksState,
  type WorkbenchMark,
} from '@/hooks/useSessionMarks';
import type { SendTrail, WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useUIStore } from '@/stores/uiStore';
import type { ComposerNotice } from '@/components/sessionWorkbench/Composer';
import type { ComposerQuoteItem } from '@/utils/textQuoteBlocks';
import {
  squeeze,
  type BranchExtras,
  type MarkAnchor,
} from '@/components/sessionWorkbench/SelectionQuote';
import {
  marksAboard,
  quotesAboard,
  type LocateState,
} from '@/components/sessionWorkbench/StackPanel';
import type { StackPopoverState } from '@/components/sessionWorkbench/StackPopover';

/** 起分支之后输入框上方那一行说到哪一步了。只属于起分支的那场会话（`parent`），切走就撤。 */
export interface BranchNotice {
  parent: string;
  state: 'starting' | 'ready' | 'unrecorded' | 'failed';
  title?: string;
  child?: string | null;
  reason?: string;
  /** 分支起来了、关联记上了，但这场主线存不了标注（CoreAgent 那一家），原文上不画线。 */
  markNotSaved?: boolean;
}

/** 分支会话里「带回主线」要带走的那一份：切回哪一场、哪一条分支、最后一段回复。 */
export interface BringBack {
  parent: string;
  child: string;
  text: string;
}

export interface PendingQuotePayload {
  text: string;
  note?: string;
  sourceMarkId?: string;
  at: number;
}

export interface RemoveQuotePayload {
  markId: string;
  note?: string;
  at: number;
}

export interface UndoDeleteToastState {
  mark: WorkbenchMark;
  index: number;
}

interface ActiveSessionHandlers {
  addMarks: (inputs: NewMark[], sessionId?: string) => void;
  markUsed: (ids: string[], sessionId?: string) => void;
  syncBranches: () => Promise<void>;
  onSessionsChanged?: () => void;
  showToast: (message: string, tone: 'info' | 'success' | 'error') => void;
}

// ── 跨会话交接账（跨越 OS 2.0 `key={sessionId}` 卸载存活）────────────────────────

const ridingStack = new Map<string, { sid: string; ids: string[] }>();
const ridingQuotes = new Map<string, { sid: string; anchors: MarkAnchor[] }>();
const ridingBranch = new Map<string, BringBack>();
let pendingBringBack: BringBack | null = null;

const activeHandlersBySid = new Map<string, Set<ActiveSessionHandlers>>();
const sessionReloadListeners = new Set<() => void>();
let ledgerUnsubscribe: (() => void) | null = null;

function hasAnyRiding(): boolean {
  return ridingStack.size > 0 || ridingQuotes.size > 0 || ridingBranch.size > 0;
}

function maybeStopLedgerSubscription(): void {
  if (!hasAnyRiding() && ledgerUnsubscribe) {
    ledgerUnsubscribe();
    ledgerUnsubscribe = null;
  }
}

function firstActiveHandler(sid: string): ActiveSessionHandlers | null {
  const set = activeHandlersBySid.get(sid);
  if (!set || set.size === 0) return null;
  for (const h of set) return h;
  return null;
}

function notifyGlobalSessionsChanged(): void {
  for (const fn of sessionReloadListeners) {
    try {
      fn();
    } catch {
      /* 忽略外层刷新回调异常 */
    }
  }
}

function toRemoteMark(input: NewMark): WorkbenchMark {
  return {
    id: newMarkId(),
    kind: input.kind,
    record_id: input.record_id,
    text: input.text,
    occurrence: input.occurrence,
    note: input.note ?? '',
    used: false,
    created_at: Date.now(),
    used_at: null,
  };
}

function persistRemoteAddMarks(sid: string, inputs: NewMark[]): void {
  if (!inputs.length) return;
  void (async () => {
    try {
      const body = await getSessionMarks(sid);
      const list = Array.isArray(body?.marks) ? body.marks : [];
      await putSessionMarks(sid, { version: 1, marks: [...list, ...inputs.map(toRemoteMark)] });
    } catch (e) {
      useUIStore.getState().showToast(
        i18n.t('workbench.errors.marksSaveFailed', {
          reason: e instanceof Error ? e.message : String(e),
        }),
        'error'
      );
    }
  })();
}

function persistRemoteMarkUsed(sid: string, ids: string[]): void {
  if (!ids.length) return;
  void (async () => {
    try {
      const body = await getSessionMarks(sid);
      const list = Array.isArray(body?.marks) ? body.marks : [];
      const want = new Set(ids);
      if (!list.some((m) => want.has(m.id) && !m.used)) return;
      const now = Date.now();
      const next = list.map((m) =>
        want.has(m.id) && !m.used ? { ...m, used: true, used_at: now } : m
      );
      await putSessionMarks(sid, { version: 1, marks: next });
    } catch (e) {
      useUIStore.getState().showToast(
        i18n.t('workbench.errors.marksSaveFailed', {
          reason: e instanceof Error ? e.message : String(e),
        }),
        'error'
      );
    }
  })();
}

async function settleBranchRemote(
  parent: string,
  child: string,
  by: 'bring-back' | 'manual'
): Promise<void> {
  try {
    await closeBranch(parent, child, by);
    const handler = firstActiveHandler(parent);
    if (handler) {
      await handler.syncBranches();
      handler.onSessionsChanged?.();
    } else {
      notifyGlobalSessionsChanged();
    }
  } catch (e) {
    const handler = firstActiveHandler(parent);
    const msg = i18n.t('workbench.branch.closeFailed', {
      reason: e instanceof Error ? e.message : String(e),
    });
    if (handler) handler.showToast(msg, 'error');
    else useUIStore.getState().showToast(msg, 'error');
  }
}

/** 幂等核销某一发送信封承载的引用留痕、暂存已用与分支带回收口。 */
function settleRidingOutbound(outboundId: string): void {
  const quoted = ridingQuotes.get(outboundId);
  if (quoted) {
    ridingQuotes.delete(outboundId);
    const inputs: NewMark[] = quoted.anchors.map((a) => ({ kind: 'quote', ...a }));
    const handler = firstActiveHandler(quoted.sid);
    if (handler) handler.addMarks(inputs, quoted.sid);
    else persistRemoteAddMarks(quoted.sid, inputs);
  }

  const aboard = ridingStack.get(outboundId);
  if (aboard) {
    ridingStack.delete(outboundId);
    const handler = firstActiveHandler(aboard.sid);
    if (handler) handler.markUsed(aboard.ids, aboard.sid);
    else persistRemoteMarkUsed(aboard.sid, aboard.ids);
  }

  const back = ridingBranch.get(outboundId);
  if (back) {
    ridingBranch.delete(outboundId);
    void settleBranchRemote(back.parent, back.child, 'bring-back');
  }

  maybeStopLedgerSubscription();
}

function dropRidingOutbound(outboundId: string): {
  quoted?: { sid: string; anchors: MarkAnchor[] };
  back?: BringBack;
} {
  ridingStack.delete(outboundId);
  const quoted = ridingQuotes.get(outboundId);
  if (quoted) ridingQuotes.delete(outboundId);
  const back = ridingBranch.get(outboundId);
  if (back) ridingBranch.delete(outboundId);
  maybeStopLedgerSubscription();
  return { quoted, back };
}

function ensureLedgerSubscription(): void {
  if (ledgerUnsubscribe || !hasAnyRiding()) return;
  ledgerUnsubscribe = useSessionLedgerStore.subscribe((state) => {
    // 单测或登出重置账本时自动清理陈旧在途交接账，避免污染下一用例
    if (Object.keys(state.sessionsById).length === 0) {
      ridingStack.clear();
      ridingQuotes.clear();
      ridingBranch.clear();
      maybeStopLedgerSubscription();
      return;
    }

    const candidates = new Map<string, string>();
    for (const [id, entry] of ridingStack) candidates.set(id, entry.sid);
    for (const [id, entry] of ridingQuotes) candidates.set(id, entry.sid);
    for (const [id, entry] of ridingBranch) candidates.set(id, entry.parent);

    for (const [intentId, sid] of candidates) {
      const intent = state.sessionsById[sid]?.optimistic.find(
        (it) => it.clientIntentId === intentId
      );
      if (!intent) continue;
      if (intent.lifecycleState === 'settled' || intent.lifecycleState === 'accepted_queued') {
        settleRidingOutbound(intentId);
      } else if (
        intent.lifecycleState === 'failed' ||
        intent.lifecycleState === 'superseded_or_aborted'
      ) {
        dropRidingOutbound(intentId);
      }
    }
  });
}

/** 仅供单元测试在用例间重置跨会话交接账。 */
export function resetSessionMarksHandover(): void {
  ridingStack.clear();
  ridingQuotes.clear();
  ridingBranch.clear();
  pendingBringBack = null;
  maybeStopLedgerSubscription();
}

export interface UseSessionMarksAndBranchOptions {
  sessionId: string | null;
  session: WorkbenchSession | null;
  records: WorkbenchRecord[];
  recordsSessionId: string | null;
  trails: SendTrail[];
  onOpenSession: (targetSessionId: string) => void;
  onSessionsChanged?: () => void;
  /**
   * 判断父主线会话是否仍可带回：
   * - 1.0 传 `(pid) => sessions.some(s => s.session_id === pid)` 严守既定边界单测；
   * - OS 2.0 缺省为 `() => true`，避免超过 24h 的历史父主线被误隐藏「带回主线」。
   */
  isBranchParentAvailable?: (parentSessionId: string) => boolean;
  /** 可选钩子：在记账在途意图时同步通知宿主（如 1.0 抑制 For you 并原位保留会话卡）。 */
  onIntentRegistered?: (sessionId: string) => void;
  showToast: (message: string, tone: 'info' | 'success' | 'error') => void;
}

export interface UseSessionMarksAndBranchReturn {
  marks: SessionMarksState;
  activeStackMarks: WorkbenchMark[];
  quoteMarks: WorkbenchMark[];
  unloadedMarkIds: ReadonlySet<string>;
  inDraftMarkIds: ReadonlySet<string>;
  setComposerQuotes: (quotes: ComposerQuoteItem[]) => void;
  quote: PendingQuotePayload | null;
  removeQuoteByMarkId: RemoveQuotePayload | null;
  stackPopover: StackPopoverState | null;
  setStackPopover: React.Dispatch<React.SetStateAction<StackPopoverState | null>>;
  closeStackPopover: (opts?: { restoreFocus?: boolean }) => void;
  handleOpenStackSummaryFromComposer: (triggerEl: HTMLElement) => void;
  fillFromStack: (mark: WorkbenchMark) => void;
  removeFromDraft: (mark: WorkbenchMark) => void;
  deleteStackWithUndo: (mark: WorkbenchMark) => void;
  undoDeleteStack: () => void;
  undoDeleteToast: UndoDeleteToastState | null;
  locateTarget: { mark: WorkbenchMark; at: number } | null;
  locateState: Record<string, LocateState>;
  onLocateResult: (id: string, result: LocateState | 'found') => void;
  onLocateMark: (mark: WorkbenchMark) => void;
  onQuote: (text: string, anchor?: MarkAnchor) => void;
  onStack: (anchor: MarkAnchor, note: string) => void;
  onBranch: (anchor: MarkAnchor, note: string, extras?: BranchExtras) => Promise<void>;
  onCloseBranch: (mark: WorkbenchMark) => void;
  branchComposerNotice: ComposerNotice | null;
  canBringBack: boolean;
  bringBack: () => void;
  registerRidingForIntent: (intentId: string, text: string) => void;
  handleSendFailed: (outboundId?: string) => void;
  landOutbound: (outboundId: string) => void;
}

export function useSessionMarksAndBranch({
  sessionId,
  session,
  records,
  recordsSessionId,
  trails,
  onOpenSession,
  onSessionsChanged,
  isBranchParentAvailable,
  onIntentRegistered,
  showToast,
}: UseSessionMarksAndBranchOptions): UseSessionMarksAndBranchReturn {
  const { t } = useTranslation();
  const marks = useSessionMarks(sessionId);
  const { addMark, addMarks, markUsed, remove, restoreMark, syncBranches } = marks;

  const marksRef = useRef<WorkbenchMark[]>(marks.marks);
  marksRef.current = marks.marks;
  const activeSidRef = useRef<string | null>(sessionId);
  activeSidRef.current = sessionId;
  useEffect(
    () => () => {
      activeSidRef.current = null;
    },
    []
  );

  const [composerQuotes, setComposerQuotes] = useState<ComposerQuoteItem[]>([]);
  const inDraftMarkIds = useMemo(() => {
    const ids = new Set<string>();
    for (const q of composerQuotes) {
      if (q.sourceMarkId) ids.add(q.sourceMarkId);
    }
    return ids;
  }, [composerQuotes]);
  const inDraftMarkIdsRef = useRef<ReadonlySet<string>>(inDraftMarkIds);
  inDraftMarkIdsRef.current = inDraftMarkIds;

  const [quote, setQuote] = useState<PendingQuotePayload | null>(null);
  const quoteSeq = useRef(0);

  const [removeQuoteByMarkId, setRemoveQuoteByMarkId] = useState<RemoveQuotePayload | null>(null);
  const removeQuoteSeq = useRef(0);

  const [stackPopover, setStackPopover] = useState<StackPopoverState | null>(null);
  const [undoDeleteToast, setUndoDeleteToast] = useState<UndoDeleteToastState | null>(null);
  const undoTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [pendingQuotes, setPendingQuotes] = useState<MarkAnchor[]>([]);
  const pendingQuotesRef = useRef<MarkAnchor[]>([]);
  pendingQuotesRef.current = pendingQuotes;

  const [pendingClose, setPendingClose] = useState<BringBack | null>(null);
  const pendingCloseRef = useRef<BringBack | null>(null);
  pendingCloseRef.current = pendingClose;

  const [locateTarget, setLocateTarget] = useState<{ mark: WorkbenchMark; at: number } | null>(
    null
  );
  const [locateState, setLocateState] = useState<Record<string, LocateState>>({});

  const [branchNotice, setBranchNotice] = useState<BranchNotice | null>(null);
  const branchSeq = useRef(0);

  // 注册当前会话处理器到跨会话交接账，保证发后留在同会话走乐观更新、切走后走远端直写
  const onSessionsChangedRef = useRef(onSessionsChanged);
  onSessionsChangedRef.current = onSessionsChanged;
  const showToastRef = useRef(showToast);
  showToastRef.current = showToast;

  useEffect(() => {
    if (!onSessionsChanged) return undefined;
    const listener = () => onSessionsChangedRef.current?.();
    sessionReloadListeners.add(listener);
    return () => {
      sessionReloadListeners.delete(listener);
    };
  }, [onSessionsChanged]);

  useEffect(() => {
    if (!sessionId) return undefined;
    const handler: ActiveSessionHandlers = {
      addMarks,
      markUsed,
      syncBranches,
      onSessionsChanged: () => onSessionsChangedRef.current?.(),
      showToast: (msg, tone) => showToastRef.current(msg, tone),
    };
    let set = activeHandlersBySid.get(sessionId);
    if (!set) {
      set = new Set();
      activeHandlersBySid.set(sessionId, set);
    }
    set.add(handler);
    return () => {
      set?.delete(handler);
      if (set && set.size === 0) activeHandlersBySid.delete(sessionId);
    };
  }, [sessionId, addMarks, markUsed, syncBranches]);

  useEffect(
    () => () => {
      if (undoTimerRef.current) clearTimeout(undoTimerRef.current);
    },
    []
  );

  // 切会话时先清干净上一场的输入区草稿同步态/浮层/待留痕引用/定位态，再接管同会话「带回主线」载荷。
  // 用 lastHandledSidRef 免疫 React 18 StrictMode 首次双调用，避免第二次误清空 pendingClose。
  const lastHandledSidRef = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    if (lastHandledSidRef.current === sessionId) return;
    lastHandledSidRef.current = sessionId;

    setComposerQuotes([]);
    setRemoveQuoteByMarkId(null);
    setStackPopover(null);
    setUndoDeleteToast(null);
    if (undoTimerRef.current) {
      clearTimeout(undoTimerRef.current);
      undoTimerRef.current = null;
    }
    setPendingQuotes([]);
    setLocateTarget(null);
    setLocateState({});
    setBranchNotice(null);

    const back = pendingBringBack;
    pendingBringBack = null;
    if (back && sessionId && sessionId === back.parent) {
      setQuote({ text: back.text, at: (quoteSeq.current += 1) });
      setPendingClose(back);
    } else {
      setQuote(null);
      setPendingClose(null);
    }
  }, [sessionId]);

  const onQuote = useCallback((text: string, anchor?: MarkAnchor) => {
    setQuote({ text, at: (quoteSeq.current += 1) });
    if (anchor) setPendingQuotes((prev) => [...prev, anchor]);
  }, []);

  const onStack = useCallback(
    (anchor: MarkAnchor, note: string) => {
      addMark({ kind: 'stack', ...anchor, note });
    },
    [addMark]
  );

  const fillFromStack = useCallback((mark: WorkbenchMark) => {
    setQuote({
      text: mark.text,
      note: mark.note,
      sourceMarkId: mark.id,
      at: (quoteSeq.current += 1),
    });
    setStackPopover(null);
    requestAnimationFrame(() => {
      const ta = document.querySelector<HTMLTextAreaElement>('[data-testid="composer-input"]');
      if (ta) ta.focus();
    });
  }, []);

  const removeFromDraft = useCallback((mark: WorkbenchMark) => {
    setRemoveQuoteByMarkId({
      markId: mark.id,
      note: mark.note,
      at: (removeQuoteSeq.current += 1),
    });
  }, []);

  const deleteStackWithUndo = useCallback(
    (mark: WorkbenchMark) => {
      const idx = marksRef.current.findIndex((m) => m.id === mark.id);
      remove(mark.id);
      if (inDraftMarkIdsRef.current.has(mark.id)) {
        removeFromDraft(mark);
      }
      if (undoTimerRef.current) clearTimeout(undoTimerRef.current);
      setUndoDeleteToast({ mark, index: idx >= 0 ? idx : marksRef.current.length });
      undoTimerRef.current = setTimeout(() => {
        undoTimerRef.current = null;
        setUndoDeleteToast(null);
      }, 4000);
    },
    [remove, removeFromDraft]
  );

  const undoDeleteStack = useCallback(() => {
    if (!undoDeleteToast) return;
    if (undoTimerRef.current) {
      clearTimeout(undoTimerRef.current);
      undoTimerRef.current = null;
    }
    restoreMark?.(undoDeleteToast.mark, undoDeleteToast.index);
    setUndoDeleteToast(null);
  }, [restoreMark, undoDeleteToast]);

  const closeStackPopover = useCallback((opts?: { restoreFocus?: boolean }) => {
    setStackPopover((prev) => {
      if (opts?.restoreFocus && prev?.triggerEl && typeof prev.triggerEl.focus === 'function') {
        requestAnimationFrame(() => prev.triggerEl?.focus());
      }
      return null;
    });
  }, []);

  const handleOpenStackSummaryFromComposer = useCallback((triggerEl: HTMLElement) => {
    const r = triggerEl.getBoundingClientRect();
    setStackPopover({
      mode: 'summary',
      anchorRect: { top: r.top, left: r.left, right: r.right, bottom: r.bottom },
      triggerEl,
      placement: 'above-left',
    });
  }, []);

  const onLocateResult = useCallback((id: string, result: LocateState | 'found') => {
    setLocateState((prev) => {
      const next = { ...prev };
      if (result === 'found') delete next[id];
      else next[id] = result;
      return next;
    });
  }, []);

  const onLocateMark = useCallback(
    (mark: WorkbenchMark) => {
      onLocateResult(mark.id, 'found');
      setLocateTarget({ mark, at: Date.now() });
      setStackPopover(null);
    },
    [onLocateResult]
  );

  const onBranch = useCallback(
    async (anchor: MarkAnchor, note: string, extras?: BranchExtras) => {
      const parent = activeSidRef.current;
      if (!parent) return;
      const seq = (branchSeq.current += 1);
      const isStillCurrent = () =>
        branchSeq.current === seq && activeSidRef.current === parent;
      const show = (next: Omit<BranchNotice, 'parent'>) => {
        if (isStillCurrent()) setBranchNotice({ parent, ...next });
      };

      show({ state: 'starting' });
      let launch;
      try {
        launch = await startBranch(parent, {
          ...anchor,
          note,
          ...(extras?.images?.length ? { images: extras.images } : {}),
          ...(extras?.documents?.length ? { documents: extras.documents } : {}),
          ...(extras?.skills?.length ? { skills: extras.skills } : {}),
          ...(extras?.employee ? { employee: extras.employee } : {}),
        });
      } catch (e) {
        show({ state: 'failed', reason: e instanceof Error ? e.message : String(e) });
        return;
      }

      const title = launch.title;
      if (launch.session_id) {
        show({
          state: launch.recorded === false ? 'unrecorded' : 'ready',
          title,
          child: launch.session_id,
          markNotSaved: launch.mark_saved === false,
        });
        if (isStillCurrent()) void syncBranches();
        onSessionsChangedRef.current?.();
        return;
      }

      show({ state: 'starting', title });
      try {
        const child = await waitForSession(launch.handle);
        show({ state: 'ready', title, child });
        onSessionsChangedRef.current?.();
        if (isStillCurrent()) {
          void syncBranches();
          setTimeout(() => {
            if (isStillCurrent()) void syncBranches();
          }, 2_000);
        }
      } catch (e) {
        const last = await fetchPending(launch.handle).catch(() => null);
        if (last && last.finished && !last.session_id && !last.error) {
          show({ state: 'unrecorded', title, child: null });
        } else {
          show({ state: 'failed', reason: e instanceof Error ? e.message : String(e) });
        }
      }
    },
    [syncBranches]
  );

  const onCloseBranch = useCallback((mark: WorkbenchMark) => {
    const parent = activeSidRef.current;
    if (parent && mark.child_session_id) {
      void settleBranchRemote(parent, mark.child_session_id, 'manual');
    }
  }, []);

  const branchComposerNotice = useMemo<ComposerNotice | null>(() => {
    if (!branchNotice || branchNotice.parent !== sessionId) return null;
    const dismiss = () => setBranchNotice(null);
    const child = branchNotice.child;
    const open = child
      ? { actionLabel: t('workbench.branch.open'), onAction: () => onOpenSession(child) }
      : {};
    switch (branchNotice.state) {
      case 'starting':
        return {
          text: branchNotice.title
            ? t('workbench.branch.startingTitled', { title: branchNotice.title })
            : t('workbench.branch.starting'),
          onDismiss: dismiss,
        };
      case 'ready':
        return {
          text: branchNotice.markNotSaved
            ? `${t('workbench.branch.started', { title: branchNotice.title ?? '' })} ${t('workbench.branch.markNotSaved')}`
            : t('workbench.branch.started', { title: branchNotice.title ?? '' }),
          ...open,
          onDismiss: dismiss,
        };
      case 'unrecorded':
        return { text: t('workbench.branch.notRecorded'), ...open, onDismiss: dismiss };
      default:
        return {
          text: t('workbench.branch.failed', { reason: branchNotice.reason ?? '' }),
          tone: 'error',
          onDismiss: dismiss,
        };
    }
  }, [branchNotice, sessionId, t, onOpenSession]);

  const branchParent =
    session?.relation?.kind === 'branch' && session.parent_session_id
      ? session.parent_session_id
      : null;

  const canBringBack = Boolean(
    branchParent && (isBranchParentAvailable ? isBranchParentAvailable(branchParent) : true)
  );

  const bringBack = useCallback(() => {
    if (!sessionId || !branchParent) return;
    let reply = '';
    if (recordsSessionId === sessionId) {
      for (let i = records.length - 1; i >= 0; i -= 1) {
        const r = records[i];
        if (r.kind !== 'agent.say' || r.agent_path.length) continue;
        const text = typeof r.payload.text === 'string' ? r.payload.text.trim() : '';
        if (text) {
          reply = text;
          break;
        }
      }
    }
    if (!reply) {
      showToastRef.current(t('workbench.branch.noReply'), 'error');
      return;
    }
    pendingBringBack = { parent: branchParent, child: sessionId, text: reply };
    onOpenSession(branchParent);
  }, [sessionId, branchParent, records, recordsSessionId, onOpenSession, t]);

  const registerRidingForIntent = useCallback(
    (intentId: string, text: string) => {
      const sid = activeSidRef.current;
      if (!sid) return;
      onIntentRegistered?.(sid);
      const aboard = marksAboard(text, Array.from(inDraftMarkIdsRef.current), marksRef.current);
      if (aboard.length) {
        ridingStack.set(intentId, { sid, ids: aboard });
      }
      const quoted = quotesAboard(text, pendingQuotesRef.current);
      if (quoted.length) {
        ridingQuotes.set(intentId, { sid, anchors: quoted });
        setPendingQuotes((prev) => prev.filter((q) => !quoted.includes(q)));
      }
      const back = pendingCloseRef.current;
      if (back && back.parent === sid && squeeze(text).includes(squeeze(back.text))) {
        ridingBranch.set(intentId, back);
        setPendingClose(null);
      }
      ensureLedgerSubscription();
    },
    [onIntentRegistered]
  );

  const handleSendFailed = useCallback((outboundId?: string) => {
    if (!outboundId) return;
    const { quoted, back } = dropRidingOutbound(outboundId);
    const sid = activeSidRef.current;
    if (quoted && quoted.sid === sid) {
      setPendingQuotes((prev) => [...prev, ...quoted.anchors.filter((q) => !prev.includes(q))]);
    }
    if (back && back.parent === sid) {
      setPendingClose(back);
    }
  }, []);

  const landOutbound = useCallback((outboundId: string) => {
    settleRidingOutbound(outboundId);
  }, []);

  useEffect(() => {
    for (const tr of trails) {
      if (tr.steps.failed !== undefined) continue;
      if (tr.steps.in_the_session !== undefined || tr.steps.queued !== undefined) {
        settleRidingOutbound(tr.id);
      }
    }
  }, [trails]);

  const activeStackMarks = useMemo(
    () => marks.marks.filter((m) => m.kind === 'stack' && !m.used),
    [marks.marks]
  );
  const quoteMarks = useMemo(
    () => marks.marks.filter((m) => m.kind === 'quote'),
    [marks.marks]
  );
  const loadedRecordIds = useMemo(
    () => new Set((recordsSessionId === sessionId ? records : []).map((r) => r.id)),
    [records, recordsSessionId, sessionId]
  );
  const unloadedMarkIds = useMemo(
    () =>
      new Set(
        [...activeStackMarks, ...quoteMarks]
          .filter((m) => !loadedRecordIds.has(m.record_id))
          .map((m) => m.id)
      ),
    [activeStackMarks, quoteMarks, loadedRecordIds]
  );

  return {
    marks,
    activeStackMarks,
    quoteMarks,
    unloadedMarkIds,
    inDraftMarkIds,
    setComposerQuotes,
    quote,
    removeQuoteByMarkId,
    stackPopover,
    setStackPopover,
    closeStackPopover,
    handleOpenStackSummaryFromComposer,
    fillFromStack,
    removeFromDraft,
    deleteStackWithUndo,
    undoDeleteStack,
    undoDeleteToast,
    locateTarget,
    locateState,
    onLocateResult,
    onLocateMark,
    onQuote,
    onStack,
    onBranch,
    onCloseBranch,
    branchComposerNotice,
    canBringBack,
    bringBack,
    registerRidingForIntent,
    handleSendFailed,
    landOutbound,
  };
}
