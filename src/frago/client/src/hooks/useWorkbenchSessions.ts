/**
 * useWorkbenchSessions — 会话工作台左栏的数据源。
 *
 * 拉 `GET /api/workbench/sessions`：三家（Claude Code / opencode / codex）的会话已经
 * 在核心数据层合并并按**最后一句回复的时刻**倒序，这里一个字不重排。
 *
 * 搜会话不在这里：它是全站的 ⌘K 浮窗（见 `SessionSearchPalette`），结果只摆在浮窗里，
 * 不去筛这份清单。
 *
 * 与 `/api/claude-sessions` 那条路井水不犯河水——那条背后有正在跑的会话页。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useTranslation } from 'react-i18next';

import i18n from '@/i18n';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import type { CallbackInboxSummary } from '@/types/api';
import {
  isSessionPlaceholderHandle,
  isSessionRunningProjection,
  type ChannelRolloverKind,
  type EmployeeWorkSource,
  type SessionLivenessTier,
  type SessionOrigin,
  type StalledReasonCode,
} from '@/ontology/runtime';
export { SESSION_ORIGINS, type SessionOrigin, type ChannelRolloverKind } from '@/ontology/runtime';
import type { EmployeeAvatarResolved } from '@/utils/employeeAvatar';
import { notifySessionIndexHealthHeaderHint } from './useSessionIndexHealth';
import { pageCache } from './pageCache';
import { useAutoRefresh } from './useAutoRefresh';
import { useProjectedSessionList } from './useOptimisticSessionProjection';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

/**
 * 会话属于哪一家。判定全在服务端做完，界面只负责显示。
 *
 * `coreagent` 是 frago 自己那个 agent——定时任务、待办拟稿这些活儿由它去办，起头时没人
 * 在旁边看着。它的记录形状与 Claude Code 的一模一样，单列一家是因为**来源要分得开**：
 * 跟人自己开的会话混在一起就找不着了。这一家在中栏同样能接着说话，只是它没有挂在终端
 * 里的交互界面，所以清单上不给「复制续接命令」那颗按钮。
 */
export type SessionFamily = 'claude-code' | 'opencode' | 'codex' | 'coreagent' | 'agy';

/**
 * 会话现在什么情况。四档，没有第五档。
 *
 * 判定全在服务端做完（末条是报错 → 距今 90 秒内 → 末条是 agent 回复 → 其余），界面
 * 一个字都不重判。**没有「等你决策」这一档**：会话停在等人输入时，末条记录就是 agent
 * 的那句回复，与已经答完在数据上一模一样，凑不出来。
 */
export type SessionStatus = 'running' | 'error' | 'done' | 'idle';

/**
 * 这场会话的来源通道（六值 + unknown 兜底，与后端 `frago.session.session_origin` 严格对齐）：
 * `human` / `terminal` / `web` / `worker` / `schedule` / `channel` / `unknown`。
 * 判定全在服务端完成，前端绝不通过标题正则反推来源。
 */
// SessionOrigin 已从 @/ontology/runtime 统一导出

/**
 * 这场会话作为子会话的那层关系：派活（worker）、分支（人从原会话圈一段原文分出来的，
 * 算人开的）、交接（留位）。收口只对分支有意义。判定在服务端（会话关系账）。
 */
export interface SessionRelation {
  kind: 'dispatch' | 'branch' | 'handoff' | 'clone';
  closed: boolean;
}

