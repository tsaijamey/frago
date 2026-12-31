/**
 * osV2Logic — Frago OS 2.0 空间画布纯函数逻辑层（PM-RELEASE-20261220-OS2-EMP-CARDS-A1）。
 *
 * 严格落实单一真源与方案 A「动态工位条」核心契约：
 * - 单一真源：优先直接消费后端 `employee.work_summary`（基于 `EmployeeActivityState` / `EmployeeWorkSourceState`），
 *   彻底移除 `active_session_ids.length > 0` 假绿标兜底；
 * - 全来源归属：`partitionSessionsByOwnership` 仅排除无岗位临时后台子 Worker（`origin === 'worker' && !employee_id`），
 *   不再一刀切丢弃携带显式 `employee_id` 的跨岗协同（`dispatch`）与分身（`clone`）会话；
 * - C-1: L1 四组状态筛选（待拍板 / 运转中 / 近期活跃 / 零会话）严格互斥归桶，四组之和恒等于员工总数；
 * - 三处口径恒等：顶栏脉搏、状态筛选条计数、分区抬头与卡片徽标共享同一纯函数口径；
 * - P1-3: L2 空列自适应收敛；C-4: L2 快切条宽窄屏收敛。
 */

import type {
  EmployeeActiveTask,
  EmployeeActivityState,
  EmployeePost,
  EmployeeWorkSource,
  EmployeeWorkSourceCounts,
} from '@/hooks/useEmployees';
import { activityTs, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import {
  deriveEmployeeActivityState,
  emptyEmployeeWorkSourceCounts,
  isEmployeeActivityState,
  isEmployeeWorkSource,
  isSessionPlaceholderHandle,
  isSessionSuspectStalled,
  matchesEmployeeSourceCountsFilter,
  matchesTaskSourceFilter,
  type EmployeeSourceFilterBucket,
  type EmployeeTodayCompletedTaskProjection,
} from '@/ontology/runtime';
import {
  isSessionWaitingDecision,
  resolveSessionEmployeeOwner,
} from '@/utils/employeeModalQueue';
import { sessionLifecycleOf } from '@/components/sessionWorkbench/SessionItem';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';

/**
 * L1 五档严格互斥主桶（配合 `all` 构成 6 档单行闭环筛选）：
 * decision > running > today（今日已交付） > earlier（更早待命） > zero（未用）
 */
export type L1EmployeeBucket = 'decision' | 'running' | 'today' | 'earlier' | 'zero';
export type L1EmployeeFilter = 'all' | L1EmployeeBucket;
export type L1SourceFilter = EmployeeSourceFilterBucket;

export interface L1BucketCounts {
  all: number;
  decision: number;
  running: number;
  today: number;
  earlier: number;
  /** 兼容字段：等于 today + earlier（非运转/非待拍板的历史有会话员工）。 */
  recent: number;
  zero: number;
}

export interface TodayDeliveredItem {
  session_id: string;
  title: string;
  summary: string;
  deliveryTs: number;
  unread: boolean;
  work_source: EmployeeWorkSource;
  work_source_label: string;
  caller_employee_title?: string | null;
  channel_label?: string | null;
  schedule_name?: string | null;
  clone_label?: string | null;
  session?: WorkbenchSession | null;
}

export interface CrewSightlineEntry {
  employee: EmployeePost;
  group: 'decision' | 'running' | 'today';
  pendingDecisionCount: number;
  activeTaskCount: number;
  todayDeliveredCount: number;
  unreadTodayCount: number;
  totalSessions: number;
  /** 轨内副标题单行预览（当前最优先任务标题或今日最新交付标题）。 */
  subtitle: string;
  /** 最新活跃或交付时间戳（毫秒）。 */
  latestTs: number;
  /** 1 步直达的优先任务会话 ID（若有）。 */
  primarySessionId: string | null;
  primarySession?: WorkbenchSession | null;
  activeTasks: EmployeeActiveTask[];
  todayDelivered: TodayDeliveredItem[];
}

export interface CrewSightlineProjection {
  awaiting: CrewSightlineEntry[];
  running: CrewSightlineEntry[];
  todayDelivered: CrewSightlineEntry[];
  /** 口径严格一致：恒等于 awaiting.length + running.length + todayDelivered.length。 */
  totalSignalCount: number;
}

export interface L2HistoryGroup {
  key: string;
  kind: 'yesterday' | 'date' | 'earlier';
  /** 如 `12-27`、`12-26`，`earlier` 时为空字符串。 */
  dateLabel: string;
  sessions: WorkbenchSession[];
}

export interface L2MasterDetailPartition {
  decision: WorkbenchSession[];
  running: WorkbenchSession[];
  /** 异常与中断会话（tool_aborted / error，独立保留，绝不混入今日交付或历史）。 */
  abnormal: WorkbenchSession[];
  /** 疑似停滞待核实会话（Top-1：独立柔和琥珀灰默认折收条，绝不混入运转中、今日交付或右窄轨历史）。 */
  stalled: WorkbenchSession[];
  /** 今日 00:00 后已完成的交付（按未读青点优先 + 当天钟点倒序）。 */
  todayDelivered: TodayDeliveredItem[];
  /** 昨天与更早的历史清单（按时间倒序）。 */
  history: WorkbenchSession[];
  /** 历史清单按日期轻分组（昨天 / 近 3 天具体日期 / 更早）。 */
  historyGroups: L2HistoryGroup[];
  hasAnyVisible: boolean;
}

export interface OsV2PulseSummary {
  counts: L1BucketCounts;
  /** 顶部「正在运转」分区员工总数（待拍板 + 运转中）。 */
  activeEmployees: number;
  runningEmployees: number;
  awaitingDecisionEmployees: number;
  /** 全部在办任务总数（与各卡在办数之和 100% 恒等）。 */
  activeTasks: number;
  /** 全部待拍板项数。 */
  pendingDecisions: number;
  /** 全部在办任务按来源拆解计数。 */
  activeSourceCounts: EmployeeWorkSourceCounts;
}

export type L2ColumnKey = 'decision' | 'running' | 'completed';

/** L2「异常与中断」分组默认展开上限（超过 5 条默认折叠，可一键展开其余）。 */
export const L2_ABNORMAL_COLLAPSE_LIMIT = 5;

export interface L2ColumnGroup {
  key: L2ColumnKey;
  sessions: WorkbenchSession[];
}

export interface L2AdaptivePartition {
  decision: WorkbenchSession[];
  running: WorkbenchSession[];
  /** 异常与中断会话（tool_aborted / error，独立归置于左栏下方，绝不混入 completed）。 */
  abnormal: WorkbenchSession[];
  completed: WorkbenchSession[];
  nonEmptyColumns: L2ColumnGroup[];
  emptyColumns: L2ColumnKey[];
  layoutMode: 'cols-3' | 'cols-2' | 'grid-expanded' | 'empty';
}

export function isV2SessionRunning(s: WorkbenchSession): boolean {
  return sessionLifecycleOf(s).key === 'running';
}

export function isV2SessionAborted(s: WorkbenchSession): boolean {
  const life = sessionLifecycleOf(s);
  return life.key === 'error' && life.aborted === true;
}

export function isV2SessionError(s: WorkbenchSession): boolean {
  return sessionLifecycleOf(s).key === 'error';
}

export function cleanV2TextTitle(rawTitle: string | null | undefined, fallback: string): string {
  const raw = rawTitle ?? '';
  const cleaned = stripTextQuoteBlocks(stripWebBridgeContext(raw));
  return (cleaned || raw || fallback).trim();
}

export function cleanV2SessionTitle(s: WorkbenchSession): string {
  return cleanV2TextTitle(s.title, s.session_id);
}

/** 浏览器本地自然日 00:00:00.000 时间戳（毫秒）。 */
export function localStartOfDayMs(nowMs = Date.now()): number {
  const d = new Date(nowMs);
  d.setHours(0, 0, 0, 0);
  return d.getTime();
}

/** 将时间戳格式化为 `HH:mm`（当天钟点）。 */
export function formatClockHm(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return '';
  const d = new Date(ts);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

/** 将时间戳格式化为 `MM-DD`。 */
export function formatMonthDay(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return '';
  const d = new Date(ts);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${mm}-${dd}`;
}

/** 单场会话交付时间戳：优先使用最新回复时间，再回落活跃与创建时间。 */
export function getSessionDeliveryTs(s: WorkbenchSession): number {
  const raw = s.last_reply_at ?? s.last_active_at ?? s.created_at ?? 0;
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : 0;
}

/** 判断某场会话是否为「今日已完成交付」（排除运行中、待拍板、异常中断、疑似停滞与占位句柄）。 */
export function isSessionDeliveredToday(
  s: WorkbenchSession,
  nowMs = Date.now()
): boolean {
  if (isSessionSuspectStalled(s) || isSessionPlaceholderHandle(s)) {
    return false;
  }
  const life = sessionLifecycleOf(s);
  if (
    life.key === 'running' ||
    life.key === 'error' ||
    life.key === 'waiting' ||
    life.key === 'stalled_suspect'
  ) {
    return false;
  }
  if (isSessionWaitingDecision(s)) return false;
  const ts = getSessionDeliveryTs(s);
  return ts >= localStartOfDayMs(nowMs);
}

/**
 * 派单/交付未读青点纯函数判定：
 * 仅消费浏览器端本地 `viewedAtBySessionId`（BrowserLedgerStore 作用域），绝不污染服务端业务真源。
 */
export function isTodayDeliveryUnread(
  sessionId: string,
  deliveryTs: number,
  viewedAtBySessionId?: Readonly<Record<string, number>>
): boolean {
  if (!sessionId || !Number.isFinite(deliveryTs) || deliveryTs <= 0) return false;
  const viewed = viewedAtBySessionId?.[sessionId] ?? 0;
  return viewed < deliveryTs;
}

/**
 * 零第二真源「今日已交付」只读投影：
 * - 若后端未来下发权威 `work_summary.today_completed_tasks`，优先直接投影消费；
 * - 现行后端尚未下发时，基于近 24h `sessionsByEmployee` 按本机自然日 00:00 做只读轻投影；
 * - 严格按「未读青点优先 + 当天钟点倒序」排序。
 */
export function getEmployeeTodayDeliveredTasks(
  emp: EmployeePost | null,
  sessions: readonly WorkbenchSession[],
  viewedAtBySessionId?: Readonly<Record<string, number>>,
  nowMs = Date.now()
): TodayDeliveredItem[] {
  const sessionById = new Map<string, WorkbenchSession>();
  for (const s of sessions) {
    sessionById.set(s.session_id, s);
  }

  const authoritativeTasks: EmployeeTodayCompletedTaskProjection[] | undefined =
    emp?.work_summary?.today_completed_tasks;

  const items: TodayDeliveredItem[] = [];

  if (Array.isArray(authoritativeTasks)) {
    for (const task of authoritativeTasks) {
      const matched = sessionById.get(task.session_id) ?? null;
      const deliveryTs =
        (typeof task.last_reply_at === 'number' && task.last_reply_at > 0
          ? task.last_reply_at
          : typeof task.last_active_at === 'number' && task.last_active_at > 0
            ? task.last_active_at
            : matched
              ? getSessionDeliveryTs(matched)
              : 0) || 0;
      const workSource: EmployeeWorkSource = isEmployeeWorkSource(task.work_source)
        ? task.work_source
        : matched
          ? inferFallbackWorkSource(matched)
          : 'human';
      const summary = (
        task.digest_done ||
        task.summary ||
        matched?.digest_done ||
        ''
      ).trim();
      items.push({
        session_id: task.session_id,
        title: cleanV2TextTitle(task.title, task.session_id),
        summary,
        deliveryTs,
        unread: isTodayDeliveryUnread(task.session_id, deliveryTs, viewedAtBySessionId),
        work_source: workSource,
        work_source_label: (task.work_source_label || matched?.work_source_label || '').trim(),
        caller_employee_title:
          task.caller_employee_title ?? matched?.caller_employee_title ?? null,
        channel_label: task.channel_label ?? matched?.channel_label ?? null,
        schedule_name: task.schedule_name ?? matched?.schedule_name ?? null,
        clone_label: task.clone_label ?? matched?.clone_label ?? null,
        session: matched,
      });
    }
  } else {
    for (const s of sessions) {
      if (!isSessionDeliveredToday(s, nowMs)) continue;
      const deliveryTs = getSessionDeliveryTs(s);
      const workSource = inferFallbackWorkSource(s);
      items.push({
        session_id: s.session_id,
        title: cleanV2SessionTitle(s),
        summary: (s.digest_done || '').trim(),
        deliveryTs,
        unread: isTodayDeliveryUnread(s.session_id, deliveryTs, viewedAtBySessionId),
        work_source: workSource,
        work_source_label: (s.work_source_label || '').trim(),
        caller_employee_title: s.caller_employee_title ?? null,
        channel_label: s.channel_label ?? null,
        schedule_name: s.schedule_name ?? null,
        clone_label: s.clone_label ?? null,
        session: s,
      });
    }
  }

  items.sort((a, b) => {
    if (a.unread !== b.unread) return a.unread ? -1 : 1;
    return b.deliveryTs - a.deliveryTs;
  });

  return items;
}

export function getEmployeeTodayDeliveredCount(
  emp: EmployeePost | null,
  sessions: readonly WorkbenchSession[],
  nowMs = Date.now()
): number {
  if (typeof emp?.work_summary?.today_delivered_count === 'number') {
    return Math.max(0, emp.work_summary.today_delivered_count);
  }
  return getEmployeeTodayDeliveredTasks(emp, sessions, undefined, nowMs).length;
}

function inferFallbackWorkSource(s: WorkbenchSession): EmployeeWorkSource {
  if (isEmployeeWorkSource(s.work_source)) return s.work_source;
  if (s.relation?.kind === 'clone' || (s.clone_depth ?? 0) >= 1) return 'clone';
  if (s.origin === 'schedule' || s.schedule_id || s.schedule_name) return 'schedule';
  if (s.origin === 'channel' || s.channel_label) return 'channel';
  if (s.caller_employee_id || s.caller_employee_title || s.relation?.kind === 'dispatch') {
    return 'dispatch';
  }
  return 'human';
}

function sessionToFallbackActiveTask(s: WorkbenchSession): EmployeeActiveTask {
  const workSource = inferFallbackWorkSource(s);
  return {
    session_id: s.session_id,
    title: s.title || s.session_id,
    status: s.status,
    lifecycle_state: s.lifecycle_state || s.status,
    need_decision: isSessionWaitingDecision(s),
    work_source: workSource,
    work_source_label: s.work_source_label || '',
    origin: s.origin,
    caller_employee_id: s.caller_employee_id ?? null,
    caller_employee_title: s.caller_employee_title ?? null,
    channel_label: s.channel_label ?? null,
    clone_label: s.clone_label ?? null,
    schedule_id: s.schedule_id ?? null,
    schedule_name: s.schedule_name ?? null,
    has_running_worker: Boolean(s.has_running_worker),
    running_worker_count: s.running_worker_count ?? 0,
    running_collab_count: s.running_collab_count ?? 0,
    last_active_at: activityTs(s),
  };
}

export function getEmployeeTotalSessions(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): number {
  if (emp.work_summary) {
    return Math.max(0, emp.work_summary.total_session_count);
  }
  const reported = emp.session_counts?.total ?? 0;
  return Math.max(reported, sessions.length);
}

/**
 * 严禁使用滞留 `active_session_ids.length` 兜底制造假绿标。
 * 优先直接读取后端权威 `work_summary.active_task_count`。
 */
export function getEmployeeActiveSessions(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): number {
  if (emp.work_summary) {
    const rawTasks = emp.work_summary.active_tasks ?? [];
    const droppedStalled = rawTasks.filter(
      (t) => isSessionSuspectStalled(t) || isSessionPlaceholderHandle(t)
    ).length;
    if (droppedStalled > 0) {
      return Math.max(0, emp.work_summary.active_task_count - droppedStalled);
    }
    return Math.max(0, emp.work_summary.active_task_count);
  }
  const liveActive = sessions.filter(
    (s) =>
      !isSessionSuspectStalled(s) &&
      !isSessionPlaceholderHandle(s) &&
      (isSessionWaitingDecision(s) || isV2SessionRunning(s))
  ).length;
  const reported = emp.session_counts?.active ?? 0;
  return Math.max(reported, liveActive);
}

export function getEmployeePendingDecisionCount(
  emp: EmployeePost,
  sessions: WorkbenchSession[],
  pendingDecisionEmployeeIds?: Set<string>
): number {
  if (emp.work_summary) {
    return Math.max(0, emp.work_summary.pending_decision_count);
  }
  const waitingCount = sessions.filter(
    (s) => !isSessionPlaceholderHandle(s) && isSessionWaitingDecision(s)
  ).length;
  if (waitingCount > 0) return waitingCount;
  return pendingDecisionEmployeeIds?.has(emp.member_post_id) ? 1 : 0;
}

export function getEmployeeActiveTasks(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): EmployeeActiveTask[] {
  if (emp.work_summary) {
    return (emp.work_summary.active_tasks ?? []).filter(
      (t) => !isSessionSuspectStalled(t) && !isSessionPlaceholderHandle(t)
    );
  }
  return sessions
    .filter(
      (s) =>
        !isSessionSuspectStalled(s) &&
        !isSessionPlaceholderHandle(s) &&
        (isSessionWaitingDecision(s) || isV2SessionRunning(s))
    )
    .sort((a, b) => {
      const aDec = isSessionWaitingDecision(a) ? 1 : 0;
      const bDec = isSessionWaitingDecision(b) ? 1 : 0;
      if (aDec !== bDec) return bDec - aDec;
      return activityTs(b) - activityTs(a);
    })
    .map(sessionToFallbackActiveTask);
}

export function getEmployeeActiveSourceCounts(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): EmployeeWorkSourceCounts {
  if (emp.work_summary?.active_source_counts) {
    const src = emp.work_summary.active_source_counts;
    return {
      human: src.human ?? 0,
      dispatch: src.dispatch ?? 0,
      channel: src.channel ?? 0,
      schedule: src.schedule ?? 0,
      clone: src.clone ?? 0,
    };
  }
  const counts = emptyEmployeeWorkSourceCounts();
  for (const task of getEmployeeActiveTasks(emp, sessions)) {
    if (isEmployeeWorkSource(task.work_source)) {
      counts[task.work_source] += 1;
    }
  }
  return counts;
}

export function getEmployeeRunningWorkerCount(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): number {
  if (emp.work_summary) {
    return Math.max(0, emp.work_summary.running_worker_count ?? 0);
  }
  return getEmployeeActiveTasks(emp, sessions).reduce(
    (acc, t) => acc + Math.max(0, t.running_worker_count ?? 0),
    0
  );
}

export function getEmployeeLatestActivityMs(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): number {
  let maxMs = 0;
  if (emp.work_summary?.active_tasks) {
    for (const task of emp.work_summary.active_tasks) {
      if (typeof task.last_active_at === 'number' && task.last_active_at > maxMs) {
        maxMs = task.last_active_at;
      }
    }
  }
  for (const s of sessions) {
    const ts = activityTs(s);
    if (ts > maxMs) maxMs = ts;
  }
  if (emp.last_used_at) {
    const parsed = Date.parse(emp.last_used_at);
    if (Number.isFinite(parsed) && parsed > maxMs) maxMs = parsed;
  }
  return maxMs;
}

/**
 * 推导员工权威活跃质量态（EmployeeActivityState）。
 * 优先直接读取后端 `work_summary.activity_state`，严禁拿滞留 `active_session_ids` 兜底。
 */
export function getEmployeeActivityState(
  emp: EmployeePost,
  sessions: WorkbenchSession[],
  pendingDecisionEmployeeIds: Set<string>
): EmployeeActivityState {
  if (emp.work_summary && isEmployeeActivityState(emp.work_summary.activity_state)) {
    return emp.work_summary.activity_state;
  }
  const pendingDecisionCount = getEmployeePendingDecisionCount(
    emp,
    sessions,
    pendingDecisionEmployeeIds
  );
  const activeTaskCount = getEmployeeActiveSessions(emp, sessions);
  const totalSessionCount =
    getEmployeeTotalSessions(emp, sessions) || (emp.last_used_at ? 1 : 0);
  return deriveEmployeeActivityState({
    pendingDecisionCount,
    activeTaskCount,
    totalSessionCount,
  });
}

/**
 * C-1 + PM-RELEASE-20261228-OS2-MENU-CREW-L2-1:
 * 严格互斥归桶（5 档主桶 + `all` = 6 档闭环，五桶之和恒等于员工总数）：
 * decision > running > today（今日已交付） > earlier（更早待命） > zero（未用）
 */
export function classifyEmployeeBucket(
  emp: EmployeePost,
  sessions: WorkbenchSession[],
  pendingDecisionEmployeeIds: Set<string>,
  nowMs = Date.now()
): L1EmployeeBucket {
  const state = getEmployeeActivityState(emp, sessions, pendingDecisionEmployeeIds);
  if (state === 'awaiting_decision') return 'decision';
  if (state === 'running') return 'running';
  if (getEmployeeTodayDeliveredCount(emp, sessions, nowMs) > 0) return 'today';
  if (state === 'recent_active') return 'earlier';
  return 'zero';
}

/**
 * 轻量来源筛选匹配（基于后端本体 `EmployeeWorkSourceState.filter_buckets` 投影）。
 * 在有今日已交付任务时也纳入来源筛选命中，避免「今日干过活」页切来源为空。
 */
export function matchesEmployeeSourceFilter(
  emp: EmployeePost,
  sessions: WorkbenchSession[],
  sourceFilter: L1SourceFilter,
  nowMs = Date.now()
): boolean {
  if (sourceFilter === 'all') return true;
  const counts = getEmployeeActiveSourceCounts(emp, sessions);
  if (matchesEmployeeSourceCountsFilter(counts, sourceFilter)) return true;
  const todayItems = getEmployeeTodayDeliveredTasks(emp, sessions, undefined, nowMs);
  return todayItems.some((item) => matchesTaskSourceFilter(item.work_source, sourceFilter));
}

/**
 * 在启用来源筛选时，将命中该来源的任务排至前 2 条展示槽位，同时保留后端原始排序权重。
 */
export function orderActiveTasksForSourceFilter(
  tasks: readonly EmployeeActiveTask[],
  sourceFilter: L1SourceFilter
): EmployeeActiveTask[] {
  if (sourceFilter === 'all' || tasks.length <= 1) {
    return [...tasks];
  }
  const matched: EmployeeActiveTask[] = [];
  const rest: EmployeeActiveTask[] = [];
  for (const task of tasks) {
    if (matchesTaskSourceFilter(task.work_source, sourceFilter)) {
      matched.push(task);
    } else {
      rest.push(task);
    }
  }
  return [...matched, ...rest];
}

/**
 * C-1 + 6 档闭环: 计算 L1 互斥计数，严格保证 decision + running + today + earlier + zero === all。
 */
export function computeL1BucketCounts(
  employees: EmployeePost[],
  sessionsByEmployee: Map<string, WorkbenchSession[]>,
  pendingDecisionEmployeeIds: Set<string>,
  nowMs = Date.now()
): L1BucketCounts {
  const counts: L1BucketCounts = {
    all: employees.length,
    decision: 0,
    running: 0,
    today: 0,
    earlier: 0,
    recent: 0,
    zero: 0,
  };
  for (const emp of employees) {
    const bucket = classifyEmployeeBucket(
      emp,
      sessionsByEmployee.get(emp.member_post_id) ?? [],
      pendingDecisionEmployeeIds,
      nowMs
    );
    counts[bucket] += 1;
  }
  counts.recent = counts.today + counts.earlier;
  return counts;
}

/**
 * 计算顶栏脉搏、筛选条、分区抬头、卡片徽标与 Dock 共享的唯一真源统计。
 * 保证三处数字 100% 严丝合缝。
 */
export function computeOsV2PulseSummary(
  employees: EmployeePost[],
  sessionsByEmployee: Map<string, WorkbenchSession[]>,
  pendingDecisionEmployeeIds: Set<string>,
  fallbackPendingDecisions = 0
): OsV2PulseSummary {
  const counts = computeL1BucketCounts(
    employees,
    sessionsByEmployee,
    pendingDecisionEmployeeIds
  );
  const hasAnyWorkSummary = employees.some((emp) => Boolean(emp.work_summary));
  let activeTasks = 0;
  let pendingDecisions = 0;
  const activeSourceCounts = emptyEmployeeWorkSourceCounts();

  for (const emp of employees) {
    const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
    activeTasks += getEmployeeActiveSessions(emp, empSessions);
    pendingDecisions += getEmployeePendingDecisionCount(
      emp,
      empSessions,
      pendingDecisionEmployeeIds
    );
    const src = getEmployeeActiveSourceCounts(emp, empSessions);
    activeSourceCounts.human += src.human;
    activeSourceCounts.dispatch += src.dispatch;
    activeSourceCounts.channel += src.channel;
    activeSourceCounts.schedule += src.schedule;
    activeSourceCounts.clone += src.clone;
  }

  if (!hasAnyWorkSummary) {
    pendingDecisions = Math.max(pendingDecisions, fallbackPendingDecisions);
  }

  return {
    counts,
    activeEmployees: counts.decision + counts.running,
    runningEmployees: counts.running,
    awaitingDecisionEmployees: counts.decision,
    activeTasks,
    pendingDecisions,
    activeSourceCounts,
  };
}

const BUCKET_RANK: Record<L1EmployeeBucket, number> = {
  decision: 0,
  running: 1,
  today: 2,
  earlier: 3,
  zero: 4,
};

/**
 * 默认排序：待拍板 → 运转中 → 今日已交付（未读优先 + 最新交付倒序） → 更早待命倒序 → 未用沉底。
 */
export function sortEmployeesForL1(
  employees: EmployeePost[],
  sessionsByEmployee: Map<string, WorkbenchSession[]>,
  pendingDecisionEmployeeIds: Set<string>,
  viewedAtBySessionId?: Readonly<Record<string, number>>,
  nowMs = Date.now()
): EmployeePost[] {
  return [...employees].sort((a, b) => {
    const aSessions = sessionsByEmployee.get(a.member_post_id) ?? [];
    const bSessions = sessionsByEmployee.get(b.member_post_id) ?? [];
    const aBucket = classifyEmployeeBucket(a, aSessions, pendingDecisionEmployeeIds, nowMs);
    const bBucket = classifyEmployeeBucket(b, bSessions, pendingDecisionEmployeeIds, nowMs);
    const aRank = BUCKET_RANK[aBucket];
    const bRank = BUCKET_RANK[bBucket];
    if (aRank !== bRank) return aRank - bRank;

    if (aBucket === 'today' && bBucket === 'today') {
      const aToday = getEmployeeTodayDeliveredTasks(a, aSessions, viewedAtBySessionId, nowMs);
      const bToday = getEmployeeTodayDeliveredTasks(b, bSessions, viewedAtBySessionId, nowMs);
      const aUnread = aToday.some((x) => x.unread) ? 1 : 0;
      const bUnread = bToday.some((x) => x.unread) ? 1 : 0;
      if (aUnread !== bUnread) return bUnread - aUnread;
      const aLatestToday = aToday[0]?.deliveryTs ?? 0;
      const bLatestToday = bToday[0]?.deliveryTs ?? 0;
      if (aLatestToday !== bLatestToday) return bLatestToday - aLatestToday;
    }

    const aTs = getEmployeeLatestActivityMs(a, aSessions);
    const bTs = getEmployeeLatestActivityMs(b, bSessions);
    if (aTs !== bTs) return bTs - aTs;

    return a.title.localeCompare(b.title);
  });
}

/**
 * 班底视野轨只读信号投影（模块二 · 零第二真源）：
 * - 按「待拍板 → 运转中 → 今日交付」严格互斥分组；
 * - 抬头总数 `totalSignalCount` 恒等于三组之和，杜绝口径矛盾。
 */
export function buildCrewSightlineProjection(
  sortedEmployees: readonly EmployeePost[],
  sessionsByEmployee: Map<string, WorkbenchSession[]>,
  pendingDecisionEmployeeIds: Set<string>,
  viewedAtBySessionId?: Readonly<Record<string, number>>,
  nowMs = Date.now()
): CrewSightlineProjection {
  const awaiting: CrewSightlineEntry[] = [];
  const running: CrewSightlineEntry[] = [];
  const todayDelivered: CrewSightlineEntry[] = [];

  for (const emp of sortedEmployees) {
    const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
    const bucket = classifyEmployeeBucket(emp, empSessions, pendingDecisionEmployeeIds, nowMs);
    if (bucket !== 'decision' && bucket !== 'running' && bucket !== 'today') {
      continue;
    }

    const activeTasks = getEmployeeActiveTasks(emp, empSessions);
    const todayTasks = getEmployeeTodayDeliveredTasks(
      emp,
      empSessions,
      viewedAtBySessionId,
      nowMs
    );
    const pendingDecisionCount = getEmployeePendingDecisionCount(
      emp,
      empSessions,
      pendingDecisionEmployeeIds
    );
    const activeTaskCount = getEmployeeActiveSessions(emp, empSessions);
    const totalSessions = getEmployeeTotalSessions(emp, empSessions);
    const unreadTodayCount = todayTasks.filter((t) => t.unread).length;

    const sessionById = new Map<string, WorkbenchSession>();
    for (const s of empSessions) sessionById.set(s.session_id, s);

    const primaryTask =
      bucket === 'decision'
        ? activeTasks.find((t) => t.need_decision) ?? activeTasks[0] ?? null
        : bucket === 'running'
          ? activeTasks[0] ?? null
          : null;

    const primaryToday = todayTasks[0] ?? null;
    const primarySessionId = primaryTask?.session_id ?? primaryToday?.session_id ?? null;
    const primarySession = primarySessionId
      ? sessionById.get(primarySessionId) ?? primaryToday?.session ?? null
      : null;

    const subtitle = primaryTask
      ? cleanV2TextTitle(primaryTask.title, primaryTask.session_id)
      : primaryToday
        ? primaryToday.title
        : (emp.description || emp.work_scope || '').trim();

    const latestTs =
      bucket === 'today'
        ? primaryToday?.deliveryTs ?? getEmployeeLatestActivityMs(emp, empSessions)
        : Math.max(
            primaryTask?.last_active_at ?? 0,
            getEmployeeLatestActivityMs(emp, empSessions)
          );

    const entry: CrewSightlineEntry = {
      employee: emp,
      group: bucket,
      pendingDecisionCount,
      activeTaskCount,
      todayDeliveredCount: Math.max(
        todayTasks.length,
        typeof emp.work_summary?.today_delivered_count === 'number'
          ? emp.work_summary.today_delivered_count
          : 0
      ),
      unreadTodayCount,
      totalSessions,
      subtitle,
      latestTs,
      primarySessionId,
      primarySession,
      activeTasks,
      todayDelivered: todayTasks,
    };

    if (bucket === 'decision') awaiting.push(entry);
    else if (bucket === 'running') running.push(entry);
    else todayDelivered.push(entry);
  }

  return {
    awaiting,
    running,
    todayDelivered,
    totalSignalCount: awaiting.length + running.length + todayDelivered.length,
  };
}

/**
 * 新版主从架构 L2 单员工看板分流纯函数（PM-RELEASE-20261228-OS2-MENU-CREW-L2-1 模块三）：
 * - 左主舞台（眼下与今天）：待拍板（就地展开） + 运转中（0 条彻底隐藏） + 异常与中断（条件独立） + 今日已交付（未读优先 + 钟点倒序）；
 * - 右历史轻清单（昨天与更早）：按本地日期轻分组（昨天 / 近 3 天日期 / 更早），绝不混入待拍板、运转中与异常。
 */
export function partitionL2MasterDetail(
  sessions: readonly WorkbenchSession[],
  options?: {
    activeLaunchCount?: number;
    viewedAtBySessionId?: Readonly<Record<string, number>>;
    nowMs?: number;
  }
): L2MasterDetailPartition {
  const nowMs = options?.nowMs ?? Date.now();
  const todayStart = localStartOfDayMs(nowMs);
  const yesterdayStart = todayStart - 24 * 60 * 60 * 1000;
  const threeDaysAgoStart = todayStart - 3 * 24 * 60 * 60 * 1000;

  const decision: WorkbenchSession[] = [];
  const running: WorkbenchSession[] = [];
  const abnormal: WorkbenchSession[] = [];
  const stalled: WorkbenchSession[] = [];
  const todayCompletedRaw: WorkbenchSession[] = [];
  const history: WorkbenchSession[] = [];

  for (const s of sessions) {
    if (isSessionPlaceholderHandle(s)) continue;
    const life = sessionLifecycleOf(s);
    if (isSessionWaitingDecision(s) && life.key !== 'running' && life.key !== 'error') {
      decision.push(s);
    } else if (life.key === 'running') {
      running.push(s);
    } else if (life.key === 'error') {
      abnormal.push(s);
    } else if (life.key === 'waiting') {
      decision.push(s);
    } else if (life.key === 'stalled_suspect' || isSessionSuspectStalled(s)) {
      stalled.push(s);
    } else {
      const deliveryTs = getSessionDeliveryTs(s);
      if (deliveryTs >= todayStart) {
        todayCompletedRaw.push(s);
      } else {
        history.push(s);
      }
    }
  }

  decision.sort((a, b) => activityTs(b) - activityTs(a));
  running.sort((a, b) => activityTs(b) - activityTs(a));
  abnormal.sort((a, b) => activityTs(b) - activityTs(a));
  stalled.sort((a, b) => activityTs(b) - activityTs(a));
  history.sort((a, b) => getSessionDeliveryTs(b) - getSessionDeliveryTs(a));

  const todayDelivered: TodayDeliveredItem[] = todayCompletedRaw
    .map((s) => {
      const deliveryTs = getSessionDeliveryTs(s);
      return {
        session_id: s.session_id,
        title: cleanV2SessionTitle(s),
        summary: (s.digest_done || '').trim(),
        deliveryTs,
        unread: isTodayDeliveryUnread(s.session_id, deliveryTs, options?.viewedAtBySessionId),
        work_source: inferFallbackWorkSource(s),
        work_source_label: (s.work_source_label || '').trim(),
        caller_employee_title: s.caller_employee_title ?? null,
        channel_label: s.channel_label ?? null,
        schedule_name: s.schedule_name ?? null,
        clone_label: s.clone_label ?? null,
        session: s,
      };
    })
    .sort((a, b) => {
      if (a.unread !== b.unread) return a.unread ? -1 : 1;
      return b.deliveryTs - a.deliveryTs;
    });

  // 按日期轻分组：昨天 / 近 3 天内具体日期 (MM-DD) / 更早
  const groupOrder: L2HistoryGroup[] = [];
  const groupMap = new Map<string, L2HistoryGroup>();

  for (const s of history) {
    const ts = getSessionDeliveryTs(s);
    let key: string;
    let kind: L2HistoryGroup['kind'];
    let dateLabel: string;

    if (ts >= yesterdayStart && ts < todayStart) {
      key = 'yesterday';
      kind = 'yesterday';
      dateLabel = formatMonthDay(ts);
    } else if (ts >= threeDaysAgoStart && ts > 0) {
      dateLabel = formatMonthDay(ts);
      key = `date-${dateLabel}`;
      kind = 'date';
    } else {
      key = 'earlier';
      kind = 'earlier';
      dateLabel = '';
    }

    let grp = groupMap.get(key);
    if (!grp) {
      grp = { key, kind, dateLabel, sessions: [] };
      groupMap.set(key, grp);
      groupOrder.push(grp);
    }
    grp.sessions.push(s);
  }

  const hasAnyVisible =
    decision.length > 0 ||
    running.length > 0 ||
    abnormal.length > 0 ||
    stalled.length > 0 ||
    todayDelivered.length > 0 ||
    history.length > 0 ||
    (options?.activeLaunchCount ?? 0) > 0;

  return {
    decision,
    running,
    abnormal,
    stalled,
    todayDelivered,
    history,
    historyGroups: groupOrder,
    hasAnyVisible,
  };
}

/**
 * 按归属拆分全局会话：
 * - 携带显式 `employee_id` 的跨岗协同（`origin === 'worker'` 且 `work_source === 'dispatch'`）与分身（`clone`）
 *   正常归入目标员工名下，绝不再被 `origin === 'worker'` 一刀切丢弃；
 * - 仅排除 `origin === 'worker' && !employee_id` 的无岗位临时后台子 Worker（由后端汇总至父任务 `running_worker_count`）；
 * - 未归属任何数字员工的非 Worker 会话归入 `independentSessions`。
 */
export function partitionSessionsByOwnership(
  allSessions: WorkbenchSession[],
  knownEmployeeIds: Set<string>
): {
  sessionsByEmployee: Map<string, WorkbenchSession[]>;
  independentSessions: WorkbenchSession[];
} {
  const sessionsByEmployee = new Map<string, WorkbenchSession[]>();
  const independentSessions: WorkbenchSession[] = [];
  const byId = new Map<string, WorkbenchSession>();

  for (const s of allSessions) {
    byId.set(s.session_id, s);
  }

  for (const s of allSessions) {
    if (isSessionPlaceholderHandle(s)) continue;
    // 仅跳过无岗位临时后台子 Worker；携带显式 employee_id 的跨岗派单/分身必须完整保留
    if (s.origin === 'worker' && !s.employee_id) continue;

    if (s.employee_id && (knownEmployeeIds.size === 0 || knownEmployeeIds.has(s.employee_id))) {
      const list = sessionsByEmployee.get(s.employee_id);
      if (list) list.push(s);
      else sessionsByEmployee.set(s.employee_id, [s]);
      continue;
    }

    const owner = resolveSessionEmployeeOwner(s, byId);
    if (owner && (knownEmployeeIds.size === 0 || knownEmployeeIds.has(owner.employeeId))) {
      const list = sessionsByEmployee.get(owner.employeeId);
      if (list) list.push(s);
      else sessionsByEmployee.set(owner.employeeId, [s]);
    } else if (s.origin !== 'worker') {
      independentSessions.push(s);
    }
  }

  independentSessions.sort((a, b) => {
    const aRun = isV2SessionRunning(a) ? 1 : 0;
    const bRun = isV2SessionRunning(b) ? 1 : 0;
    if (aRun !== bRun) return bRun - aRun;
    return activityTs(b) - activityTs(a);
  });

  return { sessionsByEmployee, independentSessions };
}

/**
 * P1-3 + PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1: L2 空列自适应收敛与异常显性分流。
 * - 复用 1.0 `sessionLifecycleOf` 统一生命周期语义（`tool_aborted` 优先于完成态）；
 * - 凡 `key === 'error'`（含 `tool_aborted` 与普通失败）一律归入 `abnormal`（渲染在左栏下方），严禁混入 `completed`；
 * - 当存在启动占位卡（`activeLaunchCount > 0`）或存在异常会话（`abnormal.length > 0`）时，左栏「运转中/异常」区强制保持可见；
 * - 3 列有数 → `cols-3`；2 列有数 → `cols-2`；1 列有数 → `grid-expanded`（仅有已完成或待拍板时展开 3 列网格）；0 列 → `empty`。
 */
export function partitionL2Columns(
  sessions: WorkbenchSession[],
  options?: { activeLaunchCount?: number }
): L2AdaptivePartition {
  const decision: WorkbenchSession[] = [];
  const running: WorkbenchSession[] = [];
  const abnormal: WorkbenchSession[] = [];
  const completed: WorkbenchSession[] = [];

  for (const s of sessions) {
    const life = sessionLifecycleOf(s);
    if (isSessionWaitingDecision(s) && life.key !== 'running' && life.key !== 'error') {
      decision.push(s);
    } else if (life.key === 'running') {
      running.push(s);
    } else if (life.key === 'error') {
      abnormal.push(s);
    } else if (life.key === 'waiting') {
      decision.push(s);
    } else {
      completed.push(s);
    }
  }

  const hasLaunchSlots = (options?.activeLaunchCount ?? 0) > 0;
  const hasRunningColumnContent = running.length > 0 || hasLaunchSlots || abnormal.length > 0;

  const ordered: L2ColumnGroup[] = [
    { key: 'decision', sessions: decision },
    { key: 'running', sessions: running },
    { key: 'completed', sessions: completed },
  ];

  const nonEmptyColumns = ordered.filter((col) =>
    col.key === 'running' ? hasRunningColumnContent : col.sessions.length > 0
  );
  const emptyColumns = ordered
    .filter((col) => !(col.key === 'running' ? hasRunningColumnContent : col.sessions.length > 0))
    .map((col) => col.key);

  let layoutMode: L2AdaptivePartition['layoutMode'] = 'empty';
  if (nonEmptyColumns.length === 3) layoutMode = 'cols-3';
  else if (nonEmptyColumns.length === 2) layoutMode = 'cols-2';
  else if (nonEmptyColumns.length === 1) {
    // 若唯一非空列是 running 且包含启动占位卡或异常分组，使用两栏/单栈布局避免卡片被挤成 3 列窄格
    layoutMode =
      nonEmptyColumns[0].key === 'running' && (hasLaunchSlots || abnormal.length > 0)
        ? 'cols-2'
        : 'grid-expanded';
  }

  return {
    decision,
    running,
    abnormal,
    completed,
    nonEmptyColumns,
    emptyColumns,
    layoutMode,
  };
}

/**
 * C-4: 计算 L2 顶部快切条直显员工列表（始终确保当前选中员工排在最前且不超过 maxVisible）。
 */
export function computeQuickSwitcherEmployees(
  sortedEmployees: EmployeePost[],
  activeEmployeeId: string | null,
  maxVisible = 4
): EmployeePost[] {
  if (maxVisible <= 0 || sortedEmployees.length === 0) return [];
  const active = activeEmployeeId
    ? sortedEmployees.find((e) => e.member_post_id === activeEmployeeId) ?? null
    : null;
  if (!active) {
    return sortedEmployees.slice(0, maxVisible);
  }
  const rest = sortedEmployees.filter((e) => e.member_post_id !== active.member_post_id);
  return [active, ...rest].slice(0, maxVisible);
}
