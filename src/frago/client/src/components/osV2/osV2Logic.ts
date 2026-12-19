/**
 * osV2Logic — Frago OS 2.0 空间画布纯函数逻辑层。
 *
 * 严格落实蓝队 #2 工程条件与 100% 真数据铁律：
 * - C-1: L1 四组状态筛选（待拍板 / 运转中 / 近期活跃 / 零会话）严格互斥归桶，四组之和恒等于员工总数；
 * - P1-3: L2 空列自适应收敛（3 列均分 / 2 列 50:50 + 空列灰标 / 单列展开 3 列网格 / 空态）；
 * - C-4: L2 快切条宽屏直显 4 位、<=1360px 窄屏收敛至 3 位，保证当前选中员工必在直显列；
 * - P1-4: 100% 消费真实后端字段，零假进度、零假紧急度、零虚构数据。
 */

import type { EmployeePost } from '@/hooks/useEmployees';
import { activityTs, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import {
  isSessionWaitingDecision,
  resolveSessionEmployeeOwner,
} from '@/utils/employeeModalQueue';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';

export type L1EmployeeBucket = 'decision' | 'running' | 'recent' | 'zero';
export type L1EmployeeFilter = 'all' | L1EmployeeBucket;

export interface L1BucketCounts {
  all: number;
  decision: number;
  running: number;
  recent: number;
  zero: number;
}

export type L2ColumnKey = 'decision' | 'running' | 'completed';

export interface L2ColumnGroup {
  key: L2ColumnKey;
  sessions: WorkbenchSession[];
}

export interface L2AdaptivePartition {
  decision: WorkbenchSession[];
  running: WorkbenchSession[];
  completed: WorkbenchSession[];
  nonEmptyColumns: L2ColumnGroup[];
  emptyColumns: L2ColumnKey[];
  layoutMode: 'cols-3' | 'cols-2' | 'grid-expanded' | 'empty';
}

export function isV2SessionRunning(s: WorkbenchSession): boolean {
  return (
    s.status === 'running' ||
    s.lifecycle_state === 'running' ||
    s.lifecycle_state === 'queued' ||
    Boolean(s.has_running_worker)
  );
}

export function isV2SessionError(s: WorkbenchSession): boolean {
  return s.status === 'error' || s.lifecycle_state === 'error';
}

export function cleanV2SessionTitle(s: WorkbenchSession): string {
  const cleaned = stripTextQuoteBlocks(stripWebBridgeContext(s.title));
  return (cleaned || s.title || s.session_id).trim();
}

export function getEmployeeTotalSessions(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): number {
  const reported = emp.session_counts?.total ?? 0;
  return Math.max(reported, sessions.length);
}

export function getEmployeeActiveSessions(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): number {
  const liveRunning = sessions.filter(isV2SessionRunning).length;
  const reported = emp.session_counts?.active ?? emp.active_session_ids?.length ?? 0;
  return Math.max(reported, liveRunning);
}

export function getEmployeeLatestActivityMs(
  emp: EmployeePost,
  sessions: WorkbenchSession[]
): number {
  let maxMs = 0;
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
 * C-1: 严格互斥归桶。每个员工只属于一个主桶：
 * decision > running > recent > zero
 */
export function classifyEmployeeBucket(
  emp: EmployeePost,
  sessions: WorkbenchSession[],
  pendingDecisionEmployeeIds: Set<string>
): L1EmployeeBucket {
  const hasDecision =
    pendingDecisionEmployeeIds.has(emp.member_post_id) ||
    sessions.some((s) => isSessionWaitingDecision(s));
  if (hasDecision) return 'decision';

  const hasRunning =
    sessions.some(isV2SessionRunning) ||
    (emp.session_counts?.active ?? 0) > 0 ||
    (emp.active_session_ids?.length ?? 0) > 0;
  if (hasRunning) return 'running';

  const hasHistory =
    sessions.length > 0 ||
    (emp.session_counts?.total ?? 0) > 0 ||
    Boolean(emp.last_used_at);
  if (hasHistory) return 'recent';

  return 'zero';
}

/**
 * C-1: 计算 L1 互斥计数，保证 decision + running + recent + zero === all。
 */
export function computeL1BucketCounts(
  employees: EmployeePost[],
  sessionsByEmployee: Map<string, WorkbenchSession[]>,
  pendingDecisionEmployeeIds: Set<string>
): L1BucketCounts {
  const counts: L1BucketCounts = {
    all: employees.length,
    decision: 0,
    running: 0,
    recent: 0,
    zero: 0,
  };
  for (const emp of employees) {
    const bucket = classifyEmployeeBucket(
      emp,
      sessionsByEmployee.get(emp.member_post_id) ?? [],
      pendingDecisionEmployeeIds
    );
    counts[bucket] += 1;
  }
  return counts;
}

const BUCKET_RANK: Record<L1EmployeeBucket, number> = {
  decision: 0,
  running: 1,
  recent: 2,
  zero: 3,
};

/**
 * 默认排序：待拍板 → 运转中 → 最近活跃倒序 → 零会话沉底（同桶按最近活跃倒序、标题字母序）。
 */
export function sortEmployeesForL1(
  employees: EmployeePost[],
  sessionsByEmployee: Map<string, WorkbenchSession[]>,
  pendingDecisionEmployeeIds: Set<string>
): EmployeePost[] {
  return [...employees].sort((a, b) => {
    const aSessions = sessionsByEmployee.get(a.member_post_id) ?? [];
    const bSessions = sessionsByEmployee.get(b.member_post_id) ?? [];
    const aRank = BUCKET_RANK[classifyEmployeeBucket(a, aSessions, pendingDecisionEmployeeIds)];
    const bRank = BUCKET_RANK[classifyEmployeeBucket(b, bSessions, pendingDecisionEmployeeIds)];
    if (aRank !== bRank) return aRank - bRank;

    const aTs = getEmployeeLatestActivityMs(a, aSessions);
    const bTs = getEmployeeLatestActivityMs(b, bSessions);
    if (aTs !== bTs) return bTs - aTs;

    return a.title.localeCompare(b.title);
  });
}

/**
 * 从全局 workbenchSessions 提取不归属任何数字员工的独立会话（排除纯后台 worker）。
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
    if (s.origin === 'worker') continue;
    const owner = resolveSessionEmployeeOwner(s, byId);
    if (owner && (knownEmployeeIds.size === 0 || knownEmployeeIds.has(owner.employeeId))) {
      const list = sessionsByEmployee.get(owner.employeeId);
      if (list) list.push(s);
      else sessionsByEmployee.set(owner.employeeId, [s]);
    } else {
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
 * P1-3: L2 空列自适应收敛分区。
 * - 3 列有数 → `cols-3`（三等分）
 * - 2 列有数 → `cols-2`（50:50，空列顶部灰标）
 * - 1 列有数 → `grid-expanded`（单列自动展开为 3 列卡片网格，空列顶部灰标）
 * - 0 列有数 → `empty`
 */
export function partitionL2Columns(sessions: WorkbenchSession[]): L2AdaptivePartition {
  const decision: WorkbenchSession[] = [];
  const running: WorkbenchSession[] = [];
  const completed: WorkbenchSession[] = [];

  for (const s of sessions) {
    if (isSessionWaitingDecision(s)) {
      decision.push(s);
    } else if (isV2SessionRunning(s)) {
      running.push(s);
    } else {
      completed.push(s);
    }
  }

  const ordered: L2ColumnGroup[] = [
    { key: 'decision', sessions: decision },
    { key: 'running', sessions: running },
    { key: 'completed', sessions: completed },
  ];

  const nonEmptyColumns = ordered.filter((col) => col.sessions.length > 0);
  const emptyColumns = ordered.filter((col) => col.sessions.length === 0).map((col) => col.key);

  let layoutMode: L2AdaptivePartition['layoutMode'] = 'empty';
  if (nonEmptyColumns.length === 3) layoutMode = 'cols-3';
  else if (nonEmptyColumns.length === 2) layoutMode = 'cols-2';
  else if (nonEmptyColumns.length === 1) layoutMode = 'grid-expanded';

  return {
    decision,
    running,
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