/** 左栏一行 = 一场会话。字段与 `record_reader.SessionCard` 逐字对齐。 */
export interface WorkbenchSession {
  session_id: string;
  family: SessionFamily;
  title: string;
  /** 引擎侧原始会话标题（未被用户自定义标题覆盖前的标题）。 */
  raw_title?: string | null;
  /** 用户在工作台自定义的会话标题。 */
  custom_title?: string | null;
  directory: string;
  /** 毫秒时间戳。 */
  created_at: number;
  /** 毫秒时间戳。会话文件最后被动过的时刻，判「还在跑吗」用它。 */
  last_active_at: number;
  /**
   * 最后一句 agent 回复是什么时候说的（毫秒时间戳）。**清单按它倒序。**
   *
   * 与上一格分开是因为两者会差很远：hook 每拦一次工具、模型每改一次标题都会推进
   * 「最后动过」，但那些都不是任何人说了话。取不到时为 null，退回上一格。
   */
  last_reply_at: number | null;
  agent_paths: string[];
  status: SessionStatus;
  /** 后端权威直接下发的运行态布尔（向后兼容旧回包缺省）。 */
  running?: boolean;
  /** 最近一件确定做完的事。取不到就是 null，界面不补占位话术。 */
  digest_done: string | null;
  /** 当前阻塞点。只有状态为报错时才有值。 */
  digest_stuck: string | null;
  /** 人自己开的，还是 frago 派出去的 worker。 */
  origin: SessionOrigin;
  /**
   * 派活的那场会话（或分支的原会话）。只有认得出来的 worker 与分支才有值。
   *
   * 左栏据此把 worker 折到派活的那一场下面。认不出父亲的 worker 仍是 worker，只是
   * 没地方可挂，另有一处收它们（见 `SessionRail`）。
   */
  parent_session_id: string | null;
  /**
   * 服务端沿父子链向上穿透平铺 worker 后解析出的权威非平铺宿主会话编号（主干/分支/交接/定时）。
   * 当中间层 worker 滑出 24h 时间窗时，前端凭此把多跳子 worker 挂回真实宿主，避免误落孤儿区。
   */
  host_session_id?: string | null;
  /**
   * 作为子会话的种类与收口没有；不是谁的子会话时为 null。分支会话也有 `parent_session_id`，
   * 所以同样折在原会话下面，但它算人开的，等你时照样挂 For you。旧服务端不给，没给就当 null。
   */
  relation?: SessionRelation | null;
  /** 同岗并发分身层级（普通会话为 0，1 层同岗分身恒为 1）。 */
  clone_depth?: number | null;
  /** 同岗并发分身业务短标签（来自 `--label`）。 */
  clone_label?: string | null;
  /**
   * 这一场此刻开在某个 tmux 会话里。左栏据此给卡片挂流光。
   *
   * 服务端只按名字 `frago-agent-<编号>` 对，飞书群、语音这类名字是业务把手的会话开着
   * 也是 false。可选是因为旧服务端不给这个字段，没给就当没开着。
   */
  in_tmux?: boolean;
  /**
   * 开着时那个 tmux 会话的名字，没开着为 null。命名规则只在服务端一处，这里不自己拼——
   * 「关闭 tmux 会话」的弹窗要把它原样摆给人看。旧服务端不给，没给就不摆。
   */
  tmux_name?: string | null;
  /**
   * 这一场此刻还活着。比 `in_tmux` 宽一格：开在 tmux 里，或者它是 CoreAgent 那一场、
   * 常驻进程还在。
   *
   * **这是会话详情页要不要持续跟住这场会话的判据**（取 `isSessionAlive`，别自己写）。
   * 从前的判据只有「开在 tmux 里」，而 CoreAgent 不跑在 tmux 里，于是它这一场既不建
   * 实时推送、兜底轮询又在静默 15 分钟后自己关掉，页面永久停在发出那句话的那一刻。
   *
   * 左栏那道流光**不看这个**：它说的是"终端还开着"，CoreAgent 没有终端。
   */
  alive?: boolean;
  /**
   * 这一场归在「本机管理」（定时任务、待办拟稿、命令审计）组下。
   * 左栏日常清单默认不把这类机器自发孤例混入主干；从 Timeline 捡回今日时仍可显式放入。
   */
  local_ops?: boolean;
  /**
   * 由「员工（Employees）」入口发起时对应的岗位编号（如 `stock`）。
   * 左栏会话卡据此在卡片顶部渲染员工专属色带与员工名称，普通会话为 null 或缺省。
   */
  employee_id?: string | null;
  /**
   * 员工岗位的展示名称（如 `Stock 投研与策略专员`）。服务端联表补齐；旧数据缺省时回退到 `employee_id`。
   */
  employee_title?: string | null;
  /**
   * 员工岗位配置的双色系颜色名（如 `amber` / `ocean`）。服务端联表补齐；缺省时按 `employee_id` 确定性回退。
   */
  employee_color?: string | null;
  /**
   * 员工当前解析后的头像状态（确定性默认 Micah / 内置 Micah / 安全上传栅格图 + 损坏回退）。
   */
  employee_avatar?: EmployeeAvatarResolved | null;
  /** 跨岗调用（invoke / ask）时的调用方员工编号（仅跨岗调用会话有值）。 */
  caller_employee_id?: string | null;
  /** 跨岗调用（invoke / ask）时的调用方员工展示名称（用于按员工筛选视图渲染「来自 <调用方>」）。 */
  caller_employee_title?: string | null;
  /** 该会话存在尚未送达或投递中的异步回调（服务端下发）。 */
  callback_queued?: boolean;
  /** 该会话待消化的异步回执收件箱摘要（服务端下发，只读聚合）。 */
  callback_inbox?: CallbackInboxSummary | null;
  /** 该会话派发了后台 Worker 且仍有子任务处于 pending / running。 */
  has_running_worker?: boolean;
  /** 该会话此刻是否真正存在需要人类拍板的未决事项（服务端收敛判定）。 */
  need_decision?: boolean;
  /** 历史已停用底座归档会话只读标记（服务端下发，前端据此温和拦截续发并隐藏续接命令）。 */
  read_only?: boolean;
  /** 只读原因结构化枚举（如 `kernel_disabled`）。 */
  read_only_reason_code?: string | null;
  /** 本体 awaiting_input 下的等待原因只读投影（如 end_turn / pending_decision_card / needs_input）。 */
  waiting_reason?: string | null;
  /** 本体六态生命周期（queued | running | awaiting_input | completed | error | cancelled）。 */
  lifecycle_state?:
    | 'queued'
    | 'running'
    | 'awaiting_input'
    | 'completed'
    | 'error'
    | 'cancelled'
    | string
    | null;
  /** 末条归一化记录类型（tool.call / agent.think / user.say / agent.say 等，只读派生）。 */
  last_kind?: string | null;
  /** 工具调用中途异常中止未返回结果（只读派生信号，本体 lifecycle_state 仍为 error）。 */
  tool_aborted?: boolean;
  /** 异常中断说明（如 process_terminated_mid_turn 或阻塞摘要）。 */
  abort_reason?: string | null;
  /** 后端权威本体 EmployeeWorkSourceState 枚举值（human | dispatch | channel | schedule | clone）。 */
  work_source?: EmployeeWorkSource | null;
  /** 后端统一下发的普通人可读工作来源短标（你安排的 / 来自 <调用方> / 飞书群 / 定时巡检 / 分身）。 */
  work_source_label?: string | null;
  /** 外部渠道人类可读名称（如 飞书群 / 飞书私聊），非渠道会话为 null。 */
  channel_label?: string | null;
  /** 关联的定时排程 ID（如 sch_03a9a743）。 */
  schedule_id?: string | null;
  /** 关联的定时排程名称。 */
  schedule_name?: string | null;
  /** 仅对无岗位后台子 Worker（origin=worker 且 employee_id=null）沿父链追溯命中的归属员工 ID。 */
  attributed_employee_id?: string | null;
  /** 无岗位后台子 Worker 追溯命中的归属员工父会话 ID。 */
  attributed_parent_session_id?: string | null;
  /** 该会话名下正在运行的无岗位后台子 Worker 数（含多层嵌套去重）。 */
  running_worker_count?: number;
  /** 该会话派出的正在运行的跨岗协同子会话数。 */
  running_collab_count?: number;
  /** 该会话的派遣账本单调修订水标（PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1）。 */
  dispatch_rev?: number;
  /** 该会话当前真正在执行中的活跃派遣数（仅 pending / running，不含已完工待回传回执 delivering）。 */
  running_dispatch_count?: number;
  /** 外部消息通道稳定归组对话标识（非渠道会话为 null，PM-SPEC-20261225-SESSION-AVATAR-CHANNEL-FOLD）。 */
  channel_conv_key?: string | null;
  /** 外部消息通道换代整数代次 1..N（非渠道会话为 null）。 */
  channel_generation?: number | null;
  /** 切入本代的渠道换代方式（auto | manual_handoff | manual_new，G1 或非渠道为 null）。 */
  channel_rollover_kind?: ChannelRolloverKind | null;
  /** 切入本代的换代原因受控枚举码（仅用于前端本地化悬停说明映射，严禁裸露在界面）。 */
  channel_rollover_reason?: string | null;
  /** 后端权威活性分层（PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1）。 */
  liveness_tier?: SessionLivenessTier | null;
  /** 疑似停滞原因受控枚举码（仅展示边界映射双语人话）。 */
  stalled_reason_code?: StalledReasonCode | null;
  /** 停滞起始毫秒时间戳。 */
  stalled_since_ms?: number | null;
  /** 后端权威静默秒数。 */
  silent_seconds?: number | null;
  /** 是否为非派发占位句柄（严格排除出运行中与今日列表）。 */
  is_placeholder_handle?: boolean | null;
  /** 是否允许发起服务端二次活体核实归档。 */
  can_reconcile_close?: boolean | null;
}

