/**
 * Page navigation state (Zustand)
 *
 * Owns: current page + the contextual ids that the active page needs
 * (task / recipe / project / todo). Split out of the former monolithic appStore.
 *
 * 这里同时是**地址的唯一出口**。`switchPage` 落状态的同时把地址栏改掉，所以刷新
 * 一下还停在原处、后退键能退回上一页、某一页可以直接发给别人。反过来那一路（人
 * 按了后退、或手改了地址）走 `applyRoute`：只落状态、不再写回地址，否则一次跳转
 * 会在历史里留下两条记录，后退键要按两下才动。
 */

import { create } from 'zustand';
import { pathForPage, readLocationRoute, writeLocationRoute } from '@/routes';
import type { PendingLaunch } from '@/hooks/useAgentClients';

// Page type - Updated for new admin panel layout
export type PageType =
  | 'live'
  | 'session_workbench'
  | 'desktop'
  | 'vibe_teaming'
  | 'whisper'
  | 'employees'
  | 'dashboard'
  | 'tasks'
  | 'task_detail'
  | 'recipes'
  | 'recipe_detail'
  | 'recipe_app'
  | 'data_repo'
  | 'todos'
  | 'todo_detail'
  | 'schedules'
  | 'schedule_detail'
  | 'skills'
  | 'guide'
  | 'files'
  | 'settings'
  | 'newTask'
  | 'workspace'
  | 'project_detail';

export interface PageSlice {
  currentPage: PageType;
  currentTaskId: string | null;
  currentRecipeName: string | null;
  currentProjectId: string | null;
  currentTodoId: string | null;
  currentScheduleId: string | null;
  /** 员工页（OS 2.0 L2 看板）当前查看的员工编号或 `__independent__`，支持 #/employees/<id> 刷新与前进后退保真。 */
  currentEmployeeId: string | null;
  /** 好友页当前查看的通道编号（切页与双壳切换保留上下文，与 #/friends/<channel_id> 对齐）。 */
  currentWhisperChannelId: string | null;
  /** 远程协助当前查看的协助码（支持 #/assist/<code> 刷新还原与双壳切换保真）。 */
  currentAssistCode: string | null;
  /** 右侧正开着的配方页面：`<配方名>`，非默认槽位时是 `<配方名>/<槽位>`。 */
  currentRecipeAppId: string | null;
  /**
   * 虚拟桌面当前绑定的会话编号（用于页头状态展示；来自显式传入或后台恢复/花朵输入同步）。
   * 不随切页清空，切去会话页再切回桌面页时仍保持同一场连接。
   */
  desktopSessionId: string | null;
  /**
   * 显式传入的虚拟桌面会话编号（仅由「创建配方」等明确指定会话的场景传入，用于写入 iframe URL）。
   * 常规打开或整页刷新时为 null，使 iframe 自行从后端 active-session 与 localStorage 恢复，
   * 避免整页刷新时凭空生成随机 session 覆盖并丢失正在进行的桌面会话。
   */
  desktopExplicitSessionId: string | null;
  /** 从会话配方浮层「转入完整虚拟桌面」一键交接的目标同源配方 URL。 */
  pendingDesktopUrl: string | null;
  /**
   * 会话页上正选着哪一场。
   *
   * 放在这里而不在会话页自己身上：会话页一切走（去配方、去待办）就整个卸掉，记在页面
   * 里的选中跟着没了，回来又得在长清单里重找一遍。它不跟着 `switchPage` 清空，
   * 也不写进地址——离开会话页不等于不看那一场了。
   */
  workbenchSessionId: string | null;
  /**
   * 跨页（如从员工页）发起的新建会话把手与第一句话。
   * 切进 `session_workbench` 后由 `SessionWorkbenchPage` 接手交给 `useSessionLaunch`（左栏启动卡 + 中栏启动面板）。
   */
  pendingWorkbenchLaunch: { launch: PendingLaunch; text: string } | null;
  /**
   * 跨页点选（如员工页名下 24 小时前历史会话）豁免 `withinToday` 过滤的会话编号列表，
   * 确保跳入工作台后左栏立刻可见并高亮聚焦，不丢失上下文。
   */
  promotedTodayIds: string[];

