/**
 * SessionRail — 左栏：搜索与新建、Timeline 入口、For you / 全部、会话清单、底部汇总。
 *
 * **左栏只摆今天。** 口径是「今天有过真正 agent 回复」（见 `withinToday`），昨天说过话、
 * 今天没动静的会话默认不在。要看这台机器上的全部会话、找回旧会话，进 Timeline 浮窗；
 * 从那儿可以把旧会话「捡到今天」（见 `useSessionToday`）。
 *
 * 五家（Claude Code / opencode / codex / CoreAgent / agy）的会话在核心数据层就按创建
 * 时刻合并排好了，这里不重排——更新一条会话不会让它换位置。
 *
 * **清单只回答一个问题：哪几场要我来读、来接着说。** 每一条要么挂「For you」（有 agent
 * 停在输入框前等你，判据见 `useForYou`），要么什么状态都不挂。Running / Done / Idle /
 * Error 这些状态词、来源字样、摘要预览都已退场——人来清单不是来看每场处在哪个状态的。
 *
 * **分区顺序**：Pinned → 今天捡回 → 主干（按创建时刻）→ Workers with no parent session
 * （默认折起）。worker 仍按派活的那场折在它下面；For you 只是卡片上的一枚标记，不再
 * 单独成区、不改变任何位置。
 * **分支会话不折**：它是人亲手起的、等的也是人，和人开的会话一样按创建时刻摆在主干上
 * （等你时只挂标记），出处只在卡片上一行「分支自 <原会话>」里说（主人 09-28 定）。
 *
 * **搜索不筛这张清单。** 顶上那一行只是入口，点它或按 ⌘K 打开全站的搜会话浮窗。
 *
 * **For you 只是一个标记。** 人在选中的那张卡上发出一句话，这一场就离开 For you
 * （页面那一层 `forYou.suppress`），卡片位置不变；状态行换成 Sending → Agent on it。
 * 点开、看过都不算离开。
 *
 * **置顶区是一片自己说了算的地方。** 名单存在服务端（见 `useSessionPins`），次序照置顶的
 * 次序，不跟时间范围与档位走。整组一块略浅的底加一圈发丝描边——窗口化列表里整组不是一个
 * 节点，所以跟 worker 框一样拆成头、中、尾三段画。
 *
 * **清单打开时停在顶部。** 选中那条不在视野里时，筛选区下面摆一行「Current session is
 * below ↓」，点一下滚过去；行尾只跟 For you 或 Sending。
 *
 * **列表走窗口化渲染。** 全量会话可能上千场，用 Virtuoso 只渲染视口内可见的卡片。分区标题
 * 是列表里的普通一行，不是 group header——后者要等量完每一行的高度才摆得出来。
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Virtuoso, type VirtuosoHandle } from 'react-virtuoso';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  CalendarDays,
  ChevronDown,
  ChevronRight,
  Loader2,
  Plus,
  RefreshCw,
  Search,
  SquareTerminal,
  X,
} from 'lucide-react';
import { useAppStore, useUIStore } from '@/stores/appStore';
import { modKey } from '@/hooks/usePlatform';
import { closeTmuxSessions } from '@/api';
import SessionItem, {
  AgentOnItChip,
  ForYouChip,
  SendingChip,
  resumeCommand,
  sessionLifecycleOf,
  shortAge,
} from './SessionItem';
import NewSessionModal from './NewSessionModal';
import { useSessionPins, type SessionPinsState } from '@/hooks/useSessionPins';
import type { SessionTodayState } from '@/hooks/useSessionToday';
import type { SessionViewsState } from '@/hooks/useSessionViews';
import type { ForYouState } from '@/hooks/useForYou';
import type { PendingLaunch } from '@/hooks/useAgentClients';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import type { DecisionInboxHookState } from '@/hooks/useDecisionInbox';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { resolveEmployeeColor } from '@/components/employees/employeeMeta';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';
import {
  activityTs,
  expandSessionGroupIds,
  getSessionGroupIds,
  startOfToday,
  type WorkbenchSession,
  type WorkbenchSessionsState,
} from '@/hooks/useWorkbenchSessions';

function isScheduledSession(session: WorkbenchSession): boolean {
  return Boolean(session.local_ops) || (session.origin as string) === 'schedule';
}

/** 档位选中态：中性填充 + 字重。整块换底，不靠任何单边色条，也不用绿。 */
const CHIP_ON = 'bg-bg-active text-text-primary font-medium';
const CHIP_OFF = 'text-text-muted hover:bg-bg-hover hover:text-text-secondary';
const WARN_CHIP_ON =
  'bg-accent-warning-10 text-accent-warning font-medium [box-shadow:inset_0_0_0_1px_var(--accent-warning-border)]';
const WARN_CHIP_OFF = 'text-accent-warning hover:bg-accent-warning-10';

export type RailFilter = 'all' | 'decision' | 'backlog' | 'running';

const RAIL_FILTERS: {
  id: RailFilter;
  i18nKey: string;
  fallback: string;
  warn: boolean;
  title: string;
}[] = [
  {
    id: 'all',
    i18nKey: 'workbench.rail.filterAll',
    fallback: 'All',
    warn: false,
    title: 'Every session today — older ones live in Timeline',
  },
  {
    id: 'decision',
    i18nKey: 'workbench.rail.filterNeedsDecision',
    fallback: 'Decision',
    warn: true,
    title: 'Sessions waiting on your decision card or input',
  },
  {
    id: 'backlog',
    i18nKey: 'workbench.rail.filterCallbackBacklog',
    fallback: 'Backlog',
    warn: true,
    title: 'Sub-sessions with undelivered or queued async callbacks',
  },
  {
    id: 'running',
    i18nKey: 'workbench.rail.filterRunning',
    fallback: 'Running',
    warn: false,
    title: 'Active turns running right now',
  },
];

/**
 * 一次往清单里放多少场。滚到底再放下一批。
 *
 * **窗口化渲染解决的是"画多少个节点"，不是"这条清单有多长"。** 七百多场会话一次全摆进去，
 * 滚动条被压成一道细缝；切成一批一批之后，滚动条的长度重新与"我看过多少"对得上。
 */
const PAGE_SIZE = 50;

/**
 * 列表里的一行：分区标题，或一张会话卡。
 *
 * 会话卡带着它在这棵树里的位置：`nested` 是"挂在上面那一行下面的 worker"，
 * `workerCount` 是这一行自己派出去过几个。两样都由 `rows` 一次算完，卡片不自己推导。
 */
type RailRow =
  | { kind: 'pinned-header' }
  | { kind: 'picked-header'; count: number }
  | { kind: 'rest-header'; count: number }
  | { kind: 'schedules-header'; count: number }
  | { kind: 'workers-header' }
  | {
      kind: 'session';
      session: WorkbenchSession;
      nested?: boolean;
      /** 组内缩进层级：0 顶层，1 父卡下的 worker / 分支卡，2 分支下的 worker / 分支的分支卡。 */
      indent?: number;
      /** 这是分支组里的源头父卡：浮起实色底加整圈细描边，是这一组的主卡。 */
      branchRoot?: boolean;
      /** 这是分支组里派生的分支子卡：退到暗槽底，收左缩进，降半档字重。 */
      branchCard?: boolean;
      /** 分支组在这一行上的位置：头、中、尾。 */
      branchPos?: GroupPos;
      workerCount?: number;
      workersExpanded?: boolean;
      groupPos?: GroupPos;
      /** 在置顶那一区里。只用来省掉每张卡上重复的图钉——分区标题已经说了这是置顶区。 */
      inPinned?: boolean;
    };

type SessionRow = Extract<RailRow, { kind: 'session' }>;

/**
 * 展开之后，主会话与它的 worker 被一个框圈在一起。框跨了好几行，而每一行在窗口化列表
 * 里是独立的一项，所以框只能拆着画：头一行画上半框、中间几行画两侧、末一行收底。
 * 三段拼起来就是一个完整的框，与折叠时那张纸同一套颜色、粗细、圆角。
 *
 * 这不是单边色条：三段合起来是四条边，颜色是清单里到处在用的那个分隔线色，不带任何强调
 * 语义——它说的是"这几行是一组"，不是"这一行被选中了"。
 */
type GroupPos = 'head' | 'mid' | 'tail';

/** 清单的两个分区。末尾那一区（认不出出处的 worker）不参与原位保留。 */
export type RailSection = 'pinned' | 'rest';
export type RailSections = Record<RailSection, WorkbenchSession[]>;

/**
 * 「原位保留」：人在选中的那张卡上发出消息那一刻，它在哪个分区、排第几。
 *
 * For you 不再决定位置之后，这个机制只在清单本身重排时兜底（比如置顶/取消置顶）：
 * 选中不变期间那一场按当时那一格摆，人切到别的会话那一刻放开，它回到自然位置。
 */
export interface HeldSlot {
  sessionId: string;
  section: RailSection;
  index: number;
  /** 当时那一场。清单里一时找不到它（比如筛在 For you 档）时照这一份摆。 */
  session: WorkbenchSession;
}

/** 这一场此刻在哪个分区、排第几；不在主干两区里（比如是折在别人下面的 worker）返回 null。 */
export function slotOf(sections: RailSections, sessionId: string): HeldSlot | null {
  for (const section of ['pinned', 'rest'] as RailSection[]) {
    const index = sections[section].findIndex((s) => s.session_id === sessionId);
    if (index >= 0) return { sessionId, section, index, session: sections[section][index] };
  }
  return null;
}

/** 把保留的那一场从它现在所在的分区拿出来，摆回当时那一格。其余的相对次序不变。 */
export function placeHeld(sections: RailSections, held: HeldSlot | null): RailSections {
  if (!held) return sections;
  let found: WorkbenchSession | null = null;
  const out = {} as RailSections;
  for (const section of ['pinned', 'rest'] as RailSection[]) {
    out[section] = sections[section].filter((s) => {
      if (s.session_id !== held.sessionId) return true;
      found = s;
      return false;
    });
  }
  const target = [...out[held.section]];
  target.splice(Math.min(held.index, target.length), 0, found ?? held.session);
  out[held.section] = target;
  return out;
}