/**
 * 这场会话此刻还活着吗——会话详情页要不要持续跟住它，看这一条。
 *
 * 服务端给的 `alive` 是权威。旧服务端不给这个字段，退回只认 `in_tmux`：那正是从前的口径，
 * CoreAgent 会退化成"死的"，不会比没这一版更差。
 *
 * 判据为什么必须宽到 CoreAgent：详情页两条取数通道共用它——服务端照它决定盯不盯记录文件
 * （实时推送），页面照它决定要不要持续取增量（兜底轮询）。CoreAgent 被误判成死的，两条
 * 一起失效，页面就停在原地等人刷新。
 */
export function isSessionAlive(session: WorkbenchSession): boolean {
  return session.alive ?? session.in_tmux === true;
}

/**
 * 这场会话该按哪个时刻摆、显示哪个时刻。
 *
 * 先看最后一句回复，取不到才退回文件最后动过的时刻。服务端排序用的是同一条判据——
 * 界面显示的时刻必须跟排序用的是同一个，否则清单看起来就是乱的。
 */
export function activityTs(session: WorkbenchSession): number {
  return session.last_reply_at ?? session.last_active_at;
}

/**
 * 家族名与状态名摆的是**词表里的键**，不是字。
 *
 * 这两张表是模块级常量，模块加载时 `t()` 还没有语言上下文；在这里直接把字取出来，会
 * 把它锁死在开局那一种语言上——人切到另一种语言，左栏的「在跑」「已完成」一个字都不动。
 * 所以这里只存键，取字的那一下由用到它的组件在渲染时做（见 `useWorkbenchLabels`）。
 */
export const FAMILY_LABEL_KEY: Record<SessionFamily, string> = {
  'claude-code': 'workbench.family.claude-code',
  opencode: 'workbench.family.opencode',
  codex: 'workbench.family.codex',
  coreagent: 'workbench.family.coreagent',
  agy: 'workbench.family.agy',
};

export const STATUS_LABEL_KEY: Record<SessionStatus, string> = {
  running: 'workbench.status.running',
  error: 'workbench.status.error',
  done: 'workbench.status.done',
  idle: 'workbench.status.idle',
};

/**
 * 把上面那两张键表取成字。**取字这一下必须发生在渲染里。**
 *
 * 用这个 hook 的组件跟着 i18next 的语言重渲染，人在设置里换一次语言，左栏的状态名与
 * 家族名当场就变，不用刷新页面。家族名认不出时原样返回——服务端将来多接一家，界面上
 * 至少还看得见它叫什么，而不是一片空白。
 */
export function useWorkbenchLabels() {
  const { t } = useTranslation();
  return useMemo(
    () => ({
      statusLabel: (status: SessionStatus) => t(STATUS_LABEL_KEY[status]),
      familyLabel: (family: string) => {
        const key = FAMILY_LABEL_KEY[family as SessionFamily];
        return key ? t(key) : family;
      },
    }),
    [t]
  );
}

