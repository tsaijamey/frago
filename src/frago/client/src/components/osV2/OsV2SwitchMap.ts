/**
 * OsV2SwitchMap — Frago WebUI 1.0 ↔ Frago OS 2.0 双向切换上下文保真映射表（纯函数）。
 *
 * 严格落实放行单 PM-RELEASE-20261220-FRAGO-OS-V2 §4 与蓝队 P1-8：
 * - v1 → v2：按当前页面与会话/设置/子项上下文无损落入对应的 2.0 空间与 L1/L2/L3 层级；
 * - v2 → v1：按当前 2.0 空间与正在协作的会话 ID 精准还原对应 1.0 页面与子项 ID；
 * - 切壳期间保留所有 Zustand Store、WebSocket、草稿与运行中会话，绝不重载页面。
 */

import type { PageType } from '@/stores/pageStore';

export type OsV2SpaceId =
  | 'employee'
  | 'recipes'
  | 'files_data'
  | 'todo_schedule'
  | 'settings'
  | 'desktop'
  | 'vibe_teaming'
  | 'whisper';

export type OsV2EmployeeLevel = 'l1' | 'l2' | 'l2_independent' | 'l3';
export type OsV2FilesTab = 'files' | 'data_repo';
export type OsV2TodoScheduleTab = 'overview' | 'todos' | 'schedules';

export interface OsV2NavigationState {
  space: OsV2SpaceId;
  employeeLevel: OsV2EmployeeLevel;
  employeeId: string | null;
  sessionId: string | null;
  whisperChannelId?: string | null;
  assistCode?: string | null;
  filesTab: OsV2FilesTab;
  todoScheduleTab: OsV2TodoScheduleTab;
}

export interface V1PageSnapshot {
  currentPage: PageType;
  workbenchSessionId: string | null;
  currentEmployeeId?: string | null;
  currentWhisperChannelId?: string | null;
  currentAssistCode?: string | null;
  currentRecipeName: string | null;
  currentRecipeAppId: string | null;
  currentTodoId: string | null;
  currentScheduleId: string | null;
}

export interface V1TargetRoute {
  page: PageType;
  id?: string;
  /** 若为 true，说明保留当前 settings hash 查询串（如 `#/settings?tab=models`），不再重置。 */
  preserveSettingsHash?: boolean;
}

export const DEFAULT_OS_V2_NAV_STATE: OsV2NavigationState = {
  space: 'employee',
  employeeLevel: 'l1',
  employeeId: null,
  sessionId: null,
  filesTab: 'files',
  todoScheduleTab: 'overview',
};

/**
 * 将 v1 当前页面与上下文映射为 v2 初始空间与钻取状态。
 */
