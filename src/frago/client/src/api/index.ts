/**
 * Unified API Layer
 *
 * Automatically selects between pywebview API and HTTP API based on runtime environment.
 * This provides a seamless transition from pywebview to web service mode.
 */

import * as pywebviewApi from './pywebview';
import * as httpApi from './client';
import type {
  RecipeItem,
  RecipeDetail,
  RecipeRunResponse,
  SkillItem,
  UserConfig,
  ConfigUpdateResponse,
  SystemStatus,
  ConnectionStatus,
  TaskStartResponse,
  RecipeDeleteResponse,
  MainConfig,
  MainConfigUpdateResponse,
  AuthUpdateRequest,
  APIEndpoint,
  RecipeSecretsResponse,
  RecipeSecretsUpdateResponse,
  GhCliStatus,
  ApiResponse,
  TutorialResponse,
  CommunityRecipeItem,
  CommunityRecipeInstallResponse,
} from '@/types/pywebview';
import { localISOString } from '@/utils/time';
import { normalizeRecipeItem } from './recipeNormalizer';

// ============================================================
// Mode Detection
// ============================================================

/**
 * Check if pywebview API is available
 */
function isPywebviewMode(): boolean {
  return typeof window !== 'undefined' && !!window.pywebview?.api;
}

/**
 * Get current API mode
 */
export function getApiMode(): 'pywebview' | 'http' {
  return isPywebviewMode() ? 'pywebview' : 'http';
}

/**
 * Dual-mode proxy: pick the http or pywebview implementation at call time.
 *
 * Replaces the repeated `if (isPywebviewMode()) ... else ...` branch that used
 * to appear in every exported function. Behavior is identical: the pywebview
 * implementation runs in pywebview mode, the http implementation otherwise.
 */
function withMode<A extends unknown[], T>(
  httpFn: (...args: A) => T,
  pywebviewFn: (...args: A) => T,
): (...args: A) => T {
  return (...args: A) => (isPywebviewMode() ? pywebviewFn(...args) : httpFn(...args));
}

// ============================================================
// API Ready State
// ============================================================

export const waitForApi = withMode(
  (): Promise<void> => httpApi.waitForApi(),
  async (): Promise<void> => { await pywebviewApi.waitForPywebview(); },
);

export const isApiReady = withMode(
  // HTTP API is always "ready" once page loads
  (): boolean => true,
  (): boolean => pywebviewApi.isApiReady(),
);

// ============================================================
// Tasks API
// ============================================================

export const startAgentTask = withMode(
  async (prompt: string): Promise<TaskStartResponse> => {
    // Start the task - the returned task_id is NOT the Claude session_id
    // Frontend should poll the task list to get the real session_id
    const task = await httpApi.startAgent(prompt);
    return {
      status: 'ok',
      // Don't return task_id - it won't match the Claude session_id
      // The real session_id will appear in the task list after sync
      message: `Started task: ${task.title}`,
    };
  },
  (prompt: string): Promise<TaskStartResponse> => pywebviewApi.startAgentTask(prompt),
);

// ============================================================
// Recipes API
// ============================================================

export const getRecipes = withMode(
  async (): Promise<RecipeItem[]> => {
    const recipes = await httpApi.getRecipes();
    return recipes.map(normalizeRecipeItem);
  },
  (): Promise<RecipeItem[]> => pywebviewApi.getRecipes(),
);

export const refreshRecipes = withMode(
  // HTTP mode - just fetch again
  (): Promise<RecipeItem[]> => getRecipes(),
  (): Promise<RecipeItem[]> => pywebviewApi.refreshRecipes(),
);

export const getRecipeDetail = withMode(
  async (name: string, options?: { signal?: AbortSignal }): Promise<RecipeDetail> => {
    // HTTP API returns extended recipe data
    const recipe = (
      options
        ? await httpApi.getRecipe(name, options)
        : await httpApi.getRecipe(name)
    ) as unknown as Record<string, unknown>;
    return {
      ...normalizeRecipeItem({
        name: recipe.name as string,
        title: recipe.title as Record<string, string> | null | undefined,
        folder: recipe.folder as string | null | undefined,
        description: recipe.description as string | null | undefined,
        category: ((recipe.type || recipe.category) as string | null | undefined) || 'atomic',
        icon: (recipe.icon as string) || null,
        tags: recipe.tags as string[] | null | undefined,
        path: (recipe.path || recipe.script_path) as string | null | undefined,
        source: recipe.source as string | null | undefined,
        runtime: recipe.runtime as string | null | undefined,
        has_page: recipe.has_page as boolean | null | undefined,
      }),
      metadata_content: null,
      recipe_dir: (recipe.base_dir as string) || null,
      // Rich metadata fields
      version: recipe.version as string | undefined,
      base_dir: recipe.base_dir as string | undefined,
      script_path: recipe.script_path as string | undefined,
      metadata_path: recipe.metadata_path as string | undefined,
      use_cases: recipe.use_cases as string[] | undefined,
      output_targets: recipe.output_targets as string[] | undefined,
      inputs: recipe.inputs as RecipeDetail['inputs'],
      outputs: recipe.outputs as RecipeDetail['outputs'],
      dependencies: recipe.dependencies as string[] | undefined,
      env: recipe.env as Record<string, unknown> | undefined,
      source_code: recipe.source_code as string | undefined,
      flow: recipe.flow as RecipeDetail['flow'],
    };
  },
  (name: string, _options?: { signal?: AbortSignal }): Promise<RecipeDetail> =>
    pywebviewApi.getRecipeDetail(name),
);

export const runRecipe = withMode(
  async (
    name: string,
    params?: Record<string, unknown>,
  ): Promise<RecipeRunResponse> => {
    try {
      const result = (await httpApi.runRecipe(name, params)) as unknown as { data?: unknown };
      return {
        status: 'ok',
        output: 'Recipe completed',
        error: null,
        data: result?.data,
      };
    } catch (error) {
      return {
        status: 'error',
        output: null,
        error: error instanceof Error ? error.message : String(error),
      };
    }
  },
  (
    name: string,
    params?: Record<string, unknown>,
  ): Promise<RecipeRunResponse> => pywebviewApi.runRecipe(name, params),
);

export async function runRecipeAsync(
  name: string,
  params?: Record<string, unknown>,
  timeout?: number,
): Promise<{ execution_id: string; status: string; poll_url: string }> {
  return httpApi.runRecipeAsync(name, params, timeout);
}

export const deleteRecipe = withMode(
  // HTTP API doesn't support delete yet
  (_name: string): Promise<RecipeDeleteResponse> => Promise.resolve({
    status: 'error',
    message: 'Delete not supported in web service mode',
  }),
  (name: string): Promise<RecipeDeleteResponse> => pywebviewApi.deleteRecipe(name),
);

// ============================================================
// Skills API
// ============================================================

export const getSkills = withMode(
  async (): Promise<SkillItem[]> => {
    // HTTP API
    const skills = await httpApi.getSkills();
    return skills.map((s) => ({
      name: s.name,
      description: s.description,
      icon: null,  // HTTP API doesn't return icons yet
      file_path: s.file_path ?? '',
    }));
  },
  (): Promise<SkillItem[]> => pywebviewApi.getSkills(),
);

export const refreshSkills = withMode(
  // HTTP mode - just fetch again
  (): Promise<SkillItem[]> => getSkills(),
  (): Promise<SkillItem[]> => pywebviewApi.refreshSkills(),
);

// ============================================================
// Employees API
// ============================================================

export const getEmployees = withMode(
  (): Promise<httpApi.EmployeeItem[]> => httpApi.getEmployees(),
  (): Promise<httpApi.EmployeeItem[]> => Promise.resolve([]),
);

// ============================================================
// Todos API — `frago todo` 的事务
// ============================================================

export type {
  TodoItem,
  TodoListResponse,
  TodoQuery,
  TodoStatus,
  TodoPriority,
  TodoComposeResponse,
  TodoDropResponse,
  TodoCategory,
  TodoCategoriesResponse,
} from './client';