  switchPage: (page: PageType, id?: string) => void;
  /** 地址栏变了（前进/后退/手改地址）时用这个落状态，不再写回地址。 */
  applyRoute: (page: PageType, id?: string | null) => void;
  setCurrentWhisperChannelId: (id: string | null) => void;
  setCurrentAssistCode: (code: string | null) => void;
  setWorkbenchSessionId: (id: string | null) => void;
  promoteSessionToToday: (sessionId: string) => void;
  setDesktopSessionId: (id: string | null, opts?: { clearExplicit?: boolean }) => void;
  setPendingDesktopUrl: (url: string | null) => void;
  consumePendingDesktopUrl: () => string | null;
  launchWorkbenchSession: (launch: PendingLaunch, text: string) => void;
  consumePendingWorkbenchLaunch: () => { launch: PendingLaunch; text: string } | null;
}

/** 编号该落进哪个字段，由目标页决定；其余字段一律清空。 */
function idFields(page: PageType, id?: string | null) {
  return {
    currentTaskId: page === 'task_detail' ? id ?? null : null,
    currentRecipeName: page === 'recipe_detail' ? id ?? null : null,
    currentProjectId: page === 'project_detail' ? id ?? null : null,
    currentTodoId: page === 'todo_detail' ? id ?? null : null,
    currentScheduleId: page === 'schedule_detail' ? id ?? null : null,
    currentRecipeAppId: page === 'recipe_app' ? id ?? null : null,
    currentEmployeeId: page === 'employees' ? id ?? null : null,
  };
}

/** 当前页面对应的地址栏编号（含 `session_workbench` 下的 `workbenchSessionId`）。 */
export function activeRouteId(
  state: Pick<
    PageSlice,
    | 'currentPage'
    | 'workbenchSessionId'
    | 'currentEmployeeId'
    | 'currentTaskId'
    | 'currentRecipeName'
    | 'currentProjectId'
    | 'currentTodoId'
    | 'currentScheduleId'
    | 'currentWhisperChannelId'
    | 'currentAssistCode'
    | 'currentRecipeAppId'
  >
): string | null {
  switch (state.currentPage) {
    case 'session_workbench':
      return state.workbenchSessionId;
    case 'employees':
      return state.currentEmployeeId;
    case 'whisper':
      return state.currentWhisperChannelId;
    case 'vibe_teaming':
      return state.currentAssistCode;
    case 'task_detail':
      return state.currentTaskId;
    case 'recipe_detail':
      return state.currentRecipeName;
    case 'project_detail':
      return state.currentProjectId;
    case 'todo_detail':
      return state.currentTodoId;
    case 'schedule_detail':
      return state.currentScheduleId;
    case 'recipe_app':
      return state.currentRecipeAppId;
    default:
      return null;
  }
}

const initial = readLocationRoute();

