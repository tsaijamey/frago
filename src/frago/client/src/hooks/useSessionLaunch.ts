/**
 * useSessionLaunch — 新建会话从「点了创建」到「它在界面上真的存在」之间的多槽位投影钩子。
 *
 * 严格遵循 PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1 与前端轻本体只读投影红线：
 * - 多槽位按 `handle` 独立索引（`launches`），同时向后兼容保留单一主视角 `launch`；
 * - 完整消费后端 `SessionLaunchStage` 17 字段契约（5 阶段 + 11 受控错误码 + 活体保活闸门），
 *   严禁前端重算 `stage` 或通过正则匹配 `error` 文本猜测 `error_code`；
 * - WebSocket 实时事件（`session_launch_stage` / `session_launch_resolved`）与 HTTP 轮询
 *   （`GET /api/workbench/sessions/pending/{handle}`）共享同一套只读投影归约函数；
 * - 活体闸门激活（`liveness_guard_active === true`）时自动放宽前端兜底上限至 180s，
 *   绝不提前打断后端保活认领；
 * - 支持由宿主注入 `shouldRetireWhenPresent` 策略，确保 2.0 跨页就绪态温和停留而不强跳。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import i18n from '@/i18n';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { createSession, fetchPending, type PendingLaunch } from '@/hooks/useAgentClients';
import type { AttachedDoc, AttachedImage } from '@/hooks/useAttachments';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { NewSessionDraft } from '@/components/sessionWorkbench/NewSessionModal';
import {
  isLaunchProgressStage,
  normalizeSessionLaunchProjection,
  type LaunchProgressStage,
  type SessionLaunchFailureCode,
  type SessionLaunchPayloadLike,
  type SessionLaunchStage,
} from '@/ontology/runtime';

/** 编号有了之后，隔多久重取一次会话清单并复核把手状态。 */
const LAUNCH_RELOAD_STEPS = [1500, 3000, 6000, 12000];

/** 认领阶段渐进轮询节拍（WS 瞬断时的同构兜底通道）。 */
const CLAIM_POLL_STEPS = [
  700, 700, 1000, 1000, 1500, 1500, 2000, 2000, 3000, 3000,
  5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000,
  5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000,
  5000, 5000, 5000, 5000, 5000, 5000,
];

/** 常规兜底超时（90s）。 */
export const LAUNCH_CEILING_MS = 90_000;

/** 后端活体保活闸门激活时的延展兜底上限（180s，覆盖后端 40s + 120s 保活窗口）。 */
export const LAUNCH_LIVENESS_CEILING_MS = 180_000;

/** 兼容 1.0 视图的三档大阶段：claiming（准备/投喂/认领）| warming（已拿真编号等待入流）| failed。 */
export type LaunchPhase = 'claiming' | 'warming' | 'failed';

/** 新建会话启动空窗期内（正式会话编号尚未就绪前）用户提前发出的追问草稿，就绪后按序自动转入真实待发队列。 */
export interface LaunchFollowUpDraft {
  id: string;
  text: string;
  images: string[];
  documents: { name: string; data: string }[];
  skills: string[];
  employees: string[];
  createdAt: number;
}