/**
 * 左栏的筛选只剩两档：「For you」与「全部」。
 *
 * 人来清单要知道的是哪几场有 agent 停在输入框前等他，不是每场处在哪个状态——Running /
 * Done / Idle / Error 四档随第四轮原型一起退场。「For you」挂不挂由 `useForYou` 从终端
 * 读，所以筛选要由调用方把那份判定交进来（`isForYou`）。
 */
export type ListFilter = 'for-you' | 'all';

export type ListCounts = Record<ListFilter, number>;

/**
 * 左栏的口径：**逐场看过去 24 小时内有没有真正动过**。
 *
 * 「真正动过」只认四件事：
 * - 它**自己**的最后一句真回复在过去 24 小时内（`last_reply_at`，服务端已跳过心跳与簿记）；
 * - 过去 24 小时内刚建、还没说过话（`last_reply_at` 为空、`created_at` 在过去 24 小时内）；
 * - 此刻在跑（`status === 'running'`，文件近 90 秒内还在动）；
 * - 人今天从 timeline 捡回来的（`pickedToday`）。
 *
 * **NEVER 用 `last_active_at` 判今天**：hook 每拦一次工具、模型每改一次标题都会推进文件
 * 修改时刻，旧会话可能被后台蹭了无数次。
 *
 * **三条不再放行的旧路**（2026-10-19 主人报缺陷后收紧）：
 * - **置顶不再豁免**：置顶只决定今天这批里的次序，不再把旧会话拉进来；
 * - **父子不连坐**：父会话在窗口内说过话，不代表它几天前派出去的 worker 有数据；
 *   子会话要和任何一场一样，自己满足上面四条之一；
 * - **tmux 开着不算**：终端挂着不等于有回复，`alive` 不再是留下理由。
 *
 * 这四条都指「这一场自己的数据」。要在左栏看到更早的旧会话，用 timeline 把它捡到今天。
 */
const EMPTY_PICKED: ReadonlySet<string> = new Set();

export const TODAY_WINDOW_MS = 24 * 60 * 60 * 1000;

/** 过去 24 小时窗口的起点（毫秒）。按滚动 24 小时而非自然日零点截断，避免一到 0 点会话全部消失。 */
export function startOfToday(now: number = Date.now()): number {
  return now - TODAY_WINDOW_MS;
}

/**
 * 构建会话家族树（主会话 + 分支会话 + 各自的 worker 会话）的父子映射。
 *
 * 一个会话与它的 branched 会话、worker 会话共同构建了完整上下文，属于同一个整体。
 */
function buildSessionFamilyGraph(sessions: WorkbenchSession[]) {
  const byId = new Map<string, WorkbenchSession>();
  for (const s of sessions) {
    if (!byId.has(s.session_id)) byId.set(s.session_id, s);
  }
  const parentOf = new Map<string, string>();
  const kidsOf = new Map<string, string[]>();
  for (const s of byId.values()) {
    const p = s.parent_session_id;
    if (!p || p === s.session_id || !byId.has(p)) continue;
    parentOf.set(s.session_id, p);
    const list = kidsOf.get(p);
    if (list) list.push(s.session_id);
    else kidsOf.set(p, [s.session_id]);
  }
  return { byId, parentOf, kidsOf };
}

function findGroupRoot(id: string, parentOf: Map<string, string>): string {
  let cur = id;
  const seen = new Set<string>([cur]);
  while (parentOf.has(cur)) {
    const next = parentOf.get(cur)!;
    if (seen.has(next)) break;
    seen.add(next);
    cur = next;
  }
  return cur;
}

function collectSubtreeIds(root: string, kidsOf: Map<string, string[]>): string[] {
  const out: string[] = [];
  const queue: string[] = [root];
  const seen = new Set<string>();
  while (queue.length > 0) {
    const cur = queue.shift()!;
    if (seen.has(cur)) continue;
    seen.add(cur);
    out.push(cur);
    for (const child of kidsOf.get(cur) ?? []) {
      if (!seen.has(child)) queue.push(child);
    }
  }
  return out;
}

/**
 * 获取某场会话所属完整上下文组（主会话 + 所有分支会话 + 所有 worker 会话）的全部会话编号。
 */
export function getSessionGroupIds(
  sessions: WorkbenchSession[],
  sessionId: string
): string[] {
  if (!sessionId) return [];
  const { byId, parentOf, kidsOf } = buildSessionFamilyGraph(sessions);
  if (!byId.has(sessionId)) return [sessionId];
  const root = findGroupRoot(sessionId, parentOf);
  return collectSubtreeIds(root, kidsOf);
}

/**
 * 将一组种子会话编号扩展为它们各自所属完整上下文组的全部会话编号集合。
 *
 * 任何一方（主会话、branched 会话或 worker 会话）被添加到 Today，整组成员一起进入 Today。
 */
export function expandSessionGroupIds(
  sessions: WorkbenchSession[],
  seedIds: Iterable<string>
): Set<string> {
  const seeds = Array.from(seedIds).filter(Boolean);
  if (!seeds.length) return new Set();
  const { byId, parentOf, kidsOf } = buildSessionFamilyGraph(sessions);
  const out = new Set<string>();
  const visitedRoots = new Set<string>();
  for (const id of seeds) {
    out.add(id);
    if (!byId.has(id)) continue;
    const root = findGroupRoot(id, parentOf);
    if (visitedRoots.has(root)) continue;
    visitedRoots.add(root);
    for (const memberId of collectSubtreeIds(root, kidsOf)) {
      out.add(memberId);
    }
  }
  return out;
}

