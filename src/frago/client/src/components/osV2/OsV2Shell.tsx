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
import { useTranslation } from 'react-i18next';
import { AlertCircle, Loader2, RotateCcw, X } from 'lucide-react';
import { useAppStore } from '@/stores/appStore';
import { usePageStore } from '@/stores/pageStore';
import { useUIStore } from '@/stores/uiStore';
import { useUiVersionStore } from '@/stores/uiVersionStore';
import {
  useEmployeeList,
  type EmployeeActiveTask,
  type EmployeePost,
} from '@/hooks/useEmployees';
import { useWorkbenchSessions, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { useEmployeeModalQueue } from '@/hooks/useEmployeeModalQueue';
import { useDecisionInbox } from '@/hooks/useDecisionInbox';
import { useSessionLaunch } from '@/hooks/useSessionLaunch';
import { useDisabledHarnesses, type PendingLaunch } from '@/hooks/useAgentClients';
import { isHarnessDisabled } from '@/ontology/readonlyProjection';
import type { NewSessionDraft } from '@/components/sessionWorkbench/NewSessionModal';
import { useClaudeUsage } from '@/hooks/useClaudeUsage';
import { useTmuxSessionCount } from '@/hooks/useTmuxSessions';
import { countAttention, useEnvironment, useEnvironmentUpgrade } from '@/hooks/useEnvironment';
import { useAutoRefresh } from '@/hooks/useAutoRefresh';
import {
  resolveSessionEmployeeOwner,
  type EmployeeModalQueueItem,
} from '@/utils/employeeModalQueue';

import GitHubGuardBanner from '@/components/github/GitHubGuardBanner';
import { UnconfiguredModelBanner } from '@/components/init';
import AutoUpdateBanner from '@/components/layout/AutoUpdateBanner';
import AutoUpdateRestartModal from '@/components/layout/AutoUpdateRestartModal';
import EnvironmentModal from '@/components/layout/EnvironmentModal';
import TmuxSessionsModal from '@/components/layout/TmuxSessionsModal';
import SessionSearchPalette from '@/components/sessionWorkbench/SessionSearchPalette';
import EmployeeDetailDialog from '@/components/employees/EmployeeDetailDialog';
import EmployeeAvatarModal from '@/components/employees/EmployeeAvatarModal';
import EmployeeInteractiveModal from '@/components/employees/EmployeeInteractiveModal';
import DesktopPage from '@/components/desktop/DesktopPage';
import VibeTeamingPage from '@/components/vibeTeaming/VibeTeamingPage';

import OsV2TopBar from './OsV2TopBar';
import OsV2MoreToolsPopover from './OsV2MoreToolsPopover';
import OsV2Dock from './OsV2Dock';
import OsV2EmployeeSpace from './OsV2EmployeeSpace';
import OsV2EmployeeMultiTaskCanvas from './OsV2EmployeeMultiTaskCanvas';
import OsV2TaskFocusCanvas from './OsV2TaskFocusCanvas';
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
  cleanV2SessionTitle,
  computeOsV2PulseSummary,
  isV2SessionRunning,
  partitionSessionsByOwnership,
  sortEmployeesForL1,
} from './osV2Logic';

const REFRESH_MS = 30_000;

export interface OsV2ShellProps {
  onOpenInitWizard?: () => void;
}