/** 一场正在起的会话。按 handle 独立索引，多槽位并存。 */
export interface SessionLaunch {
  /** 这次新建的把手。问「编号报出来没有」用的就是它。 */
  handle: string;
  /** 内核标识（agy / claude / codex / opencode / coreagent）。 */
  agent?: string;
  /** 哪一家起的，用显示名（codex / opencode / Claude Code / Antigravity CLI）。 */
  agentName: string;
  /** 在哪个目录起的。 */
  cwd: string;
  /** 建它时打的第一句话。这句已经发出去了，摆出来人才知道自己等的是什么。 */
  text: string;
  /** 认到编号没有。null = 还在准备/认领期。 */
  sessionId: string | null;
  /** 员工岗位编号（若是员工会话）。 */
  employeeId?: string | null;
  /** 员工岗位显示名。 */
  employeeTitle?: string | null;
  /** 员工岗位色板标识。 */
  employeeColor?: string | null;
  /** 兼容 1.0 的三档状态。 */
  phase: LaunchPhase;
  /** 后端权威 5 阶段枚举（launching / submitting / claiming / ready / failed）。 */
  stage?: SessionLaunchStage;
  /** 最近一次非终态阶段（用于失败时 3 步条标红叉）。 */
  lastNonFailedStage?: LaunchProgressStage;
  /** 后端权威中文阶段文案（取自本体 stage_labels_zh，无则 null）。 */
  stageLabel?: string | null;
  /** 当前阶段起始时间戳（UTC epoch 毫秒整数）。 */
  stageStartedAt?: number;
  /** 发起创建至今总耗时毫秒数（终态冻结）。 */
  elapsedMs?: number;
  /** 当前阶段已持续耗时毫秒数（终态冻结）。 */
  stageElapsedMs?: number;
  /** 认领阶段独立预算秒数。 */
  claimBudgetS?: number;
  /** 进入 claiming 后已消耗的认领计时毫秒数；尚未进入或 caller 型为 null。 */
  claimElapsedMs?: number | null;
  /** 活体保活闸门是否激活（true 表示后端检测到在生成/有转录，已拦截强杀并保活认领）。 */
  livenessGuardActive?: boolean;
  /** 没起来的原因，照抄服务端清洗后的中文文案。 */
  error: string | null;
  /** 受控闭集失败原因码（11 码之一）。 */
  errorCode?: SessionLaunchFailureCode | null;
  /** 后台首轮是否已结束。 */
  finished?: boolean;
  /** 进入 ready / failed 终态的本地时刻（供时钟定格）。 */
  resolvedAt?: number | null;
  /** 提交时的完整草稿与附件，供启动态展示附件及启动失败后「原位重试 / 编辑重发」无损回填。 */
  draft?: NewSessionDraft;
  /** 启动空窗期内用户提前排队的追问草稿（纯浏览器瞬态草稿，就绪后自动按序转入真实队列，失败时一并保全）。 */
  queuedFollowUps?: LaunchFollowUpDraft[];
  /** 原位重试请求正在提交中。 */
  retrying?: boolean;
  /** 发起时间戳（ms）。 */
  at: number;
}

export interface SessionLaunchState {
  /** 兼容 1.0 的主视角启动槽位（多槽位时优先指向最新失败或最新进行中/就绪项）。 */
  launch: SessionLaunch | null;
  /** 按 handle 独立索引的全部在途/就绪/失败启动槽位（按发起倒序）。 */
  launches: SessionLaunch[];
  /** 对话框建完那一刻调它，把这次新建接过来。 */
  begin: (
    pending: PendingLaunch,
    text: string,
    draft?: NewSessionDraft,
    initialFollowUps?: LaunchFollowUpDraft[]
  ) => void;
  /** 收掉某个槽位（传 handle 精准移除；不传时移除当前主 launch）。 */
  dismiss: (handle?: string) => void;
  /** 在启动空窗期内 0ms 接住一条追问草稿。 */
  enqueueFollowUp: (
    handle: string,
    draft: Omit<LaunchFollowUpDraft, 'id' | 'createdAt'>
  ) => void;
  /** 从启动空窗期追问队列中移除指定条目（撤销或编辑回填时调用）。 */
  removeFollowUp: (handle: string, itemId: string) => void;
  /** 调整启动空窗期追问队列顺序。 */
  moveFollowUp: (handle: string, itemId: string, direction: 'up' | 'down') => void;
  /** 替换指定槽位的启动空窗期追问列表（向真实队列移交或失败回滚时使用）。 */
  replaceFollowUps: (handle: string, items: LaunchFollowUpDraft[]) => void;
  /** 启动失败后原位重新发起会话（保留原话、附件与已排队的追问草稿）。 */
  retry: (
    handle: string,
    override?: {
      text?: string;
      images?: AttachedImage[];
      documents?: AttachedDoc[];
      skills?: string[];
    }
  ) => Promise<PendingLaunch | null>;
}

export interface UseSessionLaunchOptions {
  /** 全量会话清单（不是筛过的那一份）。新会话在这里露面就说明它进左栏了。 */
  sessions: WorkbenchSession[];
  /** 重取清单。 */
  reload: () => void | Promise<void>;
  /** 认到编号那一刻。1.0 据此切中栏，2.0 据此刷新列表而不强跳。 */
  onReady: (sessionId: string) => void;
  /**
   * 当已认领会话出现在清单或记录流中时，是否自动让位清除槽位。
   * 缺省一律返回 true（100% 兼容 1.0）；2.0 跨页态下可返回 false 让「已就绪」条停留在顶部等待用户主动点击进入。
   */
  shouldRetireWhenPresent?: (
    launch: SessionLaunch,
    ctx?: { inList: boolean; wrote: boolean }
  ) => boolean;
  /**
   * 当前对话流正在查看的会话编号。
   * 当用户正停留在新会话的对话流中且首条真实记录尚未落盘（recordCount === 0）时，
   * 绝不因 sessions 清单先到而提前卸载首句气泡（待首条真实记录到达后再原位无缝接管）。
   */
  viewingSessionId?: string | null;
  /**
   * 中栏手上这批记录是哪一场的，以及有几条。两者一起答"它写下第一笔了没有"。
   */
  recordsSessionId?: string | null;
  recordCount?: number;
}