export function withinToday(
  sessions: WorkbenchSession[],
  pickedToday: ReadonlySet<string> = EMPTY_PICKED,
  now: number = Date.now(),
  isForYou: (sessionId: string) => boolean = () => false
): WorkbenchSession[] {
  const floor = startOfToday(now);
  const pickedGroupIds = expandSessionGroupIds(sessions, pickedToday);
  const byId = new Map(sessions.map((s) => [s.session_id, s]));
  const localOpsIds = new Set(
    sessions.filter((s) => s.local_ops).map((s) => s.session_id)
  );
  const isFlatWorker = (node: WorkbenchSession | undefined): boolean =>
    node?.origin === 'worker' &&
    node?.relation?.kind !== 'branch' &&
    node?.relation?.kind !== 'handoff' &&
    node?.relation?.kind !== 'clone' &&
    !(node?.clone_depth && node.clone_depth >= 1);

  const baseKeepIds = new Set<string>();
  for (const s of sessions) {
    if (isSessionPlaceholderHandle(s)) continue;
    if (pickedGroupIds.has(s.session_id)) {
      baseKeepIds.add(s.session_id);
      continue;
    }
    if (s.local_ops) continue;
    if (s.parent_session_id && localOpsIds.has(s.parent_session_id)) continue;
    const repliedToday = s.last_reply_at !== null && s.last_reply_at >= floor;
    const bornToday = s.last_reply_at === null && s.created_at >= floor;
    // 终端正停在输入提示符等人（isForYou 为真）时，这场会话不可能同时"正在跑新一轮"。
    // 统一走 isSessionRunningProjection，严禁把 suspect_stalled 或占位句柄误算作今日运行中。
    const runningToday =
      isSessionRunningProjection(s) && s.last_active_at >= floor && !isForYou(s.session_id);
    if (repliedToday || bornToday || runningToday) {
      baseKeepIds.add(s.session_id);
    }
  }

  // 对齐后端 24h 窗口家族扩展：当某条平铺 worker 在 24h 内活跃（例如 5 天前派出的任务延迟回调
  // 今日唤醒旧子会话），若其真实非平铺宿主（主干/分支/交接/定时）已滑出 24h 窗口但仍在 sessions 中，
  // 只保留该最小宿主锚点（不连带拉入宿主的其它陈年子孙），避免该 worker 失去宿主落入孤儿分组。
  const hostAnchorIds = new Set<string>();
  for (const sid of baseKeepIds) {
    const s = byId.get(sid);
    if (!s || !isFlatWorker(s)) continue;
    let cur = s.parent_session_id;
    const seen = new Set<string>([s.session_id]);
    let anchorId: string | null = null;
    while (cur && !seen.has(cur)) {
      seen.add(cur);
      const node = byId.get(cur);
      if (!node) break;
      if (!isFlatWorker(node)) {
        anchorId = cur;
        break;
      }
      cur = node.parent_session_id;
    }
    if (!anchorId && s.host_session_id && s.host_session_id !== s.session_id) {
      const hostNode = byId.get(s.host_session_id);
      if (hostNode && !isFlatWorker(hostNode)) {
        anchorId = s.host_session_id;
      }
    }
    if (anchorId && !baseKeepIds.has(anchorId)) {
      const anchor = byId.get(anchorId);
      if (anchor && !anchor.local_ops) {
        hostAnchorIds.add(anchorId);
      }
    }
  }

  return sessions.filter((s) => baseKeepIds.has(s.session_id) || hostAnchorIds.has(s.session_id));
}

/**
 * 按会话编号去重，保留第一次出现的那一行。
 *
 * opencode 的记录会在清单里同时出现两份（原始与加工副本），2026-10-19 实测 4060 行
 * 里 110 行是重复的。同一场在左栏摆两张卡、在时间轴上算两条，都是假的；服务端没有
 * 合并之前，界面这边先按编号收一道。
 */
export function dedupeSessions(sessions: WorkbenchSession[]): WorkbenchSession[] {
  const seen = new Set<string>();
  const out: WorkbenchSession[] = [];
  for (const s of sessions) {
    if (seen.has(s.session_id)) continue;
    seen.add(s.session_id);
    out.push(s);
  }
  return out;
}

/**
 * 左栏隔多久自己去取一次清单。
 *
 * 一趟是把本机全部会话档案的元信息扫一遍，秒级；15 秒一趟在"看得出在跑"和"别把
 * 机器扫忙"之间。页面被藏起来时这个定时器不发请求（见 `useAutoRefresh`）。
 */
export const SESSION_REFRESH_MS = 15_000;
/** 默认首屏与定时轮询只拉过去 24 小时窗口，历史全量仅在打开时间轴时按需加载。 */
export const DEFAULT_WINDOW_HOURS = 24;

export interface WorkbenchSessionsOptions {
  /** 当前选中的会话编号（如直接从 URL 打开历史会话时，确保服务端轻量窗口也带上它）。 */
  selectedId?: string | null;
}