// 事务是本机 `~/.frago/todo/` 下的文件，只有服务端读得到。桌面壳那一路没有对应
// 的桥，与其编一份空清单让人以为"一件都没有"，不如把取不到这件事说出来。
const TODOS_UNAVAILABLE = 'Todos API not available in pywebview mode';

export const getTodos = withMode(
  (query?: httpApi.TodoQuery): Promise<httpApi.TodoListResponse> => httpApi.getTodos(query),
  (_query?: httpApi.TodoQuery): Promise<httpApi.TodoListResponse> =>
    Promise.reject(new Error(TODOS_UNAVAILABLE)),
);

export const getTodo = withMode(
  (todoId: string): Promise<httpApi.TodoItem> => httpApi.getTodo(todoId),
  (_todoId: string): Promise<httpApi.TodoItem> => Promise.reject(new Error(TODOS_UNAVAILABLE)),
);

export const composeTodo = withMode(
  (description: string): Promise<httpApi.TodoComposeResponse> => httpApi.composeTodo(description),
  (_description: string): Promise<httpApi.TodoComposeResponse> =>
    Promise.reject(new Error(TODOS_UNAVAILABLE)),
);

export const dropTodo = withMode(
  (todoId: string, reason: string): Promise<httpApi.TodoDropResponse> =>
    httpApi.dropTodo(todoId, reason),
  (_todoId: string, _reason: string): Promise<httpApi.TodoDropResponse> =>
    Promise.reject(new Error(TODOS_UNAVAILABLE)),
);

export const updateTodoCategories = withMode(
  (categories: { id: string; name: string }[]): Promise<httpApi.TodoCategoriesResponse> =>
    httpApi.updateTodoCategories(categories),
  (_categories: { id: string; name: string }[]): Promise<httpApi.TodoCategoriesResponse> =>
    Promise.reject(new Error(TODOS_UNAVAILABLE)),
);

// ============================================================
// Schedules API — `frago schedule` 的定时任务
// ============================================================

export type {
  ScheduleItem,
  ScheduleHistoryEntry,
  ScheduleListResponse,
  ScheduleRunResponse,
  ScheduleComposeResponse,
  ScheduleWritePayload,
  SchedulePreviewPayload,
  SchedulePreviewRun,
  SchedulePreviewResponse,
} from './client';

// 定时任务由服务端进程里的调度器执行，桌面壳那一路没有对应的桥。
const SCHEDULES_UNAVAILABLE = 'Schedules API not available in pywebview mode';

