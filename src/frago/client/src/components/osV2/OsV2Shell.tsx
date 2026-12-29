/**
 * OsV2Shell — Frago OS 2.0 空间画布总外壳。
 *
 * 严格落实 PM-RELEASE-20261220-FRAGO-OS-V2 全部交付规格与蓝队 C-1..C-5 条件：
 * 1. 全屏彩色氛围背景（4 预设 × 深浅双主题），作用域完全锁在 `.osv2-shell` 内；
 * 2. 顶部悬浮胶囊栏 + 底部 4 项 Dock + C-5 轻量化守卫横幅槽位 + C-2 底部安全留白；
 * 3. 全量真数据接入 `useEmployeeList`、`useWorkbenchSessions`、`useEmployeeModalQueue`、
 *    `useClaudeUsage`、`useEnvironment`、`useTmuxSessionCount` 与全站 Portal 浮层；
 * 4. 完整承接全站路由与跨页跳转（⌘K / Todo / Schedule / tmux / Desktop / Pairs / Settings）
 *    以及 1.0 ↔ 2.0 无损双向切换。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useAppStore } from '@/stores/appStore';
import { usePageStore } from '@/stores/pageStore';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useUIStore } from '@/stores/uiStore';
import { useUiVersionStore } from '@/stores/uiVersionStore';
import { readEmployeeMru, touchEmployeeMru } from '@/utils/employeeMru';
import {
  markSessionViewedLocal,
  mergeSessionViewedAtMaps,
  readSessionViewedAtMap,
} from '@/utils/sessionViewedAt';
import {
  useEmployeeList,
  type EmployeeActiveTask,
  type EmployeePost,
} from '@/hooks/useEmployees';
import { useWorkbenchSessions, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { useEmployeeModalQueue } from '@/hooks/useEmployeeModalQueue';
import { useDecisionInbox } from '@/hooks/useDecisionInbox';
import { useSessionIndexHealth } from '@/hooks/useSessionIndexHealth';
import { useSessionRealtimeOverlays } from '@/hooks/useOptimisticSessionProjection';
import { useSessionLaunch, type SessionLaunch } from '@/hooks/useSessionLaunch';
import {
  isDecisionItemClearedByOverlay,
  normalizeSessionOrigin,
  projectEmployeeWorkSummaryWithOptimistic,
  projectSessionsWithRealtimeOverlay,
  resolveDecisionCardCreatedAtMs,
} from '@/ontology/runtime';
import type { DecisionInboxItem } from '@/types/api';
import { useDisabledHarnesses, type PendingLaunch } from '@/hooks/useAgentClients';
import { isHarnessDisabled } from '@/ontology/readonlyProjection';
import type { NewSessionDraft } from '@/components/sessionWorkbench/NewSessionModal';
import { useClaudeUsage } from '@/hooks/useClaudeUsage';
import { useTmuxSessionCount } from '@/hooks/useTmuxSessions';
import { countAttention, useEnvironment, useEnvironmentUpgrade } from '@/hooks/useEnvironment';
import { useAutoRefresh } from '@/hooks/useAutoRefresh';
import {
  isSessionWaitingDecision,
  resolveSessionEmployeeOwner,
  type EmployeeModalQueueItem,
} from '@/utils/employeeModalQueue';

import GitHubGuardBanner from '@/components/github/GitHubGuardBanner';
import { UnconfiguredModelBanner } from '@/components/init';
import AutoUpdateBanner from '@/components/layout/AutoUpdateBanner';
import SessionIndexHealthBanner from '@/components/sessionWorkbench/SessionIndexHealthBanner';
import AutoUpdateRestartModal from '@/components/layout/AutoUpdateRestartModal';
import EnvironmentModal from '@/components/layout/EnvironmentModal';
import TmuxSessionsModal from '@/components/layout/TmuxSessionsModal';
import SessionSearchPalette from '@/components/sessionWorkbench/SessionSearchPalette';
import EmployeeDetailDialog from '@/components/employees/EmployeeDetailDialog';
import EmployeeAvatarModal from '@/components/employees/EmployeeAvatarModal';
import EmployeeInteractiveModal from '@/components/employees/EmployeeInteractiveModal';
import DesktopPage from '@/components/desktop/DesktopPage';
import VibeTeamingPage from '@/components/vibeTeaming/VibeTeamingPage';
import WhisperPage from '@/components/whisper/WhisperPage';

import OsV2TopBar from './OsV2TopBar';
import OsV2MoreToolsPopover from './OsV2MoreToolsPopover';
import OsV2Dock from './OsV2Dock';
import OsV2CrewSightlineRail from './OsV2CrewSightlineRail';
import OsV2EmployeeSpace from './OsV2EmployeeSpace';
import OsV2EmployeeMultiTaskCanvas from './OsV2EmployeeMultiTaskCanvas';
import { fetchWorkbenchSessionMeta } from '@/api/client';
import type { DispatchRunProjection } from '@/ontology/runtime';
import OsV2TaskFocusCanvas, { type OsV2ReturnParentInfo } from './OsV2TaskFocusCanvas';
import { OsV2CrossLaunchBanner } from './OsV2LaunchUI';
import OsV2RecipesSpace from './OsV2RecipesSpace';
import OsV2FilesDataSpace from './OsV2FilesDataSpace';
import OsV2TodoScheduleSpace from './OsV2TodoScheduleSpace';
import OsV2SettingsSpace from './OsV2SettingsSpace';
import {
  mapV1PageToV2State,
  mapV2StateToV1Target,
  type OsV2FilesTab,
  type OsV2NavigationState,
  type OsV2TodoScheduleTab,
} from './OsV2SwitchMap';
import {
  buildCrewSightlineProjection,
  classifyEmployeeBucket,
  cleanV2SessionTitle,
  computeOsV2PulseSummary,
  getSessionDeliveryTs,
  partitionSessionsByOwnership,
  sortEmployeesForL1,
} from './osV2Logic';

const REFRESH_MS = 30_000;
const CREW_RAIL_WIDE_BREAKPOINT = 1680;
const CREW_RAIL_PREF_STORAGE_KEY = 'frago-os2-crew-rail-mode';

type CrewRailPref = 'auto' | 'wide' | 'compact';

function readCrewRailPref(): CrewRailPref {
  if (typeof window === 'undefined') return 'auto';
  try {
    const raw = window.localStorage.getItem(CREW_RAIL_PREF_STORAGE_KEY);
    if (raw === 'wide' || raw === 'compact' || raw === 'auto') return raw;
  } catch {
    // ignore storage errors
  }
  return 'auto';
}

function writeCrewRailPref(pref: CrewRailPref): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(CREW_RAIL_PREF_STORAGE_KEY, pref);
  } catch {
    // ignore storage errors
  }
}

export interface OsV2ShellProps {
  onOpenInitWizard?: () => void;
}

export default function OsV2Shell({ onOpenInitWizard }: OsV2ShellProps) {
  const config = useAppStore((s) => s.config);
  const setTheme = useAppStore((s) => s.setTheme);
  const theme: 'dark' | 'light' = config?.theme === 'light' ? 'light' : 'dark';

  const v2BgPreset = useUiVersionStore((s) => s.v2BgPreset);
  const setUiVersion = useUiVersionStore((s) => s.setUiVersion);
  const setSessionSearchOpen = useUIStore((s) => s.setSessionSearchOpen);

  const currentPage = usePageStore((s) => s.currentPage);
  const workbenchSessionId = usePageStore((s) => s.workbenchSessionId);
  const currentEmployeeId = usePageStore((s) => s.currentEmployeeId);
  const currentWhisperChannelId = usePageStore((s) => s.currentWhisperChannelId);
  const currentAssistCode = usePageStore((s) => s.currentAssistCode);
  const promotedTodayIds = usePageStore((s) => s.promotedTodayIds);
  const switchPage = usePageStore((s) => s.switchPage);
  const promoteSessionToToday = usePageStore((s) => s.promoteSessionToToday);

  // 统一 1680px 响应式断点（L2 与 L3 1:1 共享）+ 手动展开/收起本地持久化
  const [isWideViewport, setIsWideViewport] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth >= CREW_RAIL_WIDE_BREAKPOINT : true
  );
  const [crewRailPref, setCrewRailPref] = useState<CrewRailPref>(() => readCrewRailPref());

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onResize = () => setIsWideViewport(window.innerWidth >= CREW_RAIL_WIDE_BREAKPOINT);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  const crewRailCompact =
    crewRailPref === 'compact' ? true : crewRailPref === 'wide' ? false : !isWideViewport;
  const crewRailWideForced = !isWideViewport && !crewRailCompact;

  const handleToggleCrewRailCompact = useCallback(() => {
    const nextCompact = !crewRailCompact;
    const defaultCompact = !isWideViewport;
    const nextPref: CrewRailPref =
      nextCompact === defaultCompact ? 'auto' : nextCompact ? 'compact' : 'wide';
    setCrewRailPref(nextPref);
    writeCrewRailPref(nextPref);
  }, [crewRailCompact, isWideViewport]);

  // BrowserLedgerStore 作用域本地阅读水位线（用于派生未读青点，点进 L3 自动推进消点）
  const [localViewedAt, setLocalViewedAt] = useState<Record<string, number>>(() =>
    readSessionViewedAtMap()
  );
  const ledgerSessionsById = useSessionLedgerStore((s) => s.sessionsById);
  const viewedAtBySessionId = useMemo(
    () => mergeSessionViewedAtMaps(localViewedAt, ledgerSessionsById),
    [localViewedAt, ledgerSessionsById]
  );

  // 内存最近访问员工栈（联合 employeeMru.ts 持久化）与每员工最后会话记忆
  const [recentEmployeeStack, setRecentEmployeeStack] = useState<string[]>(() => {
    const mru = readEmployeeMru();
    return Object.entries(mru)
      .sort((a, b) => b[1] - a[1])
      .map(([id]) => id)
      .slice(0, 12);
  });
  const lastFocusEmpIdRef = useRef<string | null>(null);
  const lastSessionByEmployeeRef = useRef<Record<string, string>>({});

  const [nav, setNav] = useState<OsV2NavigationState>(() =>
    mapV1PageToV2State({
      currentPage,
      workbenchSessionId,
      currentEmployeeId,
      currentWhisperChannelId,
      currentAssistCode,
    })
  );
  const navRef = useRef(nav);
  navRef.current = nav;

  // P2-1: 已打开过的配方空间保活，切出后仅隐藏不卸载 RecipeAppHost iframe
  const [recipesMounted, setRecipesMounted] = useState(() => nav.space === 'recipes');
  useEffect(() => {
    if (nav.space === 'recipes' && !recipesMounted) {
      setRecipesMounted(true);
    }
  }, [nav.space, recipesMounted]);

  // 隔空私语空间同样保活挂载，切出后保留未发草稿与前端内存态一次性密文 Map
  const [whisperMounted, setWhisperMounted] = useState(() => nav.space === 'whisper');
  useEffect(() => {
    if (nav.space === 'whisper' && !whisperMounted) {
      setWhisperMounted(true);
    }
  }, [nav.space, whisperMounted]);

  // P0-1: 精确记录本外壳最近一次主动写入的目标路由，仅匹配时跳过一次并清空，杜绝布尔 ref 粘滞
  const lastSyncedRouteRef = useRef<{
    page: string;
    sessionId: string | null;
    employeeId: string | null;
    whisperChannelId: string | null;
    assistCode: string | null;
  } | null>(null);

  useEffect(() => {
    const synced = lastSyncedRouteRef.current;
    if (synced) {
      lastSyncedRouteRef.current = null;
      if (
        synced.page === currentPage &&
        synced.sessionId === workbenchSessionId &&
        synced.employeeId === currentEmployeeId &&
        synced.whisperChannelId === currentWhisperChannelId &&
        synced.assistCode === currentAssistCode
      ) {
        return;
      }
    }
    setNav((prev) =>
      mapV1PageToV2State(
        {
          currentPage,
          workbenchSessionId,
          currentEmployeeId,
          currentWhisperChannelId,
          currentAssistCode,
        },
        prev
      )
    );
  }, [
    currentPage,
    workbenchSessionId,
    currentEmployeeId,
    currentWhisperChannelId,
    currentAssistCode,
  ]);

  // P1-3: 透传当前 sessionId 并联动 promotedTodayIds，确保 24h 外历史会话进 L3 时可补拉完整元数据
  const pickedTodaySet = useMemo(() => new Set(promotedTodayIds), [promotedTodayIds]);
  const [cachedSelectedSession, setCachedSelectedSession] = useState<WorkbenchSession | null>(null);

  // 真实员工与全局会话数据
  const { employees, loading: empLoading, error: empError, reload: reloadEmployees } =
    useEmployeeList(true);
  const workbenchState = useWorkbenchSessions(undefined, pickedTodaySet, {
    selectedId: nav.sessionId,
  });

  // P2-2 + PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2:
  // 接入全局可进会话最老优先待确认收件箱（覆盖近 7 天会话、外部渠道去重与全站同源 counts），
  // 供 L3 右侧公共区零抖动排除 currentSessionId 后截前 3 条展示，同时同步驱动顶栏与 Dock 待拍板计数。
  const decisionInbox = useDecisionInbox({
    query: { scope: 'navigable_sessions', sort: 'oldest_first' },
  });
  const reloadWorkbench = workbenchState.reload;
  const refreshDecisionInbox = decisionInbox.refresh;

  const reloadAll = useCallback(() => {
    reloadEmployees();
    reloadWorkbench();
    void refreshDecisionInbox();
  }, [reloadEmployees, reloadWorkbench, refreshDecisionInbox]);

  const indexHealth = useSessionIndexHealth({ onSynced: reloadAll });

  useAutoRefresh(reloadAll, { intervalMs: REFRESH_MS });

  // 模块二实时性提速（30s -> ~1s，零后端改动）：订阅 sessionLedgerStore.decisionInboxVersion 做 500ms 防抖刷新
  const decisionInboxVersion = useSessionLedgerStore((s) => s.decisionInboxVersion);
  const prevDecisionInboxVersionRef = useRef(decisionInboxVersion);
  useEffect(() => {
    if (decisionInboxVersion === prevDecisionInboxVersionRef.current) return;
    prevDecisionInboxVersionRef.current = decisionInboxVersion;
    const timer = window.setTimeout(() => {
      reloadEmployees();
      reloadWorkbench();
    }, 500);
    return () => window.clearTimeout(timer);
  }, [decisionInboxVersion, reloadEmployees, reloadWorkbench]);

  // 更多工具数据（环境检查、tmux、Claude 用量——后端禁用时静默跳过并清零小红点）
  const disabledHarnesses = useDisabledHarnesses();
  const claudeDisabled = isHarnessDisabled('claude', disabledHarnesses);
  const claudeUsage = useClaudeUsage({ disabled: claudeDisabled });
  const { total: tmuxTotal, totalMemoryMb: tmuxMemoryMb } = useTmuxSessionCount();
  const environment = useEnvironment();
  const refreshAfterUpgrade = useCallback(() => {
    void environment.reload(false);
  }, [environment]);
  const envUpgrade = useEnvironmentUpgrade(refreshAfterUpgrade);
  const envAttentionCount = countAttention(environment.data);

  const claudeHot = useMemo(() => {
    if (claudeDisabled || !claudeUsage?.available || claudeUsage.disabled) return false;
    return [claudeUsage.week_model, claudeUsage.week_all, claudeUsage.session].some(
      (b) => b && b.percent >= 80
    );
  }, [claudeDisabled, claudeUsage]);

  const hasMoreToolsAlert = claudeHot || envAttentionCount > 0;

  // 轻本体全站统一实时状态叠加（合并 optimistic + reconcile/session_updated runtime + full_tail 流内已答硬护栏，带 Stability Gate）
  const {
    overlaysBySession,
    intentsBySession: optimisticIntentsBySession,
    nowMs: optimisticNowMs,
  } = useSessionRealtimeOverlays();

  const rawKnownEmployeeIds = useMemo(
    () => new Set(employees.map((e) => e.member_post_id)),
    [employees]
  );

  // 修复次生隐患 F5：严格消费 useWorkbenchSessions 暴露的未投影 rawSessions（兼容未提供 rawSessions 的单测 stub）
  const rawWorkbenchSessions = workbenchState.rawSessions ?? workbenchState.sessions;

  const rawSessionById = useMemo(() => {
    const map = new Map<string, WorkbenchSession>();
    for (const s of rawWorkbenchSessions) map.set(s.session_id, s);
    return map;
  }, [rawWorkbenchSessions]);

  const { sessionsByEmployee: rawSessionsByEmployee } = useMemo(
    () => partitionSessionsByOwnership(rawWorkbenchSessions, rawKnownEmployeeIds),
    [rawWorkbenchSessions, rawKnownEmployeeIds]
  );

  const projectedWorkbenchSessions = useMemo(
    () =>
      projectSessionsWithRealtimeOverlay(
        rawWorkbenchSessions,
        overlaysBySession,
        optimisticNowMs
      ),
    [rawWorkbenchSessions, overlaysBySession, optimisticNowMs]
  );

  const projectedEmployees = useMemo(() => {
    if (employees.length === 0) return employees;
    let changed = false;
    const out = employees.map((emp) => {
      if (!emp.work_summary) return emp;
      const nextSummary = projectEmployeeWorkSummaryWithOptimistic(
        emp.work_summary,
        optimisticIntentsBySession,
        {
          extraSessions: rawSessionsByEmployee.get(emp.member_post_id),
          overlaysBySessionId: overlaysBySession,
          nowMs: optimisticNowMs,
        }
      );
      if (nextSummary === emp.work_summary) return emp;
      changed = true;
      return { ...emp, work_summary: nextSummary };
    });
    return changed ? out : employees;
  }, [
    employees,
    rawSessionsByEmployee,
    optimisticIntentsBySession,
    overlaysBySession,
    optimisticNowMs,
  ]);

  // 员工索引与会话归属
  const employeeById = useMemo(() => {
    const map = new Map<string, EmployeePost>();
    for (const e of projectedEmployees) map.set(e.member_post_id, e);
    return map;
  }, [projectedEmployees]);

  const employeeTitles = useMemo(() => {
    const map = new Map<string, string>();
    for (const e of projectedEmployees) map.set(e.member_post_id, e.title);
    return map;
  }, [projectedEmployees]);

  const knownEmployeeIds = useMemo(() => new Set(employeeById.keys()), [employeeById]);

  const { sessionsByEmployee, independentSessions } = useMemo(
    () => partitionSessionsByOwnership(projectedWorkbenchSessions, knownEmployeeIds),
    [projectedWorkbenchSessions, knownEmployeeIds]
  );

  // 多员工交互队列（待拍板 FIFO 浮窗）
  const modalQueue = useEmployeeModalQueue({
    sessions: projectedWorkbenchSessions,
    employeeTitles,
    enabled: true,
  });

  const activeModalQueueItems = useMemo(
    () =>
      modalQueue.queue.filter((item) => {
        const raw = rawSessionById.get(item.sessionId) ?? null;
        return !isDecisionItemClearedByOverlay(
          {
            proposal_id: `session:${item.sessionId}`,
            session_id: item.sessionId,
            card_record_id: item.recordId,
            created_at: item.enqueuedAt,
          },
          overlaysBySession[item.sessionId],
          raw,
          optimisticNowMs
        );
      }),
    [modalQueue.queue, rawSessionById, overlaysBySession, optimisticNowMs]
  );

  const pendingDecisionEmployeeIds = useMemo(() => {
    const set = new Set<string>();
    for (const item of activeModalQueueItems) {
      if (item.employeeId) set.add(item.employeeId);
    }
    return set;
  }, [activeModalQueueItems]);

  const sortedEmployees = useMemo(
    () =>
      sortEmployeesForL1(
        projectedEmployees,
        sessionsByEmployee,
        pendingDecisionEmployeeIds,
        viewedAtBySessionId
      ),
    [projectedEmployees, sessionsByEmployee, pendingDecisionEmployeeIds, viewedAtBySessionId]
  );

  // 班底视野轨统一只读信号投影（抬头总数严格等于 待拍板 + 运转中 + 今日交付 之和）
  const crewSightline = useMemo(
    () =>
      buildCrewSightlineProjection(
        sortedEmployees,
        sessionsByEmployee,
        pendingDecisionEmployeeIds,
        viewedAtBySessionId
      ),
    [sortedEmployees, sessionsByEmployee, pendingDecisionEmployeeIds, viewedAtBySessionId]
  );

  // 单一真源脉冲统计：顶栏脉搏、状态筛选条、分区抬头、卡片徽标与 Dock 100% 口径对齐
  const fallbackPendingDecisionCount = useMemo(() => {
    const waitingFromSessions = projectedWorkbenchSessions.filter(
      (s) => !(s.origin === 'worker' && !s.employee_id) && isSessionWaitingDecision(s)
    ).length;
    let clearedInboxPending = 0;
    let clearedInboxSessionPending = 0;
    for (const item of decisionInbox.items) {
      if (item.status !== 'pending' || !item.session_id) continue;
      const sid = item.session_id.trim();
      if (!sid) continue;
      if (
        isDecisionItemClearedByOverlay(
          item,
          overlaysBySession[sid],
          rawSessionById.get(sid) ?? null,
          optimisticNowMs
        )
      ) {
        clearedInboxPending += 1;
        if (item.source === 'session' || item.source === 'channel_card') {
          clearedInboxSessionPending += 1;
        }
      }
    }
    const inboxPending = Math.max(0, (decisionInbox.counts.pending ?? 0) - clearedInboxPending);
    const inboxSessionPending = Math.max(
      0,
      (decisionInbox.counts.session ?? 0) - clearedInboxSessionPending
    );
    return Math.max(
      activeModalQueueItems.length,
      waitingFromSessions,
      inboxPending,
      inboxSessionPending
    );
  }, [
    projectedWorkbenchSessions,
    activeModalQueueItems.length,
    decisionInbox.items,
    decisionInbox.counts.pending,
    decisionInbox.counts.session,
    rawSessionById,
    overlaysBySession,
    optimisticNowMs,
  ]);

  const pulseSummary = useMemo(
    () =>
      computeOsV2PulseSummary(
        projectedEmployees,
        sessionsByEmployee,
        pendingDecisionEmployeeIds,
        fallbackPendingDecisionCount
      ),
    [
      projectedEmployees,
      sessionsByEmployee,
      pendingDecisionEmployeeIds,
      fallbackPendingDecisionCount,
    ]
  );

  const activeEmployeeCount = pulseSummary.activeEmployees;
  const runningTaskCount = pulseSummary.activeTasks;
  const pendingDecisionCount = pulseSummary.pendingDecisions;

  // L3 会话对象与归属员工解析（统一承接员工会话与独立会话，24h 外历史会话由 cachedSelectedSession 兜底）
  const sessionById = useMemo(() => {
    const map = new Map<string, WorkbenchSession>();
    for (const s of projectedWorkbenchSessions) map.set(s.session_id, s);
    return map;
  }, [projectedWorkbenchSessions]);

  const [l3ReturnStack, setL3ReturnStack] = useState<
    Array<
      OsV2ReturnParentInfo & {
        parentEmployeeId: string | null;
        scrollTop: number;
      }
    >
  >([]);
  const [l3RestoreScroll, setL3RestoreScroll] = useState<{
    sessionId: string;
    scrollTop: number;
  } | null>(null);
  const [l3DecisionJumpTarget, setL3DecisionJumpTarget] = useState<{
    sessionId: string;
    recordId: string;
    at: number;
  } | null>(null);
  const [fetchedSessionMetaById, setFetchedSessionMetaById] = useState<
    Record<string, WorkbenchSession>
  >({});

  const activeSession = nav.sessionId
    ? sessionById.get(nav.sessionId) ??
      fetchedSessionMetaById[nav.sessionId] ??
      (cachedSelectedSession?.session_id === nav.sessionId ? cachedSelectedSession : null)
    : null;

  const resolvedL3OwnerEmpId = useMemo(() => {
    if (nav.employeeLevel !== 'l3') return nav.employeeId;
    if (activeSession) {
      const owner = resolveSessionEmployeeOwner(activeSession, sessionById);
      if (owner && employeeById.has(owner.employeeId)) {
        return owner.employeeId;
      }
      return null;
    }
    return nav.employeeId;
  }, [nav.employeeLevel, nav.employeeId, activeSession, sessionById, employeeById]);

  const activeEmployee = useMemo(() => {
    const id = nav.employeeLevel === 'l3' ? resolvedL3OwnerEmpId : nav.employeeId;
    return id ? employeeById.get(id) ?? null : null;
  }, [nav.employeeLevel, nav.employeeId, resolvedL3OwnerEmpId, employeeById]);

  const activeEmployeeDot = useMemo<'amber' | 'green' | 'receipt' | null>(() => {
    if (!activeEmployee) return null;
    const empSessions = sessionsByEmployee.get(activeEmployee.member_post_id) ?? [];
    const bucket = classifyEmployeeBucket(
      activeEmployee,
      empSessions,
      pendingDecisionEmployeeIds
    );
    if (bucket === 'decision') return 'amber';
    if (bucket === 'running') return 'green';
    if (bucket === 'today') return 'receipt';
    return null;
  }, [activeEmployee, sessionsByEmployee, pendingDecisionEmployeeIds]);

  // 维护内存最近访问员工栈（联合 employeeMru.ts）与每员工最后会话记忆，支撑「1 步无损回 A」
  const focusEmployeeId =
    nav.space === 'employee' && (nav.employeeLevel === 'l2' || nav.employeeLevel === 'l3')
      ? activeEmployee?.member_post_id ?? null
      : null;

  useEffect(() => {
    if (focusEmployeeId && nav.employeeLevel === 'l3' && nav.sessionId) {
      lastSessionByEmployeeRef.current[focusEmployeeId] = nav.sessionId;
    }
  }, [focusEmployeeId, nav.employeeLevel, nav.sessionId]);

  useEffect(() => {
    if (!focusEmployeeId) return;
    const prevId = lastFocusEmpIdRef.current;
    if (prevId && prevId !== focusEmployeeId) {
      setRecentEmployeeStack((stack) => [
        prevId,
        ...stack.filter((id) => id !== prevId && id !== focusEmployeeId),
      ].slice(0, 12));
    }
    lastFocusEmpIdRef.current = focusEmployeeId;
    touchEmployeeMru(focusEmployeeId);
  }, [focusEmployeeId]);

  const previousEmployee = useMemo<EmployeePost | null>(() => {
    for (const id of recentEmployeeStack) {
      if (id === focusEmployeeId) continue;
      const found = employeeById.get(id);
      if (found) return found;
    }
    return null;
  }, [recentEmployeeStack, focusEmployeeId, employeeById]);

  // 进入 L3 即推进 BrowserLedgerStore 本地阅读水位线，未读交付青点自动消点
  useEffect(() => {
    if (nav.space !== 'employee' || nav.employeeLevel !== 'l3' || !nav.sessionId) return;
    const sid = nav.sessionId;
    const deliveryTs = activeSession ? getSessionDeliveryTs(activeSession) : 0;
    const stamp = Math.max(Date.now(), deliveryTs + 1);
    setLocalViewedAt((prev) => {
      if ((prev[sid] ?? 0) >= stamp) return prev;
      return markSessionViewedLocal(sid, stamp);
    });
    useSessionLedgerStore.getState().setActiveSession(sid);
  }, [nav.space, nav.employeeLevel, nav.sessionId, activeSession]);

  const l3SiblingSessions = useMemo(() => {
    if (activeEmployee) {
      return sessionsByEmployee.get(activeEmployee.member_post_id) ?? [];
    }
    return independentSessions;
  }, [activeEmployee, sessionsByEmployee, independentSessions]);

  // 全站模态与 Popover 态
  const [moreToolsOpen, setMoreToolsOpen] = useState(false);
  const [moreToolsRect, setMoreToolsRect] = useState<DOMRect | null>(null);
  const [envModalOpen, setEnvModalOpen] = useState(false);
  const [tmuxModalOpen, setTmuxModalOpen] = useState(false);
  const [detailFor, setDetailFor] = useState<EmployeePost | null>(null);
  const [avatarFor, setAvatarFor] = useState<EmployeePost | null>(null);
  const [creatingEmployee, setCreatingEmployee] = useState(false);
  // Stage 4 视觉打磨 #1: EmployeeInteractiveModal 在 2.0 中默认关闭、仅按需由顶栏「待拍板」脉搏显式触发
  const [decisionModalOpen, setDecisionModalOpen] = useState(false);
  const prevModalActiveRef = useRef(false);

  useEffect(() => {
    if (!decisionModalOpen) {
      prevModalActiveRef.current = false;
      if (modalQueue.activeItem) {
        modalQueue.closeModal(true);
      }
      return;
    }
    if (modalQueue.activeItem) {
      prevModalActiveRef.current = true;
    } else if (prevModalActiveRef.current && modalQueue.transitionPhase === 'idle') {
      prevModalActiveRef.current = false;
      setDecisionModalOpen(false);
    }
  }, [
    decisionModalOpen,
    modalQueue.activeItem,
    modalQueue.transitionPhase,
    modalQueue.closeModal,
  ]);

  // P0-1: 仅当目标路由与 store 当前值确有变化时才同步写入，严禁同名写入造成 ref 粘滞
  const syncV1PageSilently = useCallback(
    (page: Parameters<typeof switchPage>[0], id?: string) => {
      const state = usePageStore.getState();
      const nextSessionId =
        page === 'session_workbench' && id !== undefined
          ? id || null
          : state.workbenchSessionId;
      const nextEmployeeId = page === 'employees' ? id || null : null;
      const nextWhisperChannelId =
        page === 'whisper' && id !== undefined
          ? id || null
          : state.currentWhisperChannelId;
      const nextAssistCode =
        page === 'vibe_teaming' && id !== undefined
          ? id || null
          : state.currentAssistCode;
      if (
        state.currentPage === page &&
        state.workbenchSessionId === nextSessionId &&
        state.currentEmployeeId === nextEmployeeId &&
        state.currentWhisperChannelId === nextWhisperChannelId &&
        state.currentAssistCode === nextAssistCode
      ) {
        return;
      }
      lastSyncedRouteRef.current = {
        page,
        sessionId: nextSessionId,
        employeeId: nextEmployeeId,
        whisperChannelId: nextWhisperChannelId,
        assistCode: nextAssistCode,
      };
      switchPage(page, id);
    },
    [switchPage]
  );

  // 空间导航动作（全部路由同步均在 setNav updater 外部独立调用，符合 React 纯函数约束）
  const handleSelectDockSpace = useCallback(
    (space: 'employee' | 'recipes' | 'files_data' | 'todo_schedule') => {
      const cur = navRef.current;
      if (space === 'employee') {
        const returnToHall = cur.space === 'employee';
        setNav((prev) => ({
          ...prev,
          space: 'employee',
          employeeLevel: returnToHall ? 'l1' : prev.employeeLevel,
          sessionId: returnToHall ? null : prev.sessionId,
        }));
        if (returnToHall || cur.employeeLevel === 'l1') {
          syncV1PageSilently('employees');
        } else if (cur.employeeLevel === 'l2' && cur.employeeId) {
          syncV1PageSilently('employees', cur.employeeId);
        } else if (cur.employeeLevel === 'l2_independent') {
          syncV1PageSilently('employees', '__independent__');
        } else if (cur.employeeLevel === 'l3' && cur.sessionId) {
          syncV1PageSilently('session_workbench', cur.sessionId);
        } else {
          syncV1PageSilently('employees');
        }
      } else if (space === 'recipes') {
        setNav((prev) => ({ ...prev, space: 'recipes' }));
        syncV1PageSilently('recipes');
      } else if (space === 'files_data') {
        const targetPage = cur.filesTab === 'data_repo' ? 'data_repo' : 'files';
        setNav((prev) => ({ ...prev, space: 'files_data' }));
        syncV1PageSilently(targetPage);
      } else if (space === 'todo_schedule') {
        const targetPage = cur.todoScheduleTab === 'schedules' ? 'schedules' : 'todos';
        setNav((prev) => ({ ...prev, space: 'todo_schedule' }));
        syncV1PageSilently(targetPage);
      }
    },
    [syncV1PageSilently]
  );

  const handleOpenSettings = useCallback(() => {
    setNav((prev) => ({ ...prev, space: 'settings' }));
    if (usePageStore.getState().currentPage !== 'settings') {
      syncV1PageSilently('settings');
    }
  }, [syncV1PageSilently]);

  const handleOpenDesktop = useCallback(() => {
    setNav((prev) => ({ ...prev, space: 'desktop' }));
    syncV1PageSilently('desktop');
  }, [syncV1PageSilently]);

  const handleOpenVibeTeaming = useCallback(() => {
    const code = usePageStore.getState().currentAssistCode;
    setNav((prev) => ({ ...prev, space: 'vibe_teaming', assistCode: code }));
    syncV1PageSilently('vibe_teaming', code ?? undefined);
  }, [syncV1PageSilently]);

  const handleBackToL1 = useCallback(() => {
    setNav((prev) => ({
      ...prev,
      space: 'employee',
      employeeLevel: 'l1',
      sessionId: null,
    }));
    syncV1PageSilently('employees');
  }, [syncV1PageSilently]);

  const handleSelectEmployeeL2 = useCallback(
    (employeeId: string) => {
      setNav((prev) => ({
        ...prev,
        space: 'employee',
        employeeLevel: 'l2',
        employeeId,
        sessionId: null,
      }));
      syncV1PageSilently('employees', employeeId);
    },
    [syncV1PageSilently]
  );

  const handleOpenIndependentL2 = useCallback(() => {
    setNav((prev) => ({
      ...prev,
      space: 'employee',
      employeeLevel: 'l2_independent',
      employeeId: null,
      sessionId: null,
    }));
    syncV1PageSilently('employees', '__independent__');
  }, [syncV1PageSilently]);

  const handleOpenSessionL3 = useCallback(
    (
      sessionId: string,
      employeeIdOverride?: string | null,
      sessionSnapshot?: WorkbenchSession | null,
      options?: { preserveReturnStack?: boolean }
    ) => {
      if (!options?.preserveReturnStack) {
        setL3ReturnStack([]);
        setL3RestoreScroll(null);
      }
      if (sessionSnapshot) {
        setCachedSelectedSession(sessionSnapshot);
      }
      const deliveryTs = sessionSnapshot ? getSessionDeliveryTs(sessionSnapshot) : 0;
      const viewStamp = Math.max(Date.now(), deliveryTs + 1);
      setLocalViewedAt(markSessionViewedLocal(sessionId, viewStamp));
      promoteSessionToToday(sessionId);
      setNav((prev) => ({
        ...prev,
        space: 'employee',
        employeeLevel: 'l3',
        employeeId: employeeIdOverride !== undefined ? employeeIdOverride : prev.employeeId,
        sessionId,
      }));
      syncV1PageSilently('session_workbench', sessionId);
    },
    [promoteSessionToToday, syncV1PageSilently]
  );

  // 1 步无损回切上一位看过员工（L3 优先回到刚才那场会话，L2 直接回到该员工看板）
  const handleReturnToPreviousEmployee = useCallback(() => {
    if (!previousEmployee) return;
    const prevId = previousEmployee.member_post_id;
    const rememberedSid = lastSessionByEmployeeRef.current[prevId];
    if (navRef.current.employeeLevel === 'l3' && rememberedSid) {
      const snap =
        sessionById.get(rememberedSid) ??
        fetchedSessionMetaById[rememberedSid] ??
        null;
      handleOpenSessionL3(rememberedSid, prevId, snap);
      return;
    }
    handleSelectEmployeeL2(prevId);
  }, [
    previousEmployee,
    sessionById,
    fetchedSessionMetaById,
    handleOpenSessionL3,
    handleSelectEmployeeL2,
  ]);

  // OS 2.0 跨岗员工/无岗位后台执行器子会话直达：记录父会话回程上下文 + 滚动位置，并在缺失列表元数据时即时构造兜底快照 + 单条补拉
  const handleJumpToChildSessionFromL3 = useCallback(
    (targetSessionId: string, dispatch?: DispatchRunProjection) => {
      const targetSid = targetSessionId.trim();
      if (!targetSid) return;
      const currentSid = navRef.current.sessionId;
      if (currentSid && currentSid !== targetSid) {
        const scrollEl = document.getElementById('record-stream-scroll');
        const scrollTop = scrollEl ? scrollEl.scrollTop : 0;
        const parentSnap =
          sessionById.get(currentSid) ??
          fetchedSessionMetaById[currentSid] ??
          (cachedSelectedSession?.session_id === currentSid ? cachedSelectedSession : null);
        const parentTitle = parentSnap
          ? cleanV2SessionTitle(parentSnap)
          : currentSid;
        setL3ReturnStack((prev) => [
          ...prev,
          {
            parentSessionId: currentSid,
            parentEmployeeId: resolvedL3OwnerEmpId ?? navRef.current.employeeId ?? null,
            parentTitle,
            jobId: dispatch?.job_id ?? null,
            dispatch: dispatch ?? null,
            scrollTop,
          },
        ]);
        setL3RestoreScroll(null);
      }

      const existing = sessionById.get(targetSid) ?? fetchedSessionMetaById[targetSid] ?? null;
      const targetEmpId =
        existing?.employee_id ?? dispatch?.employee_id ?? null;

      let fallbackSnapshot: WorkbenchSession | null = existing;
      if (!fallbackSnapshot && dispatch) {
        const familyNorm =
          dispatch.harness === 'claude' || dispatch.harness === 'claude-code'
            ? 'claude-code'
            : dispatch.harness === 'codex'
              ? 'codex'
              : dispatch.harness === 'opencode'
                ? 'opencode'
                : dispatch.harness === 'coreagent'
                  ? 'coreagent'
                  : 'agy';
        const nowTs = Date.now();
        fallbackSnapshot = {
          session_id: targetSid,
          family: familyNorm,
          title:
            dispatch.task_summary ||
            dispatch.clone_label ||
            dispatch.employee_title ||
            (dispatch.employee_id ? `@${dispatch.employee_id}` : `Worker · ${dispatch.job_id}`),
          directory: dispatch.cwd || '',
          created_at: Date.parse(dispatch.created_at) || nowTs,
          last_active_at: Date.parse(dispatch.updated_at) || nowTs,
          last_reply_at: null,
          agent_paths: [],
          status:
            dispatch.state === 'failed_no_callback'
              ? 'error'
              : dispatch.awaiting_callback
                ? 'running'
                : 'done',
          digest_done: null,
          digest_stuck: null,
          origin: dispatch.kind === 'worker' || dispatch.kind === 'drive_send' ? 'worker' : 'human',
          parent_session_id: dispatch.caller_session_id || currentSid || null,
          employee_id: dispatch.employee_id ?? null,
          employee_title: dispatch.employee_title ?? null,
          clone_label: dispatch.clone_label ?? null,
          need_decision: dispatch.state === 'awaiting_child_decision',
          lifecycle_state:
            dispatch.state === 'awaiting_child_decision'
              ? 'awaiting_input'
              : dispatch.awaiting_callback
                ? 'running'
                : 'completed',
        };
      }

      handleOpenSessionL3(
        targetSid,
        targetEmpId && employeeById.has(targetEmpId) ? targetEmpId : null,
        fallbackSnapshot,
        { preserveReturnStack: true }
      );

      if (!existing) {
        void fetchWorkbenchSessionMeta<WorkbenchSession>(targetSid).then((meta) => {
          if (meta && meta.session_id) {
            setFetchedSessionMetaById((prev) => ({ ...prev, [meta.session_id]: meta }));
          }
        });
        workbenchState.reload();
      }
    },
    [
      sessionById,
      fetchedSessionMetaById,
      cachedSelectedSession,
      resolvedL3OwnerEmpId,
      employeeById,
      handleOpenSessionL3,
      workbenchState,
    ]
  );

  const handleReturnToParentFromL3 = useCallback(() => {
    if (l3ReturnStack.length === 0) return;
    const top = l3ReturnStack[l3ReturnStack.length - 1];
    setL3ReturnStack((prev) => prev.slice(0, -1));
    setL3RestoreScroll({ sessionId: top.parentSessionId, scrollTop: top.scrollTop });
    const parentSnap =
      sessionById.get(top.parentSessionId) ?? fetchedSessionMetaById[top.parentSessionId] ?? null;
    handleOpenSessionL3(top.parentSessionId, top.parentEmployeeId, parentSnap, {
      preserveReturnStack: true,
    });
  }, [l3ReturnStack, sessionById, fetchedSessionMetaById, handleOpenSessionL3]);

  // OS 2.0 跨员工感知的关联会话跳转（供分支「打开」与「带回主线」按真实归属员工更新面包屑与上下文）
  const handleOpenRelatedSessionFromL3 = useCallback(
    (targetSessionId: string) => {
      const targetSid = targetSessionId.trim();
      if (!targetSid) return;
      const existing =
        sessionById.get(targetSid) ??
        fetchedSessionMetaById[targetSid] ??
        (cachedSelectedSession?.session_id === targetSid ? cachedSelectedSession : null);
      const owner = existing ? resolveSessionEmployeeOwner(existing, sessionById) : null;
      const targetEmpId =
        owner && employeeById.has(owner.employeeId) ? owner.employeeId : null;
      handleOpenSessionL3(targetSid, targetEmpId, existing);
      if (!existing) {
        void fetchWorkbenchSessionMeta<WorkbenchSession>(targetSid).then((meta) => {
          if (meta && meta.session_id) {
            setFetchedSessionMetaById((prev) => ({ ...prev, [meta.session_id]: meta }));
          }
        });
      }
      reloadAll();
    },
    [
      sessionById,
      fetchedSessionMetaById,
      cachedSelectedSession,
      employeeById,
      handleOpenSessionL3,
      reloadAll,
    ]
  );

  const handleOpenActiveTaskFromL1 = useCallback(
    (sessionId: string, employeeId: string, task?: EmployeeActiveTask) => {
      const existing = sessionById.get(sessionId);
      if (existing) {
        handleOpenSessionL3(sessionId, employeeId, existing);
        return;
      }
      const emp = employeeById.get(employeeId);
      const snapshot: WorkbenchSession | null = task
        ? {
            session_id: task.session_id,
            family: 'coreagent',
            title: task.title,
            directory: emp?.cwd || '',
            created_at: task.last_active_at || Date.now(),
            last_active_at: task.last_active_at || Date.now(),
            last_reply_at: task.last_active_at || null,
            agent_paths: [],
            status:
              task.status === 'running' ||
              task.status === 'error' ||
              task.status === 'done' ||
              task.status === 'idle'
                ? task.status
                : 'running',
            digest_done: null,
            digest_stuck: null,
            origin: normalizeSessionOrigin(task.origin, 'human'),
            parent_session_id: null,
            employee_id: employeeId,
            employee_title: emp?.title ?? employeeId,
            need_decision: task.need_decision,
            lifecycle_state: task.lifecycle_state,
            work_source: task.work_source,
            work_source_label: task.work_source_label,
            caller_employee_id: task.caller_employee_id ?? null,
            caller_employee_title: task.caller_employee_title ?? null,
            channel_label: task.channel_label ?? null,
            clone_label: task.clone_label ?? null,
            schedule_id: task.schedule_id ?? null,
            schedule_name: task.schedule_name ?? null,
            has_running_worker: Boolean(task.has_running_worker),
            running_worker_count: task.running_worker_count,
            running_collab_count: task.running_collab_count,
          }
        : null;
      handleOpenSessionL3(sessionId, employeeId, snapshot);
    },
    [sessionById, employeeById, handleOpenSessionL3]
  );

  // P0-3 + PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1:
  // 在 OsV2Shell 层托管多槽位 useSessionLaunch：
  // 1) 按 handle 独立追踪多路并发启动，绝不互相覆盖；
  // 2) 认领成功后严禁强行抢跳当前页面：目标员工 L2 原位呈现「进入会话 ›」并在会话入表后让位，
  //    切离目标员工页时在顶栏下方展示跨页「已就绪 · 不抢跳」提醒条，等待用户主动点击进入。
  const [l3RecordInfo, setL3RecordInfo] = useState<{ sessionId: string | null; count: number }>({
    sessionId: null,
    count: 0,
  });
  const handleL3RecordsChange = useCallback((sid: string | null, count: number) => {
    setL3RecordInfo((prev) =>
      prev.sessionId === sid && prev.count === count ? prev : { sessionId: sid, count }
    );
  }, []);
  const [launchRetryRequest, setLaunchRetryRequest] = useState<{
    employeeId: string | null;
    draft: NewSessionDraft;
    seq: number;
  } | null>(null);
  const launchRetrySeqRef = useRef(0);
  // 记录用户在跨页提醒条手动点 × 隐藏的进行中 handle（若后续转入 ready/failed 自动解除隐藏）
  const [mutedBannerByHandle, setMutedBannerByHandle] = useState<Record<string, string>>({});

  const [activeL3LaunchHandle, setActiveL3LaunchHandle] = useState<string | null>(null);
  const activeL3LaunchHandleRef = useRef<string | null>(null);
  activeL3LaunchHandleRef.current = activeL3LaunchHandle;

  const isViewingLaunchTarget = useCallback((item: SessionLaunch, curNav: OsV2NavigationState) => {
    if (curNav.space !== 'employee') return false;
    if (
      curNav.employeeLevel === 'l3' &&
      ((curNav.sessionId && item.sessionId === curNav.sessionId) ||
        (activeL3LaunchHandleRef.current && item.handle === activeL3LaunchHandleRef.current))
    ) {
      return true;
    }
    const targetEmpId = item.employeeId || null;
    if (targetEmpId) {
      return curNav.employeeLevel === 'l2' && curNav.employeeId === targetEmpId;
    }
    return curNav.employeeLevel === 'l2_independent';
  }, []);

  const sessionLaunch = useSessionLaunch({
    sessions: workbenchState.sessions,
    reload: reloadAll,
    onReady: (sid) => {
      // 若用户当前正在 L3 观察这次重试/启动的 handle，静默补齐真实 sessionId；
      // 绝不在跨页浏览态强行抢跳。
      if (
        navRef.current.space === 'employee' &&
        navRef.current.employeeLevel === 'l3' &&
        activeL3LaunchHandleRef.current &&
        !navRef.current.sessionId
      ) {
        setNav((prev) =>
          prev.space === 'employee' && prev.employeeLevel === 'l3' && !prev.sessionId
            ? { ...prev, sessionId: sid }
            : prev
        );
      }
      reloadAll();
    },
    shouldRetireWhenPresent: (item, ctx) => {
      // 只有当用户正停留在目标员工 L2 或目标 L3 时，才允许自动让位；
      // 若用户正在目标 L3 且首条真实记录尚未落盘，由 viewingSessionId 护栏继续保住首句气泡。
      if (
        navRef.current.space === 'employee' &&
        navRef.current.employeeLevel === 'l3' &&
        navRef.current.sessionId === item.sessionId &&
        ctx &&
        !ctx.wrote
      ) {
        return false;
      }
      return isViewingLaunchTarget(item, navRef.current);
    },
    viewingSessionId:
      nav.space === 'employee' && nav.employeeLevel === 'l3' ? nav.sessionId : null,
    recordsSessionId: l3RecordInfo.sessionId,
    recordCount: l3RecordInfo.count,
  });
  const beginSessionLaunch = sessionLaunch.begin;
  const dismissSessionLaunch = sessionLaunch.dismiss;
  const allLaunches = useMemo<SessionLaunch[]>(
    () =>
      Array.isArray(sessionLaunch.launches)
        ? sessionLaunch.launches
        : sessionLaunch.launch
          ? [sessionLaunch.launch]
          : [],
    [sessionLaunch.launches, sessionLaunch.launch]
  );

  // 当用户从跨页切回目标员工 L2 时，若已就绪会话已出现在清单中则自动清理占位槽位；
  // 若用户正在 L3 对话流中查看该会话，必须等到首条真实记录到达（l3RecordInfo.count > 0）再清理，防止首句闪退蒸发。
  useEffect(() => {
    if (allLaunches.length === 0) return;
    const sessionIds = new Set(workbenchState.sessions.map((s) => s.session_id));
    for (const item of allLaunches) {
      if (!item.sessionId || item.phase === 'failed') continue;
      if ((item.queuedFollowUps?.length ?? 0) > 0) continue;
      if (!isViewingLaunchTarget(item, nav) || !sessionIds.has(item.sessionId)) continue;
      const viewingInL3 =
        nav.space === 'employee' &&
        nav.employeeLevel === 'l3' &&
        nav.sessionId === item.sessionId;
      const l3HasRecords =
        l3RecordInfo.sessionId === item.sessionId && l3RecordInfo.count > 0;
      if (viewingInL3 && !l3HasRecords) continue;
      dismissSessionLaunch(item.handle);
    }
  }, [
    allLaunches,
    workbenchState.sessions,
    nav,
    l3RecordInfo.sessionId,
    l3RecordInfo.count,
    isViewingLaunchTarget,
    dismissSessionLaunch,
  ]);

  // 清理已不存在或状态已跃迁至 ready/failed 的静音标记
  useEffect(() => {
    setMutedBannerByHandle((prev) => {
      const keys = Object.keys(prev);
      if (keys.length === 0) return prev;
      let changed = false;
      const next: Record<string, string> = {};
      const byHandle = new Map(allLaunches.map((l) => [l.handle, l]));
      for (const h of keys) {
        const cur = byHandle.get(h);
        const curKey = cur ? (cur.stage ?? cur.phase) : null;
        if (!cur || curKey !== prev[h]) {
          changed = true;
          continue;
        }
        next[h] = prev[h];
      }
      return changed ? next : prev;
    });
  }, [allLaunches]);

  const handleBeginLaunch = useCallback(
    (pending: PendingLaunch, text: string, draft?: NewSessionDraft) => {
      const resolvedEmpId =
        pending.employee_id ||
        (navRef.current.space === 'employee' && navRef.current.employeeLevel === 'l2'
          ? navRef.current.employeeId
          : null);
      const emp = resolvedEmpId ? employeeById.get(resolvedEmpId) : null;
      const enrichedPending: PendingLaunch = {
        ...pending,
        employee_id: resolvedEmpId ?? pending.employee_id ?? null,
        employee_title: pending.employee_title ?? emp?.title ?? null,
      };
      beginSessionLaunch(enrichedPending, text, draft);
    },
    [beginSessionLaunch, employeeById]
  );

  const handleOpenLaunchedSession = useCallback(
    (sessionId: string, item: SessionLaunch) => {
      const ownerId =
        item.employeeId && employeeById.has(item.employeeId) ? item.employeeId : null;
      const snap = sessionById.get(sessionId) ?? null;
      setActiveL3LaunchHandle(item.handle);
      handleOpenSessionL3(sessionId, ownerId, snap);
    },
    [employeeById, sessionById, handleOpenSessionL3]
  );

  const handleEditRetryLaunch = useCallback(
    (target?: SessionLaunch | null) => {
      const curLaunch = target ?? allLaunches.find((l) => l.phase === 'failed') ?? allLaunches[0];
      if (!curLaunch) return;
      const draft: NewSessionDraft = curLaunch.draft ?? {
        text: curLaunch.text,
        images: [],
        documents: [],
        cwd: curLaunch.cwd,
      };
      const targetEmpId =
        curLaunch.employeeId && employeeById.has(curLaunch.employeeId)
          ? curLaunch.employeeId
          : null;
      dismissSessionLaunch(curLaunch.handle);
      launchRetrySeqRef.current += 1;
      setLaunchRetryRequest({
        employeeId: targetEmpId,
        draft,
        seq: launchRetrySeqRef.current,
      });
      if (targetEmpId) {
        handleSelectEmployeeL2(targetEmpId);
      } else {
        handleOpenIndependentL2();
      }
    },
    [allLaunches, employeeById, dismissSessionLaunch, handleSelectEmployeeL2, handleOpenIndependentL2]
  );

  const handleJumpToLaunchOwnerL2 = useCallback(
    (item: SessionLaunch) => {
      if (item.employeeId && employeeById.has(item.employeeId)) {
        handleSelectEmployeeL2(item.employeeId);
      } else {
        handleOpenIndependentL2();
      }
    },
    [employeeById, handleSelectEmployeeL2, handleOpenIndependentL2]
  );

  const handleDismissCrossBanner = useCallback(
    (handle: string) => {
      const item = allLaunches.find((l) => l.handle === handle);
      if (!item) return;
      const isTerminal =
        item.phase === 'failed' ||
        item.stage === 'failed' ||
        item.stage === 'ready' ||
        Boolean(item.sessionId);
      if (isTerminal) {
        dismissSessionLaunch(handle);
      } else {
        // 进行中仅隐藏顶部跨页条，不毁掉 L2 占位追踪槽位；就绪或失败时会自动重新提醒
        setMutedBannerByHandle((prev) => ({ ...prev, [handle]: item.stage ?? item.phase }));
      }
    },
    [allLaunches, dismissSessionLaunch]
  );

  // 右侧「待确认决策」公共区点击跳转：支持跨员工、独立会话与近 7 天历史会话直达，自动切回对话页签并定位高亮目标未答卡片
  const handleOpenPendingDecisionFromAside = useCallback(
    (item: DecisionInboxItem) => {
      const targetSid = (item.session_id ?? '').trim();
      if (!targetSid) return;
      const existing =
        sessionById.get(targetSid) ??
        fetchedSessionMetaById[targetSid] ??
        (cachedSelectedSession?.session_id === targetSid ? cachedSelectedSession : null);

      const resolvedOwnerFromExisting = existing
        ? resolveSessionEmployeeOwner(existing, sessionById)
        : null;
      const itemEmpId = (item.employee_id ?? '').trim() || null;
      const targetEmpId =
        itemEmpId && employeeById.has(itemEmpId)
          ? itemEmpId
          : resolvedOwnerFromExisting && employeeById.has(resolvedOwnerFromExisting.employeeId)
            ? resolvedOwnerFromExisting.employeeId
            : null;

      let snapshot: WorkbenchSession | null = existing;
      if (!snapshot) {
        const cardTsMs = resolveDecisionCardCreatedAtMs(item) || Date.now();
        const emp = targetEmpId ? employeeById.get(targetEmpId) ?? null : null;
        snapshot = {
          session_id: targetSid,
          family: 'agy',
          title: item.session_title?.trim() || item.title?.trim() || targetSid,
          directory: emp?.cwd || '',
          created_at: cardTsMs,
          last_active_at: cardTsMs,
          last_reply_at: cardTsMs,
          agent_paths: [],
          status: 'done',
          digest_done: null,
          digest_stuck: null,
          origin: item.work_source === 'channel' ? 'channel' : 'human',
          parent_session_id: null,
          employee_id: targetEmpId ?? itemEmpId,
          employee_title: emp?.title ?? item.employee_name ?? null,
          need_decision: true,
          lifecycle_state: 'awaiting_input',
          channel_label: item.channel_label ?? null,
        };
      }

      setL3DecisionJumpTarget({
        sessionId: targetSid,
        recordId: (item.card_record_id ?? '').trim(),
        at: Date.now(),
      });
      handleOpenSessionL3(targetSid, targetEmpId, snapshot);

      if (!existing) {
        void fetchWorkbenchSessionMeta<WorkbenchSession>(targetSid).then((meta) => {
          if (meta && meta.session_id) {
            setFetchedSessionMetaById((prev) => ({ ...prev, [meta.session_id]: meta }));
          }
        });
      }
    },
    [
      sessionById,
      fetchedSessionMetaById,
      cachedSelectedSession,
      employeeById,
      handleOpenSessionL3,
    ]
  );

  const handleOpenDecisionQueue = useCallback(() => {
    if (activeModalQueueItems.length > 0) {
      setDecisionModalOpen(true);
      modalQueue.openHead();
      return;
    }
    const pendingSessionItem = decisionInbox.items.find(
      (item) =>
        item.status === 'pending' &&
        Boolean(item.session_id?.trim()) &&
        !isDecisionItemClearedByOverlay(
          item,
          overlaysBySession[(item.session_id ?? '').trim()],
          rawSessionById.get((item.session_id ?? '').trim()) ?? null,
          optimisticNowMs
        )
    );
    if (pendingSessionItem) {
      handleOpenPendingDecisionFromAside(pendingSessionItem);
      return;
    }
    setDecisionModalOpen(true);
    modalQueue.openHead();
  }, [
    activeModalQueueItems.length,
    modalQueue,
    decisionInbox.items,
    overlaysBySession,
    rawSessionById,
    optimisticNowMs,
    handleOpenPendingDecisionFromAside,
  ]);

  const handleCloseDecisionModal = useCallback(
    (dismissToCapsule?: boolean) => {
      const willCloseCompletely =
        Boolean(dismissToCapsule) ||
        (modalQueue.decided ? modalQueue.queue.length === 0 : modalQueue.queue.length <= 1);
      if (willCloseCompletely) {
        setDecisionModalOpen(false);
      }
      modalQueue.closeModal(dismissToCapsule);
    },
    [modalQueue]
  );

  const handleBackToL2FromL3 = useCallback(() => {
    if (activeEmployee) {
      handleSelectEmployeeL2(activeEmployee.member_post_id);
    } else {
      handleOpenIndependentL2();
    }
  }, [activeEmployee, handleSelectEmployeeL2, handleOpenIndependentL2]);

  const handleChangeFilesTab = useCallback(
    (tab: OsV2FilesTab) => {
      setNav((prev) => ({ ...prev, space: 'files_data', filesTab: tab }));
      syncV1PageSilently(tab === 'data_repo' ? 'data_repo' : 'files');
    },
    [syncV1PageSilently]
  );

  const handleChangeTodoScheduleTab = useCallback(
    (tab: OsV2TodoScheduleTab) => {
      setNav((prev) => ({ ...prev, space: 'todo_schedule', todoScheduleTab: tab }));
      if (tab === 'schedules') syncV1PageSilently('schedules');
      else if (tab === 'todos') syncV1PageSilently('todos');
    },
    [syncV1PageSilently]
  );

  // P1-8: 切回 1.0 时精确映射并保留当前上下文（不重载页面、不丢草稿）
  const handleSwitchToV1 = useCallback(() => {
    const pageSnap = usePageStore.getState();
    const target = mapV2StateToV1Target(nav, {
      currentRecipeName: pageSnap.currentRecipeName,
      currentRecipeAppId: pageSnap.currentRecipeAppId,
      currentTodoId: pageSnap.currentTodoId,
      currentScheduleId: pageSnap.currentScheduleId,
      currentWhisperChannelId: pageSnap.currentWhisperChannelId,
      currentAssistCode: pageSnap.currentAssistCode,
    });
    if (!target.preserveSettingsHash) {
      pageSnap.switchPage(target.page, target.id);
    } else if (pageSnap.currentPage !== 'settings') {
      pageSnap.applyRoute('settings', null);
    }
    setUiVersion('v1');
  }, [nav, setUiVersion]);

  const handleGoToModalSession = useCallback(
    (item: EmployeeModalQueueItem) => {
      setDecisionModalOpen(false);
      modalQueue.closeModal(true);
      const ownerId =
        item.sourceType !== 'worker' && employeeById.has(item.employeeId)
          ? item.employeeId
          : null;
      handleOpenSessionL3(item.sessionId, ownerId);
    },
    [modalQueue, employeeById, handleOpenSessionL3]
  );

  // 判断当前空间是否使用固定高度单滚动容器（C-2）
  const isFixedCanvas =
    (nav.space === 'employee' && nav.employeeLevel === 'l3') ||
    nav.space === 'recipes' ||
    nav.space === 'files_data' ||
    nav.space === 'todo_schedule' ||
    nav.space === 'settings' ||
    nav.space === 'desktop' ||
    nav.space === 'vibe_teaming' ||
    nav.space === 'whisper';

  const activeModalEmployee = modalQueue.activeItem
    ? employeeById.get(modalQueue.activeItem.employeeId) ?? null
    : null;

  const activeL3PendingLaunch = useMemo(() => {
    if (nav.space !== 'employee' || nav.employeeLevel !== 'l3') return null;
    if (nav.sessionId) {
      const bySid = allLaunches.find((item) => item.sessionId === nav.sessionId);
      if (bySid) return bySid;
    }
    if (activeL3LaunchHandle) {
      return allLaunches.find((item) => item.handle === activeL3LaunchHandle) ?? null;
    }
    return null;
  }, [allLaunches, nav.space, nav.employeeLevel, nav.sessionId, activeL3LaunchHandle]);

  useEffect(() => {
    if (nav.space !== 'employee' || nav.employeeLevel !== 'l3') {
      if (activeL3LaunchHandle) setActiveL3LaunchHandle(null);
      return;
    }
    if (activeL3LaunchHandle && !allLaunches.some((item) => item.handle === activeL3LaunchHandle)) {
      setActiveL3LaunchHandle(null);
    }
  }, [nav.space, nav.employeeLevel, activeL3LaunchHandle, allLaunches]);

  const activeL2LaunchSlots = useMemo(() => {
    if (nav.space !== 'employee') return [];
    const existingIds = new Set(workbenchState.sessions.map((s) => s.session_id));
    if (nav.employeeLevel === 'l2' && activeEmployee) {
      return allLaunches.filter(
        (item) =>
          item.employeeId === activeEmployee.member_post_id &&
          !(item.sessionId && existingIds.has(item.sessionId))
      );
    }
    if (nav.employeeLevel === 'l2_independent') {
      return allLaunches.filter(
        (item) =>
          !item.employeeId && !(item.sessionId && existingIds.has(item.sessionId))
      );
    }
    return [];
  }, [allLaunches, workbenchState.sessions, nav.space, nav.employeeLevel, activeEmployee]);

  // 仅切离目标员工 L2（且不在对应 L3）时才展示跨页提醒条；停留在目标 L2 时由占位卡全权承接绝不重复叠放
  const crossPageLaunches = useMemo(
    () =>
      allLaunches.filter(
        (item) =>
          !isViewingLaunchTarget(item, nav) &&
          mutedBannerByHandle[item.handle] !== (item.stage ?? item.phase)
      ),
    [allLaunches, nav, isViewingLaunchTarget, mutedBannerByHandle]
  );

  const renderCrewRail = (mode: 'l2' | 'l3') => (
    <OsV2CrewSightlineRail
      projection={crewSightline}
      allEmployees={sortedEmployees}
      sessionsByEmployee={sessionsByEmployee}
      pendingDecisionEmployeeIds={pendingDecisionEmployeeIds}
      viewedAtBySessionId={viewedAtBySessionId}
      activeEmployeeId={activeEmployee?.member_post_id ?? null}
      activeEmployeeTitle={activeEmployee?.title ?? null}
      previousEmployee={previousEmployee}
      independentCount={independentSessions.length}
      isIndependentView={nav.employeeLevel === 'l2_independent' || (nav.employeeLevel === 'l3' && !activeEmployee)}
      compact={crewRailCompact}
      mode={mode}
      onToggleCompact={handleToggleCrewRailCompact}
      onReturnToPrevious={handleReturnToPreviousEmployee}
      onSelectEmployeeBoard={handleSelectEmployeeL2}
      onSelectSession={(sid, empId, snap) => handleOpenSessionL3(sid, empId, snap)}
      onOpenIndependent={handleOpenIndependentL2}
    />
  );

  return (
    <div
      className="osv2-shell"
      data-testid="os-v2-shell"
      data-v2-bg={v2BgPreset}
      data-v2-space={nav.space}
    >
      {/* 全屏彩色氛围背景层 */}
      <div className="v2-backdrop" aria-hidden="true" />

      {/* 顶部悬浮胶囊栏 */}
      <OsV2TopBar
        nav={nav}
        activeEmployee={activeEmployee}
        activeEmployeeDot={activeEmployeeDot}
        previousEmployee={previousEmployee}
        showTopReturnChip={crewRailCompact}
        activeEmployeeCount={activeEmployeeCount}
        runningTaskCount={runningTaskCount}
        pendingDecisionCount={pendingDecisionCount}
        theme={theme}
        hasMoreToolsAlert={hasMoreToolsAlert}
        onToggleTheme={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
        onSwitchToV1={handleSwitchToV1}
        onOpenSettings={handleOpenSettings}
        onOpenSearch={() => setSessionSearchOpen(true)}
        onOpenDecisionQueue={handleOpenDecisionQueue}
        onBackToL1={handleBackToL1}
        onBackToL2={handleBackToL2FromL3}
        onReturnToPreviousEmployee={handleReturnToPreviousEmployee}
        moreToolsOpen={moreToolsOpen}
        onToggleMoreTools={(rect) => {
          setMoreToolsRect(rect);
          setMoreToolsOpen((v) => !v);
        }}
      />

      {/* C-5: 全局守卫横幅轻量化悬浮槽位 */}
      <div className="v2-banner-slot" data-testid="v2-banner-slot">
        <SessionIndexHealthBanner
          variant="os2"
          health={indexHealth.health}
          syncing={indexHealth.syncing}
          recovered={indexHealth.recovered}
          onTriggerSync={() => void indexHealth.triggerSync('incremental')}
          onDismissRecovered={indexHealth.dismissRecovered}
        />
        <GitHubGuardBanner />
        <UnconfiguredModelBanner onOpenInitWizard={onOpenInitWizard ?? (() => {})} />
        <AutoUpdateBanner />
      </div>

      {/* 切离目标员工页时的高对比三态跨页提醒条（1320px 齐边，不受深灰 !important 覆盖） */}
      {crossPageLaunches.length > 0 ? (
        <OsV2CrossLaunchBanner
          launches={crossPageLaunches}
          employeeById={employeeById}
          onWatchProgress={handleJumpToLaunchOwnerL2}
          onEnterReadySession={(item) => {
            if (item.sessionId) {
              handleOpenLaunchedSession(item.sessionId, item);
            } else {
              handleJumpToLaunchOwnerL2(item);
            }
          }}
          onReviewFailed={handleJumpToLaunchOwnerL2}
          onDismissBanner={handleDismissCrossBanner}
        />
      ) : null}

      {/* 主画布区（严格区分可滚动与固定单滚动容器，底部留出 Dock 安全距离） */}
      <main
        className={`v2-canvas ${isFixedCanvas ? 'v2-canvas--fixed' : ''}`}
        data-testid="v2-main-canvas"
      >
        {nav.space === 'employee' && nav.employeeLevel === 'l1' ? (
          <OsV2EmployeeSpace
            sortedEmployees={sortedEmployees}
            sessionsByEmployee={sessionsByEmployee}
            pendingDecisionEmployeeIds={pendingDecisionEmployeeIds}
            viewedAtBySessionId={viewedAtBySessionId}
            independentCount={independentSessions.length}
            loading={empLoading}
            error={empError}
            onSelectEmployee={handleSelectEmployeeL2}
            onSelectTask={handleOpenActiveTaskFromL1}
            onSelectSession={(sid, empId, snap) => handleOpenSessionL3(sid, empId, snap)}
            onOpenIndependent={handleOpenIndependentL2}
            onCreateEmployee={() => setCreatingEmployee(true)}
            onEditEmployee={(emp) => setDetailFor(emp)}
            onChangeAvatar={(emp) => setAvatarFor(emp)}
            onReload={reloadAll}
          />
        ) : null}

        {nav.space === 'employee' && nav.employeeLevel === 'l2' && activeEmployee ? (
          <OsV2EmployeeMultiTaskCanvas
            key={activeEmployee.member_post_id}
            employee={activeEmployee}
            workbenchSessions={sessionsByEmployee.get(activeEmployee.member_post_id) ?? []}
            launchSlots={activeL2LaunchSlots}
            viewedAtBySessionId={viewedAtBySessionId}
            modalQueueItems={activeModalQueueItems}
            crewRail={renderCrewRail('l2')}
            crewRailCompact={crewRailCompact}
            crewRailWideForced={crewRailWideForced}
            onSelectSession={(sid, snap) =>
              handleOpenSessionL3(sid, activeEmployee.member_post_id, snap)
            }
            onBeginLaunch={handleBeginLaunch}
            onOpenLaunchedSession={handleOpenLaunchedSession}
            onEditRetryLaunch={handleEditRetryLaunch}
            onDismissLaunch={dismissSessionLaunch}
            retryRequest={
              launchRetryRequest &&
              launchRetryRequest.employeeId === activeEmployee.member_post_id
                ? { draft: launchRetryRequest.draft, seq: launchRetryRequest.seq }
                : null
            }
            onConsumeRetryRequest={(seq) => {
              setLaunchRetryRequest((cur) => (cur?.seq === seq ? null : cur));
            }}
            onEditEmployee={(emp) => setDetailFor(emp)}
            onChangeAvatar={(emp) => setAvatarFor(emp)}
            onSessionsChanged={reloadAll}
            onDecisionSubmitted={(sid) => {
              modalQueue.clearBySessionId(sid);
              reloadAll();
            }}
          />
        ) : null}

        {nav.space === 'employee' && nav.employeeLevel === 'l2_independent' ? (
          <OsV2EmployeeMultiTaskCanvas
            key="__independent__"
            employee={null}
            workbenchSessions={independentSessions}
            launchSlots={activeL2LaunchSlots}
            viewedAtBySessionId={viewedAtBySessionId}
            modalQueueItems={activeModalQueueItems}
            crewRail={renderCrewRail('l2')}
            crewRailCompact={crewRailCompact}
            crewRailWideForced={crewRailWideForced}
            onSelectSession={(sid, snap) => handleOpenSessionL3(sid, null, snap)}
            onBeginLaunch={handleBeginLaunch}
            onOpenLaunchedSession={handleOpenLaunchedSession}
            onEditRetryLaunch={handleEditRetryLaunch}
            onDismissLaunch={dismissSessionLaunch}
            retryRequest={
              launchRetryRequest && launchRetryRequest.employeeId === null
                ? { draft: launchRetryRequest.draft, seq: launchRetryRequest.seq }
                : null
            }
            onConsumeRetryRequest={(seq) => {
              setLaunchRetryRequest((cur) => (cur?.seq === seq ? null : cur));
            }}
            onSessionsChanged={reloadAll}
            onDecisionSubmitted={(sid) => {
              modalQueue.clearBySessionId(sid);
              reloadAll();
            }}
          />
        ) : null}

        {nav.space === 'employee' && nav.employeeLevel === 'l3' && (nav.sessionId || activeL3PendingLaunch) ? (
          /* 严格 key 防跨会话请求与定时器串流 */
          <OsV2TaskFocusCanvas
            key={nav.sessionId ?? `launch-${activeL3PendingLaunch?.handle ?? ''}`}
            sessionId={nav.sessionId}
            session={activeSession}
            siblingSessions={l3SiblingSessions}
            isIndependent={!activeEmployee}
            employeeTitle={activeEmployee?.title ?? null}
            crewRail={renderCrewRail('l3')}
            crewRailCompact={crewRailCompact}
            pendingLaunch={activeL3PendingLaunch}
            onRetryLaunch={
              activeL3PendingLaunch
                ? () => {
                    const targetHandle = activeL3PendingLaunch.handle;
                    void sessionLaunch.retry(targetHandle).then((nextPending) => {
                      if (!nextPending) return;
                      setActiveL3LaunchHandle(nextPending.handle);
                      setNav((prev) =>
                        prev.space === 'employee' && prev.employeeLevel === 'l3'
                          ? { ...prev, sessionId: nextPending.session_id ?? null }
                          : prev
                      );
                    });
                  }
                : undefined
            }
            onDismissLaunch={() => {
              if (activeL3PendingLaunch) {
                dismissSessionLaunch(activeL3PendingLaunch.handle);
                setActiveL3LaunchHandle(null);
              }
              if (!nav.sessionId) {
                handleBackToL2FromL3();
              }
            }}
            onEditRetryLaunch={() => handleEditRetryLaunch(activeL3PendingLaunch)}
            onEnqueueLaunchFollowUp={
              activeL3PendingLaunch
                ? (draft) => sessionLaunch.enqueueFollowUp(activeL3PendingLaunch.handle, draft)
                : undefined
            }
            onRemoveLaunchFollowUp={
              activeL3PendingLaunch
                ? (itemId) => sessionLaunch.removeFollowUp(activeL3PendingLaunch.handle, itemId)
                : undefined
            }
            onMoveLaunchFollowUp={
              activeL3PendingLaunch
                ? (itemId, dir) =>
                    sessionLaunch.moveFollowUp(activeL3PendingLaunch.handle, itemId, dir)
                : undefined
            }
            onReplaceLaunchFollowUps={
              activeL3PendingLaunch
                ? (items) =>
                    sessionLaunch.replaceFollowUps(activeL3PendingLaunch.handle, items)
                : undefined
            }
            onResendFromFailedLaunch={
              activeL3PendingLaunch
                ? async (draft) => {
                    const nextPending = await sessionLaunch.retry(
                      activeL3PendingLaunch.handle,
                      draft
                    );
                    if (!nextPending) return;
                    setActiveL3LaunchHandle(nextPending.handle);
                    setNav((prev) =>
                      prev.space === 'employee' && prev.employeeLevel === 'l3'
                        ? { ...prev, sessionId: nextPending.session_id ?? null }
                        : prev
                    );
                  }
                : undefined
            }
            onRecordsChange={handleL3RecordsChange}
            onSelectSibling={(sid) =>
              handleOpenSessionL3(
                sid,
                activeEmployee?.member_post_id ?? null,
                l3SiblingSessions.find((s) => s.session_id === sid) ?? null
              )
            }
            onOpenSession={handleOpenRelatedSessionFromL3}
            onSessionsChanged={reloadAll}
            onSelectChildSession={handleJumpToChildSessionFromL3}
            returnToParent={l3ReturnStack.length > 0 ? l3ReturnStack[l3ReturnStack.length - 1] : null}
            onReturnToParent={l3ReturnStack.length > 0 ? handleReturnToParentFromL3 : undefined}
            initialScrollTop={
              l3RestoreScroll && l3RestoreScroll.sessionId === nav.sessionId
                ? l3RestoreScroll.scrollTop
                : null
            }
            pendingDecisionItems={decisionInbox.items}
            rawSessionById={rawSessionById}
            employeeById={employeeById}
            onOpenPendingDecision={handleOpenPendingDecisionFromAside}
            decisionJumpTarget={
              l3DecisionJumpTarget && l3DecisionJumpTarget.sessionId === nav.sessionId
                ? { recordId: l3DecisionJumpTarget.recordId, at: l3DecisionJumpTarget.at }
                : null
            }
            onSessionReplied={(sid) => {
              modalQueue.clearBySessionId(sid);
              workbenchState.reload();
              reloadEmployees();
              void decisionInbox.refresh();
            }}
          />
        ) : null}

        {/* P2-1: 已打开过的配方空间采用隐藏保活，避免切出空间卸载 RecipeAppHost iframe */}
        {recipesMounted ? (
          <div
            style={{
              display: nav.space === 'recipes' ? 'flex' : 'none',
              flex: 1,
              minHeight: 0,
              height: '100%',
              flexDirection: 'column',
            }}
            data-testid="v2-recipes-keepalive"
          >
            <OsV2RecipesSpace />
          </div>
        ) : null}

        {nav.space === 'files_data' ? (
          <OsV2FilesDataSpace
            activeTab={nav.filesTab}
            onChangeTab={handleChangeFilesTab}
          />
        ) : null}

        {nav.space === 'todo_schedule' ? (
          <OsV2TodoScheduleSpace
            activeTab={nav.todoScheduleTab}
            onChangeTab={handleChangeTodoScheduleTab}
          />
        ) : null}

        {nav.space === 'settings' ? (
          <OsV2SettingsSpace onOpenInitWizard={onOpenInitWizard} />
        ) : null}

        {nav.space === 'desktop' ? (
          <div className="v2-container--full" data-testid="v2-desktop-space">
            <div className="v2-space-host">
              <DesktopPage />
            </div>
          </div>
        ) : null}

        {nav.space === 'vibe_teaming' ? (
          <div className="v2-container--full" data-testid="v2-vibe-teaming-space">
            <div className="v2-space-host">
              <VibeTeamingPage isActive={nav.space === 'vibe_teaming'} />
            </div>
          </div>
        ) : null}

        {whisperMounted ? (
          <div
            className="v2-container--full"
            data-testid="v2-whisper-space"
            style={{ display: nav.space === 'whisper' ? 'flex' : 'none' }}
          >
            <div className="v2-space-host">
              <WhisperPage isActive={nav.space === 'whisper'} />
            </div>
          </div>
        ) : null}
      </main>

      {/* C-2: 底部 Dock 上方轻渐隐柔雾垫层 */}
      <div className="v2-dock-fade" aria-hidden="true" />

      {/* 底部悬浮 4 项 Dock */}
      <OsV2Dock
        activeSpace={nav.space}
        pendingDecisionCount={pendingDecisionCount}
        runningTaskCount={runningTaskCount}
        runningEmployeeCount={activeEmployeeCount}
        totalEmployeeCount={sortedEmployees.length}
        isEmployeeSubView={nav.space === 'employee' && nav.employeeLevel !== 'l1'}
        onSelectSpace={handleSelectDockSpace}
      />

      {/* 顶栏「更多工具」Popover */}
      <OsV2MoreToolsPopover
        open={moreToolsOpen}
        anchorRect={moreToolsRect}
        onClose={() => setMoreToolsOpen(false)}
        onOpenDesktop={handleOpenDesktop}
        onOpenVibeTeaming={handleOpenVibeTeaming}
        onOpenEnvironment={() => setEnvModalOpen(true)}
        onOpenTmux={() => setTmuxModalOpen(true)}
        envAttentionCount={envAttentionCount}
        envUpgrading={envUpgrade.busy}
        tmuxTotal={tmuxTotal}
        tmuxMemoryMb={tmuxMemoryMb}
        claudeUsage={claudeUsage}
      />

      {/* 全站 Portal 浮层 */}
      <SessionSearchPalette />
      <AutoUpdateRestartModal />

      {envModalOpen
        ? createPortal(
            <EnvironmentModal
              environment={environment}
              upgrade={envUpgrade}
              onClose={() => setEnvModalOpen(false)}
            />,
            document.body
          )
        : null}

      {tmuxModalOpen
        ? createPortal(
            <TmuxSessionsModal onClose={() => setTmuxModalOpen(false)} />,
            document.body
          )
        : null}

      <EmployeeDetailDialog
        post={detailFor}
        creating={creatingEmployee}
        onClose={() => {
          setDetailFor(null);
          setCreatingEmployee(false);
        }}
        onSaved={reloadAll}
        onChangeAvatar={(post) => setAvatarFor(post)}
        onCreated={(created) => {
          setCreatingEmployee(false);
          setDetailFor(created);
        }}
      />

      <EmployeeAvatarModal
        employee={avatarFor}
        onClose={() => setAvatarFor(null)}
        onSaved={reloadAll}
      />

      {decisionModalOpen && modalQueue.activeItem ? (
        <EmployeeInteractiveModal
          activeItem={modalQueue.activeItem}
          employee={activeModalEmployee}
          queueLength={modalQueue.queue.length}
          decided={modalQueue.decided}
          decisionSummary={modalQueue.decisionSummary}
          decidedAt={modalQueue.decidedAt}
          notice={modalQueue.notice}
          remainingMs={modalQueue.remainingMs}
          durationSec={modalQueue.durationSec}
          transitionPhase={modalQueue.transitionPhase}
          onSubmittingChange={modalQueue.setTimerPaused}
          onGoToSession={handleGoToModalSession}
          onDecided={(summary, expectedItemId) => {
            modalQueue.markDecided(summary, expectedItemId);
            workbenchState.reload();
            reloadEmployees();
            void decisionInbox.refresh();
          }}
          onClose={handleCloseDecisionModal}
        />
      ) : null}
    </div>
  );
}
