/**
 * SessionRail — 左栏极简平铺会话清单（#2 结构极简 + #9 三态分流）。
 *
 * 自上而下：
 * 1. `.rail-top`：单行（⌘K 全局搜索框 + Timeline 时钟图标按钮 + `+` 新建按钮）
 * 2. `.inbox-dock`：统一待拍板收件箱胶囊（停靠在顶部筛选条正上方）
 * 3. `.rail-truth-filters`：三态互斥筛选（全部 / 等待拍板 / 待你处理）
 * 4. `.emp-filter-bar`：单员工过滤条（仅在点击员工头像或名字时出现）
 * 5. 平铺流 Virtuoso：置顶优先 → 急事（等待拍板 / 中断出错 / 待你处理）优先 → 最近活跃，
 *    分支/交接挂在父卡正下方轻缩进（`.is-branch`），默认隐藏纯后台非选中 worker 与非出错定时任务。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Virtuoso, type VirtuosoHandle } from 'react-virtuoso';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ChevronDown,
  ChevronRight,
  Clock,
  Filter,
  Plus,
  Search,
  X,
} from 'lucide-react';
import { useAppStore, useUIStore } from '@/stores/appStore';
import { modKey } from '@/hooks/usePlatform';
import SessionItem, {
  AgentOnItChip,
  ForYouChip,
  SendingChip,
  isForYouSession,
  resumeCommand,
  sessionLifecycleOf,
} from './SessionItem';
import NewSessionModal from './NewSessionModal';
import { useSessionPins, type SessionPinsState } from '@/hooks/useSessionPins';
import { useProjectedSessionList } from '@/hooks/useOptimisticSessionProjection';
import type { SessionTodayState } from '@/hooks/useSessionToday';
import type { SessionViewsState } from '@/hooks/useSessionViews';
import type { ForYouState } from '@/hooks/useForYou';
import type { PendingLaunch } from '@/hooks/useAgentClients';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import type { DecisionInboxHookState } from '@/hooks/useDecisionInbox';
import EmployeeAvatar, { DefaultSessionAvatar } from '@/components/employees/EmployeeAvatar';
import { resolveEmployeeColor } from '@/components/employees/employeeMeta';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';
import {
  buildDesktopHandoffLayout,
  canReconcileStalledSession,
  groupChannelConversations,
  isChannelSessionProjection,
  isSessionPlaceholderHandle,
  isSessionRunningProjection,
  isSessionSuspectStalled,
  type ChannelConversationGroup,
} from '@/ontology/runtime';
import {
  useStalledReconcile,
  type SessionIndexHealthState,
} from '@/hooks/useSessionIndexHealth';
import SessionIndexHealthBanner from './SessionIndexHealthBanner';
import {
  activityTs,
  expandSessionGroupIds,
  getSessionGroupIds,
  startOfToday,
  type WorkbenchSession,
  type WorkbenchSessionsState,
} from '@/hooks/useWorkbenchSessions';

function isScheduledSession(session: WorkbenchSession): boolean {
  return Boolean(session.local_ops) || session.origin === 'schedule';
}

function isCloneSession(session: WorkbenchSession): boolean {
  return session.relation?.kind === 'clone' || (session.clone_depth ?? 0) >= 1;
}

function isPureWorker(session: WorkbenchSession): boolean {
  if (isCloneSession(session)) return false;
  return (
    session.origin === 'worker' &&
    session.relation?.kind !== 'branch' &&
    session.relation?.kind !== 'handoff'
  );
}

export type RailFilter = 'all' | 'decision' | 'foryou';

const PAGE_SIZE = 50;
const CHANNEL_SECTION_PREF_KEY = 'frago.workbench.channelSectionOpen';

function readChannelSectionPref(): boolean {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(CHANNEL_SECTION_PREF_KEY) === '1';
  } catch {
    return false;
  }
}

function writeChannelSectionPref(open: boolean): void {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(CHANNEL_SECTION_PREF_KEY, open ? '1' : '0');
    }
  } catch {
    // 浏览器隐私模式或禁用存储时静默降级纯内存态
  }
}

type RailRow =
  | {
      kind: 'session';
      session: WorkbenchSession;
      isBranch?: boolean;
      inPinned?: boolean;
      isChannelMain?: boolean;
      liftedChannel?: boolean;
      channelPrevCount?: number;
      channelGenOpen?: boolean;
      channelConvKey?: string;
    }
  | {
      kind: 'handoff-prev';
      session: WorkbenchSession;
      inPinned?: boolean;
    }
  | {
      kind: 'channel-header';
      open: boolean;
      convCount: number;
      segCount: number;
      decisionCount: number;
      runningCount: number;
    }
  | {
      kind: 'channel-subhead';
      convCount: number;
    }
  | {
      kind: 'channel-prev';
      session: WorkbenchSession;
      convKey: string;
      genNumber: number | null;
      hasSelectedInDrawer: boolean;
      isLastInDrawer: boolean;
    }
  | {
      kind: 'stalled-header';
      open: boolean;
      count: number;
      reconcilableIds: string[];
    }
  | {
      kind: 'stalled-item';
      session: WorkbenchSession;
    }
  | {
      kind: 'stalled-foot';
      extraCount: number;
    };

export type RailSection = 'pinned' | 'rest';
export type RailSections = Record<RailSection, WorkbenchSession[]>;

export interface HeldSlot {
  sessionId: string;
  section: RailSection;
  index: number;
  session: WorkbenchSession;
}

export function slotOf(sections: RailSections, sessionId: string): HeldSlot | null {
  for (const section of ['pinned', 'rest'] as RailSection[]) {
    const index = sections[section].findIndex((s) => s.session_id === sessionId);
    if (index >= 0) return { sessionId, section, index, session: sections[section][index] };
  }
  return null;
}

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
  launch?: SessionLaunch | null;
  onCreated?: (pending: PendingLaunch, text: string) => void;
  onDismissLaunch?: () => void;
  views: SessionViewsState;
  forYou: ForYouState;
  sendingId?: string | null;
  busyId?: string | null;
  holdId?: string | null;
  decisionCardOf?: (sessionId: string) => string | null;
  callbackSessionIds?: ReadonlySet<string>;
  onSessionDeleted?: (sessionId: string) => void;
  pins?: SessionPinsState;
  onOpenTimeline?: () => void;
  today?: SessionTodayState;
  creatingNew?: boolean;
  onToggleNew?: () => void;
  inbox?: DecisionInboxHookState;
  isInboxOpen?: boolean;
  onOpenInbox?: (proposalId?: string) => void;
  /** Top-1：会话索引同步健康投影（缺省或健康态时零占位渲染）。 */
  indexHealth?: SessionIndexHealthState | null;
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
  indexHealth = null,
}: SessionRailProps) {
  const {
    sessions: rawSessions,
    todaySessions: rawTodaySessions,
    visible: rawVisible,
    loading,
    error,
    filter,
    setFilter,
    reload,
  } = state;
  const sessions = useProjectedSessionList(rawSessions);
  const todaySessions = useProjectedSessionList(rawTodaySessions);
  const visible = useProjectedSessionList(rawVisible);
  const { t } = useTranslation();
  const showToast = useAppStore((s) => s.showToast);
  const openSearch = useUIStore((s) => s.setSessionSearchOpen);
  const ownPins = useSessionPins();
  const pins = pinsProp ?? ownPins;
  const [newOpen, setNewOpen] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [empFilter, setEmpFilter] = useState<string | null>(null);
  const [railFilter, setRailFilter] = useState<RailFilter>(filter === 'for-you' ? 'foryou' : 'all');
  /** 事项 B：「消息通道」底部折叠区手动偏好（默认收起，持久化至本地视图偏好；因选中态临时展开时不覆写）。 */
  const [manualChannelOpen, setManualChannelOpen] = useState<boolean>(() => readChannelSectionPref());
  const [dismissedChannelAutoForId, setDismissedChannelAutoForId] = useState<string | null>(null);
  /** 事项 B：各外部对话「前序换代」抽屉手动展开表（按 channel_conv_key 索引，默认收起）。 */
  const [manualGenOpen, setManualGenOpen] = useState<Record<string, boolean>>({});
  const [dismissedGenAutoForId, setDismissedGenAutoForId] = useState<string | null>(null);
  /** Top-1：底部「待核实停滞」独立分组默认收起，选中停滞会话时自动临时展开。 */
  const [manualStalledOpen, setManualStalledOpen] = useState(false);
  const [dismissedStalledAutoForId, setDismissedStalledAutoForId] = useState<string | null>(null);

  const stalledReconcile = useStalledReconcile(() => {
    void reload();
  });

  useEffect(() => {
    setDismissedChannelAutoForId(null);
    setDismissedGenAutoForId(null);
    setDismissedStalledAutoForId(null);
  }, [selectedId]);
  const prevPropFilter = useRef(filter);
  const pendingParentFilterRef = useRef<WorkbenchSessionsState['filter'] | null>(null);
  useEffect(() => {
    if (prevPropFilter.current !== filter) {
      prevPropFilter.current = filter;
      if (pendingParentFilterRef.current === filter) {
        pendingParentFilterRef.current = null;
        return;
      }
      pendingParentFilterRef.current = null;
      setRailFilter(filter === 'for-you' ? 'foryou' : 'all');
    }
  }, [filter]);

  const selectRailFilter = useCallback(
    (next: RailFilter) => {
      const nextParent: WorkbenchSessionsState['filter'] = next === 'foryou' ? 'for-you' : 'all';
      pendingParentFilterRef.current = nextParent !== prevPropFilter.current ? nextParent : null;
      setRailFilter(next);
      setFilter(nextParent);
      if (next === 'all') {
        setEmpFilter(null);
      }
    },
    [setFilter]
  );

  const handleToggleEmployeeFilter = useCallback((employeeId: string) => {
    setEmpFilter((prev) => (prev === employeeId ? null : employeeId));
  }, []);

  const runningWorkerParentIds = useMemo(() => {
    const ids = new Set<string>();
    for (const s of sessions) {
      if (s.origin === 'worker' && isSessionRunningProjection(s) && s.parent_session_id) {
        ids.add(s.parent_session_id);
      }
    }
    return ids;
  }, [sessions]);

  const runningCloneCountByParent = useMemo(() => {
    const counts = new Map<string, number>();
    for (const s of sessions) {
      if (isCloneSession(s) && isSessionRunningProjection(s) && s.parent_session_id) {
        counts.set(s.parent_session_id, (counts.get(s.parent_session_id) ?? 0) + 1);
      }
    }
    return counts;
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

  const isDecisionSession = useCallback(
    (s: WorkbenchSession): boolean => {
      const life = lifeOf(s);
      return (
        life.key === 'waiting' &&
        life.label !== 'Awaiting input' &&
        !isScheduledSession(s) &&
        !snoozedSessionIds.has(s.session_id)
      );
    },
    [lifeOf, snoozedSessionIds]
  );

  const isForYouItem = useCallback(
    (s: WorkbenchSession): boolean =>
      isForYouSession(lifeOf(s).key, forYou.infoOf(s.session_id)),
    [lifeOf, forYou]
  );

  const pickedDirectIds = useMemo(() => {
    const ids = new Set<string>();
    if (!today) return ids;
    for (const id of today.picked) ids.add(id);
    for (const s of sessions) {
      if (today.isPicked(s.session_id)) ids.add(s.session_id);
    }
    return ids;
  }, [today, sessions]);

  const pickedGroupIds = useMemo(() => {
    if (!today) return new Set<string>();
    return expandSessionGroupIds(sessions, pickedDirectIds);
  }, [sessions, today, pickedDirectIds]);

  const pinnedRows = useMemo(() => {
    if (!pins.pinned.length) return [];
    const rank = new Map(pins.pinned.map((id, i) => [id, i]));
    return sessions
      .filter((s) => rank.has(s.session_id))
      .sort((a, b) => rank.get(a.session_id)! - rank.get(b.session_id)!);
  }, [sessions, pins.pinned]);

  /** 可见候选池（置顶 + 今日基础集 + 捡回集 + 出错定时任务 + 当前选中及其家族），并自动剔除纯后台噪声。 */
  const visiblePool = useMemo(() => {
    const allById = new Map(sessions.map((s) => [s.session_id, s]));
    const byId = new Map<string, WorkbenchSession>();

    for (const s of pinnedRows) {
      byId.set(s.session_id, s);
    }
    for (const s of baseSessions) {
      byId.set(s.session_id, s);
    }
    if (pickedGroupIds.size > 0) {
      for (const s of sessions) {
        if (!byId.has(s.session_id) && pickedGroupIds.has(s.session_id)) {
          byId.set(s.session_id, s);
        }
      }
    }

    const todayFloor = startOfToday();
    const isRecentOrRunning = (s: WorkbenchSession): boolean =>
      s.status === 'running' || (s.last_reply_at ?? s.created_at) >= todayFloor;

    for (const s of sessions) {
      if (byId.has(s.session_id)) continue;
      if (isScheduledSession(s) && s.status === 'error' && isRecentOrRunning(s)) {
        byId.set(s.session_id, s);
      }
    }

    if (selectedId && !byId.has(selectedId) && allById.has(selectedId)) {
      const sel = allById.get(selectedId)!;
      byId.set(sel.session_id, sel);
      if (
        sel.relation?.kind === 'branch' ||
        sel.relation?.kind === 'handoff' ||
        isCloneSession(sel)
      ) {
        let cur = sel.parent_session_id;
        const seen = new Set<string>([sel.session_id]);
        while (cur && !seen.has(cur)) {
          seen.add(cur);
          const parent = allById.get(cur);
          if (!parent) break;
          if (!byId.has(cur)) byId.set(cur, parent);
          cur = parent.parent_session_id;
        }
      }
      // 若选中项为外部渠道会话，连带补齐同 channel_conv_key 的同对话兄弟代，确保前序抽屉与最新代主行完整
      if (isChannelSessionProjection(sel) && sel.channel_conv_key) {
        for (const s of sessions) {
          if (
            isChannelSessionProjection(s) &&
            s.channel_conv_key === sel.channel_conv_key &&
            !byId.has(s.session_id)
          ) {
            byId.set(s.session_id, s);
          }
        }
      }
    }

    const isHiddenNoise = (s: WorkbenchSession): boolean => {
      if (isSessionPlaceholderHandle(s)) return true;
      if (s.session_id === selectedId || pins.isPinned(s.session_id) || pickedDirectIds.has(s.session_id)) {
        return false;
      }
      if (isCloneSession(s)) return true;
      if (isPureWorker(s)) return true;
      if (isScheduledSession(s) && s.status !== 'error') return true;
      return false;
    };

    // 保持与上游 `sessions`（后端/状态层按 created_at 倒序）一致的固定顺序，
    // 避免把历史捡回、出错定时或选中会话按插入先后误排到列表末尾。
    const result: WorkbenchSession[] = [];
    const emitted = new Set<string>();
    for (const s of sessions) {
      if (!byId.has(s.session_id) || isHiddenNoise(s)) continue;
      emitted.add(s.session_id);
      result.push(s);
    }
    for (const s of byId.values()) {
      if (emitted.has(s.session_id) || isHiddenNoise(s)) continue;
      result.push(s);
    }
    return result;
  }, [sessions, pinnedRows, baseSessions, pickedGroupIds, pickedDirectIds, selectedId, pins]);

  /** 三态分流实时计数（全部计桌面主干 + 置顶渠道项；等待拍板 / 待你处理全量覆盖桌面与消息通道）。 */
  const railCounts = useMemo<Record<RailFilter, number>>(() => {
    const pinSet = new Set(pins.pinned);
    let trunkAll = 0;
    let decision = 0;
    let foryou = 0;
    const channelItems: WorkbenchSession[] = [];
    for (const s of visiblePool) {
      if (isSessionPlaceholderHandle(s)) continue;
      if (isChannelSessionProjection(s)) {
        channelItems.push(s);
        if (pinSet.has(s.session_id)) trunkAll += 1;
        continue;
      }
      if (isSessionSuspectStalled(s) && !pinSet.has(s.session_id)) {
        continue;
      }
      trunkAll += 1;
      if (isDecisionSession(s)) decision += 1;
      else if (isForYouItem(s)) foryou += 1;
    }
    const channelConvs = groupChannelConversations(channelItems);
    for (const conv of channelConvs) {
      const matchedDecision = conv.all.some((x) => isDecisionSession(x));
      const matchedForYou = !matchedDecision && conv.all.some((x) => isForYouItem(x));
      if (matchedDecision) decision += 1;
      else if (matchedForYou) foryou += 1;
    }
    return {
      all: trunkAll,
      decision,
      foryou,
    };
  }, [visiblePool, pins.pinned, isDecisionSession, isForYouItem]);

  const empMeta = useMemo(() => {
    if (!empFilter) return null;
    const match = sessions.find((s) => s.employee_id === empFilter);
    return {
      id: empFilter,
      title: match?.employee_title || empFilter,
      color: resolveEmployeeColor(match?.employee_color, empFilter),
    };
  }, [empFilter, sessions]);

  /** 按 Employee 筛选时的独立候选池：与主列表去噪解耦，完整放行该员工 24h 内主会话、同岗分身、跨岗调用与定时任务（运行中/待拍板/选中豁免截断），无岗位通用 Worker 不混入。 */
  const employeeFilteredBase = useMemo(() => {
    if (!empFilter) return null;
    const byId = new Map<string, WorkbenchSession>();
    for (const s of pinnedRows) {
      if (s.employee_id === empFilter) byId.set(s.session_id, s);
    }
    for (const s of baseSessions) {
      if (s.employee_id === empFilter) byId.set(s.session_id, s);
    }
    if (pickedGroupIds.size > 0) {
      for (const s of sessions) {
        if (s.employee_id === empFilter && pickedGroupIds.has(s.session_id)) {
          byId.set(s.session_id, s);
        }
      }
    }
    for (const s of sessions) {
      if (s.employee_id !== empFilter || byId.has(s.session_id)) continue;
      if (s.session_id === selectedId || s.status === 'running' || isDecisionSession(s)) {
        byId.set(s.session_id, s);
      }
    }
    const result: WorkbenchSession[] = [];
    const emitted = new Set<string>();
    for (const s of sessions) {
      if (!byId.has(s.session_id)) continue;
      emitted.add(s.session_id);
      result.push(s);
    }
    for (const s of byId.values()) {
      if (emitted.has(s.session_id)) continue;
      result.push(s);
    }
    return result;
  }, [empFilter, pinnedRows, baseSessions, pickedGroupIds, sessions, selectedId, isDecisionSession]);

  const activeSourcePool = employeeFilteredBase ?? visiblePool;

  /**
   * 事项 B：拆分桌面/终端主干会话与外部消息通道对话组。
   * - 置顶的渠道会话优先提至顶部置顶区，并从底部「消息通道」折叠区中扣减；
   * - 非「全部」筛选态（等待拍板 / 待你处理）下，命中的渠道对话直展不锁在折叠头后；
   * - 桌面/终端手动交接采用正向排布：最新接棒代顶格加粗在上，已交棒前代缩进挂在下方。
   */
  const {
    pinnedTop,
    restTop,
    branchChildrenOf,
    handoffPrevsOf,
    pinnedChannelConvById,
    unpinnedChannelConvs,
    liftedFilteredConvs,
    channelHeaderStats,
  } = useMemo(() => {
    const pinRank = new Map(pins.pinned.map((id, i) => [id, i]));
    const matchesRail = (s: WorkbenchSession): boolean => {
      if (railFilter === 'decision') return isDecisionSession(s);
      if (railFilter === 'foryou') return isForYouItem(s);
      return true;
    };

    const allChannelInPool = activeSourcePool.filter((s) => isChannelSessionProjection(s));
    const allChannelConvs = groupChannelConversations(allChannelInPool);

    const pinnedChannelConvMap = new Map<string, ChannelConversationGroup<WorkbenchSession>>();
    const unpinnedConvs: ChannelConversationGroup<WorkbenchSession>[] = [];
    const liftedConvs: ChannelConversationGroup<WorkbenchSession>[] = [];
    const pinnedList: WorkbenchSession[] = [];

    for (const conv of allChannelConvs) {
      const latestPinned = pinRank.has(conv.latest.session_id);
      if (railFilter !== 'all') {
        const matched = conv.all.some((x) => matchesRail(x));
        if (matched) {
          liftedConvs.push(conv);
        }
        continue;
      }

      if (latestPinned) {
        pinnedChannelConvMap.set(conv.latest.session_id, conv);
        pinnedList.push(conv.latest);
        // 若同对话里另有较早代被单独置顶，也一并保留在置顶区避免丢失
        for (const p of conv.prevs) {
          if (pinRank.has(p.session_id)) {
            pinnedList.push(p);
          }
        }
      } else {
        const pinnedPrevs = conv.prevs.filter((p) => pinRank.has(p.session_id));
        for (const p of pinnedPrevs) {
          pinnedList.push(p);
        }
        const remainingPrevs = conv.prevs.filter((p) => !pinRank.has(p.session_id));
        const remainingAll = [conv.latest, ...remainingPrevs];
        unpinnedConvs.push({
          ...conv,
          prevs: remainingPrevs,
          all: remainingAll,
        });
      }
    }

    const desktopPool = activeSourcePool.filter(
      (s) =>
        !isChannelSessionProjection(s) &&
        !isSessionPlaceholderHandle(s) &&
        !(isSessionSuspectStalled(s) && !pinRank.has(s.session_id)) &&
        matchesRail(s)
    );
    const desktopById = new Map(desktopPool.map((s) => [s.session_id, s]));
    const branches = new Map<string, WorkbenchSession[]>();
    const restList: WorkbenchSession[] = [];

    const { supersededBelowOf, supersededIds } = buildDesktopHandoffLayout(desktopPool, pinRank);

    if (empFilter) {
      for (const s of desktopPool) {
        if (supersededIds.has(s.session_id)) continue;
        if (pinRank.has(s.session_id)) {
          pinnedList.push(s);
        } else {
          restList.push(s);
        }
      }
      pinnedList.sort((a, b) => pinRank.get(a.session_id)! - pinRank.get(b.session_id)!);
      restList.sort((a, b) => {
        const actDiff = activityTs(b) - activityTs(a);
        if (actDiff !== 0) return actDiff;
        return b.created_at - a.created_at;
      });
    } else {
      for (const s of desktopPool) {
        if (supersededIds.has(s.session_id)) continue;
        if (
          s.relation?.kind === 'branch' &&
          s.parent_session_id &&
          desktopById.has(s.parent_session_id) &&
          !pinRank.has(s.session_id)
        ) {
          const bucket = branches.get(s.parent_session_id);
          if (bucket) bucket.push(s);
          else branches.set(s.parent_session_id, [s]);
          continue;
        }
        if (pinRank.has(s.session_id)) {
          pinnedList.push(s);
        } else {
          restList.push(s);
        }
      }
      pinnedList.sort((a, b) => pinRank.get(a.session_id)! - pinRank.get(b.session_id)!);
    }

    let chanDecision = 0;
    let chanRunning = 0;
    let chanSegs = 0;
    for (const conv of unpinnedConvs) {
      chanSegs += conv.all.length;
      if (conv.all.some((x) => isDecisionSession(x))) {
        chanDecision += 1;
      } else if (conv.all.some((x) => lifeOf(x).key === 'running')) {
        chanRunning += 1;
      }
    }

    return {
      pinnedTop: pinnedList,
      restTop: restList,
      branchChildrenOf: branches,
      handoffPrevsOf: supersededBelowOf,
      pinnedChannelConvById: pinnedChannelConvMap,
      unpinnedChannelConvs: unpinnedConvs,
      liftedFilteredConvs: liftedConvs,
      channelHeaderStats: {
        convCount: unpinnedConvs.length,
        segCount: chanSegs,
        decisionCount: chanDecision,
        runningCount: chanRunning,
      },
    };
  }, [activeSourcePool, pins.pinned, empFilter, railFilter, isDecisionSession, isForYouItem, lifeOf]);

  const natural = useMemo<RailSections>(
    () => ({ pinned: pinnedTop, rest: restTop }),
    [pinnedTop, restTop]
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
  const heldValid = held !== null && (held.section === 'pinned') === pins.isPinned(held.sessionId);
  const placed = useMemo(() => placeHeld(natural, heldValid ? held : null), [natural, held, heldValid]);
  const { pinned: pinnedPlaced, rest: restPlaced } = placed;

  const [shown, setShown] = useState(PAGE_SIZE);
  useEffect(() => {
    setShown(PAGE_SIZE);
  }, [railFilter, empFilter]);

  useEffect(() => {
    if (!selectedId) return;
    const idx = restPlaced.findIndex((s) => s.session_id === selectedId);
    if (idx >= shown) {
      setShown(Math.ceil((idx + 1) / PAGE_SIZE) * PAGE_SIZE);
    }
  }, [selectedId, restPlaced, shown]);

  const pagedRest = useMemo(() => restPlaced.slice(0, shown), [restPlaced, shown]);
  const loadable = restPlaced.length;
  const loaded = pagedRest.length;
  const hasMore = loaded < loadable;

  const stalledSessions = useMemo(() => {
    const pinSet = new Set(pins.pinned);
    return sessions
      .filter((s) => {
        if (isSessionPlaceholderHandle(s)) return false;
        if (isChannelSessionProjection(s)) return false;
        if (!isSessionSuspectStalled(s)) return false;
        if (pinSet.has(s.session_id)) return false;
        if (empFilter && s.employee_id !== empFilter) return false;
        return true;
      })
      .sort((a, b) => activityTs(b) - activityTs(a));
  }, [sessions, pins.pinned, empFilter]);

  const stalledReconcilableIds = useMemo(
    () => stalledSessions.filter((s) => canReconcileStalledSession(s)).map((s) => s.session_id),
    [stalledSessions]
  );

  const hasSelectedInStalled = useMemo(
    () => Boolean(selectedId && stalledSessions.some((s) => s.session_id === selectedId)),
    [selectedId, stalledSessions]
  );

  const effectiveStalledOpen =
    manualStalledOpen || (hasSelectedInStalled && dismissedStalledAutoForId !== selectedId);

  const handleToggleStalledSection = useCallback(() => {
    if (effectiveStalledOpen) {
      setManualStalledOpen(false);
      if (hasSelectedInStalled && selectedId) {
        setDismissedStalledAutoForId(selectedId);
      }
    } else {
      setManualStalledOpen(true);
      setDismissedStalledAutoForId(null);
    }
  }, [effectiveStalledOpen, hasSelectedInStalled, selectedId]);

  const hasSelectedInUnpinnedChannel = useMemo(
    () =>
      Boolean(
        selectedId &&
          unpinnedChannelConvs.some((conv) => conv.all.some((s) => s.session_id === selectedId))
      ),
    [selectedId, unpinnedChannelConvs]
  );

  const effectiveChannelOpen =
    manualChannelOpen ||
    (hasSelectedInUnpinnedChannel && dismissedChannelAutoForId !== selectedId);

  const handleToggleChannelSection = useCallback(() => {
    if (effectiveChannelOpen) {
      setManualChannelOpen(false);
      writeChannelSectionPref(false);
      if (hasSelectedInUnpinnedChannel && selectedId) {
        setDismissedChannelAutoForId(selectedId);
      }
    } else {
      setManualChannelOpen(true);
      writeChannelSectionPref(true);
      setDismissedChannelAutoForId(null);
    }
  }, [effectiveChannelOpen, hasSelectedInUnpinnedChannel, selectedId]);

  const handleToggleChannelGen = useCallback(
    (convKey: string, hasSelectedPrev: boolean) => {
      const isCurrentlyOpen = Boolean(
        manualGenOpen[convKey] || (hasSelectedPrev && dismissedGenAutoForId !== selectedId)
      );
      if (isCurrentlyOpen) {
        setManualGenOpen((prev) => ({ ...prev, [convKey]: false }));
        if (hasSelectedPrev && selectedId) {
          setDismissedGenAutoForId(selectedId);
        }
      } else {
        setManualGenOpen((prev) => ({ ...prev, [convKey]: true }));
        setDismissedGenAutoForId(null);
      }
    },
    [manualGenOpen, dismissedGenAutoForId, selectedId]
  );

  const rows = useMemo<RailRow[]>(() => {
    const out: RailRow[] = [];
    const seen = new Set<string>();

    const appendChannelConv = (
      conv: ChannelConversationGroup<WorkbenchSession>,
      opts: { inPinned: boolean; liftedChannel: boolean }
    ) => {
      if (seen.has(conv.latest.session_id)) return;
      seen.add(conv.latest.session_id);
      const visiblePrevs = conv.prevs.filter((p) => !seen.has(p.session_id));
      const hasSelPrev = Boolean(
        selectedId && visiblePrevs.some((p) => p.session_id === selectedId)
      );
      const matchedPrevInFilter =
        railFilter !== 'all' &&
        visiblePrevs.some((p) =>
          railFilter === 'decision' ? isDecisionSession(p) : isForYouItem(p)
        );
      const genOpen = Boolean(
        manualGenOpen[conv.convKey] ||
          matchedPrevInFilter ||
          (hasSelPrev && dismissedGenAutoForId !== selectedId)
      );

      out.push({
        kind: 'session',
        session: conv.latest,
        inPinned: opts.inPinned,
        isChannelMain: true,
        liftedChannel: opts.liftedChannel,
        channelPrevCount: visiblePrevs.length,
        channelGenOpen: genOpen,
        channelConvKey: conv.convKey,
      });

      if (genOpen && visiblePrevs.length > 0) {
        visiblePrevs.forEach((prevSession, idx) => {
          seen.add(prevSession.session_id);
          const fallbackGen =
            conv.totalGenerations > visiblePrevs.length
              ? conv.totalGenerations - 1 - idx
              : visiblePrevs.length - idx;
          out.push({
            kind: 'channel-prev',
            session: prevSession,
            convKey: conv.convKey,
            genNumber: prevSession.channel_generation ?? fallbackGen,
            hasSelectedInDrawer: hasSelPrev,
            isLastInDrawer: idx === visiblePrevs.length - 1,
          });
        });
      }
    };

    const appendDesktopTree = (
      session: WorkbenchSession,
      inPinned: boolean,
      isBranch: boolean
    ) => {
      if (seen.has(session.session_id)) return;
      if (inPinned && isChannelSessionProjection(session)) {
        const pinnedConv = pinnedChannelConvById.get(session.session_id);
        if (pinnedConv) {
          appendChannelConv(pinnedConv, { inPinned: true, liftedChannel: true });
          return;
        }
        seen.add(session.session_id);
        out.push({
          kind: 'session',
          session,
          inPinned: true,
          isChannelMain: true,
          liftedChannel: true,
        });
        return;
      }

      seen.add(session.session_id);
      out.push({ kind: 'session', session, isBranch, inPinned });

      // 桌面手动交接：已交棒前代按由新到旧挂在最新接棒主卡正下方
      for (const prevHandoff of handoffPrevsOf.get(session.session_id) ?? []) {
        if (seen.has(prevHandoff.session_id)) continue;
        seen.add(prevHandoff.session_id);
        out.push({ kind: 'handoff-prev', session: prevHandoff, inPinned });
        for (const b of branchChildrenOf.get(prevHandoff.session_id) ?? []) {
          appendDesktopTree(b, inPinned, true);
        }
      }

      for (const b of branchChildrenOf.get(session.session_id) ?? []) {
        appendDesktopTree(b, inPinned, true);
      }
    };

    for (const s of pinnedPlaced) {
      appendDesktopTree(s, true, false);
    }
    for (const s of pagedRest) {
      appendDesktopTree(s, false, false);
    }

    // 非「全部」筛选态（等待拍板 / 待你处理）：命中渠道对话直接展开，不锁在折叠头后
    if (railFilter !== 'all') {
      for (const conv of liftedFilteredConvs) {
        appendChannelConv(conv, { inPinned: false, liftedChannel: true });
      }
      return out;
    }

    // 单员工筛选态：下方以轻量常展「消息通道」分隔头承接该员工的外部对话
    if (empFilter) {
      if (unpinnedChannelConvs.length > 0) {
        out.push({ kind: 'channel-subhead', convCount: unpinnedChannelConvs.length });
        for (const conv of unpinnedChannelConvs) {
          appendChannelConv(conv, { inPinned: false, liftedChannel: false });
        }
      }
      return out;
    }

    // 主视图默认「全部」态：底部独立「消息通道」折叠区（独立于 50 条分页）
    if (unpinnedChannelConvs.length > 0) {
      out.push({
        kind: 'channel-header',
        open: effectiveChannelOpen,
        convCount: channelHeaderStats.convCount,
        segCount: channelHeaderStats.segCount,
        decisionCount: channelHeaderStats.decisionCount,
        runningCount: channelHeaderStats.runningCount,
      });
      if (effectiveChannelOpen) {
        for (const conv of unpinnedChannelConvs) {
          appendChannelConv(conv, { inPinned: false, liftedChannel: false });
        }
      }
    }

    // Top-1：底部独立默认收起「待核实停滞」分组（不占 50 条主干分页）
    if (stalledSessions.length > 0) {
      out.push({
        kind: 'stalled-header',
        open: effectiveStalledOpen,
        count: stalledSessions.length,
        reconcilableIds: stalledReconcilableIds,
      });
      if (effectiveStalledOpen) {
        for (const s of stalledSessions) {
          if (seen.has(s.session_id)) continue;
          seen.add(s.session_id);
          out.push({ kind: 'stalled-item', session: s });
        }
        const totalStalled = indexHealth?.health?.stalled_total_count ?? 0;
        const extraIsolated = Math.max(0, totalStalled - stalledSessions.length);
        if (extraIsolated > 0) {
          out.push({ kind: 'stalled-foot', extraCount: extraIsolated });
        }
      }
    }

    return out;
  }, [
    pinnedPlaced,
    pagedRest,
    branchChildrenOf,
    handoffPrevsOf,
    pinnedChannelConvById,
    unpinnedChannelConvs,
    liftedFilteredConvs,
    channelHeaderStats,
    effectiveChannelOpen,
    manualGenOpen,
    dismissedGenAutoForId,
    stalledSessions,
    stalledReconcilableIds,
    effectiveStalledOpen,
    indexHealth?.health?.stalled_total_count,
    selectedId,
    railFilter,
    empFilter,
    isDecisionSession,
    isForYouItem,
  ]);

  const sessionRowCount = useMemo(
    () =>
      rows.filter(
        (r) =>
          r.kind === 'session' ||
          r.kind === 'handoff-prev' ||
          r.kind === 'channel-prev' ||
          r.kind === 'stalled-item'
      ).length,
    [rows]
  );

  const virtuoso = useRef<VirtuosoHandle>(null);
  const [range, setRange] = useState<{ startIndex: number; endIndex: number } | null>(null);
  const selectedIndex = useMemo(
    () =>
      selectedId
        ? rows.findIndex(
            (r) =>
              (r.kind === 'session' ||
                r.kind === 'handoff-prev' ||
                r.kind === 'channel-prev' ||
                r.kind === 'stalled-item') &&
              r.session.session_id === selectedId
          )
        : -1,
    [rows, selectedId]
  );
  const offscreen: 'above' | 'below' | null =
    selectedIndex < 0 || !range
      ? null
      : selectedIndex < range.startIndex
        ? 'above'
        : selectedIndex > range.endIndex
          ? 'below'
          : null;
  const scrollToSelected = () => {
    if (selectedIndex >= 0) virtuoso.current?.scrollToIndex({ index: selectedIndex, align: 'center' });
  };
  const selectedForYou = selectedId ? forYou.infoOf(selectedId) : null;

  const handleTogglePin = async (session: WorkbenchSession) => {
    try {
      await pins.toggle(session.session_id);
    } catch (e) {
      showToast(
        e instanceof Error ? e.message : t('workbench.errors.pinSaveFailedPlain'),
        'error'
      );
    }
  };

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

  const listComponents = useMemo(
    () => ({
      Header: () => <div className="h-1.5" />,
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

  const handleSelect = useCallback(
    (sessionId: string) => {
      views.markViewed(sessionId);
      onSelect(sessionId);
    },
    [views, onSelect]
  );

  const tmuxIds = useMemo(
    () => new Set(forYou.rows.map((r) => r.session_id).filter(Boolean) as string[]),
    [forYou.rows]
  );
  const inTmuxOf = (session: WorkbenchSession) =>
    views.isInTmux(session) || tmuxIds.has(session.session_id);

  const handleStopped = () => {
    forYou.refresh();
    void reload();
  };

  const handleDeleted = (session: WorkbenchSession) => {
    onSessionDeleted?.(session.session_id);
    void reload();
  };

  const handleCopy = async (session: WorkbenchSession) => {
    const cmd = resumeCommand(session);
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
      {/* 1. 单行顶栏：全局搜索 + Timeline 时钟入口 + 新建会话 */}
      <div className="rail-top shrink-0 border-b border-border-color px-2.5 py-2">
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
            onClick={onOpenTimeline}
            data-testid="open-timeline"
            aria-label={t('workbench.rail.timeline')}
            title={t('workbench.rail.timelineHint')}
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] border border-border-color text-text-secondary transition-colors duration-200 hover:bg-bg-hover hover:text-text-primary"
          >
            <Clock size={14} strokeWidth={1.5} />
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
      </div>

      {/* 1.5 Top-1 会话索引同步滞后固定提示槽（位于 .rail-top 正下方，绝不进入 Virtuoso rows；健康态零占位） */}
      {indexHealth ? (
        <SessionIndexHealthBanner
          variant="rail"
          health={indexHealth.health}
          syncing={indexHealth.syncing}
          recovered={indexHealth.recovered}
          onTriggerSync={() => void indexHealth.triggerSync('incremental')}
          onDismissRecovered={indexHealth.dismissRecovered}
        />
      ) : null}

      {/* 2. 统一待拍板收件箱胶囊（紧接在 .rail-top 正下方、三态筛选条正上方） */}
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

      {/* 3. 三态分流筛选条：全部 / 等待拍板 / 待你处理 */}
      <div
        className="rail-truth-filters shrink-0"
        role="tablist"
        aria-label={t('workbench.rail.filterAll')}
        data-testid="rail-truth-filters"
      >
        <button
          type="button"
          role="tab"
          aria-selected={railFilter === 'all'}
          aria-pressed={railFilter === 'all'}
          data-testid="rail-filter-all"
          title={empFilter ? t('workbench.rail.empFilterClear') : undefined}
          onClick={() => selectRailFilter('all')}
          className={`rtf-btn ${railFilter === 'all' ? 'on' : ''}`}
        >
          <span>{t('workbench.rail.filterAll')}</span>
          <span className="rtf-cnt">{railCounts.all}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={railFilter === 'decision'}
          aria-pressed={railFilter === 'decision'}
          data-testid="rail-filter-decision"
          title={t('workbench.rail.filterDecisionHint')}
          onClick={() => selectRailFilter('decision')}
          className={`rtf-btn is-dec ${railFilter === 'decision' ? 'on' : ''}`}
        >
          <span className="rtf-lbl">
            <i className="rtf-dot dec" aria-hidden="true" />
            {t('workbench.rail.filterDecision')}
          </span>
          <span className="rtf-cnt">{railCounts.decision}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={railFilter === 'foryou'}
          aria-pressed={railFilter === 'foryou'}
          data-testid="rail-filter-foryou"
          title={t('workbench.rail.filterForYouHint')}
          onClick={() => selectRailFilter('foryou')}
          className={`rtf-btn is-fy ${railFilter === 'foryou' ? 'on' : ''}`}
        >
          <span className="rtf-lbl">
            <i className="rtf-dot fy" aria-hidden="true" />
            {t('workbench.rail.filterForYou')}
          </span>
          <span className="rtf-cnt">{railCounts.foryou}</span>
        </button>
      </div>

      {/* 4. 单员工过滤条（仅选中某位员工时显现） */}
      {empMeta ? (
        <div
          className="emp-filter-bar shrink-0"
          data-testid="emp-filter-pill"
          data-emp-color={empMeta.color}
          role="status"
          aria-live="polite"
        >
          <span className="emp-filter-badge" data-testid="emp-filter-badge">
            <Filter size={11} strokeWidth={2.2} aria-hidden="true" />
            <span>{t('workbench.rail.empFilterActive')}</span>
          </span>
          <EmployeeAvatar employeeId={empMeta.id} size={16} testId="emp-filter-av" />
          <span className="emp-filter-name trunc" title={empMeta.title}>
            {empMeta.title}
          </span>
          <span className="emp-filter-cnt num">{sessionRowCount}</span>
          <button
            type="button"
            className="emp-filter-clear"
            data-testid="emp-filter-clear"
            title={t('workbench.rail.empFilterClear')}
            aria-label={t('workbench.rail.empFilterClear')}
            onClick={() => setEmpFilter(null)}
          >
            <span>{t('workbench.rail.empFilterClearShort')}</span>
            <X size={12} strokeWidth={2.2} aria-hidden="true" />
          </button>
        </div>
      ) : null}

      {/* 5. 启动中占位卡（与 SessionItem 共用两行极简卡片结构与尺寸，过渡零跳变） */}
      {launch ? (() => {
        const isLaunchSelected =
          !creatingNew && (selectedId === null || selectedId === launch.sessionId);
        const launchTitle =
          (launch.text
            ? stripTextQuoteBlocks(stripWebBridgeContext(launch.text)) || launch.text
            : '') || t('workbench.launch.railTitle');
        return (
          <div className="shrink-0 px-1 pt-1.5 pb-0.5">
            <div
              role="button"
              tabIndex={0}
              aria-current={isLaunchSelected ? 'true' : undefined}
              data-testid="rail-launch"
              data-phase={launch.phase}
              data-employee={launch.employeeId ?? undefined}
              onClick={() => {
                if (launch.sessionId) onSelect(launch.sessionId);
              }}
              onKeyDown={(e) => {
                if ((e.key === 'Enter' || e.key === ' ') && launch.sessionId) {
                  e.preventDefault();
                  onSelect(launch.sessionId);
                }
              }}
              className={`si relative z-[1] w-full cursor-pointer rounded-[8px] px-3 pt-2 pb-[7px] text-left transition-colors duration-200 ${
                isLaunchSelected
                  ? 'bg-[var(--sel-bg)] [box-shadow:inset_0_0_0_1px_var(--sel-border),var(--sel-shadow)]'
                  : 'hover:bg-bg-hover'
              }`}
            >
              <div className="si-grid">
                {launch.employeeId ? (
                  <EmployeeAvatar
                    employeeId={launch.employeeId}
                    size={24}
                    statusBadge={launch.phase === 'failed' ? 'error' : 'running'}
                    className="emp-av-rail"
                  />
                ) : (
                  <DefaultSessionAvatar
                    size={24}
                    statusBadge={launch.phase === 'failed' ? 'error' : 'running'}
                    className="emp-av-rail"
                    testId="launch-default-avatar"
                  />
                )}
                <div className="si-body">
                  <div className="si-r1 flex min-w-0 items-center gap-1.5">
                    <span
                      title={launchTitle}
                      className="min-w-0 flex-1 truncate text-[13px] font-semibold leading-[1.35] text-text-primary"
                    >
                      {launchTitle}
                    </span>
                  </div>
                  <div className="si-r2 mt-[3px] flex h-[17px] min-w-0 items-center gap-1.5 text-[11px] leading-[17px] text-[var(--card-meta)]">
                    <div className="flex min-w-0 flex-1 items-center gap-1.5 overflow-hidden">
                      {launch.employeeId ? (
                        <>
                          <span className="max-w-[110px] shrink-0 truncate text-text-muted">
                            {launch.employeeTitle || launch.employeeId}
                          </span>
                          <span aria-hidden="true" className="shrink-0 text-text-dim">
                            ·
                          </span>
                        </>
                      ) : null}
                      {launch.phase === 'failed' ? (
                        <span className="inline-flex min-w-0 items-center gap-1 font-medium text-accent-error">
                          <AlertTriangle size={11} className="shrink-0" />
                          <span className="truncate">{t('workbench.launch.failedTitle')}</span>
                        </span>
                      ) : (
                        <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-accent-primary">
                          <span
                            aria-hidden
                            className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent-primary"
                          />
                          <span className="truncate">{t('workbench.forYou.agentOnIt')}</span>
                        </span>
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
        );
      })() : null}

      {/* 6. 选中项滑出视口时的快捷回跳条 */}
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

      {/* 7. 极简平铺 Virtuoso 会话流 */}
      <div className="min-h-0 flex-1" data-session-menu-bound>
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
          <div className="px-3 py-8 text-center text-[12px] text-text-muted">
            <p>
              {empFilter
                ? t('workbench.rail.emptyEmployee')
                : railFilter === 'decision'
                  ? t('workbench.rail.emptyDecision')
                  : railFilter === 'foryou'
                    ? forYou.error || t('workbench.rail.emptyForYou')
                    : t('workbench.rail.empty')}
            </p>
            {railFilter === 'foryou' && forYou.error ? (
              <button
                type="button"
                className="emp-filter-empty-clear"
                data-testid="foryou-retry-btn"
                onClick={() => forYou.refresh()}
              >
                {t('workbench.notice.retryAction')}
              </button>
            ) : null}
            {empFilter ? (
              <button
                type="button"
                className="emp-filter-empty-clear"
                data-testid="emp-filter-empty-clear"
                onClick={() => setEmpFilter(null)}
              >
                {t('workbench.rail.empFilterClear')}
              </button>
            ) : null}
          </div>
        ) : (
          <Virtuoso
            ref={virtuoso}
            data={rows}
            initialItemCount={Math.min(rows.length, 30)}
            defaultItemHeight={50}
            components={listComponents}
            rangeChanged={setRange}
            endReached={() => {
              if (hasMore) setShown((s) => s + PAGE_SIZE);
            }}
            computeItemKey={(index, row) => {
              if (!row) return `row-${index}`;
              if (row.kind === 'channel-header') return 'rail-channel-header';
              if (row.kind === 'channel-subhead') return 'rail-channel-subhead';
              if (row.kind === 'stalled-header') return 'rail-stalled-header';
              if (row.kind === 'stalled-foot') return 'rail-stalled-foot';
              return row.session.session_id;
            }}
            itemContent={(_index, row) => {
              if (!row) return null;
              if (row.kind === 'stalled-header') {
                return (
                  <div className="rail-stalled-sec-head" data-testid="rail-stalled-group">
                    <div className="rail-stalled-hd-row">
                      <button
                        type="button"
                        data-testid="rail-stalled-toggle"
                        aria-expanded={row.open}
                        title={t('workbench.stalled.sectionHint')}
                        onClick={handleToggleStalledSection}
                        className={`rail-stalled-hd ${row.open ? 'is-open' : ''}`}
                      >
                        {row.open ? (
                          <ChevronDown
                            size={13}
                            strokeWidth={1.8}
                            className="shrink-0"
                            aria-hidden="true"
                          />
                        ) : (
                          <ChevronRight
                            size={13}
                            strokeWidth={1.8}
                            className="shrink-0"
                            aria-hidden="true"
                          />
                        )}
                        <span className="rst-dot" aria-hidden="true" />
                        <span className="lbl">{t('workbench.stalled.sectionTitle')}</span>
                        <span className="cnt" data-testid="rail-stalled-cnt">
                          {row.count}
                        </span>
                      </button>
                      {row.reconcilableIds.length > 0 ? (
                        <button
                          type="button"
                          className="rail-stalled-archive-btn"
                          data-testid="rail-stalled-archive-all"
                          disabled={stalledReconcile.reconcilingBatch}
                          onClick={(e) => {
                            e.stopPropagation();
                            void stalledReconcile.reconcileAll(row.reconcilableIds);
                          }}
                        >
                          {stalledReconcile.reconcilingBatch
                            ? t('workbench.stalled.archiving')
                            : t('workbench.stalled.archiveAll')}
                        </button>
                      ) : null}
                    </div>
                  </div>
                );
              }
              if (row.kind === 'stalled-item') {
                const session = row.session;
                return (
                  <div className="px-1 pb-0.5" data-testid={`rail-stalled-item-${session.session_id}`}>
                    <SessionItem
                      live={false}
                      session={session}
                      selected={session.session_id === selectedId}
                      copied={copiedId === session.session_id}
                      pinned={false}
                      inPinnedGroup={false}
                      isStalledRow
                      reconcilingStalled={
                        stalledReconcile.reconcilingBatch ||
                        stalledReconcile.reconcilingIds.has(session.session_id)
                      }
                      onReconcileStalled={(s) => void stalledReconcile.reconcileOne(s.session_id)}
                      onSelect={handleSelect}
                      onCopy={handleCopy}
                      onTogglePin={handleTogglePin}
                      pickedToday={pickedGroupIds.has(session.session_id)}
                      onRemoveToday={today ? handleRemoveToday : undefined}
                      onStopped={handleStopped}
                      onDeleted={handleDeleted}
                    />
                  </div>
                );
              }
              if (row.kind === 'stalled-foot') {
                return (
                  <div className="rail-stalled-foot" data-testid="rail-stalled-foot">
                    {t('workbench.stalled.moreIsolatedFoot', { n: row.extraCount })}
                  </div>
                );
              }
              if (row.kind === 'channel-header') {
                return (
                  <div className="rail-ch-sec-head" data-testid="rail-channel-group">
                    <button
                      type="button"
                      data-testid="rail-channel-toggle"
                      aria-expanded={row.open}
                      title={t('workbench.rail.channelSectionHint', {
                        convs: row.convCount,
                        segs: row.segCount,
                      })}
                      onClick={handleToggleChannelSection}
                      className={`rail-ch-hd ${row.open ? 'is-open' : ''}`}
                    >
                      {row.open ? (
                        <ChevronDown size={13} strokeWidth={1.8} className="shrink-0" aria-hidden="true" />
                      ) : (
                        <ChevronRight size={13} strokeWidth={1.8} className="shrink-0" aria-hidden="true" />
                      )}
                      <span className="lbl">{t('workbench.rail.channelSectionTitle')}</span>
                      {row.decisionCount > 0 ? (
                        <span className="rch-alert is-wait" data-testid="rail-ch-alert">
                          <i className="rch-dot" aria-hidden="true" />
                          <span>
                            {t('workbench.rail.channelAlertDecision', { n: row.decisionCount })}
                          </span>
                        </span>
                      ) : row.runningCount > 0 ? (
                        <span className="rch-alert is-run" data-testid="rail-ch-alert">
                          <i className="rch-dot" aria-hidden="true" />
                          <span>
                            {t('workbench.rail.channelAlertRunning', { n: row.runningCount })}
                          </span>
                        </span>
                      ) : null}
                      <span className="cnt" data-testid="rail-channel-cnt">
                        {row.convCount}
                      </span>
                    </button>
                  </div>
                );
              }
              if (row.kind === 'channel-subhead') {
                return (
                  <div className="rail-ch-subhd" data-testid="emp-filter-channel-group">
                    <span>{t('workbench.rail.channelSectionTitle')}</span>
                    <span className="cnt" data-testid="emp-filter-channel-cnt">
                      {row.convCount}
                    </span>
                  </div>
                );
              }
              if (row.kind === 'channel-prev') {
                const session = row.session;
                return (
                  <div
                    className={`ch-gen-drawer-row ${row.isLastInDrawer ? 'is-last' : ''}`}
                    data-testid={`ch-gen-drawer-row-${session.session_id}`}
                  >
                    <div
                      className={`ch-gen-drawer-slot ${row.hasSelectedInDrawer ? 'has-sel' : ''}`}
                    >
                      <SessionItem
                        live={false}
                        session={session}
                        selected={session.session_id === selectedId}
                        copied={copiedId === session.session_id}
                        pinned={pins.isPinned(session.session_id)}
                        inPinnedGroup={false}
                        isChannelGenChild
                        channelGenNumber={row.genNumber}
                        employeeFilterActive={Boolean(empFilter)}
                        forYou={forYou.infoOf(session.session_id)}
                        sending={sendingId === session.session_id}
                        agentOnIt={busyId === session.session_id && sendingId !== session.session_id}
                        busyTurn={busyId === session.session_id}
                        inTmux={inTmuxOf(session)}
                        card={decisionCardOf?.(session.session_id) ?? null}
                        onSelect={handleSelect}
                        onCopy={handleCopy}
                        onTogglePin={handleTogglePin}
                        pickedToday={pickedGroupIds.has(session.session_id)}
                        onRemoveToday={today ? handleRemoveToday : undefined}
                        onStopped={handleStopped}
                        onDeleted={handleDeleted}
                      />
                    </div>
                  </div>
                );
              }
              if (row.kind === 'handoff-prev') {
                const session = row.session;
                return (
                  <div className="px-1 pb-0.5">
                    <SessionItem
                      live={false}
                      session={session}
                      selected={session.session_id === selectedId}
                      copied={copiedId === session.session_id}
                      pinned={pins.isPinned(session.session_id)}
                      inPinnedGroup={false}
                      isHandoffPrev
                      employeeFilterActive={Boolean(empFilter)}
                      forYou={forYou.infoOf(session.session_id)}
                      sending={sendingId === session.session_id}
                      agentOnIt={busyId === session.session_id && sendingId !== session.session_id}
                      busyTurn={busyId === session.session_id}
                      inTmux={inTmuxOf(session)}
                      card={decisionCardOf?.(session.session_id) ?? null}
                      onSelect={handleSelect}
                      onCopy={handleCopy}
                      onTogglePin={handleTogglePin}
                      pickedToday={pickedGroupIds.has(session.session_id)}
                      onRemoveToday={today ? handleRemoveToday : undefined}
                      onStopped={handleStopped}
                      onDeleted={handleDeleted}
                    />
                  </div>
                );
              }
              const session = row.session;
              const convKey = row.channelConvKey;
              const hasSelPrevForRow = Boolean(
                convKey &&
                  selectedId &&
                  rows.some(
                    (r) =>
                      r.kind === 'channel-prev' &&
                      r.convKey === convKey &&
                      r.session.session_id === selectedId
                  )
              );
              return (
                <div className="px-1 pb-0.5">
                  <SessionItem
                    live={views.isInTmux(session)}
                    session={session}
                    selected={session.session_id === selectedId}
                    copied={copiedId === session.session_id}
                    pinned={pins.isPinned(session.session_id)}
                    inPinnedGroup={false}
                    isBranch={row.isBranch}
                    isChannelMain={row.isChannelMain}
                    liftedChannel={row.liftedChannel}
                    channelPrevCount={row.channelPrevCount}
                    channelGenOpen={row.channelGenOpen}
                    onToggleChannelGen={
                      convKey
                        ? () => handleToggleChannelGen(convKey, hasSelPrevForRow)
                        : undefined
                    }
                    employeeFilterActive={Boolean(empFilter)}
                    runningCloneCount={
                      empFilter ? 0 : (runningCloneCountByParent.get(session.session_id) ?? 0)
                    }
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
                    onSelect={handleSelect}
                    onCopy={handleCopy}
                    onTogglePin={handleTogglePin}
                    pickedToday={pickedGroupIds.has(session.session_id)}
                    onRemoveToday={today ? handleRemoveToday : undefined}
                    onToggleEmployeeFilter={handleToggleEmployeeFilter}
                    onStopped={handleStopped}
                    onDeleted={handleDeleted}
                  />
                </div>
              );
            }}
          />
        )}
      </div>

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