export default function OsV2Shell({ onOpenInitWizard }: OsV2ShellProps) {
  const { t } = useTranslation();
  const config = useAppStore((s) => s.config);
  const setTheme = useAppStore((s) => s.setTheme);
  const theme: 'dark' | 'light' = config?.theme === 'light' ? 'light' : 'dark';

  const v2BgPreset = useUiVersionStore((s) => s.v2BgPreset);
  const setUiVersion = useUiVersionStore((s) => s.setUiVersion);
  const setSessionSearchOpen = useUIStore((s) => s.setSessionSearchOpen);

  const currentPage = usePageStore((s) => s.currentPage);
  const workbenchSessionId = usePageStore((s) => s.workbenchSessionId);
  const promotedTodayIds = usePageStore((s) => s.promotedTodayIds);
  const switchPage = usePageStore((s) => s.switchPage);
  const promoteSessionToToday = usePageStore((s) => s.promoteSessionToToday);

  const [nav, setNav] = useState<OsV2NavigationState>(() =>
    mapV1PageToV2State({ currentPage, workbenchSessionId })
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

  // P0-1: 精确记录本外壳最近一次主动写入的目标路由，仅匹配时跳过一次并清空，杜绝布尔 ref 粘滞
  const lastSyncedRouteRef = useRef<{ page: string; sessionId: string | null } | null>(null);

  useEffect(() => {
    const synced = lastSyncedRouteRef.current;
    if (synced) {
      lastSyncedRouteRef.current = null;
      if (synced.page === currentPage && synced.sessionId === workbenchSessionId) {
        return;
      }
    }
    setNav((prev) => mapV1PageToV2State({ currentPage, workbenchSessionId }, prev));
  }, [currentPage, workbenchSessionId]);

  // P1-3: 透传当前 sessionId 并联动 promotedTodayIds，确保 24h 外历史会话进 L3 时可补拉完整元数据
  const pickedTodaySet = useMemo(() => new Set(promotedTodayIds), [promotedTodayIds]);
  const [cachedSelectedSession, setCachedSelectedSession] = useState<WorkbenchSession | null>(null);

  // 真实员工与全局会话数据
  const { employees, loading: empLoading, error: empError, reload: reloadEmployees } =
    useEmployeeList(true);
  const workbenchState = useWorkbenchSessions(undefined, pickedTodaySet, {
    selectedId: nav.sessionId,
  });

  // P2-2: 接入全局待拍板收件箱，避免漏计 24h 以前挂起拍板会话
  const decisionInbox = useDecisionInbox();
  const reloadWorkbench = workbenchState.reload;
  const refreshDecisionInbox = decisionInbox.refresh;

  const reloadAll = useCallback(() => {
    reloadEmployees();
    reloadWorkbench();
    void refreshDecisionInbox();
  }, [reloadEmployees, reloadWorkbench, refreshDecisionInbox]);

  useAutoRefresh(reloadAll, { intervalMs: REFRESH_MS });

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

  // 员工索引与会话归属
  const employeeById = useMemo(() => {
    const map = new Map<string, EmployeePost>();
    for (const e of employees) map.set(e.member_post_id, e);
    return map;
  }, [employees]);

  const employeeTitles = useMemo(() => {
    const map = new Map<string, string>();
    for (const e of employees) map.set(e.member_post_id, e.title);
    return map;
  }, [employees]);

  const knownEmployeeIds = useMemo(() => new Set(employeeById.keys()), [employeeById]);

  const { sessionsByEmployee, independentSessions } = useMemo(
    () => partitionSessionsByOwnership(workbenchState.sessions, knownEmployeeIds),
    [workbenchState.sessions, knownEmployeeIds]
  );

  // 多员工交互队列（待拍板 FIFO 浮窗）
  const modalQueue = useEmployeeModalQueue({
    sessions: workbenchState.sessions,
    employeeTitles,
    enabled: true,
  });

  const pendingDecisionEmployeeIds = useMemo(() => {
    const set = new Set<string>();
    for (const item of modalQueue.queue) {
      if (item.employeeId) set.add(item.employeeId);
    }
    return set;
  }, [modalQueue.queue]);

  const sortedEmployees = useMemo(
    () => sortEmployeesForL1(employees, sessionsByEmployee, pendingDecisionEmployeeIds),
    [employees, sessionsByEmployee, pendingDecisionEmployeeIds]
  );

  // 单一真源脉冲统计：顶栏脉搏、状态筛选条、分区抬头、卡片徽标与 Dock 100% 口径对齐
  const fallbackPendingDecisionCount = useMemo(() => {
    const waitingFromSessions = workbenchState.sessions.filter(
      (s) => !(s.origin === 'worker' && !s.employee_id) && !isV2SessionRunning(s) && s.need_decision
    ).length;
    const inboxPending = decisionInbox.counts.pending ?? 0;
    const inboxSessionPending = decisionInbox.counts.session ?? 0;
    return Math.max(
      modalQueue.queue.length,
      waitingFromSessions,
      inboxPending,
      inboxSessionPending
    );
  }, [
    workbenchState.sessions,
    modalQueue.queue.length,
    decisionInbox.counts.pending,
    decisionInbox.counts.session,
  ]);

  const pulseSummary = useMemo(
    () =>
      computeOsV2PulseSummary(
        employees,
        sessionsByEmployee,
        pendingDecisionEmployeeIds,
        fallbackPendingDecisionCount
      ),
    [employees, sessionsByEmployee, pendingDecisionEmployeeIds, fallbackPendingDecisionCount]
  );

  const activeEmployeeCount = pulseSummary.activeEmployees;
  const runningTaskCount = pulseSummary.activeTasks;
  const pendingDecisionCount = pulseSummary.pendingDecisions;

  // L3 会话对象与归属员工解析（统一承接员工会话与独立会话，24h 外历史会话由 cachedSelectedSession 兜底）
  const sessionById = useMemo(() => {
    const map = new Map<string, WorkbenchSession>();
    for (const s of workbenchState.sessions) map.set(s.session_id, s);
    return map;
  }, [workbenchState.sessions]);

  const activeSession = nav.sessionId
    ? sessionById.get(nav.sessionId) ??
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
      if (state.currentPage === page && state.workbenchSessionId === nextSessionId) {
        return;
      }
      lastSyncedRouteRef.current = { page, sessionId: nextSessionId };
      switchPage(page, id);
    },
    [switchPage]
  );

  // 空间导航动作（全部路由同步均在 setNav updater 外部独立调用，符合 React 纯函数约束）
  const handleSelectDockSpace = useCallback(
    (space: 'employee' | 'recipes' | 'files_data' | 'todo_schedule') => {
      const cur = navRef.current;
      if (space === 'employee') {
        setNav((prev) => ({
          ...prev,
          space: 'employee',
          employeeLevel: prev.space === 'employee' ? 'l1' : prev.employeeLevel,
        }));
        syncV1PageSilently('employees');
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
    setNav((prev) => ({ ...prev, space: 'vibe_teaming' }));
    syncV1PageSilently('vibe_teaming');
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
      syncV1PageSilently('employees');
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
    syncV1PageSilently('employees');
  }, [syncV1PageSilently]);

  const handleOpenSessionL3 = useCallback(
    (
      sessionId: string,
      employeeIdOverride?: string | null,
      sessionSnapshot?: WorkbenchSession | null
    ) => {
      if (sessionSnapshot) {
        setCachedSelectedSession(sessionSnapshot);
      }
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
            origin: task.origin === 'worker' ? 'worker' : 'human',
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

  // P0-3: 在 OsV2Shell 层托管 useSessionLaunch，确保 L2 → L3 切入不断裂启动认领、warming 探错与失败重试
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
  const launchOwnerRef = useRef<string | null>(null);

  const sessionLaunch = useSessionLaunch({
    sessions: workbenchState.sessions,
    reload: reloadAll,
    onReady: (sid) => {
      const ownerId =
        launchOwnerRef.current && employeeById.has(launchOwnerRef.current)
          ? launchOwnerRef.current
          : null;
      handleOpenSessionL3(sid, ownerId);
    },
    recordsSessionId: l3RecordInfo.sessionId,
    recordCount: l3RecordInfo.count,
  });
  const beginSessionLaunch = sessionLaunch.begin;

  const handleBeginLaunch = useCallback(
    (pending: PendingLaunch, text: string, draft?: NewSessionDraft) => {
      launchOwnerRef.current =
        pending.employee_id ??
        (navRef.current.employeeLevel === 'l2' ? navRef.current.employeeId : null);
      beginSessionLaunch(pending, text, draft);
    },
    [beginSessionLaunch]
  );

  const handleEditRetryLaunch = useCallback(() => {
    const curLaunch = sessionLaunch.launch;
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
    sessionLaunch.dismiss();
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
  }, [sessionLaunch, employeeById, handleSelectEmployeeL2, handleOpenIndependentL2]);

  const handleOpenDecisionQueue = useCallback(() => {
    if (modalQueue.queue.length > 0) {
      setDecisionModalOpen(true);
      modalQueue.openHead();
      return;
    }
    const pendingSessionItem = decisionInbox.items.find(
      (item) => item.status === 'pending' && item.session_id
    );
    if (pendingSessionItem?.session_id) {
      handleOpenSessionL3(pendingSessionItem.session_id);
      return;
    }
    setDecisionModalOpen(true);
    modalQueue.openHead();
  }, [modalQueue, decisionInbox.items, handleOpenSessionL3]);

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
    nav.space === 'vibe_teaming';

  const activeModalEmployee = modalQueue.activeItem
    ? employeeById.get(modalQueue.activeItem.employeeId) ?? null
    : null;

  const isLaunchInActiveL3 = Boolean(
    sessionLaunch.launch &&
      nav.space === 'employee' &&
      nav.employeeLevel === 'l3' &&
      nav.sessionId &&
      sessionLaunch.launch.sessionId === nav.sessionId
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
        sortedEmployees={sortedEmployees}
        activeEmployee={activeEmployee}
        activeSessionTitle={activeSession ? cleanV2SessionTitle(activeSession) : nav.sessionId}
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
        onSelectEmployeeL2={handleSelectEmployeeL2}
        moreToolsOpen={moreToolsOpen}
        onToggleMoreTools={(rect) => {
          setMoreToolsRect(rect);
          setMoreToolsOpen((v) => !v);
        }}
      />

      {/* C-5: 全局守卫横幅轻量化悬浮槽位（含 P0-3 启动认领/失败重试态反馈条） */}
      <div className="v2-banner-slot" data-testid="v2-banner-slot">
        <GitHubGuardBanner />
        <UnconfiguredModelBanner onOpenInitWizard={onOpenInitWizard ?? (() => {})} />
        <AutoUpdateBanner />
        {sessionLaunch.launch && !isLaunchInActiveL3 ? (
          <div
            className={`v2-launch-banner ${sessionLaunch.launch.phase === 'failed' ? 'is-failed' : ''}`}
            data-testid="v2-launch-status-banner"
            data-launch-phase={sessionLaunch.launch.phase}
          >
            <div className="v2-launch-banner-main">
              {sessionLaunch.launch.phase === 'failed' ? (
                <AlertCircle size={15} strokeWidth={1.7} className="v2-launch-banner-icon danger" />
              ) : (
                <Loader2 size={15} strokeWidth={1.7} className="cs-spin v2-launch-banner-icon" />
              )}
              <span className="v2-launch-banner-title">
                {sessionLaunch.launch.phase === 'failed'
                  ? t('workbench.launch.failedTitle')
                  : t('workbench.launch.title', {
                      name:
                        sessionLaunch.launch.employeeTitle || sessionLaunch.launch.agentName,
                    })}
              </span>
              <span className="v2-launch-banner-detail">
                {sessionLaunch.launch.phase === 'failed'
                  ? sessionLaunch.launch.error || t('workbench.launch.railFailed')
                  : sessionLaunch.launch.phase === 'claiming'
                    ? t('workbench.launch.railClaiming')
                    : t('workbench.launch.railWarming')}
              </span>
            </div>
            {sessionLaunch.launch.phase === 'failed' ? (
              <div className="v2-launch-banner-actions">
                <button
                  type="button"
                  className="v2-btn primary"
                  data-testid="v2-launch-retry-btn"
                  onClick={handleEditRetryLaunch}
                >
                  <RotateCcw size={13} strokeWidth={1.7} />
                  <span>{t('workbench.launch.backToEdit')}</span>
                </button>
                <button
                  type="button"
                  className="v2-btn"
                  data-testid="v2-launch-dismiss-btn"
                  onClick={sessionLaunch.dismiss}
                >
                  <X size={13} strokeWidth={1.7} />
                  <span>{t('workbench.launch.dismiss')}</span>
                </button>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>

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
            independentCount={independentSessions.length}
            loading={empLoading}
            error={empError}
            onSelectEmployee={handleSelectEmployeeL2}
            onSelectTask={handleOpenActiveTaskFromL1}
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
            onSelectSession={(sid, snap) =>
              handleOpenSessionL3(sid, activeEmployee.member_post_id, snap)
            }
            onBeginLaunch={handleBeginLaunch}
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
          />
        ) : null}

        {nav.space === 'employee' && nav.employeeLevel === 'l2_independent' ? (
          <OsV2EmployeeMultiTaskCanvas
            key="__independent__"
            employee={null}
            workbenchSessions={independentSessions}
            onSelectSession={(sid, snap) => handleOpenSessionL3(sid, null, snap)}
            onBeginLaunch={handleBeginLaunch}
            retryRequest={
              launchRetryRequest && launchRetryRequest.employeeId === null
                ? { draft: launchRetryRequest.draft, seq: launchRetryRequest.seq }
                : null
            }
            onConsumeRetryRequest={(seq) => {
              setLaunchRetryRequest((cur) => (cur?.seq === seq ? null : cur));
            }}
            onSessionsChanged={reloadAll}
          />
        ) : null}

        {nav.space === 'employee' && nav.employeeLevel === 'l3' && nav.sessionId ? (
          /* 严格 key={nav.sessionId} 防跨会话请求与定时器串流 */
          <OsV2TaskFocusCanvas
            key={nav.sessionId}
            sessionId={nav.sessionId}
            session={activeSession}
            siblingSessions={l3SiblingSessions}
            isIndependent={!activeEmployee}
            pendingLaunch={isLaunchInActiveL3 ? sessionLaunch.launch : null}
            onDismissLaunch={sessionLaunch.dismiss}
            onEditRetryLaunch={handleEditRetryLaunch}
            onRecordsChange={handleL3RecordsChange}
            onSelectSibling={(sid) =>
              handleOpenSessionL3(
                sid,
                activeEmployee?.member_post_id ?? null,
                l3SiblingSessions.find((s) => s.session_id === sid) ?? null
              )
            }
            onSessionReplied={(sid) => {
              modalQueue.clearBySessionId(sid);
              workbenchState.reload();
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
              <VibeTeamingPage />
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
            void decisionInbox.refresh();
          }}
          onClose={handleCloseDecisionModal}
        />
      ) : null}
    </div>
  );
}
