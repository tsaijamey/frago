/**
 * employeeModalQueue — 多员工交互浮窗 FIFO 排队状态机与本体触发判定引擎。
 *
 * 严格守本体边界（PM-RELEASE-20261204-EMPLOYEE-GRID-MODAL-FIX-1）：
 * 1. 仅当「员工任务」或其派出的「关联 Worker 任务」尾部存在真正的未决决策卡（`stop_card`）时才允许入队：
 *    - `stop_card`：必须是**最后一个与 stop 相关的未决交互卡**（会话停驻等待人类拍板时对应的最后一张卡，
 *      其后无人类回复、无新的 agent.say 正文或新工具调用覆盖停驻态；历史旧卡绝不入队）；
 *    - 普通 Markdown Mermaid 流程图块与纯展示图片网格（`image-grid`）绝不触发决策浮窗。
 * 2. 多员工同时触发时按 FIFO 排队，同一时刻仅展示队首大浮窗；
 * 3. 默认 120 秒（2 分钟）倒计时，每条最多自动超时重排 1 次（`EMQ_MAX_TIMEOUT_REQUEUE = 1`），
 *    全员超时一轮仍未决策即自动收起至顶部胶囊并轻提示，严禁死循环；
 * 4. 用户做出决策后立即移出队列并停表，但**绝不自动关闭窗口**；必须等窗口关闭后才弹出下一位。
 */