export function mapV1PageToV2State(
  snapshot: Pick<V1PageSnapshot, 'currentPage' | 'workbenchSessionId'> &
    Partial<
      Pick<
        V1PageSnapshot,
        'currentEmployeeId' | 'currentWhisperChannelId' | 'currentAssistCode'
      >
    >,
  prev?: Partial<OsV2NavigationState>
): OsV2NavigationState {
  const base: OsV2NavigationState = {
    ...DEFAULT_OS_V2_NAV_STATE,
    ...prev,
  };

  switch (snapshot.currentPage) {
    case 'session_workbench':
    case 'live':
    case 'dashboard':
    case 'tasks':
    case 'task_detail': {
      const sid = snapshot.workbenchSessionId;
      if (sid && sid !== 'inbox') {
        return {
          ...base,
          space: 'employee',
          employeeLevel: 'l3',
          sessionId: sid,
        };
      }
      return {
        ...base,
        space: 'employee',
        employeeLevel: 'l1',
        sessionId: null,
      };
    }

    case 'employees': {
      const empId = snapshot.currentEmployeeId?.trim() || null;
      if (empId === '__independent__') {
        return {
          ...base,
          space: 'employee',
          employeeLevel: 'l2_independent',
          employeeId: null,
          sessionId: null,
        };
      }
      if (empId) {
        return {
          ...base,
          space: 'employee',
          employeeLevel: 'l2',
          employeeId: empId,
          sessionId: null,
        };
      }
      return {
        ...base,
        space: 'employee',
        employeeLevel: 'l1',
        sessionId: null,
      };
    }

    case 'recipes':
    case 'recipe_detail':
    case 'recipe_app':
      return {
        ...base,
        space: 'recipes',
      };

    case 'files':
      return {
        ...base,
        space: 'files_data',
        filesTab: 'files',
      };

    case 'data_repo':
      return {
        ...base,
        space: 'files_data',
        filesTab: 'data_repo',
      };

    case 'todos':
    case 'todo_detail':
      return {
        ...base,
        space: 'todo_schedule',
        todoScheduleTab: 'todos',
      };

    case 'schedules':
    case 'schedule_detail':
      return {
        ...base,
        space: 'todo_schedule',
        todoScheduleTab: 'schedules',
      };

    case 'settings':
      return {
        ...base,
        space: 'settings',
      };

    case 'desktop':
      return {
        ...base,
        space: 'desktop',
      };

    case 'vibe_teaming':
      return {
        ...base,
        space: 'vibe_teaming',
        assistCode: snapshot.currentAssistCode ?? base.assistCode ?? null,
      };

    case 'whisper':
      return {
        ...base,
        space: 'whisper',
        whisperChannelId: snapshot.currentWhisperChannelId ?? base.whisperChannelId ?? null,
      };

    default:
      return {
        ...base,
        space: 'employee',
        employeeLevel: 'l1',
      };
  }
}

/**
 * 将 v2 当前空间与焦点会话精确还原回 v1 对应页面与子项 ID。
 */
export function mapV2StateToV1Target(
  v2: OsV2NavigationState,
  snapshot: Pick<
    V1PageSnapshot,
    'currentRecipeName' | 'currentRecipeAppId' | 'currentTodoId' | 'currentScheduleId'
  > &
    Partial<Pick<V1PageSnapshot, 'currentWhisperChannelId' | 'currentAssistCode'>>
): V1TargetRoute {
  switch (v2.space) {
    case 'employee': {
      if (v2.employeeLevel === 'l3' && v2.sessionId) {
        return { page: 'session_workbench', id: v2.sessionId };
      }
      return { page: 'employees' };
    }

    case 'recipes': {
      if (snapshot.currentRecipeAppId) {
        return { page: 'recipe_app', id: snapshot.currentRecipeAppId };
      }
      if (snapshot.currentRecipeName) {
        return { page: 'recipe_detail', id: snapshot.currentRecipeName };
      }
      return { page: 'recipes' };
    }

    case 'files_data':
      return v2.filesTab === 'data_repo' ? { page: 'data_repo' } : { page: 'files' };

    case 'todo_schedule': {
      if (v2.todoScheduleTab === 'schedules') {
        return snapshot.currentScheduleId
          ? { page: 'schedule_detail', id: snapshot.currentScheduleId }
          : { page: 'schedules' };
      }
      return snapshot.currentTodoId
        ? { page: 'todo_detail', id: snapshot.currentTodoId }
        : { page: 'todos' };
    }

    case 'settings':
      return { page: 'settings', preserveSettingsHash: true };

    case 'desktop':
      return { page: 'desktop' };

    case 'vibe_teaming': {
      const code = snapshot.currentAssistCode ?? v2.assistCode ?? null;
      return code ? { page: 'vibe_teaming', id: code } : { page: 'vibe_teaming' };
    }

    case 'whisper': {
      const channelId = snapshot.currentWhisperChannelId ?? v2.whisperChannelId ?? null;
      return channelId ? { page: 'whisper', id: channelId } : { page: 'whisper' };
    }

    default:
      return { page: 'employees' };
  }
}