function stageToPhase(stage: SessionLaunchStage, sessionId: string | null): LaunchPhase {
  if (stage === 'failed') return 'failed';
  if (stage === 'ready' || Boolean(sessionId)) return 'warming';
  return 'claiming';
}

let launchFollowUpSeq = 0;

export function createInitialSessionLaunch(
  pending: PendingLaunch,
  text: string,
  draft?: NewSessionDraft,
  nowMs = Date.now(),
  initialFollowUps: LaunchFollowUpDraft[] = []
): SessionLaunch {
  const proj = normalizeSessionLaunchProjection(pending);
  const stage: SessionLaunchStage = proj
    ? proj.stage
    : pending.error
      ? 'failed'
      : pending.session_id
        ? 'ready'
        : 'claiming';
  const sessionId = proj?.session_id ?? pending.session_id ?? null;
  const phase = stageToPhase(stage, sessionId);
  const lastNonFailedStage: LaunchProgressStage = isLaunchProgressStage(stage)
    ? stage
    : sessionId
      ? 'claiming'
      : 'launching';

  return {
    handle: pending.handle,
    agent: proj?.agent || pending.agent || '',
    agentName: proj?.display_name || pending.display_name || pending.agent || '',
    cwd: proj?.cwd || pending.cwd || '',
    text: text.trim(),
    sessionId,
    employeeId:
      (pending.employee_id && pending.employee_id.trim()) ||
      (proj?.employee_id ? proj.employee_id : null),
    employeeTitle: pending.employee_title ?? null,
    employeeColor: pending.employee_color ?? null,
    phase,
    stage,
    lastNonFailedStage,
    stageLabel: proj?.stage_label ?? null,
    stageStartedAt: proj?.stage_started_at ?? nowMs,
    elapsedMs: proj?.elapsed_ms ?? 0,
    stageElapsedMs: proj?.stage_elapsed_ms ?? 0,
    claimBudgetS: proj?.claim_budget_s ?? (sessionId ? 0 : 40),
    claimElapsedMs: proj?.claim_elapsed_ms ?? null,
    livenessGuardActive: proj?.liveness_guard_active ?? false,
    error: proj?.error ?? pending.error ?? null,
    errorCode: proj?.error_code ?? null,
    finished: proj?.finished ?? Boolean(pending.finished),
    resolvedAt: stage === 'ready' || stage === 'failed' ? nowMs : null,
    draft,
    queuedFollowUps: initialFollowUps.length ? [...initialFollowUps] : [],
    retrying: false,
    at: nowMs,
  };
}

/**
 * 同构只读投影归约函数：WebSocket (`session_launch_stage` / `session_launch_resolved`) 与
 * HTTP 轮询 (`GET /api/workbench/sessions/pending/{handle}`) 共用。
 */