export interface WorkbenchSessionsState {
  sessions: WorkbenchSession[];
  /** 未经乐观/实时投影叠加的原始后端会话快照列表（供统一实时投影层二次对齐与去抖使用）。 */
  rawSessions?: WorkbenchSession[];
  /**
   * 今天这一道之后、For you / 全部档位之前的清单。
   *
   * 置顶区要用它：置顶仍是一块自己说了算的区域，不跟档位走，但**必须跟今天走**——
   * 从前的置顶区从整份清单里取，29 场置顶里有 22 场是几天前的，首屏看起来跟没筛一样
   * （2026-10-19 主人报的缺陷）。
   */
  todaySessions: WorkbenchSession[];
  /** 过滤后的清单，左栏实际渲染的就是它。 */
  visible: WorkbenchSession[];
  /** 本机累计会话总数（服务端通过 `X-Frago-Total-Sessions` 下发，旧服务端回退到 `sessions.length`）。 */
  totalCount?: number;
  /** 是否已按需拉取过全量历史（供时间轴使用）。 */
  hasFullHistory?: boolean;
  /** 是否正在按需拉取全量历史。 */
  loadingHistory?: boolean;
  /** 按需拉取全量历史会话（打开时间轴时调用）。 */
  loadFullHistory?: () => Promise<void>;
  loading: boolean;
  error: string | null;
  filter: ListFilter;
  setFilter: (value: ListFilter) => void;
  /**
   * 两档各有几场。全是已经发生的绝对数，没有分母。
   *
   * 计数按**今天这一道之后、档位筛选之前**算：筛掉的那一档也要报出真实条数。
   */
  counts: ListCounts;
  reload: () => Promise<void>;
  /** 原地更新单场会话的标题（人类编辑或 AI 生成后立刻刷新左栏与页头，不等下一趟轮询）。 */
  setSessionTitle?: (sessionId: string, title: string) => void;
}

export interface FetchWorkbenchSessionsOptions {
  /** 传入正数时走服务端时间窗口轻列表；传 `null` 或不传时拉全量历史。 */
  windowHours?: number | null;
  /** 窗口模式下必须一并带回的会话编号（如今天捡回的旧会话、URL 直达的选中会话）。 */
  includeIds?: Iterable<string>;
}

interface WorkbenchSessionsPayload {
  sessions: WorkbenchSession[];
  totalCount: number | null;
}

function buildWorkbenchSessionsUrl(options: FetchWorkbenchSessionsOptions = {}): string {
  const params = new URLSearchParams();
  if (typeof options.windowHours === 'number' && options.windowHours > 0) {
    params.set('window_hours', String(options.windowHours));
  }
  if (options.includeIds) {
    const ids = Array.from(new Set(Array.from(options.includeIds).filter(Boolean))).sort();
    if (ids.length > 0) {
      params.set('include_ids', ids.join(','));
    }
  }
  const qs = params.toString();
  return qs ? `${API_BASE_URL}/api/workbench/sessions?${qs}` : `${API_BASE_URL}/api/workbench/sessions`;
}

/** 同 URL 在途请求单飞合并，避免页面刷新或多组件同时触发重复扫描。 */
const inFlightSessionRequests = new Map<string, Promise<WorkbenchSessionsPayload>>();

async function fetchWorkbenchSessionsWithMeta(
  options: FetchWorkbenchSessionsOptions = {}
): Promise<WorkbenchSessionsPayload> {
  const url = buildWorkbenchSessionsUrl(options);
  const existing = inFlightSessionRequests.get(url);
  if (existing) return existing;

  const req = (async () => {
    const res = await fetch(url);
    if (!res.ok) {
      throw new Error(i18n.t('workbench.errors.sessionsFetchFailed', { status: res.status }));
    }
    const totalHeader = res.headers?.get?.('X-Frago-Total-Sessions');
    const parsedTotal = totalHeader ? Number.parseInt(totalHeader, 10) : Number.NaN;
    const indexHealthStatusHeader = res.headers?.get?.('X-Frago-Index-Health-Status');
    notifySessionIndexHealthHeaderHint(indexHealthStatusHeader);
    const data = (await res.json()) as WorkbenchSession[];
    return {
      sessions: data,
      totalCount: Number.isFinite(parsedTotal) ? parsedTotal : null,
    };
  })().finally(() => {
    if (inFlightSessionRequests.get(url) === req) {
      inFlightSessionRequests.delete(url);
    }
  });

  inFlightSessionRequests.set(url, req);
  return req;
}

export async function fetchWorkbenchSessions(
  options: FetchWorkbenchSessionsOptions = {}
): Promise<WorkbenchSession[]> {
  const payload = await fetchWorkbenchSessionsWithMeta(options);
  return payload.sessions;
}

/**
 * 把最新窗口数据合并进已加载的全量历史，保持最新状态且不丢失已拉取的历史会话。
 *
 * 排序口径必须与服务端核心层（`record_reader.sort_key`）一致：按 `created_at` 倒序，
 * 同刻按 `session_id` 倒序，避免全量加载后被定时轮询重排成按最后活动时间跳动。
 */
function mergeWindowIntoFull(
  prev: WorkbenchSession[],
  recent: WorkbenchSession[]
): WorkbenchSession[] {
  const byId = new Map<string, WorkbenchSession>();
  for (const s of recent) {
    if (!byId.has(s.session_id)) byId.set(s.session_id, s);
  }
  const merged: WorkbenchSession[] = [...byId.values()];
  for (const s of prev) {
    if (!byId.has(s.session_id)) {
      byId.set(s.session_id, s);
      merged.push(s);
    }
  }
  merged.sort((a, b) => {
    if (b.created_at !== a.created_at) return b.created_at - a.created_at;
    if (b.session_id === a.session_id) return 0;
    return b.session_id > a.session_id ? 1 : -1;
  });
  return merged;
}

