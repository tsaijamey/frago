/**
 * SessionItem — 左栏清单里的一张会话卡，从 SessionRail 拆出，供窗口化渲染与骨架屏共用高度基线。
 *
 * **两行，每行独占整宽**（去掉会话内容预览以节省垂直空间）。任何图标、按钮、标签都不和标题挤在同一行：
 *
 * | 行 | 内容 |
 * |---|---|
 * | 标题 | 最多两行，放不下截断，悬停看全文 |
 * | 状态行 | For you（发出后是 Sending / Agent on it）· 时长 · 终端 · 子会话数 · 图钉；最右「…」 |
 *
 * For you 与其余会话同一结构；两档字：标题 13/600、状态行 11，只有 For you
 * 标签带颜色。
 */

import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, CornerDownRight, GitBranch, Loader2, Pin, SquareTerminal } from 'lucide-react';
import i18n from '@/i18n';
import EmployeeAvatar, { type AvatarStatusBadge } from '@/components/employees/EmployeeAvatar';
import { resolveEmployeeColor } from '@/components/employees/employeeMeta';
import { formatClock } from './RecordCard';
import { activityTs, type SessionFamily, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { keepTail, type ForYouInfo } from '@/hooks/useForYou';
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
export function resumeCommand(session: WorkbenchSession): string | null {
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

/** 6 类会话出身源（与原型 ORIGIN_MAP 1:1 对应）。 */
export type SessionOriginKey = 'human' | 'employee' | 'worker' | 'schedule' | 'pair' | 'hook';

/** 6 态生命周期（与原型 sessionLifecycleOf 1:1 对应）。 */
export type SessionLifecycleKey = 'waiting' | 'callback' | 'error' | 'running' | 'idle' | 'completed';

export const ORIGIN_LABEL: Record<SessionOriginKey, string> = {
  human: 'Direct',
  employee: 'Employee',
  worker: 'Worker',
  schedule: 'Cron',
  pair: 'Pair',
  hook: 'Hook',
};

const ORIGIN_I18N_KEY: Record<SessionOriginKey, string> = {
  human: 'workbench.origin.human',
  employee: 'workbench.origin.employee',
  worker: 'workbench.origin.worker',
  schedule: 'workbench.origin.schedule',
  pair: 'workbench.origin.pair',
  hook: 'workbench.origin.hook',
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
  const origin = session.origin as string | undefined;
  const title = session.title || '';
  if (origin === 'schedule' || /schedule|定时任务/i.test(title)) return 'schedule';
  if (origin === 'pair' || /paired session/i.test(title)) return 'pair';
  if (origin === 'hook' || (/hook/i.test(title) && origin !== 'human')) return 'hook';
  if (
    origin === 'worker' ||
    Boolean(session.parent_session_id && session.relation?.kind !== 'branch' && session.relation?.kind !== 'handoff')
  ) {
    return 'worker';
  }
  if (session.employee_id || origin === 'employee') return 'employee';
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
  // 1. 当前轮次正在发送/接手/运行中（含子任务在跑）：优先判定为 Running，
  //    避免上一轮遗留的 status === 'error' 在新一轮启动后仍残留红色 Error 标签。
  if (
    opts.sending ||
    opts.agentOnIt ||
    session.status === 'running' ||
    opts.hasRunningWorker ||
    meta.has_running_worker ||
    ((ontoState === 'running' || ontoState === 'queued') &&
      session.status !== 'done' &&
      session.status !== 'idle' &&
      meta.status !== 'error' &&
      meta.tool_aborted !== true)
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
  if (
    opts.hasDecisionCard ||
    meta.need ||
    meta.need_decision === true ||
    (meta.need_decision === undefined && Boolean(opts.forYou))
  ) {
    return { key: 'waiting', label: 'Waiting decision' };
  }
  // 3b. 本体 awaiting_input（无决策卡但正在等待人类输入）→ 严禁折叠为 Completed / Idle
  if (ontoState === 'awaiting_input') {
    return { key: 'waiting', label: 'Awaiting input' };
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

function MaybeLiveCard({
  live,
  fill,
  selected,
  branchRoot,
  children,
}: {
  live: boolean;
  fill?: string;
  selected?: boolean;
  branchRoot?: boolean;
  children: ReactNode;
}) {
  return live ? (
    <LiveBorder fill={fill} selected={selected} branchRoot={branchRoot}>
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
  inBranchGroup = false,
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
  branchRoot = false,
  branchCard = false,
  branchOf = null,
  workerCount = 0,
  workersExpanded = false,
  live = false,
  onSelect,
  onCopy,
  onTogglePin,
  pickedToday = false,
  onRemoveToday,
  onToggleWorkers,
  onStopped,
  onDeleted,
}: {
  session: WorkbenchSession;
  selected: boolean;
  copied: boolean;
  /** 这场会话在不在置顶名单里。 */
  pinned?: boolean;
  /**
   * 这张卡摆在 Pinned 那一区里：分区标题已经说了这是置顶区，每张再画一个图钉是重复，不画。
   * 组外（按筛选单独看到的置顶会话）照旧画。
   */
  inPinnedGroup?: boolean;
  /** 这张卡摆在分支组里：容器已经有暗槽底，卡自己的底与叠纸都跟着容器走，不能透出栏底色。 */
  inBranchGroup?: boolean;
  /** 这一场挂着 For you：有 agent 停在输入框前等你（判据见 `useForYou`）。 */
  forYou?: ForYouInfo | null;
  /** 这一场本地刚发出一句话、还在路上。 */
  sending?: boolean;
  /** 这一场本地发出的那句已进会话、这一轮还没答完。 */
  agentOnIt?: boolean;
  /** 此刻开在 tmux 里：状态行画终端图标，「…」菜单才有 Close tmux session。 */
  inTmux?: boolean;
  /** 选中那场末条回复里留了合法的「要人拍板」卡片：预览换成卡片的问题。 */
  card?: string | null;
  /** 存在待回传 / 积压的异步回调。 */
  callbackQueued?: boolean;
  /** 未消化的异步回执条数（来自 callback_inbox.count）。 */
  callbackCount?: number;
  /** 存在正在后台运行的子 Worker 会话。 */
  hasRunningWorker?: boolean;
  /** 本页刚发出的一句还没答完：菜单里关 tmux 先问。 */
  busyTurn?: boolean;
  /**
   * 这一行是挂在别人下面的 worker。
   *
   * 区分**不靠颜色**：从属关系靠三样一起说：缩进（位置本身）、行首那个折角、标题降一档字色。
   */
  nested?: boolean;
  /**
   * 分支容器里的分支卡。和原会话装在同一块里，用整卡描边和底色跟容器区分开；
   * 它不是折角的 worker 行，所以不传 `nested`。
   */
  branchCard?: boolean;
  /**
   * 分支组里那张源头父卡（组内第一张非 worker 的卡）。它是这一组的主卡：浮起实色底
   * `--grp-card-bg` 加整圈细描边 `--grp-card-border`，与退到暗槽底的派生分支子卡拉开主次。
   */
  branchRoot?: boolean;
  /**
   * 这一场是从哪场会话分出来的分支。出处只在这一行说：「分支自 <原会话>」，
   * 点它切到原会话。原会话标题认不出时写编号开头。
   */
  branchOf?: { id: string; title: string | null } | null;
  /** 这场派出去过几个 worker。0 就不长子会话数。 */
  workerCount?: number;
  workersExpanded?: boolean;
  /** 开在 tmux 里：最上面这张卡外面一圈流光。 */
  live?: boolean;
  onSelect: (id: string) => void;
  onCopy: (session: WorkbenchSession) => void;
  /** 置顶开关。不给就没有「…」菜单里那一项——骨架屏与只读场景用得上。 */
  onTogglePin?: (session: WorkbenchSession) => void;
  /** 这场是今天从 timeline 捡回来的：「…」菜单顶上多一项「从今天移出」。 */
  pickedToday?: boolean;
  onRemoveToday?: (session: WorkbenchSession) => void;
  /** 展开/折起这场派出去的 worker。不给就不长子会话数。 */
  onToggleWorkers?: (session: WorkbenchSession) => void;
  /** 从「…」菜单关掉了 tmux。 */
  onStopped?: (session: WorkbenchSession) => void;
  /** 从「…」菜单删掉了这一场。 */
  onDeleted?: (session: WorkbenchSession, result: DeleteSessionResult) => void;
}) {
  const { t } = useTranslation();
  const age = forYou ? forYou.waitingSince : activityTs(session);
  const hasWorkers = workerCount > 0 && Boolean(onToggleWorkers);
  /** 折着的时候才叠纸——展开之后那一叠已经摊在下面了，再画一叠是重复说一遍。 */
  const stacked = hasWorkers && !workersExpanded;
  const hasEmpBar = !nested && Boolean(session.employee_id);
  const empColor = hasEmpBar
    ? resolveEmployeeColor(session.employee_color, session.employee_id)
    : undefined;
  const empTitle = session.employee_title || session.employee_id || '';
  /**
   * 分支组里的三种卡各有一层底，主次由此分开：
   * - 源头父卡（`branchRoot`）：浮起实色底 `--grp-card-bg` 加整圈细描边，稳住主卡重心；
   * - 派生分支子卡（`branchCard`）：直接落在暗槽底上，不画任何凸起边框，只靠左内边距与半档字重退后；
   * - 展开的 worker 行（`nested`）：缩进加折角，同样不带盒。
   * 选中态一律交由 SELECTED 接管，三条分支都不再各自画边。
   */
  const branchRootLook =
    branchRoot && !selected
      ? 'bg-[var(--grp-card-bg)] [box-shadow:inset_0_0_0_1px_var(--grp-card-border),0_1px_2px_rgba(0,0,0,0.14)] hover:bg-[color-mix(in_srgb,var(--text-primary)_5%,var(--grp-card-bg))]'
      : '';
  const branchCardLook =
    branchCard && !selected ? 'bg-[var(--branch-card-bg)] hover:bg-bg-hover' : '';
  /**
   * 折着 worker 的那张主卡自己也要有一层不透明实色底，把身后那两张纸片挡住；
   * 边只留极淡一圈组描边，看起来仍是一张纸，不是第二个框。
   */
  const stackedLook =
    stacked && !selected && !live
      ? 'bg-[var(--surface-fill)] [box-shadow:inset_0_0_0_1px_var(--grp-border)] hover:bg-[color-mix(in_srgb,var(--text-primary)_5%,var(--surface-fill))]'
      : '';
  const empCardLook =
    hasEmpBar && !selected && !branchRoot && !stacked && !branchCard
      ? 'bg-[var(--surface-fill)] [box-shadow:inset_0_0_0_1px_var(--emp-border,var(--border-color))] hover:bg-[color-mix(in_srgb,var(--text-primary)_5%,var(--surface-fill))]'
      : '';
  /** 叠纸那两层纸片与流光内层要填的底：有 worker 的主卡自身有实色底，纸片就跟它同色。 */
  const onGroupFill = inBranchGroup;
  const paperFill = 'bg-[var(--surface-fill)]';
  const liveFill = undefined;
  /** 分支父卡的底面要一路传下去（叠纸、流光内层都读它），否则内层会填回栏底而露出浅灰补丁。 */
  const surfaceScope = branchRoot ? '[--surface-fill:var(--grp-card-bg)]' : '';
  /** 组内三种卡的横向内边距：分支子卡微收左缩进，worker 行紧凑，其余是默认那一档。带员工顶栏的卡由内层承载边距，顶栏铺满整卡上沿。 */
  const bodyPadding = nested
    ? 'py-[5px] pl-2 pr-2.5'
    : branchCard
      ? 'pl-[14px] pr-[11px] py-[7px]'
      : hasEmpBar
        ? 'px-3 pt-[5px] pb-[7px]'
        : 'px-3 pt-2 pb-[7px]';
  const padding = hasEmpBar ? 'overflow-hidden p-0' : bodyPadding;
  /** 发出之后状态行只说这句话走到哪了，不再写时长。 */
  const progress = sending ? 'sending' : agentOnIt ? 'agent' : null;
  /**
   * 平时不是一张卡，鼠标经过才浮出一层底；选中的那一场整卡换底加整圈描边。
   * 分支组里的三种卡、以及折着 worker 的那张主卡，各自已经带了自己的底与悬停色，
   * 这里不再叠一层，免得两个悬停色打架。
   */
  const hasOwnLook =
    branchRootLook !== '' || stackedLook !== '' || branchCardLook !== '' || empCardLook !== '';
  const stateCls = selected
    ? SELECTED
    : `${branchRootLook || stackedLook || branchCardLook || empCardLook}${
        hasOwnLook ? '' : onGroupFill ? ' hover:bg-bg-active' : ' hover:bg-bg-hover'
      }`;
  /** 标题的字重与字色：分支子卡降半档，worker 行再降一档并改用次级字色，选中时都回到最重那一档。 */
  const titleCls = nested
    ? selected
      ? 'font-semibold text-text-primary'
      : 'font-medium text-text-secondary'
    : branchCard
      ? selected
        ? 'font-semibold text-text-primary'
        : 'font-medium text-[color-mix(in_srgb,var(--text-primary)_86%,transparent)]'
      : 'font-semibold text-text-primary';
  /**
   * 这一场的状态档：等拍板 / 在跑 / 已完成。只用来决定右端那枚信号点的样子。
   *
   * 判据全部来自已经在手上的状态，**不新取数据、不改排序**：
   *   pending  — 有 agent 停在输入框前等人拿主意（For you 那一档）；
   *   running  — 本地刚发出去还在路上，或这一轮还没答完；
   *   done     — 其余，也就是「此刻没在等谁、也没在跑」。
   *
   * 颜色从不单独承载语义：那枚点带 `title`，写着它是什么档。取字复用会话状态那一套
   * 词表（`workbench.status.*`，左栏状态行与时间线用的是同一份），不另造一套说法。
   */
  const originKey = sessionOriginOf(session);
  const effectiveCallbackCount = callbackCount > 0 ? callbackCount : (session.callback_inbox?.count ?? 0);
  const meta = session as SessionMetaExtra;
  const isTrueDecision = Boolean(card) || Boolean(meta.need) || meta.need_decision === true;
  const life = sessionLifecycleOf(session, {
    forYou,
    sending,
    agentOnIt,
    hasDecisionCard: Boolean(card),
    callbackQueued: callbackQueued || effectiveCallbackCount > 0,
    hasRunningWorker,
  });
  const isWaitingCard = life.key === 'waiting';
  const showDecisionWaiting = isWaitingCard && isTrueDecision;
  const showAwaitingInputOnly = isWaitingCard && !isTrueDecision && !forYou;
  const showForYouChip = !isTrueDecision && Boolean(forYou);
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
        : 'workbench.status.done'
  );
  const railStatusBadge: AvatarStatusBadge =
    life.key === 'running'
      ? 'running'
      : life.key === 'waiting'
        ? 'waiting'
        : life.key === 'error'
          ? 'error'
          : life.key === 'callback'
            ? 'callback'
            : 'completed';
  const lifeColorCls =
    isWaitingCard
      ? showDecisionWaiting
        ? 'text-accent-warning font-semibold'
        : 'text-text-muted font-medium'
      : life.key === 'callback'
        ? 'text-text-muted font-normal rounded-[4px] border border-[var(--border-subtle)] bg-bg-hover px-[5px] py-[0.5px]'
        : life.key === 'error'
          ? 'text-accent-error'
          : life.key === 'running'
            ? 'text-accent-primary'
            : 'text-text-muted';
  const lifeDotCls =
    isWaitingCard
      ? showDecisionWaiting
        ? 'bg-accent-warning'
        : 'bg-text-muted'
      : life.key === 'callback'
        ? 'bg-text-muted'
        : life.key === 'error'
          ? 'bg-accent-error'
          : life.key === 'running'
            ? 'bg-accent-primary'
            : 'bg-text-muted';
  return (
    /* 叠纸画在这一层：两张纸片是绝对定位的兄弟节点，排在卡片**前面**，于是被卡片盖住，
       只露出下缘与两侧收进去的那一点。层数固定三层，不随实际条数变——数量由展开后
       列出来的那几行回答，让纸片去数数只会让一叠纸在 2 个和 9 个之间抖动。
       折着时底下多留一点空，否则最下面那张纸会贴到下一行头上。 */
    <div className={`relative ${surfaceScope} ${stacked ? (inBranchGroup ? 'mb-1.5' : 'mb-2') : ''}`.trim()}>
      {stacked ? (
        <>
          {/* 两张纸片只露出一线，边用组容器那道淡描边，底跟所在底面同色，于是看起来是同一叠纸
              往后错开的几层，而不是两张独立的框。 */}
          <span
            aria-hidden="true"
            className={`pointer-events-none absolute inset-x-[10px] top-[8px] -bottom-[6px] z-0 rounded-[8px] border border-[var(--grp-border)] ${paperFill} opacity-[0.38]`}
          />
          <span
            aria-hidden="true"
            className={`pointer-events-none absolute inset-x-[5px] top-[4px] -bottom-[3px] z-0 rounded-[8px] border border-[var(--grp-border)] ${paperFill} opacity-[0.68]`}
          />
        </>
      ) : null}
      {/* 开在 tmux 里的那道流光只围最上面这张卡。套在外层的话，身后那一叠纸也被圈进去，
          光就沿着整叠的外框跑到最底下那张纸的下缘去了（主人 09-29 指出）。 */}
      <MaybeLiveCard live={live} fill={liveFill} selected={selected} branchRoot={branchRoot}>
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
        data-for-you={forYou ? 'true' : undefined}
        data-pinned={pinned ? 'true' : undefined}
        data-origin={session.origin}
        data-employee={session.employee_id ?? undefined}
        data-emp-color={empColor}
        data-nested={nested ? 'true' : undefined}
        data-stacked={stacked ? 'true' : undefined}
        data-branch-root={branchRoot ? 'true' : undefined}
        data-branch-card={branchCard ? 'true' : undefined}
        /* **平时不是一张卡。** 清单要的是一列可扫读的行：平时没有任何容器，鼠标经过才浮出
           一层底，选中的那一场换中性底再加一圈完整描边——整张卡换样子，不靠任何单边色条，
           也不用绿。**底下压着 worker 的那几场、以及分支组里的卡是例外**：它们要有一张实在
           的纸，身后那一叠才立得住。内边距照原型 .si：上 8、左右 12、下 7；分支子卡与 worker
           行各收一档，见上面的 `padding`。 */
        className={`si group/session relative z-[1] w-full cursor-pointer rounded-[8px] text-left transition-colors duration-200 ${padding} ${stateCls}`}
      >
        {hasEmpBar ? (
          <div
            data-testid="session-employee"
            data-employee-id={session.employee_id ?? undefined}
            title={t('workbench.rail.employeeSession', { id: empTitle })}
            aria-label={t('workbench.rail.employeeSession', { id: empTitle })}
            className="si-emp-bar"
          >
            <span className="emp-name">{empTitle}</span>
          </div>
        ) : null}

        <div className={hasEmpBar ? `${bodyPadding} si-grid` : undefined}>
          {hasEmpBar && session.employee_id ? (
            <EmployeeAvatar
              employeeId={session.employee_id}
              avatar={session.employee_avatar}
              size={24}
              statusBadge={railStatusBadge}
              statusLabel={signalLabel}
              statusSignal={signal}
              statusTestId="session-signal"
              className="emp-av-rail"
              testId={`emp-avatar-${session.employee_id}`}
              ariaLabel={empTitle}
            />
          ) : null}
          <div className={hasEmpBar ? 'si-body' : undefined}>
          {/* 分支只留一枚 branched 微标：无底无框的行内小字，出处全称放进悬停提示，不占正文。
              从前它是一枚灰底胶囊，和下面 For you 的胶囊叠在一起成了双重盒感。 */}
          {branchOf ? (
            <button
              type="button"
              data-testid="branch-of"
              title={branchOf.title ?? branchOf.id}
              onClick={(e) => {
                e.stopPropagation();
                onSelect(branchOf.id);
              }}
              className="mb-[2px] inline-flex w-fit max-w-full items-center gap-[3.5px] bg-transparent p-0 text-left text-[11px] font-medium leading-[1.25] text-[var(--card-meta)] hover:text-text-secondary"
            >
              <GitBranch size={11} className="shrink-0" aria-hidden="true" />
              <span>{t('workbench.rail.branched')}</span>
            </button>
          ) : null}

          {(() => {
            const showOriginChip =
              !nested &&
              (originKey === 'worker' ||
                originKey === 'schedule' ||
                originKey === 'pair' ||
                originKey === 'hook' ||
                (!hasEmpBar && originKey === 'employee'));
            const showLifeChip =
              !nested &&
              (showDecisionWaiting ||
                showAwaitingInputOnly ||
                life.key === 'callback' ||
                life.key === 'running' ||
                life.key === 'error');
            const showExtraCallbackChip =
              !nested && effectiveCallbackCount > 0 && life.key !== 'callback';
            if (!showOriginChip && !showLifeChip && !showExtraCallbackChip) return null;
            return (
              <div
                data-testid="session-badges"
                className="si-badges mb-[3px] flex min-w-0 flex-wrap items-center gap-1"
              >
                {showOriginChip ? (
                  <span
                    data-testid="session-origin"
                    data-origin-key={originKey}
                    className="si-origin inline-flex h-[16px] items-center whitespace-nowrap rounded-[4px] border border-[var(--border-subtle)] bg-bg-hover px-[5px] font-mono text-[11px] leading-[16px] text-text-muted"
                  >
                    {t(ORIGIN_I18N_KEY[originKey])}
                  </span>
                ) : null}
                {showLifeChip ? (
                  <span
                    data-testid="session-lifecycle"
                    data-lifecycle={life.key}
                    data-tool-aborted={life.aborted ? 'true' : undefined}
                    data-callback-count={
                      life.key === 'callback' && effectiveCallbackCount > 0
                        ? effectiveCallbackCount
                        : undefined
                    }
                    className={`si-life ${life.key}${life.aborted ? ' aborted' : ''} inline-flex items-center gap-1 whitespace-nowrap text-[11px] ${
                      life.key === 'callback' || isWaitingCard ? '' : 'font-medium '
                    }${lifeColorCls}`}
                  >
                    <i
                      aria-hidden="true"
                      className={`dot inline-block h-[6px] w-[6px] shrink-0 rounded-full ${lifeDotCls}`}
                    />
                    <span>
                      {life.aborted
                        ? t('workbench.status.toolAborted')
                        : isWaitingCard
                          ? showDecisionWaiting
                            ? t('workbench.status.waitingDecision')
                            : t('workbench.status.awaitingInput')
                          : life.key === 'callback'
                            ? effectiveCallbackCount > 0
                              ? t('workbench.rail.callbackBadge', { n: effectiveCallbackCount })
                              : t('workbench.status.callbackQueued')
                            : life.key === 'running'
                              ? t('workbench.status.running')
                              : life.key === 'error'
                                ? t('workbench.status.error')
                                : life.label}
                    </span>
                  </span>
                ) : null}
                {showExtraCallbackChip ? (
                  <span
                    data-testid="session-callback-badge"
                    data-callback-count={effectiveCallbackCount}
                    className="si-life callback inline-flex items-center gap-1 whitespace-nowrap rounded-[4px] border border-[var(--border-subtle)] bg-bg-hover px-[5px] py-[0.5px] text-[11px] font-normal text-text-muted"
                  >
                    <i
                      aria-hidden="true"
                      className="dot inline-block h-[6px] w-[6px] shrink-0 rounded-full bg-text-muted"
                    />
                    <span>{t('workbench.rail.callbackBadge', { n: effectiveCallbackCount })}</span>
                  </span>
                ) : null}
              </div>
            );
          })()}

          {/* 第 1 行：标题，最多两行，悬停看全文。折角只在从属行上出现，且不可点。 */}
          {(() => {
            const cleanTitle =
              stripTextQuoteBlocks(stripWebBridgeContext(session.title || '')) || session.title;
            return (
              <div className={`flex min-w-0 items-start ${nested ? 'gap-[5px]' : 'gap-1.5'}`}>
                {nested ? (
                  <CornerDownRight size={12} className="mt-[2px] shrink-0 text-text-dim" aria-hidden="true" />
                ) : null}
                <span
                  data-testid="session-title"
                  title={cleanTitle}
                  className={`line-clamp-2 min-w-0 flex-1 break-words leading-[1.35] ${
                    nested ? 'text-[12px]' : 'text-[13px]'
                  } ${titleCls}`}
                >
                  {cleanTitle}
                </span>
              </div>
            );
          })()}

          {/* 第 2 行：状态行（去掉会话内容预览以节省垂直空间，照原型 .si .sr 顶距 5px）。
              worker 行再压一档顶距并把左内边距缩到 17px，越过 12px 折角图标加 5px 间距，
              于是状态行与上方的 worker 标题文字左对齐。 */}
          <div
            data-testid="session-status"
            className={`flex h-[17px] min-w-0 items-center gap-1.5 text-[11px] leading-[17px] text-[var(--card-meta)] ${
              nested ? 'mt-[3px] pl-[17px]' : 'mt-[5px]'
            }`}
          >
            <div className="flex min-w-0 flex-1 items-center gap-1.5">
              {progress === 'sending' ? (
                <SendingChip />
              ) : progress === 'agent' ? (
                <AgentOnItChip />
              ) : showForYouChip ? (
                <ForYouChip />
              ) : null}
              {progress ? null : (
                <span
                  data-testid="session-age"
                  /* 「3 分钟前」→「12 分钟前」这种位数变化，会让右邻的 worker 计数与置顶图标
                     整排横移。等宽数字把这一格钉住（`tabular-nums` 只管数字字形宽度，
                     汉字与标点照旧按比例排，中文排版宽度不变）。 */
                  className="min-w-0 truncate tabular-nums"
                  title={
                    forYou
                      ? t('workbench.forYou.stoppedAt', { time: formatClock(forYou.waitingSince) })
                      : session.last_reply_at
                        ? t('workbench.rail.tsLastReply')
                        : t('workbench.rail.tsLastActive')
                  }
                >
                  {shortAge(age)}
                </span>
              )}
              {inTmux ? (
                <SquareTerminal
                  size={12}
                  data-testid="session-in-tmux"
                  className="shrink-0"
                  aria-label="tmux"
                />
              ) : null}
              {hasWorkers ? (
                <button
                  type="button"
                  aria-expanded={workersExpanded}
                  aria-label={
                    workersExpanded
                      ? t('workbench.rail.collapseWorkers')
                      : t('workbench.rail.expandWorkers', { n: workerCount })
                  }
                  title={t('workbench.rail.workerCount', { n: workerCount })}
                  data-testid="toggle-workers"
                  onClick={(e) => {
                    e.stopPropagation();
                    onToggleWorkers?.(session);
                  }}
                  className="flex shrink-0 items-center gap-0.5 rounded-[4px] px-0.5 hover:bg-bg-hover hover:text-text-primary"
                >
                  <ChevronRight
                    size={12}
                    className={`transition-transform duration-200 ${workersExpanded ? 'rotate-90' : ''}`}
                    aria-hidden="true"
                  />
                  <span className="font-mono">{workerCount}</span>
                </button>
              ) : null}
              {pinned && !inPinnedGroup ? (
                <Pin size={12} fill="currentColor" data-testid="session-pinned" className="shrink-0" aria-hidden />
              ) : null}
            </div>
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
            {/* 状态信号点：非员工会话沿用右端信号点；员工会话已由 24px 头像右下角 8.5px 镂空状态角标承载。 */}
            {!hasEmpBar ? (
              <span
                data-testid="session-signal"
                data-signal={signal}
                title={signalLabel}
                aria-label={signalLabel}
                role="img"
                className={`wb-rail-signal wb-rail-signal--${signal}`}
              />
            ) : null}
            {/* 内核图标：颜色本来就各不相同（Claude Code 橙、CoreAgent 绿、Antigravity 蓝、
                OpenCode 黑底），每张卡都摆一个会把视线从 For you 与选中态上拉走。平时去饱和、
                压低对比退到后面，鼠标经过这张卡或它被选中时才恢复辨识度。 */}
            {FAMILY_ICON[session.family] ? (
              <img
                src={FAMILY_ICON[session.family].src}
                alt={FAMILY_ICON[session.family].label}
                title={FAMILY_ICON[session.family].label}
                data-testid="session-family-icon"
                data-family={session.family}
                className={`pointer-events-none h-[13px] w-[13px] shrink-0 select-none rounded-[3px] object-contain transition-[filter,opacity] duration-150 ${
                  selected
                    ? 'opacity-[0.82] [filter:grayscale(0.15)]'
                    : 'opacity-[0.36] [filter:grayscale(0.88)] group-hover/session:opacity-[0.82] group-hover/session:[filter:grayscale(0.15)]'
                }`}
              />
            ) : null}
          </div>
          </div>
        </div>
      </div>
      </MaybeLiveCard>
    </div>
  );
}