export const getSchedules = withMode(
  (): Promise<httpApi.ScheduleListResponse> => httpApi.getSchedules(),
  (): Promise<httpApi.ScheduleListResponse> => Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const getSchedule = withMode(
  (id: string): Promise<httpApi.ScheduleItem> => httpApi.getSchedule(id),
  (_id: string): Promise<httpApi.ScheduleItem> => Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const createSchedule = withMode(
  (payload: httpApi.ScheduleWritePayload): Promise<httpApi.ScheduleItem> =>
    httpApi.createSchedule(payload),
  (_payload: httpApi.ScheduleWritePayload): Promise<httpApi.ScheduleItem> =>
    Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const updateSchedule = withMode(
  (id: string, payload: httpApi.ScheduleWritePayload): Promise<httpApi.ScheduleItem> =>
    httpApi.updateSchedule(id, payload),
  (_id: string, _payload: httpApi.ScheduleWritePayload): Promise<httpApi.ScheduleItem> =>
    Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const previewScheduleRuns = withMode(
  (payload: httpApi.SchedulePreviewPayload): Promise<httpApi.SchedulePreviewResponse> =>
    httpApi.previewScheduleRuns(payload),
  (_payload: httpApi.SchedulePreviewPayload): Promise<httpApi.SchedulePreviewResponse> =>
    Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const toggleSchedule = withMode(
  (id: string): Promise<httpApi.ScheduleItem> => httpApi.toggleSchedule(id),
  (_id: string): Promise<httpApi.ScheduleItem> => Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const runSchedule = withMode(
  (id: string): Promise<httpApi.ScheduleRunResponse> => httpApi.runSchedule(id),
  (_id: string): Promise<httpApi.ScheduleRunResponse> =>
    Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const removeSchedule = withMode(
  (id: string): Promise<void> => httpApi.removeSchedule(id),
  (_id: string): Promise<void> => Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

export const composeSchedule = withMode(
  (description: string): Promise<httpApi.ScheduleComposeResponse> =>
    httpApi.composeSchedule(description),
  (_description: string): Promise<httpApi.ScheduleComposeResponse> =>
    Promise.reject(new Error(SCHEDULES_UNAVAILABLE)),
);

// ============================================================
// Config API
// ============================================================

export const getConfig = withMode(
  async (): Promise<UserConfig> => {
    const config = await httpApi.getConfig();
    return {
      theme: config.theme as UserConfig['theme'],
      language: (config.language || 'en') as UserConfig['language'],
      language_configured: config.language_configured,
      agent_language: (config.agent_language || '') as UserConfig['agent_language'],
      max_history_items: config.max_history_items,
      shortcuts: config.shortcuts,
    };
  },
  (): Promise<UserConfig> => pywebviewApi.getConfig(),
);

export const updateConfig = withMode(
  async (
    config: Partial<UserConfig>
  ): Promise<ConfigUpdateResponse> => {
    try {
      const updated = await httpApi.updateConfig(config);
      return {
        status: 'ok',
        config: {
          theme: updated.theme as UserConfig['theme'],
          language: (updated.language || 'en') as UserConfig['language'],
          language_configured: updated.language_configured ?? true,
          agent_language: (updated.agent_language || '') as UserConfig['agent_language'],
          max_history_items: updated.max_history_items,
          shortcuts: updated.shortcuts,
        },
      };
    } catch (error) {
      return {
        status: 'error',
        error: error instanceof Error ? error.message : String(error),
      };
    }
  },
  (config: Partial<UserConfig>): Promise<ConfigUpdateResponse> => pywebviewApi.updateConfig(config),
);

// ============================================================
// System API
// ============================================================

export const getSystemStatus = withMode(
  async (): Promise<SystemStatus> => {
    // HTTP API - call real /api/status endpoint
    const status = await httpApi.getServerStatus();
    return {
      cpu_percent: status.cpu_percent ?? 0,
      memory_percent: status.memory_percent ?? 0,
      browser_connected: status.browser_connected ?? false,
    };
  },
  (): Promise<SystemStatus> => pywebviewApi.getSystemStatus(),
);

export const checkConnection = withMode(
  async (): Promise<ConnectionStatus> => {
    try {
      await httpApi.getServerStatus();
      return {
        connected: true,
        message: 'Connected to Frago web service',
      };
    } catch {
      return {
        connected: false,
        message: 'Failed to connect to Frago web service',
      };
    }
  },
  (): Promise<ConnectionStatus> => pywebviewApi.checkConnection(),
);

export const openPath = withMode(
  (
    path: string,
    reveal: boolean = false
  ): Promise<ApiResponse> => httpApi.openPath(path, reveal),
  (
    path: string,
    reveal: boolean = false
  ): Promise<ApiResponse> => pywebviewApi.openPath(path, reveal),
);

// ============================================================
// Settings API - Main Config Management
// ============================================================

export const getMainConfig = withMode(
  async (): Promise<MainConfig> => {
    // HTTP API
    const config = await httpApi.getMainConfig();
    return {
      schema_version: '1.0',
      auth_method: config.auth_method as MainConfig['auth_method'],
      api_endpoint: config.api_endpoint ? {
        type: config.api_endpoint.type as APIEndpoint['type'],
        url: config.api_endpoint.url ?? undefined,
        api_key: config.api_endpoint.api_key,
        default_model: config.api_endpoint.default_model ?? undefined,
        sonnet_model: config.api_endpoint.sonnet_model ?? undefined,
        haiku_model: config.api_endpoint.haiku_model ?? undefined,
      } : undefined,
      ccr_enabled: false,
      working_directory_display: config.working_directory,
      resources_installed: config.resources_installed,
      resources_version: config.resources_version ?? undefined,
      init_completed: config.init_completed,
      created_at: localISOString(),
      updated_at: localISOString(),
    };
  },
  (): Promise<MainConfig> => pywebviewApi.getMainConfig(),
);

export const updateMainConfig = withMode(
  async (
    updates: Partial<MainConfig>
  ): Promise<MainConfigUpdateResponse> => {
    // HTTP API
    try {
      // Map frontend fields to backend fields
      const backendUpdates: Record<string, string | undefined> = {};
      if (updates.auth_method) {
        // Pass through directly: backend accepts 'official' or 'custom'
        backendUpdates.auth_method = updates.auth_method;
      }

      const config = await httpApi.updateMainConfig(backendUpdates);
      return {
        status: 'ok',
        config: {
          schema_version: '1.0',
          auth_method: config.auth_method as MainConfig['auth_method'],
          ccr_enabled: false,
          working_directory_display: config.working_directory,
          resources_installed: true,
          created_at: localISOString(),
          updated_at: localISOString(),
          init_completed: true,
        },
      };
    } catch (error) {
      return {
        status: 'error',
        error: error instanceof Error ? error.message : String(error),
      };
    }
  },
  (updates: Partial<MainConfig>): Promise<MainConfigUpdateResponse> => pywebviewApi.updateMainConfig(updates),
);

export const updateAuthMethod = withMode(
  async (
    authData: AuthUpdateRequest
  ): Promise<MainConfigUpdateResponse> => {
    // HTTP API - use dedicated auth update endpoint that creates ~/.claude/settings.json
    try {
      const result = await httpApi.updateAuth({
        auth_method: authData.auth_method,
        api_endpoint: authData.api_endpoint ? {
          type: authData.api_endpoint.type,
          api_key: authData.api_endpoint.api_key,
          url: authData.api_endpoint.url,
          default_model: authData.api_endpoint.default_model,
          sonnet_model: authData.api_endpoint.sonnet_model,
          haiku_model: authData.api_endpoint.haiku_model,
        } : undefined,
      });

      if (result.status === 'ok') {
        // Reload config to get updated state
        const config = await httpApi.getMainConfig();
        return {
          status: 'ok',
          config: {
            schema_version: '1.0',
            auth_method: config.auth_method as MainConfig['auth_method'],
            api_endpoint: config.api_endpoint ? {
              type: config.api_endpoint.type as APIEndpoint['type'],
              url: config.api_endpoint.url ?? undefined,
              api_key: config.api_endpoint.api_key,
              default_model: config.api_endpoint.default_model ?? undefined,
              sonnet_model: config.api_endpoint.sonnet_model ?? undefined,
              haiku_model: config.api_endpoint.haiku_model ?? undefined,
            } : undefined,
            ccr_enabled: false,
            working_directory_display: config.working_directory,
            resources_installed: config.resources_installed,
            created_at: localISOString(),
            updated_at: localISOString(),
            init_completed: config.init_completed,
          },
        };
      } else {
        return {
          status: 'error',
          error: result.error || 'Failed to update auth',
        };
      }
    } catch (error) {
      return {
        status: 'error',
        error: error instanceof Error ? error.message : String(error),
      };
    }
  },
  (authData: AuthUpdateRequest): Promise<MainConfigUpdateResponse> => pywebviewApi.updateAuthMethod(authData),
);

// ============================================================
// Settings API - Recipe Secrets Management
// ============================================================

export const getRecipeSecrets = withMode(
  async (
    recipeName: string,
    options?: { signal?: AbortSignal }
  ): Promise<RecipeSecretsResponse> => {
    // HTTP API
    const result = options
      ? await httpApi.getRecipeSecrets(recipeName, options)
      : await httpApi.getRecipeSecrets(recipeName);
    return {
      recipe_name: result.recipe_name,
      fields: result.fields.map((f) => ({
        key: f.key,
        type: f.type,
        required: f.required,
        description: f.description,
        has_value: f.has_value,
        default: f.default,
      })),
      is_ref: result.is_ref,
      ref_target: result.ref_target,
    };
  },
  (recipeName: string, _options?: { signal?: AbortSignal }): Promise<RecipeSecretsResponse> =>
    pywebviewApi.getRecipeSecrets(recipeName),
);

export const updateRecipeSecrets = withMode(
  async (
    recipeName: string,
    updates: Record<string, unknown>
  ): Promise<RecipeSecretsUpdateResponse> => {
    // HTTP API
    try {
      const result = await httpApi.updateRecipeSecrets(recipeName, updates);
      return {
        status: result.status,
        message: result.message,
      };
    } catch (error) {
      return {
        status: 'error',
        error: error instanceof Error ? error.message : String(error),
      };
    }
  },
  (
    recipeName: string,
    updates: Record<string, unknown>
  ): Promise<RecipeSecretsUpdateResponse> => pywebviewApi.updateRecipeSecrets(recipeName, updates),
);

// ============================================================
// Settings API - GitHub Integration
// ============================================================

export const checkGhCli = withMode(
  async (force: boolean = false): Promise<GhCliStatus> => {
    // HTTP API
    const status = await httpApi.checkGhCli(force);
    return {
      installed: status.installed,
      authenticated: status.authenticated,
      version: status.version ?? undefined,
      username: status.username ?? undefined,
      // Distinguishes "logged out" from "could not reach GitHub to check" —
      // without it a network blip reads as a lost login.
      verified: status.verified ?? false,
      verify_error: status.verify_error ?? undefined,
      // Only sent while nobody is logged in, and it is the whole reason the
      // anonymous-quota warning can name a number instead of hand-waving.
      rate_limit: status.rate_limit ?? undefined,
    };
  },
  (_force: boolean = false): Promise<GhCliStatus> => pywebviewApi.checkGhCli(),
);

// ---- 数据仓库 ----
// HTTP only: backing up the working directory is a server-side operation on the
// owner's own machine.

export type {
  AutoInitState,
  AutoInitStatus,
  DataRepoStatus,
  DataRepoPolicy,
  PendingFile,
  AreaCount,
  SyncTask,
  SyncStartResult,
  SyncRunStatus,
  SyncPrompt,
} from './client';

export const getDataRepoStatus = withMode(
  (limit?: number): Promise<httpApi.DataRepoStatus> => httpApi.getDataRepoStatus(limit),
  (_limit?: number): Promise<httpApi.DataRepoStatus> =>
    Promise.reject(new Error('Not supported in pywebview mode')),
);

export const getDataRepoAutoInit = withMode(
  (): Promise<httpApi.AutoInitStatus> => httpApi.getDataRepoAutoInit(),
  (): Promise<httpApi.AutoInitStatus> => Promise.resolve({ state: 'idle' }),
);

export const triggerDataRepoAutoInit = withMode(
  (force: boolean = false): Promise<httpApi.AutoInitStatus> => httpApi.triggerDataRepoAutoInit(force),
  (_force: boolean = false): Promise<httpApi.AutoInitStatus> =>
    Promise.resolve({ state: 'error', error: 'Not supported in pywebview mode' }),
);

export const getDataRepoPolicy = withMode(
  (): Promise<httpApi.DataRepoPolicy> => httpApi.getDataRepoPolicy(),
  (): Promise<httpApi.DataRepoPolicy> =>
    Promise.reject(new Error('Not supported in pywebview mode')),
);

export const getDataRepoSyncPrompt = withMode(
  (mode: string, instruction?: string): Promise<httpApi.SyncPrompt> =>
    httpApi.getDataRepoSyncPrompt(mode, instruction),
  (_mode: string, _instruction?: string): Promise<httpApi.SyncPrompt> =>
    Promise.reject(new Error('Not supported in pywebview mode')),
);

export const startDataRepoSync = withMode(
  (mode: string, instruction?: string): Promise<httpApi.SyncStartResult> =>
    httpApi.startDataRepoSync(mode, instruction),
  (_mode: string, _instruction?: string): Promise<httpApi.SyncStartResult> =>
    Promise.resolve({ status: 'error', already_running: false, error: 'Not supported in pywebview mode' }),
);

export const getDataRepoSyncStatus = withMode(
  (): Promise<httpApi.SyncRunStatus> => httpApi.getDataRepoSyncStatus(),
  (): Promise<httpApi.SyncRunStatus> => Promise.resolve({ running: false }),
);

// ============================================================
// Tutorial API
// ============================================================

export const openTutorial = withMode(
  (
    _tutorialId: string,
    _lang: string = 'auto',
    _anchor: string = ''
  ): Promise<TutorialResponse> => Promise.resolve({
    status: 'error',
    error: 'Tutorial not available in web service mode',
  }),
  (
    tutorialId: string,
    lang: string = 'auto',
    anchor: string = ''
  ): Promise<TutorialResponse> => pywebviewApi.openTutorial(tutorialId, lang, anchor),
);

// ============================================================
// Prompting Capability API (static rules + LightAgent)
// ============================================================

export type { HookReviewStatus, LightAgentStatus } from './client';

/**
 * pywebview mode has no backend for this, and guessing would be worse than
 * saying nothing: reporting "in effect" for a layer that may not be running is
 * exactly the silent-failure this panel exists to end. So it reports the
 * LightAgent layer as unconfigured and leaves the rule count blank.
 */
const HOOK_REVIEW_UNAVAILABLE: httpApi.HookReviewStatus = {
  enabled: true,
  env_off: false,
  static_rules: { available: true, count: null },
  lightagent: { status: 'not_configured', profile_name: null, model: null, detail: null },
};

export const getHookReviewStatus = withMode(
  (): Promise<httpApi.HookReviewStatus> => httpApi.getHookReviewStatus(),
  (): Promise<httpApi.HookReviewStatus> => Promise.resolve(HOOK_REVIEW_UNAVAILABLE),
);

export const setHookReviewEnabled = withMode(
  (enabled: boolean): Promise<httpApi.HookReviewStatus> => httpApi.setHookReviewEnabled(enabled),
  (enabled: boolean): Promise<httpApi.HookReviewStatus> =>
    Promise.resolve({ ...HOOK_REVIEW_UNAVAILABLE, enabled }),
);

// ============================================================
// Decision Model Configuration API
// ============================================================

export type {
  DecisionWireMode,
  DecisionModelSettings,
  DecisionModelUpdatePayload,
} from './client';

const DECISION_MODEL_UNAVAILABLE: httpApi.DecisionModelSettings = {
  configured: false,
  enabled: false,
  wire: 'decisions',
  url: null,
  model: '',
  has_api_key: false,
  api_key_masked: '',
  temperature: null,
};

export const getDecisionModelSettings = withMode(
  (): Promise<httpApi.DecisionModelSettings> => httpApi.getDecisionModelSettings(),
  (): Promise<httpApi.DecisionModelSettings> => Promise.resolve(DECISION_MODEL_UNAVAILABLE),
);

export const updateDecisionModelSettings = withMode(
  (payload: httpApi.DecisionModelUpdatePayload): Promise<httpApi.DecisionModelSettings> =>
    httpApi.updateDecisionModelSettings(payload),
  (payload: httpApi.DecisionModelUpdatePayload): Promise<httpApi.DecisionModelSettings> =>
    Promise.resolve({
      ...DECISION_MODEL_UNAVAILABLE,
      configured: true,
      enabled: payload.enabled,
      wire: payload.wire,
      url: payload.url ?? null,
      model: payload.model,
      temperature: payload.temperature ?? null,
    }),
);

export const resetDecisionModelSettings = withMode(
  (): Promise<httpApi.DecisionModelSettings> => httpApi.resetDecisionModelSettings(),
  (): Promise<httpApi.DecisionModelSettings> => Promise.resolve(DECISION_MODEL_UNAVAILABLE),
);

export type {
  CliAgentClientStatus,
  CliAgentsStatus,
  OpencodeServiceStatus,
} from './client';

export const getCliAgentsStatus = withMode(
  (): Promise<httpApi.CliAgentsStatus> => httpApi.getCliAgentsStatus(),
  (): Promise<httpApi.CliAgentsStatus> => Promise.resolve({ agents: [] }),
);

export const setOpencodeServiceDisabled = withMode(
  (disabled: boolean): Promise<httpApi.CliAgentsStatus> =>
    httpApi.setOpencodeServiceDisabled(disabled),
  (_disabled: boolean): Promise<httpApi.CliAgentsStatus> => Promise.resolve({ agents: [] }),
);

// ============================================================
// VSCode Integration API
// ============================================================

export const checkVSCode = withMode(
  (): Promise<httpApi.VSCodeStatus> => httpApi.checkVSCode(),
  (): Promise<httpApi.VSCodeStatus> => Promise.resolve({ available: false, vscode_installed: false, configs: {} }), // pywebview mode doesn't support this
);

export const openConfigInVSCode = withMode(
  (agentType: string): Promise<ApiResponse> => httpApi.openConfigInVSCode(agentType),
  (_agentType: string): Promise<ApiResponse> => Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);


// ============================================================
// Claude Code Sessions API
// ============================================================

export type {
  ClaudeSessionHuman,
  ClaudeSessionItem,
  ClaudeSessionsResponse,
  ClaudeSessionMessage,
  ClaudeSessionBlock,
  ClaudeSessionDetail,
  PaSessionItem,
  PaSessionsResponse,
  PaSessionSendResponse,
  TokenCalendarResponse,
  TokenDayBucket,
  ClaudeUsage,
  ClaudeUsageBucket,
} from './client';

export const getClaudeSessions = withMode(
  (options?: {
    days?: number;
    since?: string;
    until?: string;
  }): Promise<httpApi.ClaudeSessionsResponse> => httpApi.getClaudeSessions(options),
  (_options?: {
    days?: number;
    since?: string;
    until?: string;
  }): Promise<httpApi.ClaudeSessionsResponse> => {
    throw new Error('Claude sessions API not available in pywebview mode');
  },
);

export const getClaudeSessionDetail = withMode(
  (
    sid: string,
    limit?: number
  ): Promise<httpApi.ClaudeSessionDetail> => httpApi.getClaudeSessionDetail(sid, limit),
  (
    _sid: string,
    _limit?: number
  ): Promise<httpApi.ClaudeSessionDetail> => {
    throw new Error('Claude sessions API not available in pywebview mode');
  },
);

export const getTokenCalendar = withMode(
  (month: string): Promise<httpApi.TokenCalendarResponse> => httpApi.getTokenCalendar(month),
  (_month: string): Promise<httpApi.TokenCalendarResponse> => {
    throw new Error('Claude sessions API not available in pywebview mode');
  },
);

export type {
  CompletedAffair,
  CalendarAffairsResponse,
} from './client';

export const getCalendarAffairs = withMode(
  (params?: {
    month?: string;
    date?: string;
    employee?: string;
    category?: string;
    q?: string;
  }): Promise<httpApi.CalendarAffairsResponse> => httpApi.getCalendarAffairs(params),
  (_params?: {
    month?: string;
    date?: string;
    employee?: string;
    category?: string;
    q?: string;
  }): Promise<httpApi.CalendarAffairsResponse> =>
    Promise.resolve({
      items: [],
      by_date: {},
      summary: { total_affairs: 0, active_days: 0, categories: [], employees: [] },
    }),
);

export const createCalendarAffair = withMode(
  (payload: Partial<httpApi.CompletedAffair> & { title: string }) =>
    httpApi.createCalendarAffair(payload),
  () => Promise.reject(new Error('Calendar affairs not available in pywebview mode')),
);

export const batchWriteCalendarAffairs = withMode(
  (
    items: Partial<httpApi.CompletedAffair>[],
    options?: { mode?: 'upsert' | 'replace'; default_date?: string }
  ) => httpApi.batchWriteCalendarAffairs(items, options),
  () => Promise.reject(new Error('Calendar affairs not available in pywebview mode')),
);

export const updateCalendarAffair = withMode(
  (id: string, payload: Partial<httpApi.CompletedAffair>) =>
    httpApi.updateCalendarAffair(id, payload),
  () => Promise.reject(new Error('Calendar affairs not available in pywebview mode')),
);

export const deleteCalendarAffair = withMode(
  (id: string, date?: string) => httpApi.deleteCalendarAffair(id, date),
  () => Promise.reject(new Error('Calendar affairs not available in pywebview mode')),
);

/** 桌面壳（pywebview）里没有这条服务，返回「答不出」而不是抛错——它不是错误状态。 */
export const getClaudeUsage = withMode(
  (): Promise<httpApi.ClaudeUsage> => httpApi.getClaudeUsage(),
  (): Promise<httpApi.ClaudeUsage> =>
    Promise.resolve({
      available: false,
      session: null,
      week_all: null,
      week_model: null,
      checked_at: null,
      error: 'unavailable-in-pywebview',
    }),
);

export const getPaSessions = withMode(
  (): Promise<httpApi.PaSessionsResponse> => httpApi.getPaSessions(),
  (): Promise<httpApi.PaSessionsResponse> => {
    throw new Error('PA sessions API not available in pywebview mode');
  },
);

export const sendPaSessionMessage = withMode(
  (
    convKey: string,
    text: string,
    images: string[] = []
  ): Promise<httpApi.PaSessionSendResponse> => httpApi.sendPaSessionMessage(convKey, text, images),
  (
    _convKey: string,
    _text: string,
    _images: string[] = []
  ): Promise<httpApi.PaSessionSendResponse> => {
    throw new Error('PA sessions API not available in pywebview mode');
  },
);

// ============================================================
// Community Recipes API
// ============================================================

export const getCommunityRecipes = withMode(
  async (): Promise<CommunityRecipeItem[]> => {
    const recipes = await httpApi.getCommunityRecipes();
    return recipes.map((r) => ({
      name: r.name,
      url: r.url,
      description: r.description,
      version: r.version,
      type: r.type,
      runtime: r.runtime,
      tags: r.tags,
      installed: r.installed,
      installed_version: r.installed_version,
      has_update: r.has_update,
    }));
  },
  // pywebview mode - not supported
  (): Promise<CommunityRecipeItem[]> => Promise.resolve([]),
);

export const installCommunityRecipe = withMode(
  (
    name: string,
    force: boolean = false
  ): Promise<CommunityRecipeInstallResponse> => httpApi.installCommunityRecipe(name, force),
  (
    _name: string,
    _force: boolean = false
  ): Promise<CommunityRecipeInstallResponse> => Promise.resolve({
    status: 'error',
    error: 'Community recipes not supported in pywebview mode',
  }),
);

export const updateCommunityRecipe = withMode(
  (
    name: string
  ): Promise<CommunityRecipeInstallResponse> => httpApi.updateCommunityRecipe(name),
  (
    _name: string
  ): Promise<CommunityRecipeInstallResponse> => Promise.resolve({
    status: 'error',
    error: 'Community recipes not supported in pywebview mode',
  }),
);

export const uninstallCommunityRecipe = withMode(
  (
    name: string
  ): Promise<CommunityRecipeInstallResponse> => httpApi.uninstallCommunityRecipe(name),
  (
    _name: string
  ): Promise<CommunityRecipeInstallResponse> => Promise.resolve({
    status: 'error',
    error: 'Community recipes not supported in pywebview mode',
  }),
);

// ============================================================
// Project Files API
// ============================================================

export type {
  ProjectInfo,
  ProjectDetail,
  FileInfo,
  FileOperationResponse,
} from './client';

export const getProjects = withMode(
  (): Promise<httpApi.ProjectInfo[]> => httpApi.getProjects(),
  (): Promise<httpApi.ProjectInfo[]> => Promise.resolve([]),
);

export const refreshProjects = withMode(
  (): Promise<httpApi.ProjectInfo[]> => httpApi.refreshProjects(),
  (): Promise<httpApi.ProjectInfo[]> => Promise.resolve([]),
);

export const getProject = withMode(
  (runId: string): Promise<httpApi.ProjectDetail | null> => httpApi.getProject(runId),
  (_runId: string): Promise<httpApi.ProjectDetail | null> => Promise.resolve(null),
);

export const getProjectFiles = withMode(
  (
    runId: string,
    path: string = ''
  ): Promise<httpApi.FileInfo[]> => httpApi.getProjectFiles(runId, path),
  (
    _runId: string,
    _path: string = ''
  ): Promise<httpApi.FileInfo[]> => Promise.resolve([]),
);

export function getFileDownloadUrl(runId: string, filePath: string): string {
  return httpApi.getFileDownloadUrl(runId, filePath);
}

export const openProjectInFileManager = withMode(
  (
    runId: string,
    path: string = ''
  ): Promise<httpApi.FileOperationResponse> => httpApi.openProjectInFileManager(runId, path),
  (
    _runId: string,
    _path: string = ''
  ): Promise<httpApi.FileOperationResponse> => Promise.resolve({ success: false, message: 'Not supported in pywebview mode' }),
);

export const viewProjectFile = withMode(
  (
    runId: string,
    path: string
  ): Promise<httpApi.FileOperationResponse> => httpApi.viewProjectFile(runId, path),
  (
    _runId: string,
    _path: string
  ): Promise<httpApi.FileOperationResponse> => Promise.resolve({ success: false, message: 'Not supported in pywebview mode' }),
);

// ============================================================
// Official Resource Sync API
// ============================================================

export type {
  OfficialSyncStatus,
  OfficialSyncResult,
  OfficialSyncResourceResult,
} from './client';

export const getOfficialSyncStatus = withMode(
  (): Promise<httpApi.OfficialSyncStatus> => httpApi.getOfficialSyncStatus(),
  // Official sync is only available in HTTP mode
  (): Promise<httpApi.OfficialSyncStatus> => Promise.resolve({
    enabled: false,
    last_sync: null,
    last_commit: null,
    repo: '',
    branch: 'main',
  }),
);

export const runOfficialSync = withMode(
  (): Promise<httpApi.OfficialSyncResult> => httpApi.runOfficialSync(),
  (): Promise<httpApi.OfficialSyncResult> => Promise.resolve({
    status: 'error',
    error: 'Official sync not supported in pywebview mode',
  }),
);

export const getOfficialSyncResult = withMode(
  (): Promise<httpApi.OfficialSyncResult> => httpApi.getOfficialSyncResult(),
  (): Promise<httpApi.OfficialSyncResult> => Promise.resolve({ status: 'idle' }),
);

export const setOfficialSyncEnabled = withMode(
  (enabled: boolean): Promise<ApiResponse> => httpApi.setOfficialSyncEnabled(enabled),
  (_enabled: boolean): Promise<ApiResponse> => Promise.resolve({
    status: 'error',
    error: 'Official sync not supported in pywebview mode',
  }),
);

// ============================================================
// Self-Update API
// ============================================================

export type { UpdateStatus } from './client';

export const startSelfUpdate = withMode(
  (): Promise<httpApi.UpdateStatus> => httpApi.startSelfUpdate(),
  (): Promise<httpApi.UpdateStatus> => Promise.resolve({
    status: 'error',
    progress: 0,
    message: 'Self-update not supported in pywebview mode',
    error: 'Not supported',
  }),
);

export const getSelfUpdateStatus = withMode(
  (): Promise<httpApi.UpdateStatus> => httpApi.getSelfUpdateStatus(),
  (): Promise<httpApi.UpdateStatus> => Promise.resolve({
    status: 'idle',
    progress: 0,
    message: '',
    error: null,
  }),
);

// ============================================================
// GitHub Star API
// ============================================================

export type { StarredStatus, StarResult } from './client';

export const checkGitHubStarred = withMode(
  (): Promise<httpApi.StarredStatus> => httpApi.checkGitHubStarred(),
  (): Promise<httpApi.StarredStatus> => Promise.resolve({
    status: 'ok',
    is_starred: null,
    gh_configured: false,
  }),
);

export const toggleGitHubStar = withMode(
  (star: boolean): Promise<httpApi.StarResult> => httpApi.toggleGitHubStar(star),
  (_star: boolean): Promise<httpApi.StarResult> => Promise.resolve({
    status: 'error',
    is_starred: null,
    error: 'Not supported in pywebview mode',
  }),
);

// ============================================================
// Guide API
// ============================================================

export type {
  GuideMeta,
  GuideCategory,
  GuideChapter,
  GuideContent,
  GuideTocItem,
  GuideSearchResponse,
  GuideSearchResult,
  GuideSearchMatch,
} from './client';

export const getGuideMeta = withMode(
  (lang: string = 'en'): Promise<httpApi.GuideMeta> => httpApi.getGuideMeta(lang),
  // Return empty meta in pywebview mode
  (_lang: string = 'en'): Promise<httpApi.GuideMeta> => Promise.resolve({
    version: '0.0.0',
    last_updated: '',
    languages: [],
    categories: [],
    chapters: [],
  }),
);

export const getGuideContent = withMode(
  (
    lang: string,
    chapterId: string
  ): Promise<httpApi.GuideContent | null> => httpApi.getGuideContent(lang, chapterId),
  (
    _lang: string,
    _chapterId: string
  ): Promise<httpApi.GuideContent | null> => Promise.resolve(null),
);

export const searchGuide = withMode(
  (
    query: string,
    lang: string = 'en'
  ): Promise<httpApi.GuideSearchResponse> => httpApi.searchGuide(query, lang),
  (
    query: string,
    _lang: string = 'en'
  ): Promise<httpApi.GuideSearchResponse> => Promise.resolve({
    query,
    total: 0,
    results: [],
  }),
);

// ============================================================
// API Profile Management
// ============================================================

export type {
  EndpointPreset,
  EndpointPresetListResponse,
  AgyContextWindowTier,
  ProfileItem,
  ProfileListResponse,
  ConnectionKind,
  ConnectionRole,
  ConnectionsResponse,
  RoleBinding,
  VendorCore,
  BindHarnessOptions,
  HarnessBinding,
  HarnessModelsResponse,
  HarnessNativeModelOption,
  AgentDefaultsResponse,
  ActivationTarget,
  ActivationTargetListResponse,
  CreateProfileRequest,
  UpdateProfileRequest,
} from './client';

// In pywebview mode the profile screens are unreachable anyway; an empty table
// is the honest answer, and the form falls back to "custom only".
export const getEndpointPresets = withMode(
  (): Promise<httpApi.EndpointPresetListResponse> => httpApi.getEndpointPresets(),
  (): Promise<httpApi.EndpointPresetListResponse> => Promise.resolve({ presets: [] }),
);

export const getProfiles = withMode(
  (): Promise<httpApi.ProfileListResponse> => httpApi.getProfiles(),
  (): Promise<httpApi.ProfileListResponse> => Promise.resolve({ profiles: [], active_profile_id: null, active_targets: [] }),
);

/* 桌面壳里没有这条服务。空清单会让两行角色都画不出来，所以退回一份「两个角色都在
   官方订阅上」的诚实答案——那正是没有任何绑定时的实情。 */
export const getConnections = withMode(
  (): Promise<httpApi.ConnectionsResponse> => httpApi.getConnections(),
  (): Promise<httpApi.ConnectionsResponse> => Promise.resolve({
    connections: [],
    bindings: [],
    vendor_cores: [],
  }),
);

/* 桌面壳里没有这条服务。两个槽位的实况读不到时回一份「都在跟随/缺省」的诚实答案，
   让页面照常画得出来——比让整块卡片空着强。 */
export const getAgentDefaults = withMode(
  (): Promise<httpApi.AgentDefaultsResponse> => httpApi.getAgentDefaults(),
  (): Promise<httpApi.AgentDefaultsResponse> =>
    Promise.resolve({
      main: {
        role: 'main',
        agent_kernel: null,
        follows_main: false,
        effective_kernel: 'coreagent',
        availability: 'unknown',
        blocked: false,
        block_reason: null,
      },
      worker: {
        role: 'worker',
        agent_kernel: null,
        follows_main: true,
        effective_kernel: 'coreagent',
        availability: 'unknown',
        blocked: false,
        block_reason: null,
      },
      availability: {},
      follow_main_value: 'follow_main',
    }),
);

export const setAgentDefault = withMode(
  (role: 'main' | 'worker', agentKernel: string): Promise<httpApi.AgentDefaultsResponse> =>
    httpApi.setAgentDefault(role, agentKernel),
  (_role: 'main' | 'worker', _agentKernel: string): Promise<httpApi.AgentDefaultsResponse> =>
    Promise.reject(new Error('Not supported in pywebview mode')),
);

export const bindRole = withMode(
  (role: httpApi.ConnectionRole, profileId: string, targets?: string[]): Promise<ApiResponse> =>
    httpApi.bindRole(role, profileId, targets),
  (_role: httpApi.ConnectionRole, _profileId: string, _targets?: string[]): Promise<ApiResponse> =>
    Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

export const bindHarness = withMode(
  (
    agentType: string,
    role: 'main' | 'worker',
    profileId: string,
    options?: httpApi.BindHarnessOptions,
  ): Promise<ApiResponse> => httpApi.bindHarness(agentType, role, profileId, options),
  (
    _agentType: string,
    _role: 'main' | 'worker',
    _profileId: string,
    _options?: httpApi.BindHarnessOptions,
  ): Promise<ApiResponse> =>
    Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

export const getHarnessModels = withMode(
  (agentType: string, refresh: boolean = false): Promise<httpApi.HarnessModelsResponse> =>
    httpApi.getHarnessModels(agentType, refresh),
  (agentType: string, _refresh: boolean = false): Promise<httpApi.HarnessModelsResponse> =>
    Promise.resolve({ agent_type: agentType, models: [], source: 'fallback' }),
);

export const getActivationTargets = withMode(
  (): Promise<httpApi.ActivationTargetListResponse> => httpApi.getActivationTargets(),
  (): Promise<httpApi.ActivationTargetListResponse> => Promise.resolve({ targets: [], default_targets: [] }),
);

export const createProfile = withMode(
  (data: httpApi.CreateProfileRequest): Promise<ApiResponse> => httpApi.createProfile(data),
  (_data: httpApi.CreateProfileRequest): Promise<ApiResponse> => Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

export const updateProfile = withMode(
  (id: string, data: httpApi.UpdateProfileRequest): Promise<ApiResponse> => httpApi.updateProfile(id, data),
  (_id: string, _data: httpApi.UpdateProfileRequest): Promise<ApiResponse> => Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

export const deleteProfile = withMode(
  (id: string): Promise<ApiResponse> => httpApi.deleteProfile(id),
  (_id: string): Promise<ApiResponse> => Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

export const activateProfile = withMode(
  (id: string, targets?: string[]): Promise<ApiResponse> => httpApi.activateProfile(id, targets),
  (_id: string, _targets?: string[]): Promise<ApiResponse> => Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

export const deactivateProfile = withMode(
  (): Promise<ApiResponse> => httpApi.deactivateProfile(),
  (): Promise<ApiResponse> => Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

export const saveCurrentAsProfile = withMode(
  (name: string): Promise<ApiResponse> => httpApi.saveCurrentAsProfile(name),
  (_name: string): Promise<ApiResponse> => Promise.resolve({ status: 'error', error: 'Not supported in pywebview mode' }),
);

/* 会话清点这三条都直接问本机 tmux，桌面壳（pywebview）里没有这条服务：返回空清单
   而不是抛错——「一个都没有」是个合法答案，弹一个红框不是。 */
export const getTmuxSessions = withMode(
  (excerptChars?: number) => httpApi.getTmuxSessions(excerptChars),
  (_excerptChars?: number) =>
    Promise.resolve({
      sessions: [],
      total: 0,
      total_memory_mb: 0,
      cleanup_idle_hours: 1,
    }),
);

export const closeTmuxSessions = withMode(
  (names: string[]) => httpApi.closeTmuxSessions(names),
  (_names: string[]) => Promise.resolve({ results: [], closed: 0, failed: 0 }),
);

export const setTmuxCleanupThreshold = withMode(
  (hours: number) => httpApi.setTmuxCleanupThreshold(hours),
  (hours: number) =>
    Promise.resolve({
      sessions: [],
      total: 0,
      total_memory_mb: 0,
      cleanup_idle_hours: hours,
    }),
);

export const getTmuxWaiting = withMode(
  () => httpApi.getTmuxWaiting(),
  () => Promise.resolve({ sessions: [] }),
);

export const getTmuxSessionCount = withMode(
  () => httpApi.getTmuxSessionCount(),
  () => Promise.resolve({ total: 0, total_memory_mb: 0 }),
);

/* 环境仪表盘同样只有 HTTP 服务这一条路：桌面壳里返回空表，界面按「问不到」画，
   不弹错。 */
export const getEnvironment = withMode(
  (refresh?: boolean) => httpApi.getEnvironment(refresh),
  (_refresh?: boolean) =>
    Promise.resolve({ items: [], os: '', frago_source: 'unknown', checked_at: null }),
);

/* 升级要派 agent，只有 HTTP 服务这一条路。桌面壳里当作没接受，界面照常显示表格。 */
const IDLE_UPGRADE = {
  accepted: false,
  running: false,
  order: [] as string[],
  items: {},
  started_at: null,
  finished_at: null,
};

export const startEnvironmentUpgrade = withMode(
  (ids: string[]) => httpApi.startEnvironmentUpgrade(ids),
  (_ids: string[]) => Promise.resolve(IDLE_UPGRADE),
);

export const getEnvironmentUpgradeStatus = withMode(
  () => httpApi.getEnvironmentUpgradeStatus(),
  () => Promise.resolve(IDLE_UPGRADE),
);

// ============================================================
// 会话页标注 — 引用与暂存
// ============================================================

export type {
  WorkbenchMark,
  WorkbenchMarkKind,
  SessionMarks,
  FileAnnotation,
  SessionFileAnnotations,
} from './client';

// 标注存在会话备份目录里，只有服务端读写得到。桌面壳那一路没有桥，把取不到说出来。
const MARKS_UNAVAILABLE = 'Session marks API not available in pywebview mode';

export const getSessionMarks = withMode(
  (sessionId: string): Promise<httpApi.SessionMarks> => httpApi.getSessionMarks(sessionId),
  (_sessionId: string): Promise<httpApi.SessionMarks> =>
    Promise.reject(new Error(MARKS_UNAVAILABLE)),
);

export const putSessionMarks = withMode(
  (sessionId: string, marks: httpApi.SessionMarks): Promise<httpApi.SessionMarks> =>
    httpApi.putSessionMarks(sessionId, marks),
  (_sessionId: string, _marks: httpApi.SessionMarks): Promise<httpApi.SessionMarks> =>
    Promise.reject(new Error(MARKS_UNAVAILABLE)),
);

export const getSessionFileAnnotations = withMode(
  (sessionId: string): Promise<httpApi.SessionFileAnnotations> =>
    httpApi.getSessionFileAnnotations(sessionId),
  (_sessionId: string): Promise<httpApi.SessionFileAnnotations> =>
    Promise.reject(new Error(MARKS_UNAVAILABLE)),
);

export const putSessionFileAnnotations = withMode(
  (
    sessionId: string,
    payload: httpApi.SessionFileAnnotations
  ): Promise<httpApi.SessionFileAnnotations> =>
    httpApi.putSessionFileAnnotations(sessionId, payload),
  (
    _sessionId: string,
    _payload: httpApi.SessionFileAnnotations
  ): Promise<httpApi.SessionFileAnnotations> =>
    Promise.reject(new Error(MARKS_UNAVAILABLE)),
);

// ============================================================
// 会话分支
// ============================================================

export type { BranchRequest, BranchLaunch, BranchCloseBy, BranchCloseResult } from './client';

// 起会话、记关系账都在服务端，桌面壳那一路没有桥，把做不到说出来。
const BRANCH_UNAVAILABLE = 'Session branch API not available in pywebview mode';

export const startBranch = withMode(
  (sessionId: string, body: httpApi.BranchRequest): Promise<httpApi.BranchLaunch> =>
    httpApi.startBranch(sessionId, body),
  (_sessionId: string, _body: httpApi.BranchRequest): Promise<httpApi.BranchLaunch> =>
    Promise.reject(new Error(BRANCH_UNAVAILABLE)),
);

export const closeBranch = withMode(
  (parentId: string, childId: string, by: httpApi.BranchCloseBy): Promise<httpApi.BranchCloseResult> =>
    httpApi.closeBranch(parentId, childId, by),
  (_parentId: string, _childId: string, _by: httpApi.BranchCloseBy): Promise<httpApi.BranchCloseResult> =>
    Promise.reject(new Error(BRANCH_UNAVAILABLE)),
);

// ============================================================
// 会话里动过哪些文件
// ============================================================

export type {
  SessionFileRow,
  SessionFileAction,
  SessionFileContent,
  SessionFileDiff,
  SessionFileWriteResult,
  FileDiffCell,
  FileDiffBefore,
  FileListing,
  FileEntry,
  ViewerPrep,
  PathProbe,
} from './client';

export { rawFileUrl, absoluteUrl } from './client';

// ============================================================
// 文件浏览器
// ============================================================

/**
 * 列目录与把文件交给 viewer 都在服务端做，桌面壳那一路没有这两座桥，把做不到说出来。
 *
 * `rawFileUrl` 不走这里：它只拼一个地址，图片、视频那些标签自己会去取，两边都成立。
 */
const FILE_BROWSER_UNAVAILABLE = 'File browser API not available in pywebview mode';

export const listDirectory = withMode(
  (path?: string): Promise<httpApi.FileListing> => httpApi.listDirectory(path),
  (_path?: string): Promise<httpApi.FileListing> =>
    Promise.reject(new Error(FILE_BROWSER_UNAVAILABLE)),
);

export const prepareFileView = withMode(
  (path: string): Promise<httpApi.ViewerPrep> => httpApi.prepareFileView(path),
  (_path: string): Promise<httpApi.ViewerPrep> =>
    Promise.reject(new Error(FILE_BROWSER_UNAVAILABLE)),
);

export const probeSessionPath = withMode(
  (sessionId: string, path: string): Promise<httpApi.PathProbe> =>
    httpApi.probeSessionPath(sessionId, path),
  (_sessionId: string, _path: string): Promise<httpApi.PathProbe> =>
    Promise.reject(new Error(SESSION_FILES_UNAVAILABLE)),
);

export const revealPath = withMode(
  (path: string): Promise<{ status: string; opened: string }> => httpApi.revealPath(path),
  (_path: string): Promise<{ status: string; opened: string }> =>
    Promise.reject(new Error(FILE_BROWSER_UNAVAILABLE)),
);

// 读记录、开本机目录都在服务端，桌面壳那一路没有桥，把做不到说出来。
const SESSION_FILES_UNAVAILABLE = 'Session files API not available in pywebview mode';

export const getSessionFiles = withMode(
  (sessionId: string): Promise<httpApi.SessionFileRow[]> => httpApi.getSessionFiles(sessionId),
  (_sessionId: string): Promise<httpApi.SessionFileRow[]> =>
    Promise.reject(new Error(SESSION_FILES_UNAVAILABLE)),
);

export const getSessionFileContent = withMode(
  (sessionId: string, path: string, scope?: 'touched' | 'cited'): Promise<httpApi.SessionFileContent> =>
    httpApi.getSessionFileContent(sessionId, path, scope),
  (
    _sessionId: string,
    _path: string,
    _scope?: 'touched' | 'cited'
  ): Promise<httpApi.SessionFileContent> =>
    Promise.reject(new Error(SESSION_FILES_UNAVAILABLE)),
);

export const getSessionFileDiff = withMode(
  (sessionId: string, path: string): Promise<httpApi.SessionFileDiff> =>
    httpApi.getSessionFileDiff(sessionId, path),
  (_sessionId: string, _path: string): Promise<httpApi.SessionFileDiff> =>
    Promise.reject(new Error(SESSION_FILES_UNAVAILABLE)),
);

export const putSessionFileContent = withMode(
  (sessionId: string, path: string, text: string): Promise<httpApi.SessionFileWriteResult> =>
    httpApi.putSessionFileContent(sessionId, path, text),
  (_sessionId: string, _path: string, _text: string): Promise<httpApi.SessionFileWriteResult> =>
    Promise.reject(new Error(SESSION_FILES_UNAVAILABLE)),
);

export const revealSessionPath = withMode(
  (sessionId: string, path: string): Promise<{ status: string; opened: string }> =>
    httpApi.revealSessionPath(sessionId, path),
  (_sessionId: string, _path: string): Promise<{ status: string; opened: string }> =>
    Promise.reject(new Error(SESSION_FILES_UNAVAILABLE)),
);

// ============================================================
// 会话标题（人类原地修改 & CoreAgent 单轮生成）
// ============================================================

export type { SessionTitleResult } from './client';

const SESSION_TITLE_UNAVAILABLE = 'Session title API not available in pywebview mode';

export const updateSessionTitle = withMode(
  (sessionId: string, title: string): Promise<httpApi.SessionTitleResult> =>
    httpApi.updateSessionTitle(sessionId, title),
  (_sessionId: string, _title: string): Promise<httpApi.SessionTitleResult> =>
    Promise.reject(new Error(SESSION_TITLE_UNAVAILABLE)),
);

export const generateSessionTitle = withMode(
  (sessionId: string): Promise<httpApi.SessionTitleResult> =>
    httpApi.generateSessionTitle(sessionId),
  (_sessionId: string): Promise<httpApi.SessionTitleResult> =>
    Promise.reject(new Error(SESSION_TITLE_UNAVAILABLE)),
);

// ============================================================
// 会话终端视图（Terminal View）
// ============================================================

export type { SessionTerminalSnapshot } from './client';

export const getSessionTerminal = withMode(
  (sessionId: string, lines?: number): Promise<httpApi.SessionTerminalSnapshot> =>
    httpApi.getSessionTerminal(sessionId, lines),
  (sessionId: string, _lines?: number): Promise<httpApi.SessionTerminalSnapshot> =>
    Promise.resolve({
      session_id: sessionId,
      alive: false,
      tmux_name: null,
      pane_command: null,
      client_alive: null,
      busy: false,
      memory_mb: 0,
      source: 'none',
      content: '',
    }),
);

// ============================================================
// 统一待拍板收件箱（Decision Inbox）
// ============================================================

export type {
  DecisionInboxActionType,
  DecisionInboxCounts,
  DecisionInboxItem,
  DecisionInboxListResponse,
  DecisionInboxMutationResponse,
  DecisionInboxOption,
  DecisionInboxRisk,
  DecisionInboxSource,
  DecisionInboxStatus,
  RejectDecisionRequest,
  ResolveDecisionRequest,
} from './client';

const DECISION_INBOX_UNAVAILABLE = 'Decision inbox API not available in pywebview mode';

export const getDecisionInbox = withMode(
  (params?: { status?: 'all' | 'pending' | 'snoozed'; source?: 'all' | 'schedule' | 'session' }) =>
    httpApi.getDecisionInbox(params),
  async (_params?: {
    status?: 'all' | 'pending' | 'snoozed';
    source?: 'all' | 'schedule' | 'session';
  }): Promise<httpApi.DecisionInboxListResponse> => ({
    items: [],
    counts: { pending: 0, schedule: 0, session: 0, snoozed: 0 },
  }),
);

export const resolveDecisionItem = withMode(
  (proposalId: string, body?: httpApi.ResolveDecisionRequest) =>
    httpApi.resolveDecisionItem(proposalId, body),
  (_proposalId: string, _body?: httpApi.ResolveDecisionRequest) =>
    Promise.reject(new Error(DECISION_INBOX_UNAVAILABLE)),
);

export const rejectDecisionItem = withMode(
  (proposalId: string, body?: httpApi.RejectDecisionRequest) =>
    httpApi.rejectDecisionItem(proposalId, body),
  (_proposalId: string, _body?: httpApi.RejectDecisionRequest) =>
    Promise.reject(new Error(DECISION_INBOX_UNAVAILABLE)),
);

export const snoozeDecisionItem = withMode(
  (proposalId: string) => httpApi.snoozeDecisionItem(proposalId),
  (_proposalId: string) => Promise.reject(new Error(DECISION_INBOX_UNAVAILABLE)),
);

export const unsnoozeDecisionItem = withMode(
  (proposalId: string) => httpApi.unsnoozeDecisionItem(proposalId),
  (_proposalId: string) => Promise.reject(new Error(DECISION_INBOX_UNAVAILABLE)),
);

export const undoDecisionItem = withMode(
  (proposalId: string) => httpApi.undoDecisionItem(proposalId),
  (_proposalId: string) => Promise.reject(new Error(DECISION_INBOX_UNAVAILABLE)),
);

// ============================================================
// 模型与效能比中心（Harness 订阅实探 + 每日模型排名）
// ============================================================

export type {
  HarnessSubscriptionStatus,
  HarnessSubscriptionCapability,
  HarnessQuotaGroup,
  HarnessSubscriptionSummary,
  HarnessSubscriptionItem,
  HarnessSubscriptionsResponse,
  RefreshHarnessSubscriptionsRequest,
  ModelRankingSourceKind,
  ModelRankingHealthStatus,
  ModelRankingScene,
  ModelCapabilityBreakdown,
  ModelRankingItem,
  ModelRankingUnavailableItem,
  ModelRankingSummary,
  ModelRankingRecommendations,
  ModelRankingsResponse,
  RefreshModelRankingsRequest,
  ModelRankingRefreshResponse,
  ModelRankingStatusResponse,
} from '@/types/api';

const EMPTY_HARNESS_SUBSCRIPTIONS: import('@/types/api').HarnessSubscriptionsResponse = {
  server_boot_id: null,
  probe_rev: 0,
  probing: false,
  snapshot_at: null,
  never_probed: true,
  harnesses: [],
};

const EMPTY_MODEL_RANKINGS: import('@/types/api').ModelRankingsResponse = {
  server_boot_id: null,
  ranking_rev: 0,
  schema_version: '1.0',
  snapshot_date: null,
  generated_at: null,
  status: 'never',
  stale: false,
  refreshing: false,
  next_scheduled_at: null,
  schedule_id: null,
  summary: {
    total_candidates: 0,
    verified_count: 0,
    degraded_count: 0,
    unreachable_count: 0,
    subscribed_harnesses: [],
    profile_count: 0,
  },
  recommendations: {
    best_efficiency: null,
    fastest_lookup: null,
    strongest_reasoning: null,
    long_context: null,
  },
  items: [],
  unavailable_items: [],
};

export const getHarnessSubscriptions = withMode(
  () => httpApi.getHarnessSubscriptions(),
  () => Promise.resolve(EMPTY_HARNESS_SUBSCRIPTIONS),
);

export const refreshHarnessSubscriptions = withMode(
  (payload?: import('@/types/api').RefreshHarnessSubscriptionsRequest) =>
    httpApi.refreshHarnessSubscriptions(payload),
  () => Promise.resolve(EMPTY_HARNESS_SUBSCRIPTIONS),
);

export const getModelRankings = withMode(
  (params?: { scene?: string; source?: string; harness?: string }) =>
    httpApi.getModelRankings(params),
  () => Promise.resolve(EMPTY_MODEL_RANKINGS),
);

export const refreshModelRankings = withMode(
  (payload?: import('@/types/api').RefreshModelRankingsRequest) =>
    httpApi.refreshModelRankings(payload),
  () => Promise.resolve({ status: 'idle', already_running: false }),
);

export const getModelRankingStatus = withMode(
  () => httpApi.getModelRankingStatus(),
  () => Promise.resolve({ status: 'idle' }),
);