export function applyServerLaunchProjection(
  prev: SessionLaunch,
  rawPayload: SessionLaunchPayloadLike,
  nowMs = Date.now()
): { next: SessionLaunch; becameReadySid: string | null } {
  const proj = normalizeSessionLaunchProjection(rawPayload);
  if (!proj || proj.handle !== prev.handle) {
    return { next: prev, becameReadySid: null };
  }

  const nextSessionId = proj.session_id ?? prev.sessionId;
  const hasExplicitStage =
    typeof rawPayload.stage === 'string' && rawPayload.stage.trim().length > 0;
  let nextStage: SessionLaunchStage = proj.stage;

  // 单调防倒退护栏：一旦已通过 WS 或前次轮询认领到真编号进入 ready，迟到的旧轮询回包（无 session_id 的中间态）
  // 绝不允许把 stage 倒退回 launching/submitting/claiming 或重新激活 livenessGuardActive。
  if (prev.sessionId && prev.stage === 'ready' && !proj.error && nextStage !== 'failed') {
    nextStage = 'ready';
  }

  // 若服务端显式发来 finished=true 但无 session_id 且无 error，收敛为 failed（向后兼容旧契约）
  let nextError = proj.error;
  if (!nextError && !nextSessionId && proj.finished && !hasExplicitStage) {
    nextStage = 'failed';
    nextError = i18n.t('workbench.errors.launchFailed');
  }

  const nextPhase = stageToPhase(nextStage, nextSessionId);
  const nextLastNonFailedStage: LaunchProgressStage = isLaunchProgressStage(nextStage)
    ? nextStage
    : prev.lastNonFailedStage ?? 'launching';
  const isTerminal = nextStage === 'ready' || nextStage === 'failed';
  const nextResolvedAt = isTerminal ? (prev.resolvedAt ?? nowMs) : null;
  const nextElapsedMs =
    proj.elapsed_ms !== null
      ? proj.elapsed_ms
      : isTerminal
        ? Math.max(prev.elapsedMs ?? 0, Math.max(0, (nextResolvedAt ?? nowMs) - prev.at))
        : Math.max(0, nowMs - prev.at);

  const next: SessionLaunch = {
    ...prev,
    agent: proj.agent || prev.agent || '',
    agentName: proj.display_name || prev.agentName,
    cwd: proj.cwd || prev.cwd,
    sessionId: nextSessionId,
    employeeId: proj.employee_id || prev.employeeId || null,
    phase: nextPhase,
    stage: nextStage,
    lastNonFailedStage: nextLastNonFailedStage,
    stageLabel:
      nextStage === 'ready' && proj.stage !== 'ready'
        ? (prev.stageLabel ?? null)
        : (proj.stage_label ?? (nextStage === prev.stage ? (prev.stageLabel ?? null) : null)),
    stageStartedAt:
      proj.stage_started_at !== null
        ? proj.stage_started_at
        : nextStage !== prev.stage
          ? nowMs
          : (prev.stageStartedAt ?? prev.at),
    elapsedMs: nextElapsedMs,
    stageElapsedMs: proj.stage_elapsed_ms ?? prev.stageElapsedMs ?? 0,
    claimBudgetS: proj.claim_budget_s ?? prev.claimBudgetS ?? 40,
    claimElapsedMs:
      rawPayload.claim_elapsed_ms !== undefined ? proj.claim_elapsed_ms : (prev.claimElapsedMs ?? null),
    livenessGuardActive:
      isTerminal || nextStage === 'launching'
        ? false
        : rawPayload.liveness_guard_active !== undefined
          ? proj.liveness_guard_active
          : Boolean(prev.livenessGuardActive),
    error: nextStage === 'failed' ? (nextError ?? prev.error) : null,
    errorCode: nextStage === 'failed' ? (proj.error_code ?? prev.errorCode ?? null) : null,
    finished: proj.finished,
    resolvedAt: nextResolvedAt,
  };

  const becameReadySid = !prev.sessionId && next.sessionId && next.phase !== 'failed'
    ? next.sessionId
    : null;

  return { next, becameReadySid };
}

function isSameLaunchSnapshot(a: SessionLaunch, b: SessionLaunch): boolean {
  return (
    a.sessionId === b.sessionId &&
    a.phase === b.phase &&
    a.stage === b.stage &&
    a.stageLabel === b.stageLabel &&
    a.stageStartedAt === b.stageStartedAt &&
    a.elapsedMs === b.elapsedMs &&
    a.claimElapsedMs === b.claimElapsedMs &&
    a.livenessGuardActive === b.livenessGuardActive &&
    a.error === b.error &&
    a.errorCode === b.errorCode &&
    a.finished === b.finished
  );
}