export const usePageStore = create<PageSlice>((set, get) => ({
  // 开局停在地址栏指着的那一页。地址栏是空的才回会话工作台这个首页——刷新之后
  // 被弹回首页，正是这一行在读地址之前的样子。
  currentPage: initial.page,
  ...idFields(initial.page, initial.id),
  currentWhisperChannelId: initial.page === 'whisper' ? initial.id : null,
  currentAssistCode: initial.page === 'vibe_teaming' ? initial.id : null,
  desktopSessionId: null,
  desktopExplicitSessionId: null,
  pendingDesktopUrl: null,
  workbenchSessionId: initial.page === 'session_workbench' ? initial.id : null,
  pendingWorkbenchLaunch: null,
  promotedTodayIds:
    initial.page === 'session_workbench' && initial.id && initial.id !== 'inbox'
      ? [initial.id]
      : [],

  switchPage: (page, id) => {
    const nextWorkbenchSessionId =
      page === 'session_workbench' && id !== undefined
        ? id || null
        : get().workbenchSessionId;
    const nextWhisperChannelId =
      page === 'whisper' && id !== undefined
        ? id || null
        : get().currentWhisperChannelId;
    const nextAssistCode =
      page === 'vibe_teaming' && id !== undefined
        ? id || null
        : get().currentAssistCode;
    set((state) => ({
      currentPage: page,
      ...idFields(page, id),
      currentWhisperChannelId: nextWhisperChannelId,
      currentAssistCode: nextAssistCode,
      workbenchSessionId: nextWorkbenchSessionId,
      promotedTodayIds:
        page === 'session_workbench' &&
        nextWorkbenchSessionId &&
        nextWorkbenchSessionId !== 'inbox' &&
        !state.promotedTodayIds.includes(nextWorkbenchSessionId)
          ? [...state.promotedTodayIds, nextWorkbenchSessionId]
          : state.promotedTodayIds,
      desktopSessionId:
        page === 'desktop' && id !== undefined ? id || null : state.desktopSessionId,
      desktopExplicitSessionId:
        page === 'desktop' && id !== undefined ? id || null : state.desktopExplicitSessionId,
    }));
    const routeId =
      page === 'desktop'
        ? undefined
        : page === 'session_workbench'
          ? nextWorkbenchSessionId
          : page === 'whisper'
            ? nextWhisperChannelId
            : page === 'vibe_teaming'
              ? nextAssistCode
              : id;
    writeLocationRoute(pathForPage(page, routeId));
  },

  applyRoute: (page, id) => {
    set((state) => ({
      currentPage: page,
      ...idFields(page, id),
      currentWhisperChannelId:
        page === 'whisper' ? (id ?? null) : state.currentWhisperChannelId,
      currentAssistCode:
        page === 'vibe_teaming' ? (id ?? null) : state.currentAssistCode,
      workbenchSessionId:
        page === 'session_workbench' ? (id ?? null) : state.workbenchSessionId,
      promotedTodayIds:
        page === 'session_workbench' &&
        id &&
        id !== 'inbox' &&
        !state.promotedTodayIds.includes(id)
          ? [...state.promotedTodayIds, id]
          : state.promotedTodayIds,
    }));
  },

  setCurrentWhisperChannelId: (id) => {
    set({ currentWhisperChannelId: id });
    if (get().currentPage === 'whisper') {
      writeLocationRoute(pathForPage('whisper', id));
    }
  },

  setCurrentAssistCode: (code) => {
    set({ currentAssistCode: code });
    if (get().currentPage === 'vibe_teaming') {
      writeLocationRoute(pathForPage('vibe_teaming', code));
    }
  },

  setWorkbenchSessionId: (id) => {
    set({ workbenchSessionId: id });
    if (get().currentPage === 'session_workbench') {
      writeLocationRoute(pathForPage('session_workbench', id));
    }
  },
  promoteSessionToToday: (sessionId) => {
    const clean = sessionId.trim();
    if (!clean || clean === 'inbox') return;
    set((state) =>
      state.promotedTodayIds.includes(clean)
        ? state
        : { promotedTodayIds: [...state.promotedTodayIds, clean] }
    );
  },
  setDesktopSessionId: (id, opts) =>
    set((state) => ({
      desktopSessionId: id,
      desktopExplicitSessionId: opts?.clearExplicit ? null : state.desktopExplicitSessionId,
    })),

  setPendingDesktopUrl: (url) => set({ pendingDesktopUrl: url }),

  consumePendingDesktopUrl: () => {
    const url = get().pendingDesktopUrl;
    if (url) set({ pendingDesktopUrl: null });
    return url;
  },

  launchWorkbenchSession: (launch, text) => {
    const nextSessionId = launch.session_id ?? null;
    set({
      currentPage: 'session_workbench',
      ...idFields('session_workbench'),
      workbenchSessionId: nextSessionId,
      pendingWorkbenchLaunch: { launch, text },
    });
    writeLocationRoute(pathForPage('session_workbench', nextSessionId));
  },

  consumePendingWorkbenchLaunch: () => {
    const pending = get().pendingWorkbenchLaunch;
    if (pending) set({ pendingWorkbenchLaunch: null });
    return pending;
  },
}));