interface PrefetchedSessionsWindow {
  __frago_prefetched__?: {
    sessions: WorkbenchSession[] | null;
    totalCount?: number | null;
    fetchedAt: number | null;
    windowHours?: number | null;
    promise?: Promise<{ sessions: WorkbenchSession[]; totalCount?: number | null } | null> | null;
  };
}

/**
 * 最近一次拿到手的清单（见 `pageCache`）。
 *
 * 回来时若从头开局，开局那一趟读到的还会是网页刚打开时预取的那份——可能是几小时前的，
 * 那之后新开的会话一场都不在。所以回来时摆上次那份，同时立刻安静地重取一趟。
 */
const lastSessions = pageCache<WorkbenchSession[]>();
const lastTotalCount = pageCache<number>();
const lastFullHistoryLoaded = pageCache<boolean>();

export function useWorkbenchSessions(
  isForYou: (sessionId: string) => boolean = () => false,
  pickedToday: ReadonlySet<string> = EMPTY_PICKED,
  options: WorkbenchSessionsOptions = {}
): WorkbenchSessionsState {
  const selectedId = options.selectedId ?? null;
  const [sessions, setSessionsState] = useState<WorkbenchSession[]>(() =>
    dedupeSessions(lastSessions.get() ?? [])
  );
  const [totalCount, setTotalCountState] = useState<number | null>(() => lastTotalCount.get());
  const [hasFullHistory, setHasFullHistory] = useState<boolean>(
    () => lastFullHistoryLoaded.get() === true
  );
  const [loadingHistory, setLoadingHistory] = useState(false);
  const hasFullHistoryRef = useRef(hasFullHistory);
  hasFullHistoryRef.current = hasFullHistory;
  /** 本地标题写入代次：拦截在改名/星标生成前已发出、之后才返回的在途列表请求把新标题盖回旧值。 */
  const titlePatchSeqRef = useRef(0);
  const titlePatchesRef = useRef<Map<string, { seq: number; title: string }>>(new Map());

  const setSessions = useCallback(
    (
      next: WorkbenchSession[],
      nextTotal?: number | null,
      mergeWithExisting = false,
      fetchedAtTitleSeq = titlePatchSeqRef.current
    ) => {
      // 服务端会把 opencode 的同一场回两行；按编号收一道，左栏与时间轴都只认一场。
      let unique = dedupeSessions(next);
      if (titlePatchesRef.current.size > 0) {
        if (titlePatchSeqRef.current > fetchedAtTitleSeq) {
          unique = unique.map((s) => {
            const patch = titlePatchesRef.current.get(s.session_id);
            if (!patch || patch.seq <= fetchedAtTitleSeq) return s;
            if (s.title === patch.title && s.custom_title === patch.title) return s;
            return {
              ...s,
              raw_title: s.raw_title ?? s.title,
              custom_title: patch.title,
              title: patch.title,
            };
          });
        }
        // 已晚于该次标题写入发起的新鲜响应到达后，清理已追平的本地保护记录
        for (const [sid, patch] of titlePatchesRef.current.entries()) {
          if (patch.seq <= fetchedAtTitleSeq) {
            titlePatchesRef.current.delete(sid);
          }
        }
      }
      setSessionsState((prev) => {
        const finalList =
          mergeWithExisting && prev.length > 0 ? mergeWindowIntoFull(prev, unique) : unique;
        lastSessions.set(finalList);
        // 同步全局会话运行态与回执摘要至 L1 统一状态层（Gate 4 会话列表通道切流）
        useSessionLedgerStore.getState().applySessionListSummaries(finalList);
        return finalList;
      });
      if (typeof nextTotal === 'number' && Number.isFinite(nextTotal)) {
        lastTotalCount.set(nextTotal);
        setTotalCountState(nextTotal);
      }
    },
    []
  );
  const setSessionTitle = useCallback((sessionId: string, title: string) => {
    titlePatchSeqRef.current += 1;
    titlePatchesRef.current.set(sessionId, { seq: titlePatchSeqRef.current, title });
    setSessionsState((prev) => {
      const next = prev.map((s) =>
        s.session_id === sessionId
          ? { ...s, raw_title: s.raw_title ?? s.title, custom_title: title, title }
          : s
      );
      lastSessions.set(next);
      return next;
    });
  }, []);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<ListFilter>('all');

  const extraIncludeIds = useMemo(() => {
    const ids = new Set<string>();
    for (const id of pickedToday) {
      if (id) ids.add(id);
    }
    if (selectedId) ids.add(selectedId);
    return ids;
  }, [pickedToday, selectedId]);
  const extraIncludeIdsRef = useRef(extraIncludeIds);
  extraIncludeIdsRef.current = extraIncludeIds;

  /**
   * 消费 HTML 阶段内联发起的预取请求：
   * - 若结果已到达，直接采用；
   * - 若预取请求仍在路上，直接复用同一条在途 Promise，绝不重发第二次请求。
   */
  const consumePrefetch = useCallback(async (): Promise<boolean> => {
    const w = window as unknown as PrefetchedSessionsWindow;
    const prefetched = w.__frago_prefetched__;
    if (!prefetched) return false;
    if (prefetched.sessions?.length) {
      setSessions(prefetched.sessions, prefetched.totalCount ?? null, false, 0);
      return true;
    }
    if (prefetched.promise) {
      setLoading(true);
      try {
        const resolved = await prefetched.promise;
        if (resolved?.sessions?.length) {
          setSessions(resolved.sessions, resolved.totalCount ?? null, false, 0);
          setError(null);
          return true;
        }
      } finally {
        setLoading(false);
      }
    }
    return false;
  }, [setSessions]);

  /**
   * 取清单。`silent` 决定这一趟要不要把「装载中」举起来。
   *
   * 定时那几趟必须是安静的：`loading` 一举起来，左栏整片会换成骨架屏，每 15 秒闪一
   * 次白，比清单旧还难用。人自己按刷新、或者开局第一趟才该看得见在装。
   */
  const load = useCallback(
    async (silent: boolean) => {
      if (!silent) setLoading(true);
      const seqAtStart = titlePatchSeqRef.current;
      try {
        const payload = await fetchWorkbenchSessionsWithMeta({
          windowHours: DEFAULT_WINDOW_HOURS,
          includeIds: extraIncludeIdsRef.current,
        });
        setSessions(payload.sessions, payload.totalCount, hasFullHistoryRef.current, seqAtStart);
        setError(null);
      } catch (e) {
        // 取不到就说取不到，但**手上那份清单留着**——定时重取偶尔失手时把整片清单
        // 换成一句错误，代价远大于让人多看一句提示。
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [setSessions]
  );

  const loadFullHistory = useCallback(async () => {
    setLoadingHistory(true);
    const seqAtStart = titlePatchSeqRef.current;
    try {
      const payload = await fetchWorkbenchSessionsWithMeta({ windowHours: null });
      lastFullHistoryLoaded.set(true);
      setHasFullHistory(true);
      setSessions(payload.sessions, payload.totalCount ?? payload.sessions.length, false, seqAtStart);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoadingHistory(false);
    }
  }, [setSessions]);

  const reload = useCallback(() => load(false), [load]);

  /**
   * 清单会自己变新。
   *
   * 左栏这份清单的价值全在「现在什么情况」——哪场在跑、哪场刚报错。挂载时取一次
   * 就不动的话，人在旁边跑着 agent，界面上那场永远停在"在跑"或者根本没出现，而
   * 它看起来跟刚取回的一模一样，没有任何迹象说明这是旧的。
   *
   * 预取那一份只免掉开局第一趟，此后照常按时重取。
   */
  const firstRun = useRef(true);

  useAutoRefresh(
    async () => {
      if (firstRun.current) {
        firstRun.current = false;
        // 这个网页里已经拿到过清单（切去别的菜单又回来）：上次那份已经摆着，安静重取即可。
        // NEVER 再读预取那份——它停在网页刚打开的那一刻。
        if (lastSessions.get()) {
          await load(true);
          return;
        }
        // 复用 HTML 预取（已到或仍在途中），避免刷新瞬间发出两次相同请求。
        if (await consumePrefetch()) return;
        // 开局手上什么都没有，这一趟该看得见在装。
        await load(false);
        return;
      }
      await load(true);
    },
    { intervalMs: SESSION_REFRESH_MS }
  );

  // 当用户通过 URL 直达历史会话或从时间轴捡回旧会话、而当前轻量列表中尚无该会话时，静默补拉一次。
  const missingIncludeKey = useMemo(() => {
    if (hasFullHistory || sessions.length === 0 || extraIncludeIds.size === 0) return '';
    const present = new Set(sessions.map((s) => s.session_id));
    const missing = Array.from(extraIncludeIds)
      .filter((id) => !present.has(id))
      .sort();
    return missing.join(',');
  }, [hasFullHistory, sessions, extraIncludeIds]);

  const lastRequestedMissingRef = useRef<string>('');
  useEffect(() => {
    if (!missingIncludeKey || missingIncludeKey === lastRequestedMissingRef.current) return;
    lastRequestedMissingRef.current = missingIncludeKey;
    void load(true);
  }, [missingIncludeKey, load]);

  // 轻本体只读乐观态展示投影：不改 raw sessions 与账本水标，仅在读取边界投影在途/刚落盘交互态
  const projectedSessions = useProjectedSessionList(sessions);

  /**
   * 今天这一道，判据全在 `withinToday` 里（见它的注释）。
   *
   * `Date.now()` 每趟渲染现取：会话清单每 15 秒自己重取一次，按过去 24 小时滚动窗口筛，
   * 跨过零点不会断崖清空。捡回来的名单由页面那一层持有（见 `useSessionToday`）。
   */
  const inToday = useMemo(
    () => withinToday(projectedSessions, pickedToday, Date.now(), isForYou),
    [projectedSessions, pickedToday, isForYou]
  );

  const counts = useMemo<ListCounts>(
    () => ({
      all: inToday.length,
      'for-you': inToday.filter((s) => isForYou(s.session_id)).length,
    }),
    [inToday, isForYou]
  );

  const visible = useMemo(
    () => (filter === 'all' ? inToday : inToday.filter((s) => isForYou(s.session_id))),
    [inToday, filter, isForYou]
  );

  return {
    sessions: projectedSessions,
    rawSessions: sessions,
    todaySessions: inToday,
    visible,
    totalCount: totalCount ?? projectedSessions.length,
    hasFullHistory,
    loadingHistory,
    loadFullHistory,
    loading,
    error,
    filter,
    setFilter,
    counts,
    reload,
    setSessionTitle,
  };
}