function formatInboxMiniTime(ts: number | null | undefined): string {
  if (!ts || !Number.isFinite(ts)) return '';
  const ms = ts > 1e12 ? ts : ts * 1000;
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export interface SessionRailProps {
  state: WorkbenchSessionsState;
  selectedId: string | null;
  onSelect: (id: string) => void;
  /**
   * 正在起、还没进清单的那一场。有值就在清单上方摆一张启动卡——从点完创建到这一行
   * 真的长出来有将近十秒，那十秒里左栏什么都不说的话，人只会以为没建成。
   */
  launch?: SessionLaunch | null;
  /** 建出去了。等编号、反复重取清单这些事由页面那边的启动状态接手，左栏不自己等。 */
  onCreated?: (pending: PendingLaunch, text: string) => void;
  /**
   * 把没起来的那张卡收掉。
   *
   * 这个入口在左栏也要有：人在等的时候点开了别的会话，中栏就不再是那块启动面板，
   * 那边的收起按钮他够不着，而没起来的卡不会自己消失。
   */
  onDismissLaunch?: () => void;
  /** 上次点开各场的时刻与「开在 tmux 里」。页面那一层持有，For you 判「看过没」也用它。 */
  views: SessionViewsState;
  /** 哪几场挂 For you（页面那一层持有，页头也要读）。 */
  forYou: ForYouState;
  /** 本地刚发出一句、还在路上的那一场。 */
  sendingId?: string | null;
  /** 本地发出的那句已进会话、这一轮还没答完的那一场（状态行 Agent on it，菜单里关 tmux 先问）。 */
  busyId?: string | null;
  /**
   * 原位保留哪一场：人在它上面发出了消息、还没切走。有值的那一刻记下它当时的分区与序位。
   */
  holdId?: string | null;
  /** 这一场留了合法的「要人拍板」卡片：预览换成卡片的问题。 */
  decisionCardOf?: (sessionId: string) => string | null;
  /** 存在待回传 / 积压的异步回调的会话集合。 */
  callbackSessionIds?: ReadonlySet<string>;
  /** 从「…」菜单删掉了一场：选中的正是它时页面退回清单态。 */
  onSessionDeleted?: (sessionId: string) => void;
  /**
   * 置顶名单。页头的「…」菜单也能置顶，两处要改同一份，所以页面那一层持有时从这里传进来；
   * 不传（用例、单独摆左栏）就自己持有一份。
   */
  pins?: SessionPinsState;
  /** 打开 timeline 浮窗。不传时那一颗按钮不可用（用例、单独摆左栏）。 */
  onOpenTimeline?: () => void;
  /**
   * 今天从 timeline 捡回来的名单。卡片「…」菜单里的「从今天移出」与页头是同一份，
   * 页面那一层持有时从这里传进来；不传（用例、单独摆左栏）就长不出那一项。
   */
  today?: SessionTodayState;
  /** 中栏是否正在展示内联新建会话起始页。 */
  creatingNew?: boolean;
  /** 切换中栏内联新建会话起始页；不传时退回左栏自持状态（供单独挂载左栏的组件测试使用）。 */
  onToggleNew?: () => void;
  /** 统一待拍板收件箱状态（由页面层持有；不传时不渲染顶部胶囊，保留独立左栏单测兼容性）。 */
  inbox?: DecisionInboxHookState;
  /** 当前是否处于 `#sessions/inbox` 收件箱视图。 */
  isInboxOpen?: boolean;
  /** 打开收件箱或直达其中某一项。 */
  onOpenInbox?: (proposalId?: string) => void;
}

export default function SessionRail({
  state,
  selectedId,
  onSelect,
  launch = null,
  onCreated,
  onDismissLaunch,
  views,
  forYou,
  sendingId = null,
  busyId = null,
  holdId = null,
  decisionCardOf,
  callbackSessionIds,
  onSessionDeleted,
  pins: pinsProp,
  onOpenTimeline,
  today,
  creatingNew = false,
  onToggleNew,
  inbox,
  isInboxOpen = false,
  onOpenInbox,
}: SessionRailProps) {
  const { sessions, todaySessions, visible, counts, loading, error, filter, setFilter, reload } = state;
  const { t } = useTranslation();
  const showToast = useAppStore((s) => s.showToast);
  const openSearch = useUIStore((s) => s.setSessionSearchOpen);
  const ownPins = useSessionPins();
  const pins = pinsProp ?? ownPins;
  const [newOpen, setNewOpen] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [railFilter, setRailFilter] = useState<RailFilter>(filter === 'for-you' ? 'decision' : 'all');
  const prevPropFilter = useRef(filter);
  useEffect(() => {
    if (prevPropFilter.current !== filter) {
      prevPropFilter.current = filter;
      setRailFilter(filter === 'for-you' ? 'decision' : 'all');
    }
  }, [filter]);

  const selectRailFilter = useCallback(
    (next: RailFilter) => {
      setRailFilter(next);
      setFilter(next === 'decision' ? 'for-you' : 'all');
    },
    [setFilter]
  );

  const runningWorkerParentIds = useMemo(() => {
    const ids = new Set<string>();
    for (const s of sessions) {
      if (s.origin === 'worker' && s.status === 'running' && s.parent_session_id) {
        ids.add(s.parent_session_id);
      }
    }
    return ids;
  }, [sessions]);

  const lifeOf = useCallback(
    (s: WorkbenchSession) =>
      sessionLifecycleOf(s, {
        forYou: forYou.infoOf(s.session_id),
        sending: sendingId === s.session_id,
        agentOnIt: busyId === s.session_id && sendingId !== s.session_id,
        hasDecisionCard: Boolean(decisionCardOf?.(s.session_id)),
        callbackQueued:
          Boolean(s.callback_queued) ||
          (s.callback_inbox?.count ?? 0) > 0 ||
          (callbackSessionIds?.has(s.session_id) ?? false),
        hasRunningWorker: Boolean(s.has_running_worker) || runningWorkerParentIds.has(s.session_id),
      }),
    [forYou, sendingId, busyId, decisionCardOf, callbackSessionIds, runningWorkerParentIds]
  );

  const baseSessions = useMemo(
    () => (todaySessions.length > 0 ? todaySessions : visible),
    [todaySessions, visible]
  );

  const snoozedSessionIds = useMemo(() => {
    const ids = new Set<string>();
    if (!inbox) return ids;
    for (const item of inbox.items) {
      if (item.source === 'session' && item.status === 'snoozed' && item.session_id) {
        ids.add(item.session_id);
      }
    }
    return ids;
  }, [inbox]);

  const railCounts = useMemo<Record<RailFilter, number>>(() => {
    if (baseSessions.length === 0) {
      return {
        all: counts.all,
        decision: 0,
        backlog: 0,
        running: 0,
      };
    }
    let decision = 0;
    let backlog = 0;
    let running = 0;
    for (const s of baseSessions) {
      const k = lifeOf(s).key;
      if (k === 'waiting' && !isScheduledSession(s) && !snoozedSessionIds.has(s.session_id)) {
        decision += 1;
      } else if (k === 'callback') backlog += 1;
      else if (k === 'running') running += 1;
    }
    return {
      all: baseSessions.length,
      decision,
      backlog,
      running,
    };
  }, [baseSessions, counts, lifeOf, snoozedSessionIds]);

  const filteredVisible = useMemo(() => {
    if (railFilter === 'all') return visible;
    if (railFilter === 'decision') {
      const baseIds = new Set(baseSessions.map((b) => b.session_id));
      return baseSessions.filter(
        (s) =>
          !isScheduledSession(s) &&
          !snoozedSessionIds.has(s.session_id) &&
          (lifeOf(s).key === 'waiting' ||
            sessions.some(
              (k) =>
                baseIds.has(k.session_id) &&
                k.parent_session_id === s.session_id &&
                k.relation?.kind === 'branch' &&
                !isScheduledSession(k) &&
                !snoozedSessionIds.has(k.session_id) &&
                lifeOf(k).key === 'waiting'
            ))
      );
    }
    if (railFilter === 'backlog') {
      return baseSessions.filter((s) => lifeOf(s).key === 'callback');
    }
    return baseSessions.filter((s) => lifeOf(s).key === 'running');
  }, [railFilter, visible, baseSessions, lifeOf, sessions, snoozedSessionIds]);
  /** 哪几场把自己派出去的 worker 展开着。默认一场都不展开——清单的主干是主会话。 */
  const [expandedWorkers, setExpandedWorkers] = useState<Set<string>>(new Set());
  /** 认不出谁派的那堆 worker 那一区是不是展开着。默认折起来。 */
  const [orphansOpen, setOrphansOpen] = useState(false);
  /** 「定时任务」那一区是不是展开着。默认折起来，不与用户手动会话混在主干里；直达定时任务会话时初始即展开。 */
  const [schedulesOpen, setSchedulesOpen] = useState(() =>
    Boolean(selectedId && sessions.some((s) => s.session_id === selectedId && isScheduledSession(s)))
  );
  /** 「今天捡回」那一区是不是折起来了。默认摊开——捡回来的就是要一眼看见。 */
  const [pickedCollapsed, setPickedCollapsed] = useState(false);
  /** 「其余会话」那一区是不是折起来了。默认摊开。 */
  const [restCollapsed, setRestCollapsed] = useState(false);
  /** 眼下这条清单已经放进来多少场。滚到底加一批（见 `PAGE_SIZE`）。 */
  const [shown, setShown] = useState(PAGE_SIZE);

  const familyCounts = useMemo(() => {
    let cc = 0;
    let oc = 0;
    let cx = 0;
    let ca = 0;
    for (const s of sessions) {
      if (s.family === 'claude-code') cc += 1;
      else if (s.family === 'opencode') oc += 1;
      else if (s.family === 'codex') cx += 1;
      else if (s.family === 'coreagent') ca += 1;
    }
    return { cc, oc, cx, ca };
  }, [sessions]);

  /**
   * 置顶区摆哪几场。
   *
   * **从整份清单里取，不跟今天走。** 置顶是「我点名要一直摆在上面」的意思，2026-10-19
   * 主人明确要求它不受今天过滤影响：置顶的旧会话即使今天没动过，也照样在首屏。
   *
   * 次序照置顶的次序，不按最后活动时刻重排。名单里有编号、档案里却找不到那场（被删了）
   * 时就是不显示，NEVER 因此把编号从名单里踢掉。
   */
  const pinnedRows = useMemo(() => {
    if (!pins.pinned.length) return [];
    const rank = new Map(pins.pinned.map((id, i) => [id, i]));
    // 次序只照置顶名单；For you 只是一枚标记，不参与这里的排序。
    return sessions
      .filter((s) => rank.has(s.session_id))
      .sort((a, b) => rank.get(a.session_id)! - rank.get(b.session_id)!);
  }, [sessions, pins.pinned]);

  /**
   * 把那一列会话摆成两层：主干是主会话，frago 派出去的 worker 折在派活的那一场下面。
   *
   * **为什么要分层。** 本机两千多场会话里一千五百场是 worker，它们与人自己开的会话
   * 混在同一列里，人找自己刚才谈的那一场要一直往下翻。分层之后主干只剩人开的那几百场，
   * worker 一个都没丢，只是收在它自己该在的地方。
   *
   * 三种去处，判据只看服务端给的两个字段：
   * - 派活的那场会话**也在当前这份清单里** → 折到它下面。
   * - 是 worker 但认不出谁派的（或派活的那场被筛掉了）→ 收进末尾那一区。
   * - 其余 → 主干。
   */
  /** 编号 → 标题。分支会话卡片上那一行「分支自」用；在整份清单里认，原会话被筛掉了也认得出。 */
  const titleOf = useMemo(
    () =>
      new Map(
        sessions.map((s) => [
          s.session_id,
          stripTextQuoteBlocks(stripWebBridgeContext(s.title)) || s.title,
        ])
      ),
    [sessions]
  );

  /**
   * 今天从 Timeline 捡回来的完整上下文组。
   *
   * 主会话、它的 branched 会话与各自的 worker 会话共同构建了上下文，是一个整体：
   * 任何一方被添加到 Today，整棵树上的全部会话一起进入 Today，并在左栏显示为一整个 group。
   */
  const pickedGroupIds = useMemo(() => {
    if (!today) return new Set<string>();
    const seeds = new Set<string>(today.picked);
    for (const s of sessions) {
      if (today.isPicked(s.session_id)) seeds.add(s.session_id);
    }
    return expandSessionGroupIds(sessions, seeds);
  }, [sessions, today]);

  const {
    trunkRows,
    childrenOf,
    branchChildrenOf,
    handoffChildrenOf,
    orphanRows,
    pickedRows,
    scheduleRows,
  } = useMemo(() => {
    // 认父亲要在**整份可见清单 + 置顶区**里认，不是只在下面那一片里认：派活、分出分支或交接的
    // 原会话可能被置顶了（即便原会话自己是昨天的、不在 visible 里），或者在「今天捡回」里，
    // 它的 worker、分支与交接都要跟着它挂在同一棵树下，绝不能脱离原会话掉进 Everything else。
    const allById = new Map(sessions.map((s) => [s.session_id, s]));
    const pinnedSeedIds = new Set(pinnedRows.map((s) => s.session_id));
    const isUnderPinned = (session: WorkbenchSession): boolean => {
      let cur = session.parent_session_id;
      const seen = new Set<string>([session.session_id]);
      while (cur && !seen.has(cur)) {
        if (pinnedSeedIds.has(cur)) return true;
        seen.add(cur);
        cur = allById.get(cur)?.parent_session_id ?? null;
      }
      return false;
    };

    const byId = new Map<string, WorkbenchSession>();
    for (const s of pinnedRows) {
      byId.set(s.session_id, s);
    }
    for (const s of filteredVisible) {
      byId.set(s.session_id, s);
    }
    if (pinnedSeedIds.size > 0) {
      for (const s of sessions) {
        if (!byId.has(s.session_id) && isUnderPinned(s)) {
          byId.set(s.session_id, s);
        }
      }
    }
    // 定时任务 / 本机管理会话（local_ops 或 origin === 'schedule'）默认被 withinToday 从日常主干筛除；
    // 这里把过去 24 小时或正在跑的定时任务会话集中收入「定时任务」独立分组，既不混入用户手动会话，又可随时展开查看。
    const todayFloor = startOfToday();
    const matchesRailFilter = (s: WorkbenchSession): boolean => {
      if (railFilter === 'all') return true;
      if (railFilter === 'decision') return false;
      const k = lifeOf(s).key;
      if (railFilter === 'backlog') return k === 'callback';
      return k === 'running';
    };
    const isRecentOrRunning = (s: WorkbenchSession): boolean =>
      s.status === 'running' || (s.last_reply_at ?? s.created_at) >= todayFloor;

    for (const s of sessions) {
      if (byId.has(s.session_id) || pins.isPinned(s.session_id)) continue;
      if (!isScheduledSession(s)) continue;
      if (!isRecentOrRunning(s) || !matchesRailFilter(s)) continue;
      byId.set(s.session_id, s);
    }
    // 若定时任务会话派出了子 worker / 分支，一并收入树下避免孤立。
    if (railFilter === 'all') {
      for (const s of sessions) {
        if (byId.has(s.session_id) || !s.parent_session_id) continue;
        const p = byId.get(s.parent_session_id);
        if (p && isScheduledSession(p) && isRecentOrRunning(s)) {
          byId.set(s.session_id, s);
        }
      }
    }
    // 路由直达或搜索选中了 24 小时之前 / 本机管理会话时，在「全部」档把该会话所属家族组
    // 一并放入左栏，保证当前打开的会话在左栏有对应选中卡。
    if (railFilter === 'all' && selectedId && !byId.has(selectedId) && allById.has(selectedId)) {
      for (const memberId of getSessionGroupIds(sessions, selectedId)) {
        const member = allById.get(memberId);
        if (member && !byId.has(memberId)) {
          byId.set(memberId, member);
        }
      }
    }
    // 全部档位下，若某条交接会话今天在可见列表中，把它的交接祖先链也一并认进 byId，保证跨零点交接不断组。
    if (railFilter === 'all') {
      for (const s of Array.from(byId.values())) {
        if (s.relation?.kind !== 'handoff') continue;
        let cur = s.parent_session_id;
        const seen = new Set<string>([s.session_id]);
        while (cur && !seen.has(cur)) {
          seen.add(cur);
          const parentSession = allById.get(cur);
          if (!parentSession) break;
          if (!byId.has(cur)) byId.set(cur, parentSession);
          if (parentSession.relation?.kind !== 'handoff') break;
          cur = parentSession.parent_session_id;
        }
      }
    }
    const present = new Set(byId.keys());
    const children = new Map<string, WorkbenchSession[]>();
    const branches = new Map<string, WorkbenchSession[]>();
    const handoffs = new Map<string, WorkbenchSession[]>();
    const trunk: WorkbenchSession[] = [];
    const orphans: WorkbenchSession[] = [];
    const picked: WorkbenchSession[] = [];
    const schedules: WorkbenchSession[] = [];
    const placedRoots = new Set<string>();

    /**
     * 找出一场子会话在当前可见列表里能够挂载的最近非平铺 worker 祖先（主会话、分支会话、交接会话，
     * 或已被用户置顶的祖先会话）。若直接父会话是一条平铺 worker（无论是否在当前 24h 可见窗口内），
     * 则继续向上追溯到可见的真实宿主，保证多级子会话完整收进同一个 group 而不误落孤儿区。
     */
    const resolveHostParent = (session: WorkbenchSession): string | null => {
      let cur = session.parent_session_id;
      const seen = new Set<string>([session.session_id]);
      while (cur && !seen.has(cur)) {
        seen.add(cur);
        if (present.has(cur)) {
          if (pins.isPinned(cur)) return cur;
          const pSession = byId.get(cur);
          const isFlatWorker =
            pSession?.origin === 'worker' &&
            pSession?.relation?.kind !== 'branch' &&
            pSession?.relation?.kind !== 'handoff';
          if (!isFlatWorker) return cur;
          cur = pSession?.parent_session_id ?? null;
          continue;
        }
        const offscreenParent = allById.get(cur);
        const isOffscreenFlatWorker =
          offscreenParent?.origin === 'worker' &&
          offscreenParent?.relation?.kind !== 'branch' &&
          offscreenParent?.relation?.kind !== 'handoff';
        if (isOffscreenFlatWorker) {
          cur = offscreenParent.parent_session_id ?? null;
          continue;
        }
        break;
      }
      const hostId = session.host_session_id ?? null;
      if (hostId && hostId !== session.session_id && present.has(hostId)) {
        return hostId;
      }
      return null;
    };

    /** 沿交接链向上找根会话，使整组在主干里排在最新那场交接会话所在的位置。 */
    const resolveHandoffRoot = (session: WorkbenchSession): WorkbenchSession => {
      let cur = session;
      const seen = new Set<string>([session.session_id]);
      while (cur.relation?.kind === 'handoff') {
        const parentId = resolveHostParent(cur);
        if (!parentId || seen.has(parentId)) break;
        const parentSession = byId.get(parentId);
        if (!parentSession) break;
        seen.add(parentId);
        cur = parentSession;
      }
      return cur;
    };

    const placeTrunkOrPicked = (root: WorkbenchSession) => {
      if (placedRoots.has(root.session_id) || pins.isPinned(root.session_id)) return;
      if (resolveHostParent(root) !== null) return;
      if (root.relation?.kind === 'branch' || root.relation?.kind === 'handoff') return;
      if (root.origin === 'worker') return;
      placedRoots.add(root.session_id);
      if (pickedGroupIds.has(root.session_id)) {
        picked.push(root);
      } else if (isScheduledSession(root)) {
        schedules.push(root);
      } else {
        trunk.push(root);
      }
    };

    for (const session of byId.values()) {
      // 置顶的那几场由置顶区去摆，这里只管下面那一片。置顶不跟今天走，也不跟捡回走：
      // 同一场在 Pinned 里已经有一张，不再在「今天捡回」里重复一张。
      if (pins.isPinned(session.session_id)) continue;

      const hostParent = resolveHostParent(session);

      /**
       * **交接会话与原会话装进同一个容器，并在组内向上排列（如 #3 → #2 → #1）。**
       * 当交接产生的新会话排在可见列表更靠前的位置时，顺手把整组的根会话提前到该位置，
       * 避免新交接出的会话被旧会话拽回列表底部。
       */
      if (session.relation?.kind === 'handoff') {
        if (hostParent) {
          const bucket = handoffs.get(hostParent);
          if (bucket) bucket.push(session);
          else handoffs.set(hostParent, [session]);
          placeTrunkOrPicked(resolveHandoffRoot(session));
        } else if (pickedGroupIds.has(session.session_id)) {
          placedRoots.add(session.session_id);
          picked.push(session);
        } else if (isScheduledSession(session)) {
          placedRoots.add(session.session_id);
          schedules.push(session);
        } else {
          placedRoots.add(session.session_id);
          trunk.push(session);
        }
        continue;
      }

      /**
       * **分支会话和原会话装进同一个容器。** 分支是人亲手起的、等的也是人；把它摊在主干上，
       * 人看不出它从哪里来。装进容器后，顺序是父卡 → 父的 worker → 分支卡 → 分支的 worker，
       * 层级一眼能读。无论是日常在今天活跃的，还是通过 Today 整组捡回的，都与主会话合成一整组展示。
       */
      if (session.relation?.kind === 'branch') {
        if (hostParent) {
          const bucket = branches.get(hostParent);
          if (bucket) bucket.push(session);
          else branches.set(hostParent, [session]);
        } else if (pickedGroupIds.has(session.session_id)) {
          placedRoots.add(session.session_id);
          picked.push(session);
        } else if (isScheduledSession(session)) {
          placedRoots.add(session.session_id);
          schedules.push(session);
        } else {
          placedRoots.add(session.session_id);
          trunk.push(session);
        }
        continue;
      }

      if (hostParent) {
        const bucket = children.get(hostParent);
        if (bucket) bucket.push(session);
        else children.set(hostParent, [session]);
        continue;
      }

      if (placedRoots.has(session.session_id)) continue;

      /**
       * 今天从 timeline 捡回来的上下文组根会话（或认不出父会话的独立捡回会话），
       * 摆在 Pinned 下面的「今天捡回」区；它的分支与 worker 已经挂在 `branches` 与 `children` 下，
       * 渲染时经 `trunkWithKids` 作为一整个 group 一起摆出来。
       */
      if (pickedGroupIds.has(session.session_id)) {
        placedRoots.add(session.session_id);
        picked.push(session);
        continue;
      }

      if (isScheduledSession(session)) {
        placedRoots.add(session.session_id);
        schedules.push(session);
      } else if (session.origin === 'worker') {
        orphans.push(session);
      } else {
        placedRoots.add(session.session_id);
        trunk.push(session);
      }
    }

    // 同一父会话下若有多条交接，按标题尾号 #N（或创建时间 / 最近活动时间）倒序，确保最新序号排在最上面。
    const handoffNumber = (s: WorkbenchSession): number => {
      const m = /#(\d+)\s*$/.exec(s.title);
      return m ? Number(m[1]) : 0;
    };
    for (const bucket of handoffs.values()) {
      bucket.sort((a, b) => {
        const numDiff = handoffNumber(b) - handoffNumber(a);
        if (numDiff !== 0) return numDiff;
        if (b.created_at !== a.created_at) return b.created_at - a.created_at;
        return activityTs(b) - activityTs(a);
      });
    }

    return {
      trunkRows: trunk,
      childrenOf: children,
      branchChildrenOf: branches,
      handoffChildrenOf: handoffs,
      orphanRows: orphans,
      pickedRows: picked,
      scheduleRows: schedules,
    };
  }, [sessions, pinnedRows, filteredVisible, pins, pickedGroupIds, railFilter, selectedId, lifeOf]);

  /**
   * 主干不再按 For you 拆区。服务端已经按创建时刻排好，For you 只在卡片上挂一枚标记；
   * 把它抽出来单独成区，等于重新打乱「创建时间固定」这件事。
   *
   * 原位保留记的是**上一次画出来的**分区；清单重排（置顶/取消置顶）时按这一格摆。
   */
  const natural = useMemo<RailSections>(
    () => ({ pinned: pinnedRows, rest: trunkRows }),
    [pinnedRows, trunkRows]
  );
  const lastNatural = useRef(natural);
  useEffect(() => {
    lastNatural.current = natural;
  });
  const [held, setHeld] = useState<HeldSlot | null>(null);
  const [heldFor, setHeldFor] = useState<string | null>(null);
  if (heldFor !== holdId) {
    setHeldFor(holdId);
    setHeld(holdId ? slotOf(lastNatural.current, holdId) : null);
  }
  // 保留期间在菜单里置顶 / 取消置顶了：它该去置顶区或离开置顶区，不再按原位摆。
  const heldValid = held !== null && (held.section === 'pinned') === pins.isPinned(held.sessionId);
  const placed = useMemo(() => placeHeld(natural, heldValid ? held : null), [natural, held, heldValid]);
  const { pinned: pinnedPlaced, rest: restPlaced } = placed;

  /**
   * 这一批清单放到哪儿了。预算只喂主干；末尾那一区默认折着，折着不占名额。
   */
  const orphansVisible = orphansOpen;
  const pagedRest = useMemo(() => restPlaced.slice(0, shown), [restPlaced, shown]);
  const pagedOrphans = useMemo(
    () => (orphansVisible ? orphanRows.slice(0, Math.max(0, shown - restPlaced.length)) : []),
    [orphansVisible, orphanRows, shown, restPlaced.length]
  );
  const loadable = restPlaced.length + (orphansVisible ? orphanRows.length : 0);
  const loaded = pagedRest.length + pagedOrphans.length;
  const hasMore = loaded < loadable;

  useEffect(() => {
    setShown(PAGE_SIZE);
  }, [railFilter]);

  // 路由直达或搜索选中了折叠在父会话下的 worker、定时任务会话、末尾孤立 worker 或超出首屏分页的会话时，
  // 自动展开对应分组或扩充分页，让当前选中的卡片在左栏可见。
  useEffect(() => {
    if (!selectedId) return;
    const isUnderSchedule = (sid: string): boolean => {
      if (scheduleRows.some((s) => s.session_id === sid)) return true;
      return scheduleRows.some((root) => {
        const queue = [root.session_id];
        const seen = new Set<string>();
        while (queue.length > 0) {
          const cur = queue.shift()!;
          if (seen.has(cur)) continue;
          seen.add(cur);
          if (cur === sid) return true;
          for (const k of childrenOf.get(cur) ?? []) queue.push(k.session_id);
          for (const b of branchChildrenOf.get(cur) ?? []) queue.push(b.session_id);
          for (const h of handoffChildrenOf.get(cur) ?? []) queue.push(h.session_id);
        }
        return false;
      });
    };
    if (isUnderSchedule(selectedId)) {
      setSchedulesOpen(true);
    }
    for (const [parentId, kids] of childrenOf.entries()) {
      if (kids.some((k) => k.session_id === selectedId)) {
        setExpandedWorkers((prev) => {
          if (prev.has(parentId)) return prev;
          const next = new Set(prev);
          next.add(parentId);
          return next;
        });
        return;
      }
    }
    if (orphanRows.some((s) => s.session_id === selectedId)) {
      setOrphansOpen(true);
    }
  }, [selectedId, childrenOf, branchChildrenOf, handoffChildrenOf, orphanRows, scheduleRows]);

  useEffect(() => {
    if (!selectedId) return;
    const idx = restPlaced.findIndex((s) => s.session_id === selectedId);
    if (idx >= shown) {
      setShown(Math.ceil((idx + 1) / PAGE_SIZE) * PAGE_SIZE);
    }
  }, [selectedId, restPlaced, shown]);

  /**
   * 摆进列表的每一行：分区标题与会话卡走同一条队。
   *
   * 一场都没置顶时不长任何分区标题，整片就是一个单列清单——空着的分区标题只是噪音。
   * 末尾那一区同理：没有认不出出处的 worker 就不长那行标题。
   */
  const rows = useMemo<RailRow[]>(() => {
    /**
     * 一个会话连同它派出去的 worker、分出去的分支，摆成一段连续的清单。
     *
     * 顺序照原型：父卡 → 父的 worker（展开时）→ 分支卡 → 分支的 worker（展开时）。
     * 分支可以再分分支，递归接在后面；所有行同属最外层那个分支容器。
     * `depth` 只负责缩进，分支卡用 `branchCard` 画整卡描边，不套 worker 的折角样式。
     */
    const trunkWithKids = (
      session: WorkbenchSession,
      inPinned = false,
      depth = 0,
      branchCard = false,
      inGroupContainer = false
    ): SessionRow[] => {
      const kids = childrenOf.get(session.session_id) ?? [];
      const branches = branchChildrenOf.get(session.session_id) ?? [];
      const handoffs = handoffChildrenOf.get(session.session_id) ?? [];
      const hasGroupPeers = inGroupContainer || branches.length > 0 || handoffs.length > 0;
      const expanded = expandedWorkers.has(session.session_id);
      const head: SessionRow = {
        kind: 'session',
        session,
        workerCount: kids.length,
        workersExpanded: expanded,
        inPinned,
        indent: depth,
        branchCard,
      };
      const selfOut: SessionRow[] = [head];
      if (kids.length && expanded) {
        // 展开之后这一组被一个框圈起来：主会话那行画上半框，子会话画两侧，末一行收底。
        head.groupPos = 'head';
        selfOut.push(
          ...kids.map((kid, i) => ({
            kind: 'session' as const,
            session: kid,
            nested: true,
            indent: depth + 1,
            inPinned,
            groupPos: (i === kids.length - 1 ? 'tail' : 'mid') as GroupPos,
          }))
        );
      }
      for (const branch of branches) {
        selfOut.push(...trunkWithKids(branch, inPinned, depth, true, true));
      }
      // 交接会话在组内向上排列（如 #3 排在 #2 上面，#2 排在 #1 上面）。
      const handoffOut: SessionRow[] = [];
      for (const handoff of handoffs) {
        handoffOut.push(...trunkWithKids(handoff, inPinned, depth, true, true));
      }
      const out: SessionRow[] = [...handoffOut, ...selfOut];
      // 只有最外层这段需要画容器；里层的分支与交接继续用同一个框，不再各画一圈。
      if (depth === 0 && !inGroupContainer && hasGroupPeers) {
        /* 组内主次：第一张非 worker 的卡是这一组的源头主卡，浮起在暗槽之上；其余派生卡退到暗槽底。
           展开的 worker 行两样都不是，它靠缩进和折角说自己是从属的。 */
        return out.map((row, i) => ({
          ...row,
          branchPos: i === 0 ? 'head' : i === out.length - 1 ? 'tail' : 'mid',
          branchRoot: !row.nested && i === 0,
          branchCard: !row.nested && i > 0,
        }));
      }
      return out;
    };

    const out: RailRow[] = [];
    if (pins.pinned.length) {
      out.push({ kind: 'pinned-header' });
      if (!pins.collapsed) out.push(...pinnedPlaced.flatMap((s) => trunkWithKids(s, true)));
    }
    /* 今天捡回来的紧跟 Pinned 之后（主人 2026-10-19 定的位置）。这一区与其余分区同一套标题样式，
       点标题可以折起来，折起来时只留标题和条数。 */
    if (pickedRows.length) {
      out.push({ kind: 'picked-header', count: pickedRows.length });
      if (!pickedCollapsed) out.push(...pickedRows.flatMap((s) => trunkWithKids(s)));
    }
    /* 今天捡回与其余会话之间也要一道水平分割线加分区标题，所以只要主干还有内容就推这一行，
       不再要求「有置顶」才推——那条旧条件会让没有置顶时两个区黏在一起分不出来。 */
    if ((pins.pinned.length > 0 || pickedRows.length > 0) && pagedRest.length) {
      out.push({ kind: 'rest-header', count: restPlaced.length });
    }
    if (!restCollapsed) out.push(...pagedRest.flatMap((s) => trunkWithKids(s)));
    if (scheduleRows.length) {
      out.push({ kind: 'schedules-header', count: scheduleRows.length });
      if (schedulesOpen) {
        out.push(...scheduleRows.flatMap((s) => trunkWithKids(s)));
      }
    }
    if (orphanRows.length) {
      out.push({ kind: 'workers-header' });
      out.push(
        ...pagedOrphans.map((session) => ({ kind: 'session' as const, session, nested: true }))
      );
    }
    return out;
  }, [
    pins.pinned.length,
    pins.collapsed,
    pickedCollapsed,
    restCollapsed,
    schedulesOpen,
    pinnedPlaced,
    pickedRows,
    pagedRest,
    restPlaced.length,
    scheduleRows,
    childrenOf,
    branchChildrenOf,
    handoffChildrenOf,
    orphanRows.length,
    pagedOrphans,
    expandedWorkers,
  ]);

  /**
   * 选中那一条在这张清单里排第几行，以及它此刻在不在视野里。
   *
   * 不在视野里就在筛选区下面摆一行「Current session is below ↓」。选中那条在折起的置顶组
   * 里时同样摆：点一下先展开置顶组，再滚过去。
   */
  const virtuoso = useRef<VirtuosoHandle>(null);
  const [range, setRange] = useState<{ startIndex: number; endIndex: number } | null>(null);
  const selectedIndex = useMemo(
    () =>
      selectedId
        ? rows.findIndex((r) => r.kind === 'session' && r.session.session_id === selectedId)
        : -1,
    [rows, selectedId]
  );
  const selectedHiddenInPins =
    selectedIndex < 0 && Boolean(selectedId) && pins.collapsed && pins.isPinned(selectedId ?? '');
  const pendingScroll = useRef(false);
  const offscreen: 'above' | 'below' | null = selectedHiddenInPins
    ? 'below'
    : selectedIndex < 0 || !range
      ? null
      : selectedIndex < range.startIndex
        ? 'above'
        : selectedIndex > range.endIndex
          ? 'below'
          : null;
  const scrollToSelected = () => {
    if (selectedHiddenInPins) {
      pendingScroll.current = true;
      pins.setCollapsed(false);
      return;
    }
    if (selectedIndex >= 0) virtuoso.current?.scrollToIndex({ index: selectedIndex, align: 'center' });
  };
  // 置顶组刚被展开：等它的行摆进清单再滚
  useEffect(() => {
    if (!pendingScroll.current || selectedIndex < 0) return;
    pendingScroll.current = false;
    virtuoso.current?.scrollToIndex({ index: selectedIndex, align: 'center' });
  }, [selectedIndex]);
  const selectedForYou = selectedId ? forYou.infoOf(selectedId) : null;

  /** 可关终端那一块摊没摊开，以及勾了哪几个（默认全勾）。 */
  const [closeOpen, setCloseOpen] = useState(false);
  const [unchecked, setUnchecked] = useState<Set<string>>(new Set());
  const [closing, setClosing] = useState(false);
  const closable = forYou.closable;
  const toClose = closable.filter((r) => !unchecked.has(r.name));
  const closeChecked = async () => {
    if (!toClose.length) return;
    setClosing(true);
    try {
      const res = await closeTmuxSessions(toClose.map((r) => r.name));
      showToast(t('workbench.rail.closedTerminals', { count: res.closed }), res.failed ? 'error' : 'success');
      setCloseOpen(false);
      setUnchecked(new Set());
      forYou.refresh();
      void reload();
    } catch (e) {
      showToast(e instanceof Error ? e.message : String(e), 'error');
    } finally {
      setClosing(false);
    }
  };

  /**
   * 展开末尾那一区。
   *
   * 展开的同时先给它一批名额：主干还没摆完时，那一区的名额是 0，人点开会看到一个写着
   * 一千两百场的标题底下一条都没有。展开这一下本身就是"我要看它们"，名额跟上。
   */
  const toggleOrphans = () => {
    const opening = !orphansOpen;
    if (opening) setShown((s) => Math.max(s, restPlaced.length + PAGE_SIZE));
    setOrphansOpen(opening);
  };

  const toggleWorkers = (session: WorkbenchSession) => {
    setExpandedWorkers((prev) => {
      const next = new Set(prev);
      if (!next.delete(session.session_id)) next.add(session.session_id);
      return next;
    });
  };

  const handleTogglePin = async (session: WorkbenchSession) => {
    const wasPinned = pins.isPinned(session.session_id);
    try {
      await pins.toggle(session.session_id);
      // 折起来的时候置顶一场，那一场会立刻消失在眼前。说一句它去哪了。
      if (!wasPinned && pins.collapsed) {
        showToast(t('workbench.rail.pinnedToastCollapsed'), 'success');
      }
    } catch (e) {
      showToast(
        e instanceof Error ? e.message : t('workbench.errors.pinSaveFailedPlain'),
        'error'
      );
    }
  };

  /** 卡片「…」菜单里的「从今天移出」：撤掉捡回来的那一组，今天没再动过的会话随即收起。 */
  const handleRemoveToday = async (session: WorkbenchSession) => {
    if (!today) return;
    try {
      const groupIds = getSessionGroupIds(sessions, session.session_id);
      const pickedInGroup = groupIds.filter(
        (id) => today.isPicked(id) || today.picked.includes(id)
      );
      if (pickedInGroup.length > 0 && !pickedInGroup.includes(session.session_id)) {
        for (const id of pickedInGroup) {
          await today.toggle(id);
        }
      } else {
        await today.toggle(session.session_id);
      }
    } catch (e) {
      showToast(
        e instanceof Error ? e.message : t('workbench.errors.todaySaveFailedPlain'),
        'error'
      );
    }
  };

  /**
   * 清单头尾那两块。
   *
   * 尾巴上报这一刻放了多少、还有多少——滚动条不再是"全部会话"的长度之后，人需要另一处
   * 知道下面还有没有东西。全部放完就把这行收掉，只留原来那点留白：都摆出来了还挂着一行
   * 数字，是在报一件已经没有悬念的事。
   *
   * 用 `useMemo` 兜住：这两个组件的**身份**一变，列表会把它们整个重挂载，滚动位置跟着跳。
   */
  const listComponents = useMemo(
    () => ({
      Header: () => <div className="h-2" />,
      Footer: () =>
        hasMore ? (
          <div
            data-testid="rail-page-progress"
            className="px-2.5 pb-4 pt-2 text-center text-[11px] text-text-muted"
          >
            {t('workbench.rail.pageProgress', { shown: loaded, total: loadable })}
          </div>
        ) : (
          <div className="h-4" />
        ),
    }),
    [hasMore, loaded, loadable, t]
  );

  /**
   * 点开一场会话。
   *
   * 顺手记一笔「这一场我此刻看过了」——For you 那一条停下之后没点开过的，标题加粗，
   * 不记的话它一直是粗的。
   */
  const handleSelect = useCallback(
    (sessionId: string) => {
      views.markViewed(sessionId);
      onSelect(sessionId);
    },
    [views, onSelect]
  );

  /**
   * 这一场此刻开在 tmux 里：会话清单的 `in_tmux`（只按名字对），或 tmux 清单认得出它（按
   * 屏底自报的编号，`frago agent` 拉起的那些名字对不上也认得出）。
   */
  const tmuxIds = useMemo(
    () => new Set(forYou.rows.map((r) => r.session_id).filter(Boolean) as string[]),
    [forYou.rows]
  );
  const inTmuxOf = (session: WorkbenchSession) =>
    views.isInTmux(session) || tmuxIds.has(session.session_id);

  /** 从「…」菜单关掉了 tmux：两份清单都重取，流光与菜单里那一项随之消失。 */
  const handleStopped = () => {
    forYou.refresh();
    void reload();
  };

  /** 从「…」菜单删掉了一场：清单重取；删的正是选中那场由页面退回清单态。 */
  const handleDeleted = (session: WorkbenchSession) => {
    onSessionDeleted?.(session.session_id);
    void reload();
  };

  const handleCopy = async (session: WorkbenchSession) => {
    const cmd = resumeCommand(session);
    // 这一家没有续接命令（CoreAgent）。按钮本来就不长出来，这里再拦一道：拦不住的话
    // 剪贴板里会落进一句 "null"，人粘到终端里才发现。
    if (!cmd) return;
    try {
      await navigator.clipboard.writeText(cmd);
      setCopiedId(session.session_id);
      showToast(t('workbench.rail.copied'), 'success');
      setTimeout(() => setCopiedId((cur) => (cur === session.session_id ? null : cur)), 1500);
    } catch {
      showToast(t('workbench.rail.copyFailed'), 'error');
    }
  };

  const inboxPendingItems = useMemo(
    () => (inbox ? inbox.items.filter((i) => i.status === 'pending') : []),
    [inbox]
  );

  return (
    <aside className="flex h-full min-h-0 w-full flex-col border-r border-border-color bg-bg-secondary">
      {inbox ? (
        <div className="inbox-dock shrink-0" data-testid="rail-inbox-dock">
          <div className={`inbox-capsule-row ${isInboxOpen ? 'active' : ''}`}>
            <button
              type="button"
              className="inbox-capsule"
              id="rail-inbox-toggle"
              data-testid="rail-inbox-capsule"
              onClick={() => onOpenInbox?.()}
              title={t('workbench.inbox.capsuleTooltip')}
            >
              <span
                className={`inbox-pill-cnt ${inbox.counts.pending ? '' : 'zero'}`}
                id="rail-inbox-cnt"
                data-testid="rail-inbox-cnt"
              >
                {inbox.counts.pending}
              </span>
              <span className="inbox-capsule-title">{t('workbench.inbox.capsuleTitle')}</span>
              <span className="inbox-capsule-sub" id="rail-inbox-sub">
                {inbox.counts.pending > 0
                  ? t('workbench.inbox.capsuleSubPending', {
                      schedule: inbox.counts.schedule,
                      session: inbox.counts.session,
                    })
                  : t('workbench.inbox.capsuleSubZero', { snoozed: inbox.counts.snoozed })}
              </span>
            </button>
            <button
              type="button"
              className="inbox-chev-btn"
              id="rail-inbox-chevron"
              data-testid="rail-inbox-chevron"
              aria-expanded={inbox.railExpanded}
              title={
                inbox.railExpanded
                  ? t('workbench.inbox.collapseDrawer')
                  : t('workbench.inbox.expandDrawer')
              }
              onClick={(e) => {
                e.stopPropagation();
                inbox.toggleRailExpanded();
              }}
            >
              {inbox.railExpanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
            </button>
          </div>
          {inbox.railExpanded ? (
            <div
              className="inbox-mini-drawer"
              id="rail-mini-drawer"
              data-testid="rail-inbox-mini-drawer"
            >
              {inboxPendingItems.length > 0 ? (
                inboxPendingItems.map((item) => (
                  <button
                    key={item.proposal_id}
                    type="button"
                    className={`inbox-mini-item ${
                      isInboxOpen && inbox.selectedProposalId === item.proposal_id ? 'sel' : ''
                    }`}
                    data-testid={`rail-inbox-mini-item-${item.proposal_id}`}
                    onClick={() => onOpenInbox?.(item.proposal_id)}
                  >
                    <div className="inbox-mini-top">
                      <span
                        className={`inbox-pill ${item.source === 'schedule' ? 'src-sch' : 'src-ses'}`}
                        style={{ height: 16, fontSize: 10, padding: '0 5px' }}
                      >
                        {item.source === 'schedule'
                          ? t('workbench.inbox.srcShortSchedule')
                          : t('workbench.inbox.srcShortSession')}
                      </span>
                      <span className="inbox-mini-ttl trunc">{item.title}</span>
                    </div>
                    <div className="inbox-mini-meta">
                      <span>{item.employee_name || item.employee_id || item.source_label}</span>
                      <span>·</span>
                      <span
                        className={
                          item.risk === 'high'
                            ? 'text-accent-error'
                            : item.risk === 'medium'
                              ? 'text-accent-warning'
                              : undefined
                        }
                      >
                        {item.risk_label}
                      </span>
                      <span style={{ marginLeft: 'auto' }}>
                        {formatInboxMiniTime(item.updated_at || item.created_at)}
                      </span>
                    </div>
                  </button>
                ))
              ) : (
                <div className="inbox-mini-empty" data-testid="rail-inbox-mini-empty">
                  {t('workbench.inbox.miniEmpty', { snoozed: inbox.counts.snoozed })}
                </div>
              )}
            </div>
          ) : null}
        </div>
      ) : null}
      <div className="rail-top shrink-0 space-y-1.5 border-b border-border-color px-2.5 pb-2.5 pt-2.5">
        {/* 搜索入口与新建挤在一行。新建从一整块实心绿降成右边一颗中性图标按钮：人来这一页
            是为了找会话、接着说话，这一屏唯一的实心绿留给 Send。 */}
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => openSearch(true)}
            data-testid="session-search-trigger"
            aria-label={t('sessionSearch.label')}
            className="flex h-7 min-w-0 flex-1 items-center gap-1.5 rounded-[8px] bg-bg-subtle px-2.5 text-[13px] text-text-muted transition-colors duration-200 hover:bg-bg-hover hover:text-text-secondary"
          >
            <Search size={14} strokeWidth={1.5} className="shrink-0" />
            <span className="min-w-0 flex-1 truncate text-left">{t('sessionSearch.trigger')}</span>
            <kbd className="shrink-0 rounded-[4px] border border-border-color px-1 font-mono text-[11px] leading-[16px]">
              {modKey}K
            </kbd>
          </button>
          <button
            type="button"
            onClick={() => (onToggleNew ? onToggleNew() : setNewOpen((v) => !v))}
            data-testid="new-session"
            aria-label={t('workbench.rail.newSession')}
            aria-pressed={creatingNew || newOpen}
            title={t('workbench.rail.newSession')}
            className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] border transition-colors duration-200 ${
              creatingNew || newOpen
                ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] text-text-primary'
                : 'border-border-color text-text-secondary hover:bg-bg-hover hover:text-text-primary'
            }`}
          >
            <Plus size={16} strokeWidth={1.5} />
          </button>
        </div>

        {/* Timeline 的入口与左栏口径说明。时间范围不再是左栏的题目——左栏只摆今天；
            要看这台机器上的全部会话、按时间轴找旧会话，进 Timeline（见 `SessionTimeline`）。
            右端照旧放刷新：对整张清单的动作，与这张清单怎么摆同属一行。 */}
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={onOpenTimeline}
            data-testid="open-timeline"
            title={t('workbench.rail.timelineHint')}
            className="flex h-6 items-center gap-1 rounded-[6px] px-1.5 text-[12px] text-text-secondary transition-colors duration-200 hover:bg-bg-hover hover:text-text-primary"
          >
            <CalendarDays size={13} strokeWidth={1.5} className="shrink-0" />
            <span>{t('workbench.rail.timeline')}</span>
          </button>
          <span className="text-[11px] text-text-muted" title={t('workbench.rail.todayOnlyHint')}>
            {t('workbench.rail.todayOnly')}
          </span>
          <span className="flex-1" />
          <button
            type="button"
            onClick={() => {
              void reload();
              forYou.refresh();
            }}
            disabled={loading}
            aria-label={t('workbench.rail.reload')}
            title={t('workbench.rail.reload')}
            className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] text-text-muted transition-colors duration-200 hover:bg-bg-hover hover:text-text-primary disabled:opacity-50"
          >
            {loading ? (
              <Loader2 size={14} strokeWidth={1.5} className="animate-spin" />
            ) : (
              <RefreshCw size={14} strokeWidth={1.5} />
            )}
          </button>
        </div>

        <div
          className="chips flex flex-nowrap items-center gap-[3px] overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
          data-testid="rail-filters"
        >
          {RAIL_FILTERS.map((item) => {
            const active = railFilter === item.id;
            const count = railCounts[item.id];
            const isZero = (item.id === 'backlog' || item.id === 'running') && count === 0 && !active;
            const chipTone = item.warn
              ? active
                ? WARN_CHIP_ON
                : WARN_CHIP_OFF
              : active
                ? CHIP_ON
                : CHIP_OFF;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => selectRailFilter(item.id)}
                aria-pressed={active}
                title={item.title}
                data-testid={`list-filter-${item.id}`}
                className={`chip ${item.warn ? 'warn-chip' : ''} ${active ? 'on' : ''} ${
                  isZero ? 'is-zero opacity-[0.48]' : ''
                } flex h-[22px] shrink-0 items-center gap-[3px] whitespace-nowrap rounded-[12px] px-[5px] text-[11px] transition-colors duration-200 ${chipTone}`}
              >
                <span>{t(item.i18nKey, item.fallback)}</span>
                <span className={`n font-mono ${item.warn && count > 0 ? 'font-semibold' : 'opacity-65'}`}>
                  {count}
                </span>
              </button>
            );
          })}
        </div>

        {/* 可关的终端：客户端已经退出、只剩一个 shell 的那几个。在等你的、在忙的都不算。
            一个都没有时这一行不出现。 */}
        {closable.length ? (
          <div data-testid="closable-terminals" className="text-[11px]">
            <button
              type="button"
              onClick={() => setCloseOpen((v) => !v)}
              aria-expanded={closeOpen}
              className="flex items-center gap-1 text-text-muted hover:text-text-secondary"
            >
              {closeOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
              {t('workbench.rail.idleTerminals', { count: closable.length })}
            </button>
            {closeOpen ? (
              <div className="mt-1.5 space-y-1 rounded-[8px] border border-border-color bg-bg-primary p-2">
                {closable.map((r) => (
                  <label key={r.name} className="flex cursor-pointer items-start gap-2">
                    <input
                      type="checkbox"
                      checked={!unchecked.has(r.name)}
                      onChange={() =>
                        setUnchecked((prev) => {
                          const next = new Set(prev);
                          if (!next.delete(r.name)) next.add(r.name);
                          return next;
                        })
                      }
                      className="mt-[2px]"
                    />
                    <span className="flex min-w-0 flex-col">
                      <span className="truncate font-mono text-text-secondary">
                        {r.name.replace(/^frago-agent-/, '')}
                      </span>
                      <span className="text-text-muted">
                        {r.last_stop_at
                          ? t('workbench.rail.idleFor', { age: shortAge(Date.parse(r.last_stop_at)) })
                          : t('workbench.rail.clientExited')}
                      </span>
                    </span>
                  </label>
                ))}
                <button
                  type="button"
                  data-testid="close-terminals"
                  disabled={!toClose.length || closing}
                  onClick={() => void closeChecked()}
                  className="mt-1 flex w-full items-center justify-center gap-1 rounded-[6px] border border-border-color px-2 py-1 text-text-secondary hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
                >
                  {closing ? <Loader2 size={11} className="animate-spin" /> : null}
                  {t('workbench.rail.closeTerminals', { count: toClose.length })}
                </button>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>

      {/* 正在起的那一场先占一行。它摆在滚动区**外面**：这一行的意义是"你刚建的那场在
          这儿"，滚下去看不见就等于没有。直接采用与普通会话一致的两行卡片结构（标题 + 状态行），会话真进了
          清单它自己就消失，位置随即让给真那一行。 */}
      {launch ? (
        <div className="shrink-0 px-1 pt-2">
          <div
            data-testid="rail-launch"
            data-phase={launch.phase}
            data-employee={launch.employeeId ?? undefined}
            data-emp-color={
              launch.employeeId
                ? resolveEmployeeColor(launch.employeeColor, launch.employeeId)
                : undefined
            }
            onClick={() => {
              if (launch.sessionId) onSelect(launch.sessionId);
            }}
            className={`group/session relative w-full rounded-[8px] ${
              launch.employeeId ? 'overflow-hidden p-0' : 'px-3 pb-[7px] pt-2'
            } text-left transition-colors duration-200 ${
              !creatingNew && (selectedId === null || selectedId === launch.sessionId)
                ? 'bg-[var(--sel-bg)] [box-shadow:inset_0_0_0_1px_var(--sel-border),var(--sel-shadow)]'
                : launch.employeeId
                  ? 'bg-[var(--surface-fill)] [box-shadow:inset_0_0_0_1px_var(--emp-border,var(--border-color))] hover:bg-[color-mix(in_srgb,var(--text-primary)_5%,var(--surface-fill))]'
                  : 'hover:bg-bg-hover'
            }`}
          >
            {launch.employeeId ? (
              <div
                data-testid="session-employee"
                data-employee-id={launch.employeeId}
                title={t('workbench.rail.employeeSession', {
                  id: launch.employeeTitle || launch.employeeId,
                })}
                aria-label={t('workbench.rail.employeeSession', {
                  id: launch.employeeTitle || launch.employeeId,
                })}
                className="si-emp-bar"
              >
                <span className="emp-name">{launch.employeeTitle || launch.employeeId}</span>
              </div>
            ) : null}

            <div className={launch.employeeId ? 'px-3 pb-[7px] pt-[7px] si-grid' : undefined}>
              {launch.employeeId ? (
                <EmployeeAvatar
                  employeeId={launch.employeeId}
                  size={24}
                  statusBadge={launch.phase === 'failed' ? 'error' : 'running'}
                  className="emp-av-rail"
                />
              ) : null}
              <div className={launch.employeeId ? 'si-body' : undefined}>
              {/* 第 1 行：标题（首条消息或「新会话」） */}
              <div className="flex min-w-0 items-start gap-1.5">
                <span className="line-clamp-2 min-w-0 flex-1 break-words text-[13px] font-semibold leading-[1.35] text-text-primary">
                  {(launch.text
                    ? stripTextQuoteBlocks(stripWebBridgeContext(launch.text)) || launch.text
                    : '') || t('workbench.launch.railTitle')}
                </span>
              </div>

              {/* 第 2 行：状态行（与 SessionItem 对齐） */}
              <div className="mt-[5px] flex h-[17px] min-w-0 items-center justify-between gap-1.5 text-[11px] leading-[17px] text-[var(--card-meta)]">
                <div className="flex min-w-0 flex-1 items-center gap-1.5">
                  {launch.phase === 'failed' ? (
                    <span className="inline-flex min-w-0 items-center gap-1 font-medium text-accent-error">
                      <AlertTriangle size={11} className="shrink-0" />
                      <span className="truncate">{t('workbench.launch.failedTitle')}</span>
                    </span>
                  ) : launch.phase === 'claiming' ? (
                    <>
                      <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-text-secondary">
                        <Loader2 size={10} className="shrink-0 animate-spin text-text-muted" />
                        <span className="truncate">{t('workbench.forYou.sending')}</span>
                      </span>
                      <SquareTerminal size={12} className="shrink-0" aria-hidden="true" />
                    </>
                  ) : (
                    <>
                      <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-text-secondary">
                        <span
                          aria-hidden
                          className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent-primary"
                        />
                        <span className="truncate">{t('workbench.forYou.agentOnIt')}</span>
                      </span>
                      <SquareTerminal size={12} className="shrink-0" aria-hidden="true" />
                    </>
                  )}
                </div>
                {launch.phase === 'failed' ? (
                  <button
                    type="button"
                    data-testid="rail-launch-dismiss"
                    onClick={(e) => {
                      e.stopPropagation();
                      onDismissLaunch?.();
                    }}
                    aria-label={t('workbench.launch.dismiss')}
                    className="shrink-0 rounded-[6px] p-0.5 text-text-muted hover:bg-bg-hover hover:text-text-primary"
                  >
                    <X size={13} />
                  </button>
                ) : null}
              </div>
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {/* 选中那条不在视野里：说一声它在哪，点一下滚过去。行尾只跟 For you 或 Sending。 */}
      {offscreen ? (
        <div className="shrink-0 px-2 pt-2">
          <button
            type="button"
            data-testid="current-below"
            data-direction={offscreen}
            onClick={scrollToSelected}
            className="flex w-full items-center gap-1.5 rounded-[8px] border border-border-color px-2.5 py-1.5 text-left text-[11px] text-text-secondary hover:bg-bg-hover"
          >
            {offscreen === 'above' ? <ArrowUp size={12} /> : <ArrowDown size={12} />}
            <span className="min-w-0 flex-1 truncate">
              {offscreen === 'above'
                ? t('workbench.rail.currentAbove')
                : t('workbench.rail.currentBelow')}
            </span>
            {sendingId && sendingId === selectedId ? (
              <SendingChip />
            ) : busyId && busyId === selectedId ? (
              <AgentOnItChip />
            ) : selectedForYou ? (
              <ForYouChip />
            ) : null}
          </button>
        </div>
      ) : null}

      {/* 列表区：Virtuoso 只渲染视口内卡片。装载时给骨架屏占位，有数据才展示窗口化列表。 */}
      <div className="min-h-0 flex-1" data-session-menu-bound>
        {/* 报错摆在清单**上面**而不是替掉清单：定时重取偶尔失手时，手上那份清单仍
            比一句错误有用得多。 */}
        {error && (
          <p className="m-3 rounded-[6px] bg-bg-subtle px-2.5 py-2 text-[12px] text-text-secondary">
            {error}
          </p>
        )}
        {loading && !visible.length ? (
          <div className="animate-pulse px-1 pt-2">
            {Array.from({ length: 8 }).map((_, i) => (
              <div key={i} className="mb-0.5 w-full rounded-[8px] px-3 pb-[7px] pt-2">
                <div className="mb-[5px] h-3.5 w-2/3 rounded bg-bg-hover" />
                <div className="h-2.5 w-1/3 rounded bg-bg-hover" />
              </div>
            ))}
          </div>
        ) : !rows.length ? (
          <p className="px-3 py-8 text-center text-[12px] text-text-muted">
            {railFilter === 'decision' ? t('workbench.rail.emptyForYou') : t('workbench.rail.empty')}
          </p>
        ) : (
          /* 置顶区与其余那一片共用同一条队、同一条滚动条。 */
          <Virtuoso
            ref={virtuoso}
            data={rows}
            initialItemCount={Math.min(rows.length, 30)}
            /* 条目高度基线：标题与状态行两行结构约 52px。 */
            defaultItemHeight={52}
            components={listComponents}
            rangeChanged={setRange}
            /* 滚到底就续上下一批。人已经滚到底了，那一下就是"还要看"本身。 */
            endReached={() => {
              if (hasMore) setShown((s) => s + PAGE_SIZE);
            }}
            /* 拿不到行也要给得出键：清单重算时行数会变短，窗口化列表可能还按上一批的位置来问。 */
            computeItemKey={(index, row) =>
              !row ? `row-${index}` : row.kind === 'session' ? row.session.session_id : row.kind
            }
            itemContent={(index, row) => {
              // 同上：位置对不上时给一个空位，NEVER 伸手去读一个不在的行。
              if (!row) return null;
              /**
               * 分区标题的外壳：第一个标题行贴着清单顶，其余标题行前面带一道 1px 水平分割线
               * 与 8px 上间距，把两个区清楚地切开。四个分区共用这一个壳，字号与左边缘才对齐得上。
               */
              const headerShell = (inner: ReactNode, key: string) => (
                <div
                  key={key}
                  className={index > 0 ? 'mt-2 border-t border-border-color px-1 pt-1' : 'px-1 pt-0.5'}
                >
                  {inner}
                </div>
              );
              if (row.kind === 'pinned-header') {
                return headerShell(
                  <button
                    type="button"
                    onClick={() => pins.setCollapsed(!pins.collapsed)}
                    aria-expanded={!pins.collapsed}
                    data-testid="pinned-header"
                    className="flex w-full items-center gap-1.5 rounded-[6px] px-2 pb-[5px] pt-1.5 text-left text-[11px] font-semibold uppercase tracking-[0.04em] text-text-muted transition-colors duration-200 hover:bg-bg-hover hover:text-text-secondary"
                  >
                    {pins.collapsed ? (
                      <ChevronRight size={12} className="shrink-0" />
                    ) : (
                      <ChevronDown size={12} className="shrink-0" />
                    )}
                    <span>{t('workbench.rail.pinnedHeader')}</span>
                    <span className="font-mono font-medium tabular-nums tracking-normal text-text-dim">
                      {pinnedRows.length}
                    </span>
                    <span className="ml-auto text-[11px] font-normal normal-case tracking-normal text-text-muted">
                      {t('workbench.rail.alwaysOnTop')}
                    </span>
                  </button>,
                  'pinned-header'
                );
              }
              if (row.kind === 'picked-header') {
                return headerShell(
                  <button
                    type="button"
                    onClick={() => setPickedCollapsed((v) => !v)}
                    aria-expanded={!pickedCollapsed}
                    data-testid="picked-header"
                    className="flex w-full flex-col items-start gap-0.5 rounded-[6px] px-2 pb-[5px] pt-1.5 text-left text-[11px] font-semibold uppercase tracking-[0.04em] text-text-muted transition-colors duration-200 hover:bg-bg-hover hover:text-text-secondary"
                  >
                    <span className="flex w-full items-center gap-1.5">
                      {pickedCollapsed ? (
                        <ChevronRight size={12} className="shrink-0" />
                      ) : (
                        <ChevronDown size={12} className="shrink-0" />
                      )}
                      <span>{t('workbench.rail.pickedHeader')}</span>
                      <span className="font-mono font-medium tabular-nums tracking-normal text-text-dim">
                        {row.count}
                      </span>
                    </span>
                    <span className="pl-[18px] text-[11px] font-normal normal-case leading-[1.35] tracking-normal text-text-muted">
                      {t('workbench.rail.pickedHeaderHint')}
                    </span>
                  </button>,
                  'picked-header'
                );
              }
              if (row.kind === 'rest-header') {
                return headerShell(
                  <button
                    type="button"
                    onClick={() => setRestCollapsed((v) => !v)}
                    aria-expanded={!restCollapsed}
                    data-testid="rest-header"
                    className="flex w-full items-center gap-1.5 rounded-[6px] px-2 pb-[5px] pt-1.5 text-left text-[11px] font-semibold uppercase tracking-[0.04em] text-text-muted transition-colors duration-200 hover:bg-bg-hover hover:text-text-secondary"
                  >
                    {restCollapsed ? (
                      <ChevronRight size={12} className="shrink-0" />
                    ) : (
                      <ChevronDown size={12} className="shrink-0" />
                    )}
                    <span>{t('workbench.rail.everythingElse')}</span>
                    <span className="font-mono font-medium tabular-nums tracking-normal text-text-dim">
                      {row.count}
                    </span>
                  </button>,
                  'rest-header'
                );
              }
              if (row.kind === 'schedules-header') {
                return headerShell(
                  <button
                    type="button"
                    onClick={() => setSchedulesOpen((v) => !v)}
                    aria-expanded={schedulesOpen}
                    data-testid="schedules-header"
                    className="flex w-full items-center gap-1.5 rounded-[6px] px-2 pb-[5px] pt-1.5 text-left text-[11px] font-semibold uppercase tracking-[0.04em] text-text-muted transition-colors duration-200 hover:bg-bg-hover hover:text-text-secondary"
                  >
                    {schedulesOpen ? (
                      <ChevronDown size={12} className="shrink-0" />
                    ) : (
                      <ChevronRight size={12} className="shrink-0" />
                    )}
                    <span>{t('workbench.rail.schedulesHeader')}</span>
                    <span className="font-mono font-medium tabular-nums tracking-normal text-text-dim">
                      {row.count}
                    </span>
                  </button>,
                  'schedules-header'
                );
              }
              if (row.kind === 'workers-header') {
                return headerShell(
                  <button
                    type="button"
                    onClick={toggleOrphans}
                    aria-expanded={orphansVisible}
                    data-testid="workers-header"
                    className="flex w-full items-center gap-1.5 rounded-[6px] px-2 pb-[5px] pt-1.5 text-left text-[11px] font-semibold uppercase tracking-[0.04em] text-text-muted transition-colors duration-200 hover:bg-bg-hover hover:text-text-secondary"
                  >
                    {orphansVisible ? (
                      <ChevronDown size={12} className="shrink-0" />
                    ) : (
                      <ChevronRight size={12} className="shrink-0" />
                    )}
                    <span>{t('workbench.rail.orphanWorkersHeader')}</span>
                    <span className="font-mono font-medium tabular-nums tracking-normal text-text-dim">
                      {orphanRows.length}
                    </span>
                  </button>,
                  'workers-header'
                );
              }
              const session = row.session;
              const pos = row.groupPos;
              const branchPos = row.branchPos;
              /* 分支组内的横向内边距由容器自己给（`branchPad`），组里的行不再各加一份，
                 否则卡片会被往里挤两次。组外的 worker 才需要按层级缩进。 */
              const indent = row.indent ?? (row.nested ? 1 : 0);
              const outerIndentCls = branchPos
                ? indent > 0
                  ? indent === 1
                    ? 'pl-3'
                    : 'pl-6'
                  : ''
                : indent > 0
                  ? indent === 1
                    ? 'pl-4 pr-1'
                    : 'pl-7 pr-1'
                  : 'px-1';
              const innerIndentCls = '';
              /* 展开的 worker 不再另套一圈框：它靠缩进、行首折角与次级字色说自己从属，
                 再画一个类似分支组的描边盒子就成了第二个框。 */
              const box = '';
              /* 分支组容器：整段用下沉暗槽底 --grp-bg 与一圈 10px 圆角淡描边 --grp-border，跨行拆成头、中、尾三段画。
                 组里所有卡都落在这个底上，卡自己不再画背景（见 SessionItem 的 --surface-fill 继承）。
                 flow-root 封住内部卡片（如折叠 worker 的外边距）的外边距，防止穿透底边造成容器背景断裂。 */
              const branchBox =
                branchPos === 'head'
                  ? 'flow-root rounded-t-[10px] border-x border-t border-[var(--grp-border)] bg-[var(--grp-bg)] [--surface-fill:var(--grp-bg)]'
                  : branchPos === 'mid'
                    ? 'flow-root border-x border-[var(--grp-border)] bg-[var(--grp-bg)] [--surface-fill:var(--grp-bg)]'
                    : branchPos === 'tail'
                      ? 'flow-root rounded-b-[10px] border-x border-b border-[var(--grp-border)] bg-[var(--grp-bg)] [--surface-fill:var(--grp-bg)]'
                      : '';
              /* 容器内边距：左右各 6px，头尾各 6px；组内卡片之间留 5px 间距。 */
              const branchRowGap =
                (branchPos === 'head' || branchPos === 'mid') && pos !== 'head' && pos !== 'mid'
                  ? 'pb-[5px]'
                  : '';
              const branchPad =
                branchPos === 'head'
                  ? `px-1.5 pt-1.5 ${branchRowGap}`.trim()
                  : branchPos === 'tail'
                    ? 'px-1.5 pb-1.5'
                    : branchPos === 'mid'
                      ? `px-1.5 ${branchRowGap}`.trim()
                      : '';
              /* 组与组（或组与普通独立卡片）之间拉开到 14px（接近组内 5px 间距的 3 倍）：
                 - 组尾（branchPos === 'tail' 或顶层 worker 组 pos === 'tail'）统一留 h-3.5（14px）；
                 - 组头（branchPos === 'head' 或顶层 worker 组 pos === 'head'）若前一行是只带 2px 缝的普通独立卡片，补 pt-3（12px），合起来同样是 14px。
                 Pinned 区里的组与其余区同一个待遇，不再因为所在分区不同而换一套间距。 */
              const isGroupHead = branchPos === 'head' || (!branchPos && pos === 'head');
              const isGroupTail = branchPos === 'tail' || (!branchPos && pos === 'tail');
              const prevRow = index > 0 ? rows[index - 1] : null;
              const prevIsStandaloneSession =
                prevRow?.kind === 'session' &&
                prevRow.branchPos !== 'tail' &&
                !(!prevRow.branchPos && prevRow.groupPos === 'tail');
              const groupTopGap = isGroupHead && prevIsStandaloneSession ? 'pt-3' : '';
              const item = (
                <div className={`${branchPos ? 'mx-1' : ''} ${groupTopGap}`.trim()} data-branch-pos={branchPos}>
                  <div className={branchBox}>
                    <div className={branchPad}>
                      <div className={outerIndentCls}>
                        <div className={box} data-group={pos}>
                          <div className={innerIndentCls}>
                            {/* 开在 tmux 里的那几场一圈流光（主人 09-24 定：保留）。画在 SessionItem 里、
                                只围最上面那张卡——底下压着 worker 的那一叠纸不进光圈。 */}
                            <SessionItem
                              live={views.isInTmux(session)}
                              session={session}
                              selected={session.session_id === selectedId}
                              copied={copiedId === session.session_id}
                              pinned={pins.isPinned(session.session_id)}
                              inPinnedGroup={row.inPinned}
                              inBranchGroup={Boolean(branchPos)}
                              forYou={forYou.infoOf(session.session_id)}
                              sending={sendingId === session.session_id}
                              agentOnIt={busyId === session.session_id && sendingId !== session.session_id}
                              busyTurn={busyId === session.session_id}
                              inTmux={inTmuxOf(session)}
                              card={decisionCardOf?.(session.session_id) ?? null}
                              callbackQueued={
                                Boolean(session.callback_queued) ||
                                (session.callback_inbox?.count ?? 0) > 0 ||
                                (callbackSessionIds?.has(session.session_id) ?? false)
                              }
                              callbackCount={session.callback_inbox?.count ?? 0}
                              hasRunningWorker={
                                Boolean(session.has_running_worker) ||
                                runningWorkerParentIds.has(session.session_id)
                              }
                              nested={row.nested}
                              branchRoot={row.branchRoot}
                              branchCard={row.branchCard}
                              branchOf={
                                session.relation?.kind === 'branch' && session.parent_session_id
                                  ? {
                                      id: session.parent_session_id,
                                      title: titleOf.get(session.parent_session_id) ?? null,
                                    }
                                  : null
                              }
                              workerCount={row.workerCount}
                              workersExpanded={row.workersExpanded}
                              onSelect={handleSelect}
                              onCopy={handleCopy}
                              onTogglePin={handleTogglePin}
                              pickedToday={pickedGroupIds.has(session.session_id)}
                              onRemoveToday={today ? handleRemoveToday : undefined}
                              onToggleWorkers={toggleWorkers}
                              onStopped={handleStopped}
                              onDeleted={handleDeleted}
                            />
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                  {/* 行与行之间的间隔：同一组之内不留外缝；组尾留 14px（h-3.5）与下一组或下一张卡彻底断开；普通独立卡片之间留 2px（h-0.5）。 */}
                  {pos === 'head' || pos === 'mid' || branchPos === 'head' || branchPos === 'mid' ? null : isGroupTail ? (
                    <div className="h-3.5" data-testid="group-gap" />
                  ) : (
                    <div className="h-0.5" />
                  )}
                </div>
              );
              /* Pinned 区不再有专属背景层与外框：区里的卡片与其余分区同一套外层边距，直接落左栏基准面上。 */
              return item;
            }}
          />
        )}
      </div>

      <div
        data-testid="rail-foot"
        title={t('workbench.rail.summary', {
          total: state.totalCount ?? sessions.length,
          cc: familyCounts.cc,
          oc: familyCounts.oc,
          cx: familyCounts.cx,
          ca: familyCounts.ca,
        })}
        className="rail-foot shrink-0 truncate border-t border-border-color px-3 py-1.5 text-[11px] leading-[1.4] text-text-muted"
      >
        {t('workbench.rail.summaryCompact', { total: state.totalCount ?? sessions.length })}
      </div>

      {/* 页面传入 `onToggleNew` 时由中栏直接渲染内联新建会话起始页；仅在单独挂载左栏时兜底渲染。 */}
      {!onToggleNew ? (
        <NewSessionModal
          isOpen={newOpen}
          onClose={() => setNewOpen(false)}
          onCreated={(pending, text) => onCreated?.(pending, text)}
        />
      ) : null}
    </aside>
  );
}