export function useSessionLaunch({
  sessions,
  reload,
  onReady,
  shouldRetireWhenPresent,
  viewingSessionId = null,
  recordsSessionId = null,
  recordCount = 0,
}: UseSessionLaunchOptions): SessionLaunchState {
  const [launches, setLaunches] = useState<SessionLaunch[]>([]);
  const launchesRef = useRef<SessionLaunch[]>(launches);
  launchesRef.current = launches;
  const sessionsRef = useRef<WorkbenchSession[]>(sessions);
  sessionsRef.current = sessions;

  const reloadRef = useRef(reload);
  reloadRef.current = reload;
  const onReadyRef = useRef(onReady);
  onReadyRef.current = onReady;
  const shouldRetireRef = useRef(shouldRetireWhenPresent);
  shouldRetireRef.current = shouldRetireWhenPresent;

  // 记录已触发过 onReady 通知的 handle，避免 WS 与轮询并发重复触发
  const notifiedReadyHandlesRef = useRef<Set<string>>(new Set());

  const applyProjectionForHandle = useCallback(
    (rawPayload: SessionLaunchPayloadLike) => {
      const handle = typeof rawPayload.handle === 'string' ? rawPayload.handle.trim() : '';
      if (!handle) return;

      // 基于 launchesRef 同步判定是否首次认领到真编号，避免 React 18 批处理延迟执行 updater 导致回调漏发
      const existing = launchesRef.current.find((item) => item.handle === handle);
      if (!existing) return;
      const preview = applyServerLaunchProjection(existing, rawPayload);
      const shouldFireReady = Boolean(
        preview.becameReadySid && !notifiedReadyHandlesRef.current.has(handle)
      );
      if (shouldFireReady && preview.becameReadySid) {
        notifiedReadyHandlesRef.current.add(handle);
      }

      setLaunches((prevList) => {
        const idx = prevList.findIndex((item) => item.handle === handle);
        if (idx < 0) return prevList;
        const cur = prevList[idx];
        const { next } = applyServerLaunchProjection(cur, rawPayload);
        if (isSameLaunchSnapshot(cur, next)) return prevList;
        const out = [...prevList];
        out[idx] = next;
        return out;
      });

      if (shouldFireReady && preview.becameReadySid) {
        onReadyRef.current(preview.becameReadySid);
        void reloadRef.current();
      }
    },
    []
  );

  const begin = useCallback(
    (
      pending: PendingLaunch,
      text: string,
      draft?: NewSessionDraft,
      initialFollowUps?: LaunchFollowUpDraft[]
    ) => {
      const item = createInitialSessionLaunch(
        pending,
        text,
        draft,
        Date.now(),
        initialFollowUps ?? []
      );
      notifiedReadyHandlesRef.current.delete(item.handle);
      const nextList = [item, ...launchesRef.current.filter((x) => x.handle !== item.handle)];
      launchesRef.current = nextList;
      setLaunches(nextList);
      if (item.sessionId && item.phase !== 'failed') {
        notifiedReadyHandlesRef.current.add(item.handle);
        onReadyRef.current(item.sessionId);
      }
    },
    []
  );

  const dismiss = useCallback((handle?: string) => {
    const prev = launchesRef.current;
    if (prev.length === 0) return;
    let next: SessionLaunch[];
    if (handle) {
      notifiedReadyHandlesRef.current.delete(handle);
      next = prev.filter((item) => item.handle !== handle);
    } else {
      const primary = prev[0];
      if (primary) notifiedReadyHandlesRef.current.delete(primary.handle);
      next = prev.slice(1);
    }
    launchesRef.current = next;
    setLaunches(next);
  }, []);

  const enqueueFollowUp = useCallback(
    (handle: string, draft: Omit<LaunchFollowUpDraft, 'id' | 'createdAt'>) => {
      launchFollowUpSeq += 1;
      const entry: LaunchFollowUpDraft = {
        ...draft,
        id: `launch-followup-${Date.now()}-${launchFollowUpSeq}`,
        createdAt: Date.now(),
      };
      setLaunches((prev) => {
        const next = prev.map((item) =>
          item.handle === handle
            ? { ...item, queuedFollowUps: [...(item.queuedFollowUps ?? []), entry] }
            : item
        );
        launchesRef.current = next;
        return next;
      });
    },
    []
  );

  const removeFollowUp = useCallback((handle: string, itemId: string) => {
    setLaunches((prev) => {
      const next = prev.map((item) =>
        item.handle === handle
          ? {
              ...item,
              queuedFollowUps: (item.queuedFollowUps ?? []).filter((q) => q.id !== itemId),
            }
          : item
      );
      launchesRef.current = next;
      return next;
    });
  }, []);

  const moveFollowUp = useCallback(
    (handle: string, itemId: string, direction: 'up' | 'down') => {
      setLaunches((prev) => {
        const next = prev.map((item) => {
          if (item.handle !== handle) return item;
          const list = [...(item.queuedFollowUps ?? [])];
          const idx = list.findIndex((q) => q.id === itemId);
          if (idx < 0) return item;
          const targetIdx = direction === 'up' ? idx - 1 : idx + 1;
          if (targetIdx < 0 || targetIdx >= list.length) return item;
          const [moved] = list.splice(idx, 1);
          list.splice(targetIdx, 0, moved);
          return { ...item, queuedFollowUps: list };
        });
        launchesRef.current = next;
        return next;
      });
    },
    []
  );

  const replaceFollowUps = useCallback((handle: string, items: LaunchFollowUpDraft[]) => {
    setLaunches((prev) => {
      const next = prev.map((item) =>
        item.handle === handle ? { ...item, queuedFollowUps: [...items] } : item
      );
      launchesRef.current = next;
      return next;
    });
  }, []);

  const retry = useCallback(
    async (
      handle: string,
      override?: {
        text?: string;
        images?: AttachedImage[];
        documents?: AttachedDoc[];
        skills?: string[];
      }
    ): Promise<PendingLaunch | null> => {
      const target = launchesRef.current.find((item) => item.handle === handle);
      if (!target || target.retrying) return null;

      const nextText = (override?.text ?? target.draft?.text ?? target.text).trim();
      const nextImages = override?.images ?? target.draft?.images ?? [];
      const nextDocs = override?.documents ?? target.draft?.documents ?? [];
      const nextAgent = (target.draft?.agent || target.agent || '').trim();
      const nextCwd = (target.draft?.cwd || target.cwd || '').trim();
      const preservedFollowUps = [...(target.queuedFollowUps ?? [])];

      setLaunches((prev) => {
        const next = prev.map((item) =>
          item.handle === handle ? { ...item, retrying: true } : item
        );
        launchesRef.current = next;
        return next;
      });

      try {
        const pending = await createSession({
          agent: nextAgent,
          cwd: nextCwd,
          text: nextText,
          images: nextImages.map((im) => im.dataUrl),
          documents: nextDocs.map((d) => ({ name: d.name, data: d.dataUrl })),
          ...(override?.skills?.length ? { skills: override.skills } : {}),
          ...(target.employeeId ? { employee: target.employeeId } : {}),
        });
        const enriched: PendingLaunch = {
          ...pending,
          employee_id: target.employeeId ?? pending.employee_id ?? null,
          employee_title: target.employeeTitle ?? pending.employee_title ?? null,
          employee_color: target.employeeColor ?? pending.employee_color ?? null,
        };
        const nextDraft: NewSessionDraft = {
          text: nextText,
          images: [...nextImages],
          documents: [...nextDocs],
          cwd: nextCwd,
          agent: nextAgent || null,
        };
        const replacement = createInitialSessionLaunch(
          enriched,
          nextText,
          nextDraft,
          Date.now(),
          preservedFollowUps
        );
        notifiedReadyHandlesRef.current.delete(handle);
        notifiedReadyHandlesRef.current.delete(replacement.handle);
        setLaunches((prev) => {
          const filtered = prev.filter(
            (item) => item.handle !== handle && item.handle !== replacement.handle
          );
          const next = [replacement, ...filtered];
          launchesRef.current = next;
          return next;
        });
        if (replacement.sessionId && replacement.phase !== 'failed') {
          notifiedReadyHandlesRef.current.add(replacement.handle);
          onReadyRef.current(replacement.sessionId);
          void reloadRef.current();
        }
        return enriched;
      } catch (e) {
        const reason = e instanceof Error ? e.message : i18n.t('workbench.errors.launchFailed');
        setLaunches((prev) => {
          const next = prev.map((item) =>
            item.handle === handle
              ? {
                  ...item,
                  retrying: false,
                  phase: 'failed' as const,
                  stage: 'failed' as const,
                  error: reason,
                  resolvedAt: Date.now(),
                }
              : item
          );
          launchesRef.current = next;
          return next;
        });
        return null;
      }
    },
    []
  );

  // 1. 实时通道监听：同时订阅 session_launch_stage 与 session_launch_resolved（全槽位同构投影）
  const activeWsKey = useMemo(
    () =>
      launches
        .filter((l) => l.phase !== 'failed')
        .map((l) => l.handle)
        .sort()
        .join('|'),
    [launches]
  );

  useEffect(() => {
    if (!activeWsKey) return;
    const ws = getWebSocketClient();
    const handleEvent = (msg: WebSocketMessage) => {
      const data = msg.data;
      if (!data || typeof data.handle !== 'string') return;
      applyProjectionForHandle(data as SessionLaunchPayloadLike);
    };
    const unsubStage = ws.on(MessageType.SESSION_LAUNCH_STAGE, handleEvent);
    const unsubResolved = ws.on(MessageType.SESSION_LAUNCH_RESOLVED, handleEvent);
    return () => {
      unsubStage();
      unsubResolved();
    };
  }, [activeWsKey, applyProjectionForHandle]);

  // 2. 认领期轮询兜底（多槽位按 handle 隔离管理，WS 瞬断时照样推送全部 17 字段与活体闸门）
  const claimPollControllersRef = useRef<Map<string, AbortController>>(new Map());
  const claimingHandlesKey = useMemo(
    () =>
      launches
        .filter((l) => l.phase === 'claiming')
        .map((l) => l.handle)
        .sort()
        .join('|'),
    [launches]
  );

  useEffect(() => {
    const activeClaimHandles = new Set(
      claimingHandlesKey ? claimingHandlesKey.split('|') : []
    );

    // 取消已离开 claiming 状态的旧轮询器
    for (const [handle, ctrl] of claimPollControllersRef.current.entries()) {
      if (!activeClaimHandles.has(handle)) {
        ctrl.abort();
        claimPollControllersRef.current.delete(handle);
      }
    }

    // 为新增的 claiming handle 启动独立渐进轮询
    for (const handle of activeClaimHandles) {
      if (claimPollControllersRef.current.has(handle)) continue;
      const ctrl = new AbortController();
      claimPollControllersRef.current.set(handle, ctrl);

      void (async () => {
        try {
          for (const delay of CLAIM_POLL_STEPS) {
            await new Promise((r) => setTimeout(r, delay));
            if (ctrl.signal.aborted) return;
            const pending = await fetchPending(handle);
            if (ctrl.signal.aborted) return;
            applyProjectionForHandle(pending);
            if (pending.session_id || pending.error || pending.stage === 'failed') {
              return;
            }
            if (pending.finished && !pending.session_id) {
              setLaunches((prev) =>
                prev.map((item) =>
                  item.handle === handle && item.phase === 'claiming'
                    ? {
                        ...item,
                        phase: 'failed',
                        stage: 'failed',
                        error: i18n.t('workbench.errors.noSessionId', {
                          name: pending.display_name || item.agentName,
                        }),
                        errorCode: pending.error_code ?? 'launch_failed',
                        finished: true,
                        resolvedAt: Date.now(),
                      }
                    : item
                )
              );
              return;
            }
          }
          if (!ctrl.signal.aborted) {
            setLaunches((prev) =>
              prev.map((item) =>
                item.handle === handle && item.phase === 'claiming'
                  ? {
                      ...item,
                      phase: 'failed',
                      stage: 'failed',
                      error: i18n.t('workbench.errors.waitTimeout'),
                      errorCode: 'claim_timeout',
                      resolvedAt: Date.now(),
                    }
                  : item
              )
            );
          }
        } catch (e) {
          if (ctrl.signal.aborted) return;
          const reason = e instanceof Error ? e.message : i18n.t('workbench.errors.launchFailed');
          setLaunches((prev) =>
            prev.map((item) =>
              item.handle === handle && item.phase === 'claiming'
                ? {
                    ...item,
                    phase: 'failed',
                    stage: 'failed',
                    error: reason,
                    errorCode: item.errorCode ?? 'launch_failed',
                    resolvedAt: Date.now(),
                  }
                : item
            )
          );
        } finally {
          if (claimPollControllersRef.current.get(handle) === ctrl) {
            claimPollControllersRef.current.delete(handle);
          }
        }
      })();
    }
  }, [claimingHandlesKey, applyProjectionForHandle]);

  useEffect(() => {
    const map = claimPollControllersRef.current;
    return () => {
      for (const ctrl of map.values()) ctrl.abort();
      map.clear();
    };
  }, []);

  // 3. 预热期（已拿真编号）：渐进重取会话清单并复核把手是否报错
  const warmingPollControllersRef = useRef<Map<string, AbortController>>(new Map());
  const warmingHandlesKey = useMemo(
    () =>
      launches
        .filter((l) => l.phase === 'warming')
        .map((l) => l.handle)
        .sort()
        .join('|'),
    [launches]
  );

  useEffect(() => {
    const activeWarmHandles = new Set(
      warmingHandlesKey ? warmingHandlesKey.split('|') : []
    );

    for (const [handle, ctrl] of warmingPollControllersRef.current.entries()) {
      if (!activeWarmHandles.has(handle)) {
        ctrl.abort();
        warmingPollControllersRef.current.delete(handle);
      }
    }

    for (const handle of activeWarmHandles) {
      if (warmingPollControllersRef.current.has(handle)) continue;
      const ctrl = new AbortController();
      warmingPollControllersRef.current.set(handle, ctrl);

      void (async () => {
        try {
          for (const delay of LAUNCH_RELOAD_STEPS) {
            await new Promise((r) => setTimeout(r, delay));
            if (ctrl.signal.aborted) return;
            try {
              const pending = await fetchPending(handle);
              if (ctrl.signal.aborted) return;
              applyProjectionForHandle(pending);
              if (pending.error || pending.stage === 'failed') return;
            } catch (e) {
              if (ctrl.signal.aborted) return;
              const reason =
                e instanceof Error ? e.message : i18n.t('workbench.errors.launchFailed');
              setLaunches((prev) =>
                prev.map((item) =>
                  item.handle === handle && item.phase === 'warming'
                    ? {
                        ...item,
                        phase: 'failed',
                        stage: 'failed',
                        error: reason,
                        errorCode: item.errorCode ?? 'launch_failed',
                        resolvedAt: Date.now(),
                      }
                    : item
                )
              );
              return;
            }
            await reloadRef.current();
          }
        } finally {
          if (warmingPollControllersRef.current.get(handle) === ctrl) {
            warmingPollControllersRef.current.delete(handle);
          }
        }
      })();
    }
  }, [warmingHandlesKey, applyProjectionForHandle]);

  useEffect(() => {
    const map = warmingPollControllersRef.current;
    return () => {
      for (const ctrl of map.values()) ctrl.abort();
      map.clear();
    };
  }, []);

  // 4. 退场判据：会话进了清单或记录流里写下第一笔后，按宿主策略决定自动让位；
  // 若用户正在当前对话流查看该会话（viewingSessionId === item.sessionId），须等首条真实记录落盘（wrote）才退场，
  // 彻底杜绝「列表先到、首句气泡闪退蒸发」黑洞。
  useEffect(() => {
    if (launches.length === 0) return;
    const sessionIds = new Set(sessions.map((s) => s.session_id));
    const shouldRetire = shouldRetireRef.current;

    const toRetire = new Set<string>();
    for (const item of launches) {
      if (!item.sessionId) continue;
      // 启动空窗期内接住的追问草稿尚未向真实队列移交完毕前，绝不提前卸载槽位，确保零丢字。
      if ((item.queuedFollowUps?.length ?? 0) > 0) continue;
      const inList = sessionIds.has(item.sessionId);
      const wrote = recordsSessionId === item.sessionId && recordCount > 0;
      if (!inList && !wrote) continue;
      if (viewingSessionId && viewingSessionId === item.sessionId && !wrote) continue;
      if (!shouldRetire || shouldRetire(item, { inList, wrote })) {
        toRetire.add(item.handle);
      }
    }
    if (toRetire.size === 0) return;
    setLaunches((prev) => prev.filter((item) => !toRetire.has(item.handle)));
    for (const h of toRetire) {
      notifiedReadyHandlesRef.current.delete(h);
    }
  }, [launches, sessions, viewingSessionId, recordsSessionId, recordCount]);

  // 5. 假超时自愈复核：若某槽位先进入了 failed 且尚无 sessionId，清单刷新时顺手复核一次把手
  useEffect(() => {
    const candidates = launchesRef.current.filter(
      (item) => item.phase === 'failed' && !item.sessionId
    );
    if (candidates.length === 0) return;
    let cancelled = false;
    void (async () => {
      for (const item of candidates) {
        try {
          const pending = await fetchPending(item.handle);
          if (cancelled || !pending.session_id || pending.error) continue;
          applyProjectionForHandle(pending);
        } catch {
          // 复核失败保持原报错卡不动
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [sessions, applyProjectionForHandle]);

  // 6. 前端兜底超时（常规 90s；后端激活活体保活闸门时自动放宽至 180s 绝不提前误杀）
  const ceilingSignature = useMemo(
    () =>
      launches
        .filter((l) => l.phase !== 'failed')
        .map((l) => `${l.handle}:${l.at}:${l.livenessGuardActive ? 1 : 0}`)
        .join('|'),
    [launches]
  );

  useEffect(() => {
    if (!ceilingSignature) return;
    const timers: Array<ReturnType<typeof setTimeout>> = [];
    const now = Date.now();
    for (const item of launchesRef.current) {
      if (item.phase === 'failed') continue;
      const ceilingMs = item.livenessGuardActive
        ? LAUNCH_LIVENESS_CEILING_MS
        : LAUNCH_CEILING_MS;
      const remaining = Math.max(0, item.at + ceilingMs - now);
      const handle = item.handle;
      const seconds = Math.round(ceilingMs / 1000);
      const timer = setTimeout(() => {
        setLaunches((prev) =>
          prev.map((cur) => {
            if (cur.handle !== handle || cur.phase === 'failed') return cur;
            // 若会话已在后端清单落地（仅因等待首条真实记录防闪退而暂留首句气泡），绝不误报超时失败
            if (
              cur.sessionId &&
              sessionsRef.current.some((s) => s.session_id === cur.sessionId)
            ) {
              return cur;
            }
            return {
              ...cur,
              phase: 'failed',
              stage: 'failed',
              error: i18n.t('workbench.launch.ceilingTimeout', { seconds }),
              errorCode: cur.errorCode ?? 'claim_timeout',
              resolvedAt: Date.now(),
            };
          })
        );
      }, remaining);
      timers.push(timer);
    }
    return () => {
      for (const timer of timers) clearTimeout(timer);
    };
  }, [ceilingSignature]);

  // 主视角 launch：兼容 1.0，多槽位时返回数组首项（最新发起的槽位）
  const launch = launches[0] ?? null;

  return {
    launch,
    launches,
    begin,
    dismiss,
    enqueueFollowUp,
    removeFollowUp,
    moveFollowUp,
    replaceFollowUps,
    retry,
  };
}