import { repliesAfter } from '@/hooks/useDecisionCards';
import { isLifecycleStopRecord, type WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import {
  parseDecisionBlock,
  parseUiComponentOutput,
  splitTrailingBlock,
  type DecisionBlock,
  type Yaml,
} from '@/utils/decisionBlock';

export const EMQ_DEFAULT_DURATION_SEC = 120;
export const EMQ_MAX_TIMEOUT_REQUEUE = 1;
export const EMQ_RING_R = 7.2;
export const EMQ_RING_C = Number((2 * Math.PI * EMQ_RING_R).toFixed(3));

export type EmployeeModalTriggerKind = 'stop_card';

export interface EmployeeModalQueueItem {
  /** 唯一稳定 ID（`sessionId::recordId::triggerKind`），用于去重与已决策屏蔽。 */
  id: string;
  employeeId: string;
  sessionId: string;
  sessionTitle: string;
  recordId: string;
  sourceType: 'employee' | 'worker';
  workerTaskTitle?: string;
  triggerKind: EmployeeModalTriggerKind;
  /** 仅 `stop_card` 有效：严格标识为最后一个与 stop 相关的交互卡。 */
  isLastStopCard: boolean;
  /** `stop_card` 载荷 */
  decisionBlock?: DecisionBlock;
  title: string;
  description: string;
  requeuedCount: number;
  enqueuedAt: number;
}

export interface SessionEmployeeOwner {
  employeeId: string;
  sourceType: 'employee' | 'worker';
  workerTaskTitle?: string;
}

/**
 * 沿 `parent_session_id` / `host_session_id` 血缘链解析一条会话归属的员工岗位。
 * 最多向上追溯 8 跳（与服务端员工血缘判定对齐），区分员工主任务与关联 Worker 任务。
 */
export function resolveSessionEmployeeOwner(
  session: WorkbenchSession,
  byId: Map<string, WorkbenchSession>
): SessionEmployeeOwner | null {
  if (session.employee_id) {
    return {
      employeeId: session.employee_id,
      sourceType: session.origin === 'worker' ? 'worker' : 'employee',
      workerTaskTitle: session.origin === 'worker' ? session.title : undefined,
    };
  }

  let cur: WorkbenchSession | undefined = session;
  const seen = new Set<string>([session.session_id]);
  for (let hop = 0; hop < 8; hop += 1) {
    const nextId = cur?.parent_session_id || cur?.host_session_id;
    if (!nextId || seen.has(nextId)) break;
    seen.add(nextId);
    const parent = byId.get(nextId);
    if (!parent) break;
    if (parent.employee_id) {
      return {
        employeeId: parent.employee_id,
        sourceType: 'worker',
        workerTaskTitle: session.title,
      };
    }
    cur = parent;
  }

  return null;
}

const MERMAID_FENCE_RE = /```mermaid[ \t]*\r?\n([\s\S]*?)```/gi;

/** 提取 Markdown 正文中所有非空 Mermaid 代码块（优先返回最后一个）。 */
export function extractLastMermaidBlock(text: string): string | null {
  if (!text || !text.includes('```mermaid')) return null;
  MERMAID_FENCE_RE.lastIndex = 0;
  let last: string | null = null;
  let match: RegExpExecArray | null = MERMAID_FENCE_RE.exec(text);
  while (match !== null) {
    const code = (match[1] ?? '').trim();
    if (code) last = code;
    match = MERMAID_FENCE_RE.exec(text);
  }
  return last;
}

/** 判断某条记录是否会打破先前交互卡的「停驻尾态」（新对话正文或新工具调用）。 */
function breaksStopTail(record: WorkbenchRecord): boolean {
  if (record.agent_path.length > 0) return false;
  if (isLifecycleStopRecord(record)) return false;
  if (record.kind === 'agent.say' || record.kind === 'tool.call' || record.kind === 'user.say') {
    return true;
  }
  return false;
}

function recordBodyText(record: WorkbenchRecord): string {
  const p = record.payload;
  if (typeof p.text === 'string') return p.text;
  if (typeof p.body === 'string') return p.body;
  return '';
}

export interface ExtractTriggerOptions {
  session: WorkbenchSession;
  owner: SessionEmployeeOwner;
  records: WorkbenchRecord[];
  yaml: Yaml | null;
}

/**
 * 严格按本体边界从会话尾部记录中提取允许触发大浮窗的条目。
 *
 * 规则（PM-RELEASE-20261204-EMPLOYEE-GRID-MODAL-FIX-1）：
 * - 仅查最后一个未决交互卡（`agent.say` 尾部的 `answer-needed-by-human` 或 `tool.result` 的 `decision-card`）：
 *   - 若已被人类回复（在 `repliesAfter` 中），忽略；
 *   - 若其后出现了新的 `agent.say` / `tool.call`（说明不是最后一个与 stop 相关的交互卡），严禁触发；
 * - 普通 Markdown Mermaid 代码块与纯展示图片网格（`image-grid`）绝不触发决策浮窗。
 */
export function extractModalTriggerFromRecords({
  session,
  owner,
  records,
  yaml,
}: ExtractTriggerOptions): EmployeeModalQueueItem | null {
  if (!records.length) return null;

  const replies = repliesAfter(records);

  // 1. 从尾向前找最后一个交互卡宿主记录，并确保它位于停驻尾态（其后无新 agent.say / tool.call）
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const r = records[i];
    if (r.agent_path.length > 0) continue;

    // 已经过了人类回复，更早的卡片都是历史旧卡，绝不触发
    if (r.kind === 'user.say') break;

    let decisionBlock: DecisionBlock | null = null;
    if (r.kind === 'tool.result' && r.payload.status !== 'error') {
      const body = recordBodyText(r);
      const parsed = parseUiComponentOutput(body);
      if (parsed?.ok) {
        decisionBlock = parsed.block;
      }
    } else if (r.kind === 'agent.say') {
      const text = recordBodyText(r);
      const trailing = splitTrailingBlock(text);
      if (trailing && yaml) {
        const parsed = parseDecisionBlock(trailing.raw, yaml);
        if (parsed.ok) {
          decisionBlock = parsed.block;
        }
      }
    }

    if (decisionBlock) {
      if (replies.has(r.id)) return null;
      // 检查该卡片之后是否还有打破停驻态的新工具调用或新回复
      let tailBroken = false;
      for (let j = i + 1; j < records.length; j += 1) {
        if (breaksStopTail(records[j])) {
          tailBroken = true;
          break;
        }
      }
      if (tailBroken) return null;

      return {
        id: `${session.session_id}::${r.id}::stop_card`,
        employeeId: owner.employeeId,
        sessionId: session.session_id,
        sessionTitle: session.title,
        recordId: r.id,
        sourceType: owner.sourceType,
        workerTaskTitle: owner.workerTaskTitle,
        triggerKind: 'stop_card',
        isLastStopCard: true,
        decisionBlock,
        title: decisionBlock.question,
        description: decisionBlock.why || '',
        requeuedCount: 0,
        enqueuedAt: r.ts || Date.now(),
      };
    }
  }

  return null;
}

/** 严格入队守卫：仅最后一个 stop 相关的交互卡允许入队；同 ID 不重复入队。 */
export function enqueueModalItem(
  queue: EmployeeModalQueueItem[],
  item: EmployeeModalQueueItem
): EmployeeModalQueueItem[] {
  if (!item.employeeId) return queue;
  if (item.triggerKind !== 'stop_card' || !item.isLastStopCard) {
    return queue;
  }
  if (queue.some((q) => q.id === item.id)) {
    return queue;
  }
  return [...queue, item];
}

