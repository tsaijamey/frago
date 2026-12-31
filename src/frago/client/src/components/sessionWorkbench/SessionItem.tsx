/**
 * SessionItem — 左栏清单里的一张会话卡（#2 两行极简结构 + #9 三态正交渲染）。
 *
 * 左侧固定 24×24px 头像列（员工会话为 EmployeeAvatar + 8.5px 状态角标；非员工会话为 DefaultSessionAvatar 中性对话圆章 + 8.5px 状态角标）：
 * | 行 | 内容 |
 * |---|---|
 * | `.si-r1` | 单行标题（CSS 省略 + title 悬停）+ `.pin`（若置顶）+ 悬停 `...` 菜单 |
 * | `.si-r2` | 员工名 / 分支标识 · 最高优先级活跃状态（Waiting decision / Callback / Running / For you / 时间；异常态静默退回列表历史态，不再展示红字/红点）|
 */

import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, Pin } from 'lucide-react';
import i18n from '@/i18n';
import EmployeeAvatar, {
  DefaultSessionAvatar,
  type AvatarStatusBadge,
} from '@/components/employees/EmployeeAvatar';
import { formatClock } from './RecordCard';
import { activityTs, type SessionFamily, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { keepTail, type ForYouInfo } from '@/hooks/useForYou';
import { getCachedDisabledHarnesses } from '@/hooks/useAgentClients';
import { isHarnessDisabled } from '@/ontology/readonlyProjection';
import {
  canReconcileStalledSession,
  isSessionRunningProjection,
  isSessionSuspectStalled,
  normalizeChannelRolloverKind,
  normalizeStalledReasonCode,
} from '@/ontology/runtime';
import { formatChannelGenerationHint } from '@/utils/channelRollover';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';
import { LiveBorder } from '@/components/ui/LiveEdge';
import SessionMenu from './SessionMenu';
import type { DeleteSessionResult } from './DeleteSessionButton';

/** 各会话内核对应的程序图标（CoreAgent 采用 frago 图标）。 */
export const FAMILY_ICON: Record<SessionFamily, { src: string; label: string }> = {
  'claude-code': { src: '/icons/claude-code.svg', label: 'Claude Code' },
  codex: { src: '/icons/codex.svg', label: 'Codex' },
  opencode: { src: '/icons/opencode.svg', label: 'OpenCode' },
  agy: { src: '/icons/antigravity.png', label: 'Antigravity' },
  coreagent: { src: '/icons/coreagent.png', label: 'CoreAgent' },
};

/** 选中：整张卡用品牌绿淡底加品牌绿整圈细描边与微阴影，与中性灰下沉组容器拉开清晰层级，不用单边条。 */
const SELECTED = 'bg-[var(--sel-bg)] [box-shadow:inset_0_0_0_1px_var(--sel-border),var(--sel-shadow)]';

/** 路径里有空格、引号这类字符时裹一层单引号，否则粘进终端会被拆成两个参数。 */
export function shellArg(value: string): string {
  return /^[A-Za-z0-9_\-./~:@%+=,]+$/.test(value) ? value : `'${value.replace(/'/g, `'\\''`)}'`;
}

/**
 * 在终端里接着这一场说话的那条命令 —— 复制按钮给的就是它。
 *
 * 每一家只认自己那一种写法：claude 是 `--resume <编号>`，codex 是 `resume <编号>`，
 * opencode 是 `-s <编号>`，antigravity 是 `--conversation <编号>`。四条都与 frago 起这些
 * 会话时用的续接命令同一个写法（见各家 driver 的 `_launch`），只是不带自动化用的那几个
 * 免确认开关——人自己在终端里跑，该问的还是要问。
 *
 * **每一家都显式列出，没有兜底分支。** 从前这里是 `switch` 的 default 兜住一切，于是每接
 * 一家新内核就复制出 claude 的命令一次：CoreAgent 那回是 `claude --resume core_…`，
 * antigravity 这回落进同一条分支。那个编号在 claude 的档案里根本不存在，粘到终端里 claude
 * 会拿它当新编号开一场空白会话，人以为自己接上了原来那场。
 *
 * 现在列不全就不出按钮（返回 null），**NEVER 猜**。`family` 是联合类型，新增内核时
 * TypeScript 会在这里报「并非所有代码路径都有返回值」，逼着人补一条——比事后发现复制错了强。
 *
 * **CoreAgent 那条必须带上当初的工作目录，不能照抄 claude 那一种。** 它的会话记录按工作
 * 目录分开放（`~/.frago/coreagent/sessions/<目录名>/<编号>.jsonl`），`--resume` 只在当初那
 * 个目录下找得到：换个目录跑，frago-core 不报错，静默开一场空白会话，还在新目录下用同一个
 * 编号另写一份记录。编号拿得到、目录拿不到时返回 null 不出按钮——少了目录的续接命令正是上
 * 面那种会骗人的。它与另外几家还有一处不同：claude 那些进的是交互界面，CoreAgent 一轮就是
 * 一个进程，不给 `-p` 就从标准输入读这一轮要说的话（打完按 Ctrl-D）。
 *
 * 一家返回 null、按钮不长出来：
 *
 * - **antigravity 有命令，但复制出来只够一半用。** 续接必须在**原来那个工作目录**里跑才
 *   接得回同一场（目录记在它的摘要库 `workspace_uris`，见 `server/services/session_send.py`
 *   的 agy 分支）；终端里直接粘会落在当前目录，接不到原来那场。这里仍给出命令本身，用的人
 *   需自己 `cd` 过去——与其余三家「在哪儿粘都行」不同，故这条注释留个记号。
 */
export function resumeCommand(
  session: WorkbenchSession,
  disabledHarnesses?: readonly string[]
): string | null {
  if (session.read_only) {
    return null;
  }
  const effectiveDisabled = disabledHarnesses ?? getCachedDisabledHarnesses();
  if (isHarnessDisabled(session.family, effectiveDisabled)) {
    return null;
  }
  switch (session.family) {
    case 'claude-code':
      return `claude --resume ${session.session_id}`;
    case 'opencode':
      return `opencode -s ${session.session_id}`;
    case 'codex':
      return `codex resume ${session.session_id}`;
    case 'agy':
      return `agy --conversation ${session.session_id}`;
    case 'coreagent':
      return session.directory
        ? `frago-core --resume ${session.session_id} --cwd ${shellArg(session.directory)}`
        : null;
  }
}

/**
 * 相对时刻。取字走 i18next 实例而不是 `useTranslation`——这是个纯函数，不是组件。
 *
 * 取字发生在**调用那一刻**（也就是渲染那一刻），所以它拿到的永远是当下这一种语言；
 * 调它的那张卡自己订阅了语言变化，换语言时整行重算，不用刷新页面。
 */
export function relativeTime(ts: number, now: number = Date.now()): string {
  if (!ts) return '';
  const delta = Math.max(0, now - ts);
  const minute = 60_000;
  if (delta < minute) return i18n.t('workbench.rail.justNow');
  if (delta < 60 * minute) {
    return i18n.t('workbench.rail.minutesAgo', { n: Math.floor(delta / minute) });
  }
  if (delta < 24 * 60 * minute) {
    return i18n.t('workbench.rail.hoursAgo', { n: Math.floor(delta / (60 * minute)) });
  }
  const days = Math.floor(delta / (24 * 60 * minute));
  if (days < 30) return i18n.t('workbench.rail.daysAgo', { n: days });
  const d = new Date(ts);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(
    d.getDate()
  ).padStart(2, '0')}`;
}

/**
 * 过了多久，不带「ago」：「just now」「5 min」「3 h」「2 d」，一个月以上写日期。
 *
 * 清单第一行的时间只剩这一种写法。For you 那几场它就是「停了多久」，其余是「多久前说的
 * 最后一句」——两种读法都不需要「ago」来撑。
 */
export function shortAge(ts: number, now: number = Date.now()): string {
  if (!ts) return '';
  const delta = Math.max(0, now - ts);
  const minute = 60_000;
  if (delta < minute) return i18n.t('workbench.rail.ageNow');
  if (delta < 60 * minute) return i18n.t('workbench.rail.ageMin', { n: Math.floor(delta / minute) });
  if (delta < 24 * 60 * minute) {
    return i18n.t('workbench.rail.ageHour', { n: Math.floor(delta / (60 * minute)) });
  }
  const days = Math.floor(delta / (24 * 60 * minute));
  if (days < 30) return i18n.t('workbench.rail.ageDay', { n: days });
  const d = new Date(ts);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(
    d.getDate()
  ).padStart(2, '0')}`;
}

/**
 * 「For you」标签。所有 For you 长一个样：品牌绿淡底绿字，与 Send 同色系——它标的是人要做
 * 的决定（主人 09-29 定）。从前按问句 / 选项 / 出错 / 决策卡加重成告警橙、悬停说原因，
 * 第五轮一并删掉。
 */
export function ForYouChip({ testid = 'for-you-chip' }: { testid?: string } = {}) {
  const { t } = useTranslation();
  return (
    <span
      data-testid={testid}
      className="inline-flex shrink-0 items-center rounded-[5px] bg-accent-primary-10 px-1.5 text-[11px] font-medium leading-[17px] text-accent-primary"
    >
      {t('workbench.forYou.label')}
    </span>
  );
}

/** 本地先挂的「Sending」：话刚出门，不等清单那 15 秒一刷。 */
export function SendingChip() {
  const { t } = useTranslation();
  return (
    <span
      data-testid="sending-chip"
      className="inline-flex shrink-0 items-center gap-1 rounded-[5px] border border-border-color px-1.5 text-[11px] leading-[15px] text-text-muted"
    >
      <Loader2 size={10} className="animate-spin" />
      {t('workbench.forYou.sending')}
    </span>
  );
}

/** 话已进会话、agent 接手了：中性圆点加字，不用绿（这一屏的绿只给 Send 与 For you）。 */
export function AgentOnItChip() {
  const { t } = useTranslation();
  return (
    <span
      data-testid="agent-on-it-chip"
      className="inline-flex shrink-0 items-center gap-1 text-[11px] font-medium leading-[17px] text-text-secondary"
    >
      <span aria-hidden className="h-1.5 w-1.5 rounded-full bg-text-muted" />
      {t('workbench.forYou.agentOnIt')}
    </span>
  );
}

/** 7 类会话出身源（与原型 ORIGIN_MAP 1:1 对应，含路线 A 同岗分身 clone）。 */
export type SessionOriginKey = 'human' | 'employee' | 'clone' | 'worker' | 'schedule' | 'pair' | 'hook';

/** 7 态生命周期（含 Top-1 独立停滞态 stalled_suspect，严格不混入 running 或 completed/idle）。 */
export type SessionLifecycleKey =
  | 'waiting'
  | 'callback'
  | 'error'
  | 'running'
  | 'stalled_suspect'
  | 'idle'
  | 'completed';

export const ORIGIN_LABEL: Record<SessionOriginKey, string> = {
  human: 'Direct',
  employee: 'Employee',
  clone: 'Clone',
  worker: 'Worker',
  schedule: 'Cron',
  pair: 'Pair',
  hook: 'Hook',
};

type SessionMetaExtra = WorkbenchSession & {
  callback_queued?: boolean;
  has_running_worker?: boolean;
  need_decision?: boolean;
  need?: unknown;
  lifecycle?: SessionLifecycleKey;
  status?: WorkbenchSession['status'] | 'error';
};

export function sessionOriginOf(session: WorkbenchSession): SessionOriginKey {
  const origin = session.origin;
  // 严格采信服务端结构化真源，彻底废除靠标题正则（/schedule|定时任务/i 等）猜测 Cron/Pair/Hook 来源
  if (origin === 'schedule' || Boolean(session.schedule_id) || Boolean(session.local_ops)) {
    return 'schedule';
  }
  if (session.relation?.kind === 'clone' || (session.clone_depth ?? 0) >= 1) {
    return 'clone';
  }
  if (
    origin === 'worker' ||
    Boolean(
      session.parent_session_id &&
        session.relation?.kind !== 'branch' &&
        session.relation?.kind !== 'handoff'
    )
  ) {
    return 'worker';
  }
  if (session.employee_id) return 'employee';
  return 'human';
}

export function sessionLifecycleOf(
  session: WorkbenchSession,
  opts: {
    forYou?: ForYouInfo | null;
    sending?: boolean;
    agentOnIt?: boolean;
    hasDecisionCard?: boolean;
    callbackQueued?: boolean;
    hasRunningWorker?: boolean;
  } = {}
): { key: SessionLifecycleKey; label: string; aborted?: boolean } {
  const meta = session as SessionMetaExtra;
  const ontoState =
    typeof meta.lifecycle_state === 'string' ? meta.lifecycle_state.toLowerCase() : '';
  // 1. 当前轮次正在发送/接手/运行中（含子任务、跨岗协同或活跃派遣在跑）：全站收口至唯一 isSessionRunningProjection
  if (
    isSessionRunningProjection({
      ...session,
      sending: opts.sending,
      agentOnIt: opts.agentOnIt,
      hasRunningWorkerOverride: opts.hasRunningWorker,
    })
  ) {
    return { key: 'running', label: 'Running' };
  }
  // 2a. 工具调用中途异常中断（未返回结果）→ 显式 error + aborted，严禁被 done/idle 掩盖
  if (meta.tool_aborted === true) {
    return { key: 'error', label: 'Aborted (incomplete)', aborted: true };
  }
  // 2b. 明确以错误收场且当前未在跑 → Error
  if (
    meta.status === 'error' ||
    (ontoState === 'error' && session.status !== 'done')
  ) {
    return { key: 'error', label: 'Error' };
  }
  // 3. 等待人类决策（Tier 2）→ Waiting decision（严格高于 Tier 3 异步回调回执）
  // #9 真源铁律：只认真实交互决策卡或服务端 need_decision === true，绝不把无卡片的 For you 折成 Waiting decision。
  if (
    opts.hasDecisionCard ||
    meta.need ||
    meta.need_decision === true
  ) {
    return { key: 'waiting', label: 'Waiting decision' };
  }
  // 3b. 本体 awaiting_input（无决策卡、且非 For you / 非服务端明确 need_decision === false / 非普通回合收尾 end_turn）→ 严禁折叠为 Completed / Idle
  if (
    !isSessionSuspectStalled(session) &&
    ontoState === 'awaiting_input' &&
    !opts.forYou &&
    meta.need_decision !== false &&
    meta.waiting_reason !== 'end_turn'
  ) {
    return { key: 'waiting', label: 'Awaiting input' };
  }
  // 3.5. 后端权威判定为疑似停滞（suspect_stalled）：位于本地瞬态与真实待拍板之下、真实 running 与 completed/idle 之外
  if (isSessionSuspectStalled(session)) {
    return { key: 'stalled_suspect', label: 'Suspect stalled' };
  }
  // 4. 排队等待投递的异步回调（Tier 3）→ Callback queued
  if (
    opts.callbackQueued ||
    meta.callback_queued ||
    (session.callback_inbox?.count ?? 0) > 0 ||
    meta.lifecycle === 'callback'
  ) {
    return { key: 'callback', label: 'Callback queued' };
  }
  if (session.status === 'done' || ontoState === 'completed') {
    return { key: 'completed', label: 'Completed' };
  }
  return { key: 'idle', label: 'Idle' };
}

/**
 * 卡片第二行的预览。For you 那几场取收尾原话（tmux 清单的 `closing_text`，已截开头留结尾，
 * 有合法卡片时是卡片的问题）；其余取会话清单的 `digest_done`——它是最近一条回复的**开头**
 * 一段，服务端还没出「回复结尾」字段之前先用它，照样截开头留结尾，去掉开头的 Markdown
 * 标题符号。有卡片的换成卡片的问题。都没有返回空串，由卡片写「No reply from the agent yet」。
 */
export function previewOf(
  session: WorkbenchSession,
  forYou: ForYouInfo | null,
  card: string | null = null
): string {
  if (forYou?.words) return stripTextQuoteBlocks(stripWebBridgeContext(forYou.words));
  const text = card ?? session.digest_done ?? '';
  return keepTail(
    stripTextQuoteBlocks(stripWebBridgeContext(text)).replace(/^\s*#{1,6}\s+/, '')
  );
}

/** #9 三态分流纯判定：仅当会话非等待拍板、非运行、非出错、非待回传且终端停在待输入态时，属于「待你处理 (For you)」。 */
export function isForYouSession(
  lifeKey: SessionLifecycleKey,
  forYou: ForYouInfo | null | undefined
): boolean {
  return (
    Boolean(forYou) &&
    lifeKey !== 'waiting' &&
    lifeKey !== 'running' &&
    lifeKey !== 'error' &&
    lifeKey !== 'callback' &&
    lifeKey !== 'stalled_suspect'
  );
}

/** 将疑似停滞会话的静默时长与受控原因枚举格式化为纯双语大白话摘要（零工程黑话）。 */
export function formatStalledMetaText(
  session: WorkbenchSession,
  t: (key: string, opts?: Record<string, unknown>) => string
): string {
  const parts: string[] = [];
  const silentSec =
    typeof session.silent_seconds === 'number' &&
    Number.isFinite(session.silent_seconds) &&
    session.silent_seconds > 0
      ? Math.floor(session.silent_seconds)
      : null;

  if (silentSec !== null) {
    const hours = Math.floor(silentSec / 3600);
    if (hours >= 48) {
      parts.push(t('workbench.stalled.silentDays', { days: Math.floor(hours / 24) }));
    } else if (hours >= 1) {
      parts.push(t('workbench.stalled.silentHours', { hours }));
    } else {
      parts.push(
        t('workbench.stalled.silentMinutes', { minutes: Math.max(1, Math.floor(silentSec / 60)) })
      );
    }
  }

  const reasonCode = normalizeStalledReasonCode(session.stalled_reason_code);
  parts.push(
    t(
      reasonCode
        ? `workbench.stalled.reason.${reasonCode}`
        : 'workbench.stalled.reason.fallback'
    )
  );
  return parts.join(' · ');
}

function MaybeLiveCard({
  live,
  selected,
  children,
}: {
  live: boolean;
  selected?: boolean;
  children: ReactNode;
}) {
  return live ? (
    <LiveBorder selected={selected}>
      {children}
    </LiveBorder>
  ) : (
    <>{children}</>
  );
}

export default function SessionItem({
  session,
  selected,
  copied,
  pinned = false,
  inPinnedGroup = false,
  forYou = null,
  sending = false,
  agentOnIt = false,
  inTmux = false,
  card = null,
  callbackQueued = false,
  callbackCount = 0,
  hasRunningWorker = false,
  busyTurn = false,
  nested = false,
  branchCard = false,
  isBranch = false,
  isHandoffPrev = false,
  isChannelMain = false,
  liftedChannel = false,
  channelPrevCount = 0,
  channelGenOpen = false,
  onToggleChannelGen,
  isChannelGenChild = false,
  channelGenNumber = null,
  isStalledRow = false,
  reconcilingStalled = false,
  onReconcileStalled,
  employeeFilterActive = false,
  runningCloneCount = 0,
  live = false,
  onSelect,
  onCopy,
  onTogglePin,
  pickedToday = false,
  onRemoveToday,
  onToggleEmployeeFilter,
  onStopped,
  onDeleted,
}: {
  session: WorkbenchSession;
  selected: boolean;
  copied: boolean;
  pinned?: boolean;
  inPinnedGroup?: boolean;
  inBranchGroup?: boolean;
  forYou?: ForYouInfo | null;
  sending?: boolean;
  agentOnIt?: boolean;
  inTmux?: boolean;
  card?: string | null;
  callbackQueued?: boolean;
  callbackCount?: number;
  hasRunningWorker?: boolean;
  busyTurn?: boolean;
  nested?: boolean;
  branchCard?: boolean;
  branchRoot?: boolean;
  branchOf?: { id: string; title: string | null } | null;
  workerCount?: number;
  workersExpanded?: boolean;
  /** #2 平铺分支轻缩进标记（padding-left: 20px）。 */
  isBranch?: boolean;
  /** 事项 B：桌面/终端手动交接已交棒前代行（挂在最新接棒主卡下方，1px 纵导轨 + 「已交棒」轻标）。 */
  isHandoffPrev?: boolean;
  /** 事项 B：外部消息通道对话主行（最新活跃代顶格加粗）。 */
  isChannelMain?: boolean;
  /** 事项 B：置顶或筛选直展时提升的通道主行（次行显示带细描边的来源芯片）。 */
  liftedChannel?: boolean;
  /** 事项 B：该外部对话可展开的前序历史换代数量（>0 时在次行尾渲染「前序 N ▸」胶囊）。 */
  channelPrevCount?: number;
  /** 事项 B：前序换代抽屉当前是否展开。 */
  channelGenOpen?: boolean;
  /** 事项 B：切换前序换代抽屉（不触发行选中）。 */
  onToggleChannelGen?: () => void;
  /** 事项 B：前序换代抽屉内的历史代子行（#4 → #1 倒序）。 */
  isChannelGenChild?: boolean;
  /** 事项 B：历史代子行显示的代次号（如 4）。 */
  channelGenNumber?: number | null;
  /** Top-1：处于底部「待核实停滞」折叠组中的停滞行（柔和琥珀灰态 + 行尾单飞「标记已结束」）。 */
  isStalledRow?: boolean;
  /** Top-1：该停滞行正等待服务端二次活体核验结果。 */
  reconcilingStalled?: boolean;
  /** Top-1：点击行尾「标记已结束」回调。 */
  onReconcileStalled?: (session: WorkbenchSession) => void;
  /** 是否处于按单个 Employee 筛选视图（平铺极简形态：去绿框、隐重复员工名、次行显示极简来源文字）。 */
  employeeFilterActive?: boolean;
  /** 主视图父卡名下当前正在运行的同岗分身数量（>0 时在次行末尾附纯文字「N 分身在跑」，完成后自动消失）。 */
  runningCloneCount?: number;
  live?: boolean;
  onSelect: (id: string) => void;
  onCopy: (session: WorkbenchSession) => void;
  onTogglePin?: (session: WorkbenchSession) => void;
  pickedToday?: boolean;
  onRemoveToday?: (session: WorkbenchSession) => void;
  onToggleWorkers?: (session: WorkbenchSession) => void;
  /** #2 点击 24px 头像或员工名触发单员工过滤。 */
  onToggleEmployeeFilter?: (employeeId: string) => void;
  onStopped?: (session: WorkbenchSession) => void;
  onDeleted?: (session: WorkbenchSession, result: DeleteSessionResult) => void;
}) {
  const { t } = useTranslation();
  const isCloneSession =
    session.relation?.kind === 'clone' || (session.clone_depth ?? 0) >= 1;
  const isScheduled = Boolean(session.local_ops) || session.origin === 'schedule';
  const isCrossEmployee =
    !isCloneSession && !isScheduled && session.origin === 'worker' && Boolean(session.employee_id);
  const branchRow = !isCloneSession && !employeeFilterActive && (isBranch || branchCard || nested);
  const age = forYou ? forYou.waitingSince : activityTs(session);
  const empId = session.employee_id ?? null;
  const empTitle = session.employee_title || empId || '';
  const callerName = (session.caller_employee_title || session.caller_employee_id || '').trim();
  const progress = sending ? 'sending' : agentOnIt ? 'agent' : null;
  const stateCls = selected ? SELECTED : 'hover:bg-bg-hover';

  const effectiveCallbackCount = callbackCount > 0 ? callbackCount : (session.callback_inbox?.count ?? 0);
  const life = sessionLifecycleOf(session, {
    forYou,
    sending,
    agentOnIt,
    hasDecisionCard: Boolean(card),
    callbackQueued: callbackQueued || effectiveCallbackCount > 0,
    hasRunningWorker,
  });
  const isForYou = isForYouSession(life.key, forYou);

  const signal: 'pending' | 'running' | 'done' =
    life.key === 'waiting' || life.key === 'callback'
      ? 'pending'
      : life.key === 'running'
        ? 'running'
        : 'done';
  const signalLabel = t(
    signal === 'pending'
      ? 'workbench.report.slotDecision'
      : signal === 'running'
        ? 'workbench.status.running'
        : isForYou
          ? 'workbench.forYou.label'
          : 'workbench.status.done'
  );
  const railStatusBadge: AvatarStatusBadge =
    life.key === 'running'
      ? 'running'
      : life.key === 'waiting'
        ? 'waiting'
        : life.key === 'callback'
          ? 'callback'
          : isForYou
            ? 'foryou'
            : 'completed';

  const cleanTitle =
    stripTextQuoteBlocks(stripWebBridgeContext(session.title || '')) || session.title;
  const cloneDisplayTitle = (session.clone_label || '').trim() || cleanTitle;
  const channelLabelText =
    (session.channel_label || '').trim() || t('workbench.rail.channelDefaultLabel');
  const rolloverKind = normalizeChannelRolloverKind(session.channel_rollover_kind);
  const channelHintText = isChannelMain || isChannelGenChild
    ? formatChannelGenerationHint(
        t,
        channelGenNumber ?? session.channel_generation,
        rolloverKind,
        session.channel_rollover_reason
      )
    : '';

  if (isStalledRow || life.key === 'stalled_suspect') {
    const stalledMeta = formatStalledMetaText(session, t);
    const canClose = canReconcileStalledSession(session) && Boolean(onReconcileStalled);
    return (
      <div className="relative">
        <div
          role="button"
          tabIndex={0}
          onClick={() => onSelect(session.session_id)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              onSelect(session.session_id);
            }
          }}
          aria-current={selected ? 'true' : undefined}
          data-testid="session-item"
          data-stalled-row="true"
          data-lifecycle="stalled_suspect"
          data-origin={session.origin}
          data-employee={empId ?? undefined}
          className={`si is-stalled-row group/session relative z-[1] w-full cursor-pointer rounded-[8px] px-2.5 py-2 text-left transition-colors duration-200 ${stateCls}`}
        >
          <div className="si-stalled-grid">
            <div className="si-body min-w-0 flex-1">
              <div className="si-r1 flex min-w-0 items-center gap-1.5">
                <span
                  data-testid="session-title"
                  title={cleanTitle}
                  className="min-w-0 flex-1 truncate text-[12.5px] font-medium leading-[1.35] text-text-secondary"
                >
                  {cleanTitle}
                </span>
              </div>
              <div
                data-testid="session-status"
                className="si-r2 mt-[2px] flex min-w-0 items-center gap-1.5 text-[11px] leading-[16px]"
              >
                <span
                  data-testid="session-lifecycle"
                  data-lifecycle="stalled_suspect"
                  className="st-stalled min-w-0 truncate"
                >
                  {stalledMeta}
                </span>
              </div>
            </div>
            {canClose ? (
              <button
                type="button"
                className="si-stalled-end-btn shrink-0"
                data-testid={`stalled-reconcile-btn-${session.session_id}`}
                disabled={reconcilingStalled}
                onClick={(e) => {
                  e.stopPropagation();
                  onReconcileStalled?.(session);
                }}
              >
                {reconcilingStalled
                  ? t('workbench.stalled.archiving')
                  : t('workbench.stalled.markEnded')}
              </button>
            ) : null}
          </div>
        </div>
      </div>
    );
  }

  if (isHandoffPrev) {
    return (
      <div className="relative">
        <div
          role="button"
          tabIndex={0}
          onClick={() => onSelect(session.session_id)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              onSelect(session.session_id);
            }
          }}
          aria-current={selected ? 'true' : undefined}
          data-testid="session-item"
          data-handoff-prev="true"
          data-origin={session.origin}
          data-employee={empId ?? undefined}
          title={`${cleanTitle} · ${t('workbench.rail.handoffSupersededHint')}`}
          className={`si is-handoff-prev group/session relative z-[1] cursor-pointer text-left transition-colors duration-200 ${stateCls}`}
        >
          <div className="si-body">
            <div className="si-r1 flex min-w-0 items-center gap-1.5">
              <span
                data-testid="session-title"
                title={cleanTitle}
                className="min-w-0 flex-1 truncate text-[12px] font-medium leading-[18px]"
              >
                {cleanTitle}
              </span>
              <SessionMenu
                session={session}
                pinned={pinned}
                onTogglePin={onTogglePin}
                pickedToday={pickedToday}
                onRemoveToday={onRemoveToday}
                inTmux={inTmux}
                busyTurn={busyTurn}
                onStopped={() => onStopped?.(session)}
                onDeleted={(result) => onDeleted?.(session, result)}
                onCopy={onCopy}
                copied={copied}
              />
            </div>
            <div
              data-testid="session-status"
              className="si-r2 flex min-w-0 items-center gap-1.5 text-[11px] text-text-muted"
            >
              <span className="ho-prev-tag" data-testid="handoff-superseded-tag">
                {t('workbench.rail.handoffSupersededTag')}
              </span>
              {age ? (
                <>
                  <span aria-hidden="true" className="shrink-0 text-text-dim">
                    ·
                  </span>
                  <span data-testid="session-age" className="min-w-0 truncate tabular-nums">
                    {shortAge(age)}
                  </span>
                </>
              ) : null}
            </div>
          </div>
        </div>
      </div>
    );
  }

  if (isChannelGenChild) {
    const genDisplay = channelGenNumber ?? session.channel_generation ?? null;
    return (
      <div className="relative">
        <div
          role="button"
          tabIndex={0}
          onClick={() => onSelect(session.session_id)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              onSelect(session.session_id);
            }
          }}
          aria-current={selected ? 'true' : undefined}
          data-testid="session-item"
          data-channel-gen-child="true"
          data-channel-generation={genDisplay ?? undefined}
          data-origin={session.origin}
          data-employee={empId ?? undefined}
          title={channelHintText || cleanTitle}
          className={`si is-gen-child group/session relative z-[1] w-full cursor-pointer text-left transition-colors duration-200 ${stateCls}`}
        >
          <div className="si-body">
            <div className="si-r1 flex min-w-0 items-center gap-1.5">
              <span
                data-testid="session-title"
                title={channelHintText ? `${cleanTitle}\n${channelHintText}` : cleanTitle}
                className="min-w-0 flex-1 truncate text-[12px] font-medium leading-[18px]"
              >
                {cleanTitle}
              </span>
              <SessionMenu
                session={session}
                pinned={pinned}
                onTogglePin={onTogglePin}
                pickedToday={pickedToday}
                onRemoveToday={onRemoveToday}
                inTmux={inTmux}
                busyTurn={busyTurn}
                onStopped={() => onStopped?.(session)}
                onDeleted={(result) => onDeleted?.(session, result)}
                onCopy={onCopy}
                copied={copied}
              />
            </div>
            <div
              data-testid="session-status"
              className="si-r2 flex min-w-0 items-center gap-1.5 text-[11px] text-text-muted"
            >
              {genDisplay ? (
                <span className="gen-idx-lbl" data-testid="channel-gen-idx">
                  #{genDisplay}
                </span>
              ) : null}
              {rolloverKind === 'manual_new' ? (
                <>
                  {genDisplay ? (
                    <span aria-hidden="true" className="shrink-0 text-text-dim">
                      ·
                    </span>
                  ) : null}
                  <span className="ho-prev-tag" data-testid="channel-manual-new-tag">
                    {t('workbench.rail.channelManualNewTag')}
                  </span>
                </>
              ) : null}
              {age ? (
                <>
                  {genDisplay || rolloverKind === 'manual_new' ? (
                    <span aria-hidden="true" className="shrink-0 text-text-dim">
                      ·
                    </span>
                  ) : null}
                  <span data-testid="session-age" className="min-w-0 truncate tabular-nums">
                    {shortAge(age)}
                  </span>
                </>
              ) : null}
            </div>
          </div>
        </div>
      </div>
    );
  }

  const sourceLabel: string | null = isCloneSession
    ? t('workbench.rail.sourceClone')
    : isScheduled
      ? t('workbench.rail.sourceSchedule')
      : isCrossEmployee
        ? callerName
          ? t('workbench.rail.sourceFromEmployee', { name: callerName })
          : t('workbench.rail.sourceCrossDispatch')
        : isChannelMain
          ? channelLabelText
          : null;
  const hasStatePart = Boolean(
    progress ||
      life.key === 'waiting' ||
      life.key === 'callback' ||
      life.key === 'running' ||
      isForYou
  );
  const showAge = Boolean(
    age &&
      !progress &&
      life.key !== 'callback' &&
      (employeeFilterActive || life.key !== 'running') &&
      !(isChannelMain && life.key === 'waiting')
  );
  const showRunningClones = !employeeFilterActive && runningCloneCount > 0;
  const runningClonesText =
    runningCloneCount === 1
      ? t('workbench.rail.runningClonesOne')
      : t('workbench.rail.runningClones', { n: runningCloneCount });
  const showPrefix = employeeFilterActive
    ? Boolean(sourceLabel)
    : Boolean(empId) || branchRow || isChannelMain;
  const hasAfterPrefix = hasStatePart || showAge || showRunningClones;
  const showLiveBorder = live && !isCloneSession && !employeeFilterActive;

  return (
    <div className="relative">
      <MaybeLiveCard live={showLiveBorder} selected={selected}>
        <div
          role="button"
          tabIndex={0}
          onClick={() => onSelect(session.session_id)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              onSelect(session.session_id);
            }
          }}
          aria-current={selected ? 'true' : undefined}
          data-testid="session-item"
          data-for-you={isForYou ? 'true' : undefined}
          data-pinned={pinned ? 'true' : undefined}
          data-origin={isCloneSession ? 'clone' : session.origin}
          data-employee={empId ?? undefined}
          data-branch={branchRow ? 'true' : undefined}
          data-clone={isCloneSession ? 'true' : undefined}
          data-channel-main={isChannelMain ? 'true' : undefined}
          className={`si group/session relative z-[1] w-full cursor-pointer rounded-[8px] px-3 pt-2 pb-[7px] text-left transition-colors duration-200 ${
            branchRow ? 'is-branch' : ''
          } ${stateCls}`}
        >
          <div className="si-grid">
            {empId ? (
              <EmployeeAvatar
                employeeId={empId}
                avatar={session.employee_avatar}
                size={24}
                statusBadge={railStatusBadge}
                statusLabel={signalLabel}
                statusSignal={signal}
                className="emp-av-rail"
                testId={onToggleEmployeeFilter ? `emp-dot-${empId}` : `emp-avatar-${empId}`}
                asButton={Boolean(onToggleEmployeeFilter)}
                onClick={
                  onToggleEmployeeFilter
                    ? (e) => {
                        e.stopPropagation();
                        onToggleEmployeeFilter(empId);
                      }
                    : undefined
                }
                title={
                  onToggleEmployeeFilter
                    ? t('workbench.rail.empFilterPrefix', { name: empTitle })
                    : empTitle
                }
                ariaLabel={empTitle}
              />
            ) : (
              <DefaultSessionAvatar
                size={24}
                statusBadge={railStatusBadge}
                statusLabel={signalLabel}
                statusSignal={signal}
                className="emp-av-rail"
                testId="default-session-avatar"
              />
            )}
            <div className="si-body">
              {/* #2 第 1 行 .si-r1：单行标题（CSS 省略）+ 行尾置顶图钉 + 悬停「…」菜单 */}
              <div className="si-r1 flex min-w-0 items-center gap-1.5">
                <span
                  data-testid="session-title"
                  title={isCloneSession ? cloneDisplayTitle : cleanTitle}
                  className="min-w-0 flex-1 truncate text-[13px] font-semibold leading-[1.35] text-text-primary"
                >
                  {isCloneSession ? cloneDisplayTitle : cleanTitle}
                </span>
                {pinned && !inPinnedGroup ? (
                  <Pin
                    size={12}
                    fill="currentColor"
                    data-testid="session-pinned"
                    className="ic pin shrink-0 text-text-muted"
                    aria-hidden
                  />
                ) : null}
                <SessionMenu
                  session={session}
                  pinned={pinned}
                  onTogglePin={onTogglePin}
                  pickedToday={pickedToday}
                  onRemoveToday={onRemoveToday}
                  inTmux={inTmux}
                  busyTurn={busyTurn}
                  onStopped={() => onStopped?.(session)}
                  onDeleted={(result) => onDeleted?.(session, result)}
                  onCopy={onCopy}
                  copied={copied}
                />
              </div>

              {/* #2 第 2 行 .si-r2 + #9 三态分流：员工名/分支（或筛选态极简来源） · 最高优先级单一状态 · 时间 · 运行分身计数 */}
              <div
                data-testid="session-status"
                className="si-r2 mt-[3px] flex h-[17px] min-w-0 items-center gap-1.5 text-[11px] leading-[17px] text-[var(--card-meta)]"
              >
                <div className="flex min-w-0 flex-1 items-center gap-1.5 overflow-hidden">
                  {employeeFilterActive ? (
                    sourceLabel ? (
                      isChannelMain && (liftedChannel || pinned) ? (
                        <span
                          data-testid={`ch-src-chip-${session.session_id}`}
                          className="ch-src-chip"
                        >
                          {sourceLabel}
                        </span>
                      ) : (
                        <span
                          data-testid="session-source-tag"
                          className="max-w-[140px] shrink-0 truncate text-text-muted"
                        >
                          {sourceLabel}
                        </span>
                      )
                    ) : null
                  ) : empId ? (
                    <>
                      {onToggleEmployeeFilter ? (
                        <button
                          type="button"
                          data-testid={`emp-name-${empId}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            onToggleEmployeeFilter(empId);
                          }}
                          title={t('workbench.rail.empFilterPrefix', { name: empTitle })}
                          className="emp-name-link max-w-[110px] shrink-0"
                        >
                          {empTitle}
                        </button>
                      ) : (
                        <span
                          data-testid={`emp-name-${empId}`}
                          className="max-w-[110px] shrink-0 truncate text-text-muted"
                        >
                          {empTitle}
                        </span>
                      )}
                      {isChannelMain ? (
                        <>
                          <span aria-hidden="true" className="shrink-0 text-text-dim">
                            ·
                          </span>
                          {liftedChannel || pinned ? (
                            <span
                              data-testid={`ch-src-chip-${session.session_id}`}
                              className="ch-src-chip"
                            >
                              {channelLabelText}
                            </span>
                          ) : (
                            <span className="ch-src-lbl">{channelLabelText}</span>
                          )}
                        </>
                      ) : isCloneSession ? (
                        <>
                          <span aria-hidden="true" className="shrink-0 text-text-dim">
                            ·
                          </span>
                          <span
                            data-testid="session-source-tag"
                            className="shrink-0 text-text-muted"
                          >
                            {t('workbench.rail.sourceClone')}
                          </span>
                        </>
                      ) : null}
                    </>
                  ) : isChannelMain ? (
                    liftedChannel || pinned ? (
                      <span
                        data-testid={`ch-src-chip-${session.session_id}`}
                        className="ch-src-chip"
                      >
                        {channelLabelText}
                      </span>
                    ) : (
                      <span className="ch-src-lbl">{channelLabelText}</span>
                    )
                  ) : branchRow ? (
                    <span data-testid="session-branch-tag" className="shrink-0 text-text-muted">
                      {t('workbench.rail.branchShort')}
                    </span>
                  ) : null}

                  {showPrefix && hasAfterPrefix ? (
                    <span aria-hidden="true" className="shrink-0 text-text-dim">
                      ·
                    </span>
                  ) : null}

                  {progress === 'sending' ? (
                    <SendingChip />
                  ) : progress === 'agent' ? (
                    <AgentOnItChip />
                  ) : life.key === 'waiting' ? (
                    isChannelMain ? (
                      <span
                        data-testid="session-lifecycle"
                        data-lifecycle="waiting"
                        className="ch-wait-mini"
                      >
                        <i className="wd-dot" aria-hidden="true" />
                        <span>{t('workbench.rail.channelWaitMini')}</span>
                      </span>
                    ) : (
                      <span
                        data-testid="session-lifecycle"
                        data-lifecycle="waiting"
                        className={`st-wait ${
                          life.label !== 'Awaiting input' ? 'is-decision' : ''
                        } text-accent-warning font-semibold`}
                      >
                        {life.label !== 'Awaiting input' ? (
                          <i className="wd-dot" aria-hidden="true" />
                        ) : null}
                        <span>
                          {life.label === 'Awaiting input'
                            ? t('workbench.status.awaitingInput')
                            : t('workbench.status.waitingDecision')}
                        </span>
                      </span>
                    )
                  ) : life.key === 'callback' ? (
                    <span
                      data-testid="session-lifecycle"
                      data-lifecycle="callback"
                      data-callback-count={
                        effectiveCallbackCount > 0 ? effectiveCallbackCount : undefined
                      }
                      className="inline-flex shrink-0 items-center whitespace-nowrap rounded-[4px] border border-[var(--border-subtle)] bg-bg-hover px-[5px] py-[0.5px] text-[11px] font-normal text-text-muted"
                    >
                      {effectiveCallbackCount > 0
                        ? t('workbench.rail.callbackBadge', { n: effectiveCallbackCount })
                        : t('workbench.status.callbackQueued')}
                    </span>
                  ) : life.key === 'running' ? (
                    <span
                      data-testid="session-lifecycle"
                      data-lifecycle="running"
                      className="st-run inline-flex shrink-0 items-center gap-1 whitespace-nowrap font-medium text-accent-primary"
                    >
                      {employeeFilterActive ? (
                        <span
                          aria-hidden="true"
                          className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent-primary"
                        />
                      ) : null}
                      <span>{t('workbench.status.running')}</span>
                    </span>
                  ) : isForYou ? (
                    <span data-testid="rail-status-foryou" className="st-fy shrink-0">
                      <i className="fy-dot" aria-hidden="true" />
                      <span>{t('workbench.forYou.label')}</span>
                    </span>
                  ) : null}

                  {(life.key === 'waiting' || life.key === 'running') &&
                  effectiveCallbackCount > 0 ? (
                    <span
                      data-testid="session-callback-badge"
                      data-callback-count={effectiveCallbackCount}
                      className="st-cb-unread shrink-0 text-text-muted"
                    >
                      {t('workbench.rail.callbackBadge', { n: effectiveCallbackCount })}
                    </span>
                  ) : null}

                  {showAge ? (
                    <>
                      {life.key === 'waiting' ||
                      (employeeFilterActive && life.key === 'running') ||
                      isForYou ? (
                        <span aria-hidden="true" className="shrink-0 text-text-dim">
                          ·
                        </span>
                      ) : null}
                      <span
                        data-testid="session-age"
                        className="min-w-0 truncate tabular-nums"
                        title={
                          isForYou && forYou
                            ? t('workbench.forYou.stoppedAt', {
                                time: formatClock(forYou.waitingSince),
                              })
                            : session.last_reply_at
                              ? t('workbench.rail.tsLastReply')
                              : t('workbench.rail.tsLastActive')
                        }
                      >
                        {shortAge(age)}
                      </span>
                    </>
                  ) : null}

                  {showRunningClones ? (
                    <>
                      {hasStatePart || showAge ? (
                        <span aria-hidden="true" className="shrink-0 text-text-dim">
                          ·
                        </span>
                      ) : null}
                      <span
                        data-testid="running-clone-count"
                        className="min-w-0 truncate text-text-muted"
                      >
                        {runningClonesText}
                      </span>
                    </>
                  ) : null}
                </div>
                {channelPrevCount > 0 && onToggleChannelGen ? (
                  <button
                    type="button"
                    data-testid={`ch-gen-toggle-${session.session_id}`}
                    aria-expanded={channelGenOpen}
                    title={
                      channelGenOpen
                        ? t('workbench.rail.channelPrevCollapseHint', { n: channelPrevCount })
                        : t('workbench.rail.channelPrevExpandHint', { n: channelPrevCount })
                    }
                    onClick={(e) => {
                      e.stopPropagation();
                      onToggleChannelGen();
                    }}
                    className={`ch-gen-btn ${channelGenOpen ? 'on' : ''}`}
                  >
                    <span>{t('workbench.rail.channelPrevToggle', { n: channelPrevCount })}</span>
                    <span aria-hidden="true">{channelGenOpen ? '▾' : '▸'}</span>
                  </button>
                ) : null}
              </div>
            </div>
          </div>
        </div>
      </MaybeLiveCard>
    </div>
  );
}