/** 判定队列中所有条目是否均已达到超时重排上限（用于终止无限轮播死循环）。 */
export function hasExhaustedTimeoutRound(
  queue: EmployeeModalQueueItem[],
  maxRequeue = EMQ_MAX_TIMEOUT_REQUEUE
): boolean {
  return queue.length > 0 && queue.every((item) => (item.requeuedCount || 0) >= maxRequeue);
}

export function removeModalItem(
  queue: EmployeeModalQueueItem[],
  itemId: string
): EmployeeModalQueueItem[] {
  return queue.filter((q) => q.id !== itemId);
}

/** 按会话 ID 移除队列中所有失效条目（无匹配时保持原引用避免多余重渲染）。 */
export function removeModalItemsBySession(
  queue: EmployeeModalQueueItem[],
  sessionId: string
): EmployeeModalQueueItem[] {
  if (!queue.some((q) => q.sessionId === sessionId)) return queue;
  return queue.filter((q) => q.sessionId !== sessionId);
}

/**
 * 判定一条会话当前是否处于「已停稳、等待人类拍板」状态（全站唯一布尔真源口径）。
 *
 * 1. 先排除全部运转中及存在活跃后台子任务/跨岗协同的会话（与 `isV2SessionRunning` 保持同一口径）；
 * 2. 待拍板严格以服务端 `need_decision === true` 为唯一布尔真源，严禁将普通对话回合收尾的
 *    `lifecycle_state === 'awaiting_input'`（如 `waiting_reason === 'end_turn'`）误判为待拍板。
 */
export function isSessionWaitingDecision(session: WorkbenchSession): boolean {
  if (
    session.status === 'running' ||
    session.lifecycle_state === 'running' ||
    session.lifecycle_state === 'queued' ||
    Boolean(session.has_running_worker) ||
    (session.running_worker_count ?? 0) > 0 ||
    (session.running_collab_count ?? 0) > 0
  ) {
    return false;
  }
  return session.need_decision === true;
}

/** 将指定条目移至队尾并递增 `requeuedCount`。 */
export function requeueItemToTail(
  queue: EmployeeModalQueueItem[],
  itemId: string
): EmployeeModalQueueItem[] {
  const idx = queue.findIndex((q) => q.id === itemId);
  if (idx === -1) return queue;
  const moved: EmployeeModalQueueItem = {
    ...queue[idx],
    requeuedCount: (queue[idx].requeuedCount || 0) + 1,
  };
  return [...queue.slice(0, idx), ...queue.slice(idx + 1), moved];
}

/** 将某员工的队列条目提前至队首，供卡片左上角「待拍板」徽标点击优先检视。 */
export function promoteEmployeeToHead(
  queue: EmployeeModalQueueItem[],
  employeeId: string
): EmployeeModalQueueItem[] {
  const idx = queue.findIndex((q) => q.employeeId === employeeId);
  if (idx <= 0) return queue;
  const picked = queue[idx];
  return [picked, ...queue.slice(0, idx), ...queue.slice(idx + 1)];
}

export interface CountdownRingSnapshot {
  remSec: number;
  ratio: number;
  dashOffset: number;
  isUrgent: boolean;
  formattedTime: string;
}

export function formatCountdownMmSs(sec: number): string {
  const clamped = Math.max(0, Math.floor(sec));
  const m = Math.floor(clamped / 60);
  const s = clamped % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export function computeCountdownRing(
  remainingMs: number,
  durationSec: number,
  decided: boolean
): CountdownRingSnapshot {
  const totalMs = Math.max(1000, durationSec * 1000);
  const remMs = decided ? totalMs : Math.max(0, Math.min(totalMs, remainingMs));
  const remSec = decided ? durationSec : Math.max(0, Math.ceil(remMs / 1000));
  const ratio = decided ? 1 : Math.max(0, Math.min(1, remMs / totalMs));
  const dashOffset = Number(((1 - ratio) * EMQ_RING_C).toFixed(3));
  const urgentThreshold = durationSec <= 15 ? 3 : 20;
  const isUrgent = !decided && remSec <= urgentThreshold;
  return {
    remSec,
    ratio,
    dashOffset,
    isUrgent,
    formattedTime: formatCountdownMmSs(remSec),
  };
}
