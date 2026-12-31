/**
 * HTTP API Client for Frago Web Service
 *
 * Provides fetch-based API calls to the FastAPI backend.
 * This replaces pywebview.api when running in web service mode.
 *
 * Type definitions live in `@/types/api`; they are imported here for use in
 * the HTTP signatures and re-exported to preserve the existing import contract
 * (callers do `import type { ... } from '@/api/client'` and via the `api` barrel).
 */

import { useConnectionStore } from './connection';

import type {
  ServerInfo,
  ServerStatus,
  RecipeItem,
  RecipeFolder,
  RecipeFoldersPayload,
  TaskItem,
  TaskStep,
  ToolUsageStat,
  TaskSummary,
  TaskDetail,
  TaskListResponse,
  TaskStepsResponse,
  UserConfig,
  DirectoryListing,
  SystemDirectories,
  GenerateTitleResponse,
  AgentAttachedStartResponse,
  AgentAttachedInfo,
  SkillItem,
  EmployeeItem,
  GhCliStatus,
  AutoInitState,
  AutoInitStatus,
  PendingFile,
  AreaCount,
  LastCommit,
  DataRepoStatus,
  ExcludedCategory,
  IncludedArea,
  DataRepoPolicy,
  SyncTask,
  SyncStartResult,
  SyncRunStatus,
  SyncPrompt,
  APIEndpointConfig,
  MainConfig,
  ApiResponse,
  APIEndpointRequest,
  AuthUpdateRequest,
  AgentCoreSettings,
  RecipeSecretsFieldHttp,
  RecipeSecretsResponseHttp,
  VSCodeStatus,
  RunningTaskSummary,
  RecentTaskSummary,
  QuickRecipeItem,
  DashboardResourceCounts,
  DashboardStatus,
  DashboardData,
  DependencyStatus,
  InitStatus,
  DependencyCheckResult,
  InstallResultSummary,
  ResourceInstallResult,
  DependencyInstallResult,
  InitCompleteResult,
  CommunityRecipeItem,
  CommunityRecipeInstallResponse,
  ProjectInfo,
  ProjectDetail,
  FileInfo,
  FileOperationResponse,
  OfficialSyncStatus,
  OfficialSyncResourceResult,
  OfficialSyncResult,
  UpdateStatus,
  StarredStatus,
  StarResult,
  EndpointPreset,
  EndpointPresetListResponse,
  AgyContextWindowTier,
  ProfileItem,
  ProfileListResponse,
  ConnectionsResponse,
  ConnectionKind,
  ConnectionRole,
  RoleBinding,
  VendorCore,
  BindHarnessOptions,
  HarnessBinding,
  HarnessModelsResponse,
  HarnessNativeModelOption,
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
  ClearQuotaSignalsRequest,
  ClearQuotaSignalsResponse,
  ModelRankingRefreshResponse,
  ModelRankingStatusResponse,
  AgentDefaultsResponse,
  ActivationTarget,
  ActivationTargetListResponse,
  CreateProfileRequest,
  UpdateProfileRequest,
  GuideCategory,
  GuideChapter,
  GuideMeta,
  GuideTocItem,
  GuideContent,
  GuideSearchMatch,
  GuideSearchResult,
  GuideSearchResponse,
  TaskIngestionChannel,
  TaskIngestionGetResponse,
  TaskIngestionPutResponse,
  ClaudeSessionHuman,
  ClaudeSessionItem,
  ClaudeSessionsResponse,
  ClaudeSessionBlock,
  ClaudeSessionMessage,
  ClaudeSessionDetail,
  PaSessionItem,
  PaSessionsResponse,
  PaSessionSendResponse,
  TokenCalendarResponse,
  TokenDayBucket,
  ClaudeUsage,
  ClaudeUsageBucket,
  TmuxSessionsResponse,
  TmuxSessionsCount,
  TmuxWaitingResponse,
  CloseTmuxSessionsResponse,
  EnvironmentResponse,
  EnvironmentUpgradeResponse,
  WorkbenchMark,
  WorkbenchMarkKind,
  SessionMarks,
  FileAnnotation,
  SessionFileAnnotations,
  BranchRequest,
  BranchLaunch,
  BranchCloseBy,
  BranchCloseResult,
  SessionFileRow,
  SessionFileContent,
  SessionFileAction,
  SessionFileDiff,
  SessionFileWriteResult,
  FileDiffCell,
  FileDiffBefore,
  FileEntry,
  FileListing,
  ViewerPrep,
  PathProbe,
  DesktopNarrationMode,
  DesktopNarrationModeResponse,
} from '@/types/api';

export type {
  ServerInfo,
  ServerStatus,
  RecipeItem,
  RecipeFolder,
  RecipeFoldersPayload,
  TaskItem,
  TaskStep,
  ToolUsageStat,
  TaskSummary,
  TaskDetail,
  TaskListResponse,
  TaskStepsResponse,
  UserConfig,
  DirectoryListing,
  SystemDirectories,
  GenerateTitleResponse,
  AgentAttachedStartResponse,
  AgentAttachedInfo,
  SkillItem,
  EmployeeItem,
  GhCliStatus,
  AutoInitState,
  AutoInitStatus,
  PendingFile,
  AreaCount,
  LastCommit,
  DataRepoStatus,
  ExcludedCategory,
  IncludedArea,
  DataRepoPolicy,
  SyncTask,
  SyncStartResult,
  SyncRunStatus,
  SyncPrompt,
  APIEndpointConfig,
  MainConfig,
  ApiResponse,
  APIEndpointRequest,
  AuthUpdateRequest,
  AgentCoreSettings,
  RecipeSecretsFieldHttp,
  RecipeSecretsResponseHttp,
  VSCodeStatus,
  RunningTaskSummary,
  RecentTaskSummary,
  QuickRecipeItem,
  DashboardResourceCounts,
  DashboardStatus,
  DashboardData,
  DependencyStatus,
  InitStatus,
  DependencyCheckResult,
  InstallResultSummary,
  ResourceInstallResult,
  DependencyInstallResult,
  InitCompleteResult,
  CommunityRecipeItem,
  CommunityRecipeInstallResponse,
  ProjectInfo,
  ProjectDetail,
  FileInfo,
  FileOperationResponse,
  OfficialSyncStatus,
  OfficialSyncResourceResult,
  OfficialSyncResult,
  UpdateStatus,
  StarredStatus,
  StarResult,
  EndpointPreset,
  EndpointPresetListResponse,
  AgyContextWindowTier,
  ProfileItem,
  ProfileListResponse,
  ConnectionsResponse,
  ConnectionKind,
  ConnectionRole,
  RoleBinding,
  VendorCore,
  BindHarnessOptions,
  HarnessBinding,
  HarnessModelsResponse,
  HarnessNativeModelOption,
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
  ClearQuotaSignalsRequest,
  ClearQuotaSignalsResponse,
  ModelRankingRefreshResponse,
  ModelRankingStatusResponse,
  AgentDefaultsResponse,
  ActivationTarget,
  ActivationTargetListResponse,
  CreateProfileRequest,
  UpdateProfileRequest,
  GuideCategory,
  GuideChapter,
  GuideMeta,
  GuideTocItem,
  GuideContent,
  GuideSearchMatch,
  GuideSearchResult,
  GuideSearchResponse,
  TaskIngestionChannel,
  TaskIngestionGetResponse,
  TaskIngestionPutResponse,
  ClaudeSessionHuman,
  ClaudeSessionItem,
  ClaudeSessionsResponse,
  ClaudeSessionBlock,
  ClaudeSessionMessage,
  ClaudeSessionDetail,
  PaSessionItem,
  PaSessionsResponse,
  PaSessionSendResponse,
  TokenCalendarResponse,
  TokenDayBucket,
  ClaudeUsage,
  ClaudeUsageBucket,
  WorkbenchMark,
  WorkbenchMarkKind,
  SessionMarks,
  FileAnnotation,
  SessionFileAnnotations,
  BranchRequest,
  BranchLaunch,
  BranchCloseBy,
  BranchCloseResult,
  SessionFileRow,
  SessionFileAction,
  SessionFileContent,
  SessionFileDiff,
  SessionFileWriteResult,
  FileDiffCell,
  FileDiffBefore,
  FileEntry,
  FileListing,
  ViewerPrep,
  PathProbe,
  DesktopNarrationMode,
  DesktopNarrationModeResponse,
};

// API base URL - defaults to same origin in production, configurable for dev
const API_BASE_URL = import.meta.env.VITE_API_URL || '';

/**
 * Structured HTTP error preserving response status code while staying
 * backwards-compatible with plain `Error`.
 */
export class HttpApiError extends Error {
  readonly status: number;
  readonly statusText: string;
  readonly detail?: string;

  constructor(status: number, statusText: string, detail?: string) {
    super(detail || `HTTP ${status}: ${statusText}`);
    this.name = 'HttpApiError';
    this.status = status;
    this.statusText = statusText;
    this.detail = detail;
  }
}

/**
 * HTTP client wrapper with error handling
 */
async function fetchApi<T>(
  endpoint: string,
  options: RequestInit = {}
): Promise<T> {
  const url = `${API_BASE_URL}/api${endpoint}`;

  const response = await fetch(url, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...options.headers,
    },
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    const detail =
      typeof errorData?.detail === 'string' && errorData.detail.trim()
        ? errorData.detail
        : undefined;
    throw new HttpApiError(response.status, response.statusText, detail);
  }

  return response.json();
}

// ============================================================
// System API
// ============================================================

export async function getServerStatus(): Promise<ServerStatus> {
  return fetchApi<ServerStatus>('/status');
}

export async function getServerInfo(): Promise<ServerInfo> {
  return fetchApi<ServerInfo>('/info');
}

export async function getSystemDirectories(): Promise<SystemDirectories> {
  return fetchApi<SystemDirectories>('/system/directories');
}

/**
 * 一层一层翻目录，挑工作目录用。留空从家目录起。
 *
 * 路径走不通时服务端会把人放回家目录，而不是抛错——挑目录的人打错一个字就看到一句
 * 报错、清单整个消失，还不如把他放回一个一定走得通的地方。
 */
export async function browseDirectories(path = ''): Promise<DirectoryListing> {
  const query = path ? `?path=${encodeURIComponent(path)}` : '';
  return fetchApi<DirectoryListing>(`/system/directories/browse${query}`);
}

// ============================================================
// Recipes API
// ============================================================

export async function getRecipes(): Promise<RecipeItem[]> {
  return fetchApi<RecipeItem[]>('/recipes');
}

export async function getRecipe(
  name: string,
  options?: { signal?: AbortSignal }
): Promise<RecipeItem> {
  return options?.signal
    ? fetchApi<RecipeItem>(`/recipes/${encodeURIComponent(name)}`, { signal: options.signal })
    : fetchApi<RecipeItem>(`/recipes/${encodeURIComponent(name)}`);
}

// ── 文件夹 ──────────────────────────────────────────────────────────────
//
// 每一条写操作都回整张表：摆图标这件事一次动好几处（从原文件夹拿出来、放进新的、
// 顺序跟着变），各自回各自那一块的话，界面得自己把几块拼回去，拼错了就是图标凭空
// 多一个少一个。整张回来最省事，表也就几十行。

export async function getRecipeFolders(): Promise<RecipeFoldersPayload> {
  return fetchApi<RecipeFoldersPayload>('/recipes/folders');
}

export async function createRecipeFolder(body: {
  id: string;
  name_zh?: string;
  name_en?: string;
  icon?: string;
  recipes?: string[];
}): Promise<RecipeFoldersPayload> {
  return fetchApi<RecipeFoldersPayload>('/recipes/folders', {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export async function updateRecipeFolder(
  id: string,
  body: { name_zh?: string; name_en?: string; icon?: string; position?: number },
): Promise<RecipeFoldersPayload> {
  return fetchApi<RecipeFoldersPayload>(`/recipes/folders/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify(body),
  });
}

export async function deleteRecipeFolder(id: string): Promise<RecipeFoldersPayload> {
  return fetchApi<RecipeFoldersPayload>(`/recipes/folders/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
}

/** 把几张配方放进 `folder`，`null` 表示拿出来回到未分类。 */
export async function assignRecipeFolder(
  recipes: string[],
  folder: string | null,
): Promise<RecipeFoldersPayload> {
  return fetchApi<RecipeFoldersPayload>('/recipes/folders/assign', {
    method: 'POST',
    body: JSON.stringify({ recipes, folder }),
  });
}

/** 配方页面的地址。开发模式下接口在另一个端口，页面也得跟着去那边取。 */
export function recipeAppUrl(name: string, slot?: string | null): string {
  const base = `${API_BASE_URL}/app/${encodeURIComponent(name)}/`;
  return slot && slot && slot !== 'default' ? `${base}?key=${encodeURIComponent(slot)}` : base;
}

/** 虚拟桌面（agent_os）的嵌入地址。默认开启 userInput=true；仅在显式指定会话时携带 session 参数。 */
export function desktopAppUrl(sessionId?: string | null): string {
  const base = `${API_BASE_URL}/app/agent_os/`;
  return sessionId
    ? `${base}?userInput=true&session=${encodeURIComponent(sessionId)}`
    : `${base}?userInput=true`;
}

/** 查询当前后端 desktop-operator 最近活跃的桌面会话（供刷新后恢复展示）。 */
export async function getActiveDesktopSession(): Promise<{
  session_id: string | null;
  employee: string;
  restored: boolean;
}> {
  return fetchApi('/workbench/desktop-voice/active-session');
}

/** 告诉服务端：它推过来的那个「打开配方页面」这边已经打开了。 */
export async function ackRecipeAppShow(requestId: string): Promise<void> {
  await fetchApi(`/recipe-apps/ack/${encodeURIComponent(requestId)}`, { method: 'POST' });
}

export async function runRecipe(
  name: string,
  params?: Record<string, unknown>,
  timeout?: number,
): Promise<TaskItem> {
  return fetchApi<TaskItem>(`/recipes/${encodeURIComponent(name)}/run`, {
    method: 'POST',
    body: JSON.stringify({ params, timeout }),
  });
}

export async function runRecipeAsync(
  name: string,
  params?: Record<string, unknown>,
  timeout?: number,
): Promise<{ execution_id: string; status: string; poll_url: string }> {
  return fetchApi(`/recipes/${encodeURIComponent(name)}/run-async`, {
    method: 'POST',
    body: JSON.stringify({ params, timeout }),
  });
}

/** 一次运行现在的样子：状态，以及跑完之后配方交回来的结果。 */
export interface RecipeExecution {
  id: string;
  status: string;
  data?: unknown;
  error?: { message?: string } | string | null;
}

export async function getExecution(executionId: string): Promise<RecipeExecution> {
  return fetchApi<RecipeExecution>(`/executions/${encodeURIComponent(executionId)}`);
}

/**
 * 在图形界面里创建配方：起一场「导演」会话，回的地址指向虚拟桌面（带人类输入行）。
 * 人在那扇窗口里看着 worker 在终端里写配方、页面在浏览器窗口里长出来，中途还能追加需求。
 */
export async function forgeRecipe(body: {
  requirement: string;
  page: boolean;
  name?: string;
}): Promise<{ session_id: string; desktop_url: string; recipe_name: string | null }> {
  return fetchApi('/recipes/forge', {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

// ============================================================
// Tasks API
// ============================================================

export async function getTasks(options?: {
  status?: string;
  limit?: number;
  offset?: number;
}): Promise<TaskListResponse> {
  const params = new URLSearchParams();
  if (options?.status) params.set('status', options.status);
  if (options?.limit) params.set('limit', String(options.limit));
  if (options?.offset) params.set('offset', String(options.offset));

  const query = params.toString();
  return fetchApi<TaskListResponse>(`/tasks${query ? `?${query}` : ''}`);
}

export async function getTask(taskId: string): Promise<TaskDetail> {
  return fetchApi<TaskDetail>(`/tasks/${encodeURIComponent(taskId)}`);
}

export async function generateTaskTitle(taskId: string): Promise<GenerateTitleResponse> {
  return fetchApi<GenerateTitleResponse>(
    `/tasks/${encodeURIComponent(taskId)}/generate-title`,
    { method: 'POST' }
  );
}

export async function getTaskSteps(
  taskId: string,
  options?: { limit?: number; offset?: number }
): Promise<TaskStepsResponse> {
  const params = new URLSearchParams();
  if (options?.limit) params.set('limit', String(options.limit));
  if (options?.offset) params.set('offset', String(options.offset));

  const query = params.toString();
  return fetchApi<TaskStepsResponse>(
    `/tasks/${encodeURIComponent(taskId)}/steps${query ? `?${query}` : ''}`
  );
}

// ============================================================
// Agent API
// ============================================================

export async function startAgent(
  prompt: string,
  projectPath?: string
): Promise<TaskItem> {
  return fetchApi<TaskItem>('/agent', {
    method: 'POST',
    body: JSON.stringify({ prompt, project_path: projectPath }),
  });
}

// ============================================================
// Agent Attached API (real-time streaming mode)
// ============================================================

export async function startAgentAttached(
  prompt: string,
  projectPath?: string
): Promise<AgentAttachedStartResponse> {
  return fetchApi<AgentAttachedStartResponse>('/agent/attached', {
    method: 'POST',
    body: JSON.stringify({ prompt, project_path: projectPath }),
  });
}

export async function sendAgentAttachedMessage(
  internalId: string,
  prompt: string
): Promise<{ status: string }> {
  return fetchApi<{ status: string }>(`/agent/attached/${internalId}/message`, {
    method: 'POST',
    body: JSON.stringify({ prompt }),
  });
}

export async function stopAgentAttached(
  internalId: string
): Promise<{ status: string }> {
  return fetchApi<{ status: string }>(`/agent/attached/${internalId}/stop`, {
    method: 'POST',
  });
}

export async function getAgentAttachedInfo(
  internalId: string
): Promise<AgentAttachedInfo> {
  return fetchApi<AgentAttachedInfo>(`/agent/attached/${internalId}/info`);
}

// ============================================================
// Config API
// ============================================================

export async function getConfig(): Promise<UserConfig> {
  return fetchApi<UserConfig>('/config');
}

export async function updateConfig(
  config: Partial<UserConfig>
): Promise<UserConfig> {
  return fetchApi<UserConfig>('/config', {
    method: 'PUT',
    body: JSON.stringify(config),
  });
}

// ============================================================
// Skills API
// ============================================================

export async function getSkills(): Promise<SkillItem[]> {
  return fetchApi<SkillItem[]>('/skills');
}

export async function getEmployees(): Promise<EmployeeItem[]> {
  const res = await fetchApi<{ employees?: EmployeeItem[] }>('/employees');
  return res?.employees ?? [];
}

// ============================================================
// Todos API — `frago todo` 的事务
// ============================================================

/** 一件事务。字段与 `frago todo show` 输出的 JSON 逐字对齐。 */
export interface TodoItem {
  id: string;
  title: string;
  summary: string | null;
  status: TodoStatus;
  priority: TodoPriority;
  tags: string[];
  /**
   * 分类 id，未分类为 null。可能引用了已从分类清单里删掉的 id——字段原样保留，
   * 显示和排序都按未分类算。
   */
  category: string | null;
  created: string;
  updated: string;
  done_at: string | null;
  /** 弃置的日期与理由。只有 `frago todo drop` 写得出，没弃置过的是 null。 */
  dropped_at: string | null;
  drop_reason: string | null;
  context: string | null;
  steps: string[];
  done_when: string[];
  links: string[];
  /** 这件事在哪几场会话里被谈过，早的在前——顺着 id 能回到当时的原话。 */
  sessions: string[];
}

export type TodoStatus = 'todo' | 'doing' | 'done' | 'dropped';
export type TodoPriority = 'low' | 'normal' | 'high';

export interface TodoListResponse {
  todos: TodoItem[];
  /** 每一档各有几件，外加 `all`。按状态筛选之前算，所以筛来筛去这组数不变。 */
  counts: Record<string, number>;
  /** 分类清单，按名次先后。清单里的位置就是排序时的名次，不映射到高中低。 */
  categories: TodoCategory[];
}

export interface TodoCategory {
  /** 稳定 id，事务文件里存的是它；改显示名不动它。 */
  id: string;
  name: string;
  /** 从 1 数的名次。 */
  position: number;
}

export interface TodoCategoriesResponse {
  categories: TodoCategory[];
  /** 每个分类 id 被几件事务引用（含已不在清单里的 id）。 */
  usage: Record<string, number>;
}

export interface TodoQuery {
  status?: TodoStatus;
  priority?: TodoPriority;
  tag?: string;
  /** 分类 id；`none` 为未分类。 */
  category?: string;
}

export async function getTodos(query: TodoQuery = {}): Promise<TodoListResponse> {
  const params = new URLSearchParams();
  if (query.status) params.set('status', query.status);
  if (query.priority) params.set('priority', query.priority);
  if (query.tag) params.set('tag', query.tag);
  if (query.category) params.set('category', query.category);
  const qs = params.toString();
  return fetchApi<TodoListResponse>(`/todos${qs ? `?${qs}` : ''}`);
}

export async function getTodo(todoId: string): Promise<TodoItem> {
  return fetchApi<TodoItem>(`/todos/${encodeURIComponent(todoId)}`);
}

/**
 * 整张替换分类清单，数组顺序即名次。
 *
 * 这是 config.json 里的一段配置，不是事务文件——事务本身仍只走命令行写。
 */
export async function updateTodoCategories(
  categories: { id: string; name: string }[]
): Promise<TodoCategoriesResponse> {
  return fetchApi<TodoCategoriesResponse>('/todos/categories', {
    method: 'PUT',
    body: JSON.stringify({ categories }),
  });
}

/** agent 替人建完事务之后的回话。 */
export interface TodoComposeResponse {
  /** 落到哪件事务上。agent 跑完却一件都没落下时为 null。 */
  todo_id: string | null;
  /** 新建的还是追加到已有那件上的——描述的事情已经有一条时，规矩要求它追加。 */
  created: boolean;
  /** agent 自己的说法，原样展示。 */
  message: string;
  /** 它实际敲下去的那条命令。看得见执行了什么，这个按钮才不是黑箱。 */
  command: string[] | null;
}

/**
 * 把一句话交给 agent，让它写成一件像样的事务。
 *
 * 这一路会真的起一个模型跑几轮，十几秒是常态——调用方必须有等待态。
 */
export async function composeTodo(description: string): Promise<TodoComposeResponse> {
  return fetchApi<TodoComposeResponse>('/todos', {
    method: 'POST',
    body: JSON.stringify({ description }),
  });
}

/** 弃置一件事务之后的回话。 */
export interface TodoDropResponse {
  /** 弃置之后那件事务的全貌，界面直接拿它把详情换成新的样子。 */
  todo: TodoItem;
  /** 服务端替人敲下的那条命令，摆出来给人看。 */
  command: string[];
}

/**
 * 把一件事务弃置掉：这件不做了，`reason` 说清为什么。
 *
 * 理由是必填的，而且一个字不差地记进事务文件——半年后有人翻到这条，第一个问题就是
 * 「当初为什么不做了」。服务端不写文件，它去跑 `frago todo drop`，规矩长在那条命令上：
 * 已经弃置过的不许再弃置一次，那会把当初的判断悄悄换掉。
 */
export async function dropTodo(todoId: string, reason: string): Promise<TodoDropResponse> {
  return fetchApi<TodoDropResponse>(`/todos/${encodeURIComponent(todoId)}/drop`, {
    method: 'POST',
    body: JSON.stringify({ reason }),
  });
}

// ============================================================
// Schedules API — `frago schedule` 的定时任务
// ============================================================

/** 一次执行。配方和命令型写得全；自然语言型由 PA 回填，只有时间和状态。 */
export interface ScheduleHistoryEntry {
  triggered_at: string | null;
  status: string | null;
  kind?: string | null;
  exit_code?: number | null;
  duration_ms?: number | null;
  error?: string;
  /** 这一次是人手点的「立即跑」，不是按周期触发的。 */
  manual?: boolean;
  notified?: boolean;
  notify_status?: string | null;
  notify_reason?: string | null;
  task_id?: string | null;
  /**
   * 自然语言或数字员工任务这一趟开的那场会话。会话页据此摆出整场过程——中途执行了
   * 哪些命令、哪些被拦下。命令与配方不起 agent，恒为空。
   */
  session_id?: string | null;
  /** 动态生成的会话标题（例如 `[2026-11-25 周三] stock · 每日盘前巡检`）。 */
  session_title?: string | null;
  /** CoreAgent 最后答的那句话。过长会在服务端截断。 */
  answer?: string | null;
}

/** 一条定时任务。字段取自 ~/.frago/schedules.json，外加服务端现算的 next_run_at 与 running。 */
export interface ScheduleItem {
  id: string;
  name: string;
  /** employee 为原生数字员工托管；command / recipe / prompt 为无状态执行原语。 */
  kind: 'employee' | 'command' | 'recipe' | 'prompt' | string;
  employee_id?: string | null;
  employee_title?: string | null;
  employee_kernel?: string | null;
  employee_cwd?: string | null;
  employee_missing?: boolean;
  session_title_template?: string | null;
  prompt: string | null;
  recipe: string | null;
  command: string | null;
  cwd: string | null;
  /** prompt 型：CoreAgent 读的说明书（~/.frago/coreagent/ 下的文件名）。 */
  instructions: string | null;
  /** prompt 型：只允许这些工具调用（Claude Code 权限规则写法）；空数组 = 不限制。 */
  allowed_tools: string[];
  /** prompt 型：禁止的工具调用，命中即拒，优先于允许。 */
  disallowed_tools: string[];
  params: Record<string, unknown>;
  interval_seconds: number | null;
  cron: string | null;
  overlap: string;
  timeout: number;
  start_at: string | null;
  end_at: string | null;
  enabled: boolean;
  created_at: string | null;
  last_run_at: string | null;
  last_status: string | null;
  last_success_at: string | null;
  last_session_id?: string | null;
  last_session_title?: string | null;
  last_run?: { session_id?: string | null; session_title?: string | null; [key: string]: unknown } | null;
  consecutive_failures: number;
  run_count: number;
  notify: { on: string; to: string | null; context: Record<string, unknown> };
  /** 最近 50 次，早的在前。 */
  history: ScheduleHistoryEntry[];
  /** 停用的任务为 null。 */
  next_run_at: string | null;
  /** 上一次触发还没结束。 */
  running: boolean;
}

export interface ScheduleWritePayload {
  name: string;
  kind: 'employee' | 'recipe' | 'command' | 'prompt' | string;
  employee_id?: string | null;
  session_title_template?: string | null;
  prompt?: string | null;
  recipe?: string | null;
  command?: string | null;
  cwd?: string | null;
  instructions?: string | null;
  allowed_tools?: string[];
  disallowed_tools?: string[];
  params?: Record<string, unknown>;
  interval_seconds?: number | null;
  cron?: string | null;
  overlap?: string;
  timeout?: number;
  start_at?: string | null;
  end_at?: string | null;
  notify?: { on: string; to: string | null; context?: Record<string, unknown> };
  enabled?: boolean;
}

export interface SchedulePreviewPayload {
  name: string;
  kind: string;
  employee_id?: string | null;
  session_title_template?: string | null;
  cron?: string | null;
  interval_seconds?: number | null;
  run_count?: number;
  count?: number;
}

export interface SchedulePreviewRun {
  seq: number;
  triggered_at: string;
  session_title: string;
}

export interface SchedulePreviewResponse {
  runs: SchedulePreviewRun[];
}

export interface ScheduleListResponse {
  schedules: ScheduleItem[];
  /** 调度器没在跑时，「下次运行」一条都不会兑现。 */
  scheduler_running: boolean;
}

export interface ScheduleRunResponse {
  status: string;
  id: string;
  kind: string;
  triggered_at: string;
}

export interface ScheduleComposeResponse {
  /** agent 跑完却没建出任何一条时为 null。 */
  schedule_id: string | null;
  message: string;
  /** 它实际敲下去的那条 `frago schedule add`。 */
  command: string[] | null;
}

export async function getSchedules(): Promise<ScheduleListResponse> {
  return fetchApi<ScheduleListResponse>('/schedules');
}

export async function getSchedule(id: string): Promise<ScheduleItem> {
  return fetchApi<ScheduleItem>(`/schedules/${encodeURIComponent(id)}`);
}

export async function createSchedule(payload: ScheduleWritePayload): Promise<ScheduleItem> {
  return fetchApi<ScheduleItem>('/schedules/create', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function updateSchedule(
  id: string,
  payload: ScheduleWritePayload
): Promise<ScheduleItem> {
  return fetchApi<ScheduleItem>(`/schedules/${encodeURIComponent(id)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export async function previewScheduleRuns(
  payload: SchedulePreviewPayload
): Promise<SchedulePreviewResponse> {
  return fetchApi<SchedulePreviewResponse>('/schedules/preview', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function toggleSchedule(id: string): Promise<ScheduleItem> {
  return fetchApi<ScheduleItem>(`/schedules/${encodeURIComponent(id)}/toggle`, { method: 'POST' });
}

/** 立即跑一次。接口不等执行结束，结果要靠刷新执行记录看。 */
export async function runSchedule(id: string): Promise<ScheduleRunResponse> {
  return fetchApi<ScheduleRunResponse>(`/schedules/${encodeURIComponent(id)}/run`, {
    method: 'POST',
  });
}

export async function removeSchedule(id: string): Promise<void> {
  await fetchApi<unknown>(`/schedules/${encodeURIComponent(id)}`, { method: 'DELETE' });
}

/** 把一句话交给 agent 建成定时任务。会真的起一个模型跑几轮，调用方必须有等待态。 */
export async function composeSchedule(description: string): Promise<ScheduleComposeResponse> {
  return fetchApi<ScheduleComposeResponse>('/schedules', {
    method: 'POST',
    body: JSON.stringify({ description }),
  });
}

// ============================================================
// Settings API
// ============================================================

export async function checkGhCli(force: boolean = false): Promise<GhCliStatus> {
  const query = force ? '?force=true' : '';
  return fetchApi<GhCliStatus>(`/settings/gh-cli${query}`);
}

// ---- 数据仓库 ----

export async function getDataRepoStatus(limit?: number): Promise<DataRepoStatus> {
  const query = limit === undefined ? '' : `?limit=${limit}`;
  return fetchApi<DataRepoStatus>(`/data-repo/status${query}`);
}

export async function getDataRepoAutoInit(): Promise<AutoInitStatus> {
  return fetchApi<AutoInitStatus>('/data-repo/auto-init');
}

export async function triggerDataRepoAutoInit(force: boolean = false): Promise<AutoInitStatus> {
  return fetchApi<AutoInitStatus>('/data-repo/auto-init', {
    method: 'POST',
    body: JSON.stringify({ force }),
  });
}

export async function getDataRepoPolicy(): Promise<DataRepoPolicy> {
  return fetchApi<DataRepoPolicy>('/data-repo/policy');
}

export async function getDataRepoSyncPrompt(
  mode: string,
  instruction?: string
): Promise<SyncPrompt> {
  const params = new URLSearchParams({ mode });
  if (instruction) params.set('instruction', instruction);
  return fetchApi<SyncPrompt>(`/data-repo/sync/prompt?${params.toString()}`);
}

export async function startDataRepoSync(
  mode: string,
  instruction?: string
): Promise<SyncStartResult> {
  return fetchApi<SyncStartResult>('/data-repo/sync', {
    method: 'POST',
    body: JSON.stringify({ mode, instruction: instruction ?? null }),
  });
}

export async function getDataRepoSyncStatus(): Promise<SyncRunStatus> {
  return fetchApi<SyncRunStatus>('/data-repo/sync/status');
}

export async function getMainConfig(): Promise<MainConfig> {
  return fetchApi<MainConfig>('/settings/main-config');
}

export async function updateMainConfig(updates: Partial<MainConfig>): Promise<MainConfig> {
  return fetchApi<MainConfig>('/settings/main-config', {
    method: 'PUT',
    body: JSON.stringify(updates),
  });
}

export async function updateAuth(request: AuthUpdateRequest): Promise<ApiResponse> {
  return fetchApi<ApiResponse>('/settings/update-auth', {
    method: 'POST',
    body: JSON.stringify(request),
  });
}

export async function getAgentCore(): Promise<AgentCoreSettings> {
  return fetchApi<AgentCoreSettings>('/settings/agent-core');
}

export async function updateAgentCore(agentCore: string): Promise<AgentCoreSettings> {
  return fetchApi<AgentCoreSettings>('/settings/agent-core', {
    method: 'PUT',
    body: JSON.stringify({ agent_core: agentCore }),
  });
}

export async function getRecipeSecrets(
  recipeName: string,
  options?: { signal?: AbortSignal }
): Promise<RecipeSecretsResponseHttp> {
  return options?.signal
    ? fetchApi<RecipeSecretsResponseHttp>(
        `/settings/recipe-secrets/${encodeURIComponent(recipeName)}`,
        { signal: options.signal }
      )
    : fetchApi<RecipeSecretsResponseHttp>(
        `/settings/recipe-secrets/${encodeURIComponent(recipeName)}`
      );
}

export async function updateRecipeSecrets(recipeName: string, updates: Record<string, unknown>): Promise<ApiResponse> {
  return fetchApi<ApiResponse>(`/settings/recipe-secrets/${encodeURIComponent(recipeName)}`, {
    method: 'PUT',
    body: JSON.stringify({ updates }),
  });
}

export async function openPath(path: string, reveal: boolean = false): Promise<ApiResponse> {
  return fetchApi<ApiResponse>('/settings/open-path', {
    method: 'POST',
    body: JSON.stringify({ path, reveal }),
  });
}

// ============================================================
// Prompting Capability API (static rules + LightAgent)
// ============================================================

/** Which of the four LightAgent states the backend resolved to. */
export type LightAgentStatus = 'enabled' | 'disabled' | 'not_configured' | 'no_key';

export interface HookReviewStatus {
  /** The switch as persisted in ~/.frago/config.json -> hook_review.enabled. */
  enabled: boolean;
  /** FRAGO_REVIEW=off is present in the server's environment — a session-scoped
   *  override that beats the persisted switch. */
  env_off: boolean;
  static_rules: {
    available: boolean;
    /** null when the rule set could not be counted — render "in effect" with no number. */
    count: number | null;
  };
  lightagent: {
    status: LightAgentStatus;
    profile_name: string | null;
    model: string | null;
    detail: string | null;
  };
}

export async function getHookReviewStatus(): Promise<HookReviewStatus> {
  return fetchApi<HookReviewStatus>('/settings/hook-review');
}

export async function setHookReviewEnabled(enabled: boolean): Promise<HookReviewStatus> {
  return fetchApi<HookReviewStatus>('/settings/hook-review', {
    method: 'PUT',
    body: JSON.stringify({ enabled }),
  });
}

// ============================================================
// Decision Model Configuration API
// ============================================================

export type DecisionWireMode = 'ollama' | 'decisions';

export interface DecisionModelSettings {
  configured: boolean;
  enabled: boolean;
  wire: DecisionWireMode;
  url: string | null;
  model: string;
  has_api_key: boolean;
  api_key_masked: string;
  temperature: number | null;
}

export interface DecisionModelUpdatePayload {
  enabled: boolean;
  wire: DecisionWireMode;
  url?: string | null;
  model: string;
  api_key?: string | null;
  clear_api_key?: boolean;
  temperature?: number | null;
}

export async function getDecisionModelSettings(): Promise<DecisionModelSettings> {
  return fetchApi<DecisionModelSettings>('/settings/decision-model');
}

export async function updateDecisionModelSettings(
  payload: DecisionModelUpdatePayload
): Promise<DecisionModelSettings> {
  return fetchApi<DecisionModelSettings>('/settings/decision-model', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export async function resetDecisionModelSettings(): Promise<DecisionModelSettings> {
  return fetchApi<DecisionModelSettings>('/settings/decision-model', {
    method: 'DELETE',
  });
}

// ============================================================
// CLI Agent Clients & OpenCode Background Service API
// ============================================================

export interface OpencodeServiceStatus {
  supported: boolean;
  disabled: boolean;
  config_path: string;
}

export interface CliAgentClientStatus {
  agent_type: string;
  display_name: string;
  family: string | null;
  installed: boolean;
  path: string | null;
  opencode_service: OpencodeServiceStatus | null;
}

export interface CliAgentsStatus {
  agents: CliAgentClientStatus[];
}

export async function getCliAgentsStatus(): Promise<CliAgentsStatus> {
  return fetchApi<CliAgentsStatus>('/settings/cli-agents');
}

export async function setOpencodeServiceDisabled(disabled: boolean): Promise<CliAgentsStatus> {
  return fetchApi<CliAgentsStatus>('/settings/cli-agents/opencode/service', {
    method: 'PUT',
    body: JSON.stringify({ disabled }),
  });
}

// ============================================================
// VSCode Integration API
// ============================================================

export async function checkVSCode(): Promise<VSCodeStatus> {
  return fetchApi<VSCodeStatus>('/settings/vscode-status');
}

export async function openConfigInVSCode(agentType: string): Promise<ApiResponse> {
  return fetchApi<ApiResponse>('/settings/open-in-vscode', {
    method: 'POST',
    body: JSON.stringify({ agent_type: agentType }),
  });
}

// ============================================================
// Dashboard API
// ============================================================

export async function getDashboard(): Promise<DashboardData> {
  return fetchApi<DashboardData>('/dashboard');
}

// ============================================================
// API Mode Detection
// ============================================================

/**
 * Check if running in web service mode (HTTP) vs pywebview mode
 */
export function isWebServiceMode(): boolean {
  // If pywebview API is available, we're in pywebview mode
  return !window.pywebview?.api;
}

const WAIT_FOR_API_TIMEOUT_MS = 8_000;

/**
 * Wait for API to be ready (for compatibility with pywebview pattern).
 *
 * Uses the lightweight `/api/info` endpoint (same probe as `connection.ts`) with a
 * bounded timeout so slow thread-pool endpoints like `/api/status` cannot hang initial
 * boot indefinitely. If the request times out, explicitly notifies `useConnectionStore`
 * because the connection monitor ignores `AbortError`.
 */
export async function waitForApi(): Promise<void> {
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, WAIT_FOR_API_TIMEOUT_MS);

  try {
    await fetchApi<ServerInfo>('/info', {
      signal: controller.signal,
      cache: 'no-store',
    });
  } catch {
    if (timedOut) {
      useConnectionStore.getState().reportFailure();
    }
    throw new Error('Failed to connect to Frago web service');
  } finally {
    clearTimeout(timer);
  }
}

// ============================================================
// Init API - Web-based frago initialization
// ============================================================

/**
 * Get comprehensive initialization status.
 * Returns dependency status, resource status, and auth configuration.
 */
export async function getInitStatus(): Promise<InitStatus> {
  return fetchApi<InitStatus>('/init/status');
}

/**
 * Run fresh dependency check for Node.js and Claude Code.
 */
export async function checkDependencies(): Promise<DependencyCheckResult> {
  return fetchApi<DependencyCheckResult>('/init/check-deps', { method: 'POST' });
}

/**
 * Install a specific dependency (node or claude-code).
 * Note: Node.js installation on Windows requires manual installation.
 */
export async function installDependency(name: 'node' | 'claude-code'): Promise<DependencyInstallResult> {
  return fetchApi<DependencyInstallResult>(`/init/install-dep/${name}`, { method: 'POST' });
}

/**
 * Install or update resources (commands, skills, recipes).
 */
export async function installResources(forceUpdate: boolean = false): Promise<ResourceInstallResult> {
  return fetchApi<ResourceInstallResult>('/init/install-resources', {
    method: 'POST',
    body: JSON.stringify({ force_update: forceUpdate }),
  });
}

/**
 * Mark initialization as complete.
 * The init wizard will not show again after this.
 */
export async function markInitComplete(): Promise<InitCompleteResult> {
  return fetchApi<InitCompleteResult>('/init/complete', { method: 'POST' });
}

/**
 * Reset initialization status to re-run the wizard.
 */
export async function resetInitStatus(): Promise<InitCompleteResult> {
  return fetchApi<InitCompleteResult>('/init/reset', { method: 'POST' });
}

// ============================================================
// Community Recipes API
// ============================================================

/**
 * Get all community recipes with installation status.
 */
export async function getCommunityRecipes(): Promise<CommunityRecipeItem[]> {
  return fetchApi<CommunityRecipeItem[]>('/community-recipes');
}

/**
 * Get a specific community recipe by name.
 */
export async function getCommunityRecipe(name: string): Promise<CommunityRecipeItem> {
  return fetchApi<CommunityRecipeItem>(`/community-recipes/${encodeURIComponent(name)}`);
}

/**
 * Install a community recipe.
 */
export async function installCommunityRecipe(
  name: string,
  force: boolean = false
): Promise<CommunityRecipeInstallResponse> {
  return fetchApi<CommunityRecipeInstallResponse>(
    `/community-recipes/${encodeURIComponent(name)}/install`,
    {
      method: 'POST',
      body: JSON.stringify({ force }),
    }
  );
}

/**
 * Update an installed community recipe.
 */
export async function updateCommunityRecipe(
  name: string
): Promise<CommunityRecipeInstallResponse> {
  return fetchApi<CommunityRecipeInstallResponse>(
    `/community-recipes/${encodeURIComponent(name)}/update`,
    { method: 'POST' }
  );
}

/**
 * Uninstall an installed community recipe.
 */
export async function uninstallCommunityRecipe(
  name: string
): Promise<CommunityRecipeInstallResponse> {
  return fetchApi<CommunityRecipeInstallResponse>(
    `/community-recipes/${encodeURIComponent(name)}/uninstall`,
    { method: 'POST' }
  );
}

// ============================================================================
// Project Files API
// ============================================================================

/**
 * Get list of all projects.
 */
export async function getProjects(): Promise<ProjectInfo[]> {
  return fetchApi<ProjectInfo[]>('/projects');
}

/**
 * Refresh projects cache and get updated list.
 */
export async function refreshProjects(): Promise<ProjectInfo[]> {
  return fetchApi<ProjectInfo[]>('/projects/refresh', { method: 'POST' });
}

/**
 * Get project details.
 */
export async function getProject(runId: string): Promise<ProjectDetail> {
  return fetchApi<ProjectDetail>(`/projects/${encodeURIComponent(runId)}`);
}

/**
 * List files in a project directory.
 */
export async function getProjectFiles(
  runId: string,
  path: string = ''
): Promise<FileInfo[]> {
  const params = new URLSearchParams();
  if (path) params.set('path', path);
  const query = params.toString();
  return fetchApi<FileInfo[]>(
    `/projects/${encodeURIComponent(runId)}/files${query ? `?${query}` : ''}`
  );
}

/**
 * Get file download URL.
 */
export function getFileDownloadUrl(runId: string, filePath: string): string {
  return `${API_BASE_URL}/api/projects/${encodeURIComponent(runId)}/files/${encodeURIComponent(filePath)}`;
}

/**
 * Open project or file in system file manager.
 */
export async function openProjectInFileManager(
  runId: string,
  path: string = ''
): Promise<FileOperationResponse> {
  const params = new URLSearchParams();
  if (path) params.set('path', path);
  const query = params.toString();
  return fetchApi<FileOperationResponse>(
    `/projects/${encodeURIComponent(runId)}/open${query ? `?${query}` : ''}`,
    { method: 'POST' }
  );
}

/**
 * Open file in frago view.
 */
export async function viewProjectFile(
  runId: string,
  path: string
): Promise<FileOperationResponse> {
  const params = new URLSearchParams({ path });
  return fetchApi<FileOperationResponse>(
    `/projects/${encodeURIComponent(runId)}/view?${params.toString()}`,
    { method: 'POST' }
  );
}

// ============================================================
// Official Resource Sync API
// ============================================================

/**
 * Get official resource sync status and configuration.
 */
export async function getOfficialSyncStatus(): Promise<OfficialSyncStatus> {
  return fetchApi<OfficialSyncStatus>('/settings/official-resource-sync/status');
}

/**
 * Start official resource sync from GitHub.
 */
export async function runOfficialSync(): Promise<OfficialSyncResult> {
  return fetchApi<OfficialSyncResult>('/settings/official-resource-sync/run', {
    method: 'POST',
  });
}

/**
 * Get the result of the current or last official sync operation.
 */
export async function getOfficialSyncResult(): Promise<OfficialSyncResult> {
  return fetchApi<OfficialSyncResult>('/settings/official-resource-sync/result');
}

/**
 * Enable or disable auto-sync on startup.
 */
export async function setOfficialSyncEnabled(enabled: boolean): Promise<ApiResponse> {
  return fetchApi<ApiResponse>('/settings/official-resource-sync/enable', {
    method: 'PUT',
    body: JSON.stringify({ enabled }),
  });
}

// ============================================================
// Self-Update API
// ============================================================

/**
 * Start self-update process.
 * Initiates `uv tool upgrade frago-cli` and restarts the server.
 */
export async function startSelfUpdate(): Promise<UpdateStatus> {
  return fetchApi<UpdateStatus>('/settings/self-update', { method: 'POST' });
}

/**
 * Get current self-update status.
 */
export async function getSelfUpdateStatus(): Promise<UpdateStatus> {
  return fetchApi<UpdateStatus>('/settings/self-update/status');
}

// ============================================================
// GitHub Star API
// ============================================================

/**
 * Check if user has starred the frago repository.
 */
export async function checkGitHubStarred(): Promise<StarredStatus> {
  return fetchApi<StarredStatus>('/github/starred');
}

/**
 * Star or unstar the frago repository.
 */
export async function toggleGitHubStar(star: boolean): Promise<StarResult> {
  return fetchApi<StarResult>('/github/star', {
    method: 'POST',
    body: JSON.stringify({ star }),
  });
}

// ============================================================
// API Profile Management
// ============================================================

/** The built-in endpoint table. Single source of truth lives in the backend. */
export async function getEndpointPresets(): Promise<EndpointPresetListResponse> {
  return fetchApi<EndpointPresetListResponse>('/settings/endpoint-presets');
}

export async function getProfiles(): Promise<ProfileListResponse> {
  return fetchApi<ProfileListResponse>('/settings/profiles');
}

export type ProfileTestErrorCode =
  | 'invalid_key_format'
  | 'invalid_api_key'
  | 'insufficient_balance'
  | 'invalid_url'
  | 'model_not_found'
  | 'network_error';

export interface TestProfileRequest {
  endpoint_type: string;
  api_key: string;
  url?: string | null;
  default_model?: string | null;
  auth?: string | null;
}

export interface TestProfileResponse {
  ok: boolean;
  error_code: ProfileTestErrorCode | null;
  message_zh: string;
  message_en: string;
  detail?: string | null;
  latency_ms?: number | null;
  resolved_url?: string | null;
  resolved_model?: string | null;
}

/** Strictly read-only connectivity probe before persisting a profile. */
export async function testProfile(data: TestProfileRequest): Promise<TestProfileResponse> {
  return fetchApi<TestProfileResponse>('/settings/profiles/test', {
    method: 'POST',
    body: JSON.stringify(data),
  });
}

export async function createProfile(data: CreateProfileRequest): Promise<ApiResponse> {
  return fetchApi<ApiResponse>('/settings/profiles', {
    method: 'POST',
    body: JSON.stringify(data),
  });
}

export async function updateProfile(id: string, data: UpdateProfileRequest): Promise<ApiResponse> {
  return fetchApi<ApiResponse>(`/settings/profiles/${encodeURIComponent(id)}`, {
    method: 'PUT',
    body: JSON.stringify(data),
  });
}

export async function deleteProfile(id: string): Promise<ApiResponse> {
  return fetchApi<ApiResponse>(`/settings/profiles/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
}

/** The agent CLIs a profile can be activated on, and why the others can't. */
export async function getActivationTargets(): Promise<ActivationTargetListResponse> {
  return fetchApi<ActivationTargetListResponse>('/settings/profiles/targets');
}

/**
 * Activate a profile on the given agent CLIs.
 *
 * Omitting `targets` keeps the historical behavior — Claude Code only.
 */
export async function activateProfile(id: string, targets?: string[]): Promise<ApiResponse> {
  return fetchApi<ApiResponse>(`/settings/profiles/${encodeURIComponent(id)}/activate`, {
    method: 'POST',
    body: JSON.stringify({ targets: targets ?? null }),
  });
}

export async function deactivateProfile(): Promise<ApiResponse> {
  return fetchApi<ApiResponse>('/settings/profiles/deactivate', {
    method: 'POST',
  });
}

/**
 * Every bindable connection, plus what each role runs on now.
 *
 * One round trip rather than three: the two role rows have to agree with each
 * other and with the list they pick from, and loading them separately showed a
 * half-updated pair after every change.
 */
export async function getConnections(): Promise<ConnectionsResponse> {
  return fetchApi<ConnectionsResponse>('/settings/connections');
}

/**
 * 两个默认内核槽位：主 Agent（日常会话）与 Worker（后台派活）。
 *
 * 与上面那张连接表**是两件正交的事**：连接表答「跑在某一家上时去连哪个模型」，
 * 这里答「不点名时默认启动哪一家」。合成一个接口的话，读的人会以为改了一处两处都变。
 */
export async function getAgentDefaults(): Promise<AgentDefaultsResponse> {
  return fetchApi<AgentDefaultsResponse>('/settings/agent-defaults');
}

/**
 * 改一个默认槽位。
 *
 * `agentKernel` 传 `follow_main` 只对 worker 合法——主槽位就是被跟随的那一个，
 * 它不能跟随自己。服务端会当场拒绝跑不起来的默认（没装 / 没配连接），
 * 并把拒绝原因写在 detail 里原样可读。
 */
export async function setAgentDefault(
  role: 'main' | 'worker',
  agentKernel: string,
): Promise<AgentDefaultsResponse> {
  return fetchApi<AgentDefaultsResponse>('/settings/agent-defaults', {
    method: 'PUT',
    body: JSON.stringify({ role, agent_kernel: agentKernel }),
  });
}

/**
 * Point one role at one connection.
 *
 * `targets` is main-only: binding main writes the connection into those agent
 * CLIs' own configuration. Binding worker writes nothing anywhere — it is read
 * when `frago agent` opens a session.
 */
export async function bindRole(
  role: ConnectionRole,
  profileId: string,
  targets?: string[],
): Promise<ApiResponse> {
  return fetchApi<ApiResponse>(`/settings/connections/bindings/${encodeURIComponent(role)}`, {
    method: 'PUT',
    body: JSON.stringify({ profile_id: profileId, targets: targets ?? null }),
  });
}

export async function bindHarness(
  agentType: string,
  role: 'main' | 'worker',
  profileId: string,
  options?: BindHarnessOptions,
): Promise<ApiResponse> {
  const payload: Record<string, unknown> = { role, profile_id: profileId };
  if (options?.updateNativeModel) {
    payload.update_native_model = true;
    payload.native_model = options.nativeModel ?? null;
  }
  return fetchApi<ApiResponse>(`/settings/connections/harnesses/${encodeURIComponent(agentType)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export async function getHarnessModels(
  agentType: string,
  refresh: boolean = false,
): Promise<HarnessModelsResponse> {
  const suffix = refresh ? '?refresh=true' : '?refresh=false';
  return fetchApi<HarnessModelsResponse>(
    `/settings/connections/harnesses/${encodeURIComponent(agentType)}/models${suffix}`,
  );
}

export async function saveCurrentAsProfile(name: string): Promise<ApiResponse> {
  return fetchApi<ApiResponse>('/settings/profiles/from-current', {
    method: 'POST',
    body: JSON.stringify({ name }),
  });
}

// ============================================================
// Harness Subscription Probe & Daily Model Rankings API
// ============================================================

export async function getHarnessSubscriptions(): Promise<HarnessSubscriptionsResponse> {
  return fetchApi<HarnessSubscriptionsResponse>('/settings/harnesses/subscriptions');
}

export async function refreshHarnessSubscriptions(
  payload: RefreshHarnessSubscriptionsRequest = {},
): Promise<HarnessSubscriptionsResponse> {
  return fetchApi<HarnessSubscriptionsResponse>('/settings/harnesses/subscriptions/refresh', {
    method: 'POST',
    body: JSON.stringify({
      harnesses: payload.harnesses ?? null,
      wait: payload.wait ?? false,
    }),
  });
}

export async function getModelRankings(params?: {
  scene?: string;
  source?: string;
  harness?: string;
}): Promise<ModelRankingsResponse> {
  const qs = new URLSearchParams();
  if (params?.scene) qs.set('scene', params.scene);
  if (params?.source) qs.set('source', params.source);
  if (params?.harness) qs.set('harness', params.harness);
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return fetchApi<ModelRankingsResponse>(`/settings/model-rankings${suffix}`);
}

export async function refreshModelRankings(
  payload: RefreshModelRankingsRequest = {},
): Promise<ModelRankingRefreshResponse> {
  return fetchApi<ModelRankingRefreshResponse>('/settings/model-rankings/refresh', {
    method: 'POST',
    body: JSON.stringify({
      include_endpoint_probe: payload.include_endpoint_probe ?? true,
      harnesses: payload.harnesses ?? null,
      force: payload.force ?? false,
    }),
  });
}

export async function getModelRankingStatus(): Promise<ModelRankingStatusResponse> {
  return fetchApi<ModelRankingStatusResponse>('/settings/model-rankings/status');
}

export async function clearModelRankingQuotaSignals(
  payload: ClearQuotaSignalsRequest = {},
): Promise<ClearQuotaSignalsResponse> {
  return fetchApi<ClearQuotaSignalsResponse>('/settings/model-rankings/quota-signals/clear', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

/** 单飞复检本地代理路径临期预警（Top-2 · PM-RELEASE-20261229-TOP2-SECURITY-GATE-1）。 */
export async function recheckProxyAdvisory(): Promise<RecheckProxyAdvisoryResponse> {
  return fetchApi<RecheckProxyAdvisoryResponse>('/settings/proxy-advisory/recheck', {
    method: 'POST',
    body: JSON.stringify({}),
  });
}

// ============================================================
// Guide API
// ============================================================

/**
 * Get guide metadata including categories and chapters.
 */
export async function getGuideMeta(lang: string = 'en'): Promise<GuideMeta> {
  const params = new URLSearchParams({ lang });
  return fetchApi<GuideMeta>(`/guide/meta?${params.toString()}`);
}

/**
 * Get chapter content by language and chapter ID.
 */
export async function getGuideContent(lang: string, chapterId: string): Promise<GuideContent> {
  const params = new URLSearchParams({ lang, chapter: chapterId });
  return fetchApi<GuideContent>(`/guide/content?${params.toString()}`);
}

/**
 * Search guide content.
 */
export async function searchGuide(query: string, lang: string = 'en'): Promise<GuideSearchResponse> {
  const params = new URLSearchParams({ q: query, lang });
  return fetchApi<GuideSearchResponse>(`/guide/search?${params.toString()}`);
}

// ============================================================
// Task Ingestion API (spec 20260422-channel-config-ui)
// ============================================================

export async function getTaskIngestion(): Promise<TaskIngestionGetResponse> {
  return fetchApi<TaskIngestionGetResponse>('/settings/task-ingestion');
}

export async function putTaskIngestion(
  payload: { enabled: boolean; channels: TaskIngestionChannel[] }
): Promise<TaskIngestionPutResponse> {
  return fetchApi<TaskIngestionPutResponse>('/settings/task-ingestion', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export async function getRestartImpact(): Promise<import('@/types/api').RestartImpactResponse> {
  return fetchApi<import('@/types/api').RestartImpactResponse>('/server/restart-impact');
}

export async function triggerSelfUpdate(): Promise<import('@/types/api').UpdateStatus> {
  return fetchApi<import('@/types/api').UpdateStatus>('/settings/self-update', {
    method: 'POST',
  });
}

export async function restartServer(): Promise<{ status: string; message: string }> {
  return fetchApi<{ status: string; message: string }>('/server/restart', {
    method: 'POST',
  });
}

// ============================================================
// Claude Code Sessions API
// ============================================================

export async function getClaudeSessions(options?: {
  days?: number;
  since?: string;
  until?: string;
}): Promise<ClaudeSessionsResponse> {
  const params = new URLSearchParams();
  if (options?.days != null) params.set('days', String(options.days));
  if (options?.since) params.set('since', options.since);
  if (options?.until) params.set('until', options.until);
  const query = params.toString();
  return fetchApi<ClaudeSessionsResponse>(`/claude-sessions${query ? `?${query}` : ''}`);
}

export async function getClaudeSessionDetail(
  sid: string,
  limit: number = 200
): Promise<ClaudeSessionDetail> {
  const params = new URLSearchParams({ limit: String(limit) });
  return fetchApi<ClaudeSessionDetail>(
    `/claude-sessions/${encodeURIComponent(sid)}?${params.toString()}`
  );
}

export async function getPaSessions(): Promise<PaSessionsResponse> {
  return fetchApi<PaSessionsResponse>('/pa/sessions');
}

export async function sendPaSessionMessage(
  convKey: string,
  text: string,
  images: string[] = []
): Promise<PaSessionSendResponse> {
  return fetchApi<PaSessionSendResponse>('/pa/sessions/send', {
    method: 'POST',
    body: JSON.stringify({ conv_key: convKey, text, images }),
  });
}

/**
 * 本机 Claude Code 的订阅额度。读的是服务端每十分钟探一次的缓存，请求本身不跑 claude。
 */
export async function getClaudeUsage(): Promise<ClaudeUsage> {
  return fetchApi<ClaudeUsage>('/system/claude-usage');
}

export async function getTokenCalendar(month: string): Promise<TokenCalendarResponse> {
  return fetchApi<TokenCalendarResponse>(
    `/claude-sessions/token-calendar?month=${encodeURIComponent(month)}`
  );
}

// ============================================================
// Calendar Affairs API
// ============================================================

export interface CompletedAffair {
  id: string;
  date: string;
  title: string;
  summary: string;
  category: string;
  tags: string[];
  employee?: string | null;
  sessions: string[];
  artifacts: string[];
  completed_at: string;
  created_at: string;
  updated_at: string;
}

export interface CalendarAffairsResponse {
  items: CompletedAffair[];
  by_date: Record<
    string,
    {
      date: string;
      count: number;
      categories: string[];
      employees: string[];
      previews: string[];
    }
  >;
  summary: {
    total_affairs: number;
    active_days: number;
    categories: string[];
    employees: string[];
  };
  cli_guide?: {
    add_example: string;
    write_example: string;
    prompt_example: string;
  };
}

export async function getCalendarAffairs(params?: {
  month?: string;
  date?: string;
  employee?: string;
  category?: string;
  q?: string;
}): Promise<CalendarAffairsResponse> {
  const query = new URLSearchParams();
  if (params?.month) query.set('month', params.month);
  if (params?.date) query.set('date', params.date);
  if (params?.employee) query.set('employee', params.employee);
  if (params?.category) query.set('category', params.category);
  if (params?.q) query.set('q', params.q);
  const qs = query.toString();
  return fetchApi<CalendarAffairsResponse>(`/calendar/affairs${qs ? `?${qs}` : ''}`);
}

export async function createCalendarAffair(
  payload: Partial<CompletedAffair> & { title: string }
): Promise<{ ok: boolean; item: CompletedAffair }> {
  return fetchApi<{ ok: boolean; item: CompletedAffair }>('/calendar/affairs', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function batchWriteCalendarAffairs(
  items: Partial<CompletedAffair>[],
  options?: { mode?: 'upsert' | 'replace'; default_date?: string }
): Promise<{ ok: boolean; count: number; items: CompletedAffair[] }> {
  return fetchApi<{ ok: boolean; count: number; items: CompletedAffair[] }>('/calendar/affairs', {
    method: 'POST',
    body: JSON.stringify({
      items,
      mode: options?.mode ?? 'upsert',
      default_date: options?.default_date,
    }),
  });
}

export async function updateCalendarAffair(
  id: string,
  payload: Partial<CompletedAffair>
): Promise<{ ok: boolean; item: CompletedAffair }> {
  return fetchApi<{ ok: boolean; item: CompletedAffair }>(`/calendar/affairs/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export async function deleteCalendarAffair(
  id: string,
  date?: string
): Promise<{ ok: boolean; id: string }> {
  const qs = date ? `?date=${encodeURIComponent(date)}` : '';
  return fetchApi<{ ok: boolean; id: string }>(`/calendar/affairs/${encodeURIComponent(id)}${qs}`, {
    method: 'DELETE',
  });
}

/**
 * 清点本机全部 frago tmux 会话。
 *
 * `excerptChars` 决定每行那段正文截多长——够不够认出「这是哪一场会话」由界面按自己
 * 的行宽决定，服务端不写死。
 */
export async function getTmuxSessions(excerptChars = 160): Promise<TmuxSessionsResponse> {
  return fetchApi<TmuxSessionsResponse>(`/system/tmux-sessions?excerpt_chars=${excerptChars}`);
}

/** 逐条点名关闭。服务端一条失败继续下一条，结果逐条回报。 */
export async function closeTmuxSessions(names: string[]): Promise<CloseTmuxSessionsResponse> {
  return fetchApi<CloseTmuxSessionsResponse>('/system/tmux-sessions/close', {
    method: 'POST',
    body: JSON.stringify({ names }),
  });
}

/** 改「闲了多久算该清」的门槛并落盘；返回按新门槛重新清点的结果。 */
export async function setTmuxCleanupThreshold(hours: number): Promise<TmuxSessionsResponse> {
  return fetchApi<TmuxSessionsResponse>('/system/tmux-sessions/threshold', {
    method: 'PUT',
    body: JSON.stringify({ cleanup_idle_hours: hours }),
  });
}

/** 哪几场停在输入框前等人——会话页「For you」每 15 秒问一次。 */
export async function getTmuxWaiting(): Promise<TmuxWaitingResponse> {
  return fetchApi<TmuxWaitingResponse>('/system/tmux-sessions/waiting');
}

/** 只数个数和内存——左下角那个数字每分钟问一次的就是它，不读任何记录。 */
export async function getTmuxSessionCount(): Promise<TmuxSessionsCount> {
  return fetchApi<TmuxSessionsCount>('/system/tmux-sessions/count');
}

/**
 * 跑 frago 需要的每样东西，本机装的是哪一版、外面出到哪一版。
 *
 * 默认读服务端的缓存（外面的版本号六小时一轮），所以侧边栏那颗按钮每次加载页面问一遍
 * 不会真的打十来次跨境请求。`refresh` 为真才当场重问。
 */
export async function getEnvironment(refresh = false): Promise<EnvironmentResponse> {
  return fetchApi<EnvironmentResponse>(`/system/environment${refresh ? '?refresh=true' : ''}`);
}

/**
 * 把点名的那几样升到最新。服务端派 agent 去干，一样一样按顺序跑。
 *
 * 立刻返回，不等升完——一样东西可能要下载几百 MB。进度问下面那条。
 */
export async function startEnvironmentUpgrade(ids: string[]): Promise<EnvironmentUpgradeResponse> {
  return fetchApi<EnvironmentUpgradeResponse>('/system/environment/upgrade', {
    method: 'POST',
    body: JSON.stringify({ ids }),
  });
}

/** 这一批升级到哪一步了。 */
export async function getEnvironmentUpgradeStatus(): Promise<EnvironmentUpgradeResponse> {
  return fetchApi<EnvironmentUpgradeResponse>('/system/environment/upgrade');
}

// ============================================================
// 会话页标注 — 引用与暂存
// ============================================================

/** 这场会话的全部标注。还没有就是空列表。 */
export async function getSessionMarks(sessionId: string): Promise<SessionMarks> {
  return fetchApi<SessionMarks>(`/workbench/sessions/${encodeURIComponent(sessionId)}/marks`);
}

/** 整份覆盖。服务端交回落盘后的那一份。 */
export async function putSessionMarks(
  sessionId: string,
  marks: SessionMarks
): Promise<SessionMarks> {
  return fetchApi<SessionMarks>(`/workbench/sessions/${encodeURIComponent(sessionId)}/marks`, {
    method: 'PUT',
    body: JSON.stringify(marks),
  });
}

/** 这场会话在 FileViewer 里留下的全部文档批注。 */
export async function getSessionFileAnnotations(
  sessionId: string
): Promise<SessionFileAnnotations> {
  return fetchApi<SessionFileAnnotations>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/file-annotations`
  );
}

/** 整份覆盖该会话的文档批注，存入 `~/.frago/sessions/<family>/<sid>/file-annotations.json`。 */
export async function putSessionFileAnnotations(
  sessionId: string,
  payload: SessionFileAnnotations
): Promise<SessionFileAnnotations> {
  return fetchApi<SessionFileAnnotations>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/file-annotations`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    }
  );
}

// ============================================================
// 会话分支
// ============================================================

/**
 * 从这场会话圈的一段原文起一场分支会话。第一句话、记账都在服务端
 * （`POST /api/workbench/sessions/{sid}/branch`），这一侧 NEVER 另拼一份。
 */
export async function startBranch(sessionId: string, body: BranchRequest): Promise<BranchLaunch> {
  return fetchApi<BranchLaunch>(`/workbench/sessions/${encodeURIComponent(sessionId)}/branch`, {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

/** 把 `parentId` 分到 `childId` 的那条分支记为已收口：关系账与主线标注由服务端一起改。 */
export async function closeBranch(
  parentId: string,
  childId: string,
  by: BranchCloseBy
): Promise<BranchCloseResult> {
  return fetchApi<BranchCloseResult>(
    `/workbench/sessions/${encodeURIComponent(parentId)}/branches/${encodeURIComponent(childId)}/close`,
    { method: 'POST', body: JSON.stringify({ by }) }
  );
}

// ============================================================
// 会话里动过哪些文件
// ============================================================

/**
 * 这场会话写或改过的文件：路径、新建还是改、动过几次。
 *
 * 服务端要现读整场记录才算得出来（本机量过：一场 0.1–0.5 秒），不是一次轻查询。会话页
 * 切到哪一场就取哪一场——镜头排上那颗按钮的个数是这一场的读数，空着等于说「没动过文件」。
 */
export async function getSessionFiles(sessionId: string): Promise<SessionFileRow[]> {
  return fetchApi<SessionFileRow[]>(`/workbench/sessions/${encodeURIComponent(sessionId)}/files`);
}

/** 取清单里某一份文件的内容，给浮窗预览用。`scope='cited'` 允许只读查看会话引用的安全区文件。 */
export async function getSessionFileContent(
  sessionId: string,
  path: string,
  scope?: 'touched' | 'cited'
): Promise<SessionFileContent> {
  const scopeParam = scope ? `&scope=${encodeURIComponent(scope)}` : '';
  return fetchApi<SessionFileContent>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/file?path=${encodeURIComponent(path)}${scopeParam}`
  );
}

/**
 * 这份文件「改动之前」与「现在」两边的对照，给浮窗的 Changes 那一档用。
 *
 * 左边那一侧取自 git 的 HEAD——会话记录里没有文件的快照。对齐（哪一行对哪一行）由服务端
 * 算好交过来：左边那一侧本来就只有服务端拿得到。
 */
export async function getSessionFileDiff(
  sessionId: string,
  path: string
): Promise<SessionFileDiff> {
  return fetchApi<SessionFileDiff>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/file/diff?path=${encodeURIComponent(path)}`
  );
}

/**
 * 在浮窗 Edit 模式保存人类修改后的文稿内容，并立即返回最新内容与最新版本比较结果。
 */
export async function putSessionFileContent(
  sessionId: string,
  path: string,
  text: string
): Promise<SessionFileWriteResult> {
  return fetchApi<SessionFileWriteResult>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/file`,
    {
      method: 'PUT',
      body: JSON.stringify({ path, text }),
    }
  );
}

/**
 * 在**跑 frago 的那台机器**上打开这个文件所在的位置：是文件就选中它，是目录就打开它。
 * 浏览器自己开不了本机目录，所以这一下要绕服务端；服务端只认这场会话自己的工作目录
 * 与它改过的那些文件。
 */
export async function revealSessionPath(
  sessionId: string,
  path: string
): Promise<{ status: string; opened: string }> {
  return fetchApi<{ status: string; opened: string }>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/reveal`,
    { method: 'POST', body: JSON.stringify({ path }) }
  );
}

// ============================================================
// 文件浏览器
// ============================================================

/** 列出这个目录里的东西。路径省略时服务端回主目录。 */
export async function listDirectory(path?: string): Promise<FileListing> {
  const query = path ? `?path=${encodeURIComponent(path)}` : '';
  return fetchApi<FileListing>(`/files${query}`);
}

/**
 * 这份文件的**原始字节**地址，给 `<img>` / `<video>` / `<audio>` 这类标签直接指——
 * 这些标签发不了自定义请求头，只能靠一个地址。
 *
 * `disposition=inline` 不能省：不带它服务端按历史行为发 `Content-Disposition: attachment`，
 * 浏览器把响应当下载处理，图片和视频一律不肯在标签里渲染。
 */
export function rawFileUrl(path: string): string {
  return `${API_BASE_URL}/api/file?disposition=inline&path=${encodeURIComponent(path)}`;
}

/**
 * 把服务端回的路径拼成浏览器能直接去的地址。
 *
 * 服务端回的是相对它自己根的那些（`/viewer/content/<编号>/index.html`），而界面在某些
 * 部署里跟服务端不在同一个源上，前面那一段由 `API_BASE_URL` 提供。
 */
export function absoluteUrl(path: string): string {
  return /^https?:\/\//.test(path) ? path : `${API_BASE_URL}${path}`;
}

/**
 * 把这份文件交给服务端的 viewer 渲染，回一个同源的页面地址。
 *
 * 渲染只有一份实现（`frago view` 用的那套），这里不重做一遍——markdown 认 mermaid、
 * html 连同它旁边的资源一起摆、pdf 走 pdf.js。
 */
export async function prepareFileView(path: string): Promise<ViewerPrep> {
  return fetchApi<ViewerPrep>(`/file/view?path=${encodeURIComponent(path)}`);
}

/**
 * 圈中的那段文字是不是这场会话这边的一份真文件。
 *
 * 只问「在不在」，不读内容——界面上那几个字的粗筛能筛掉散文，筛不掉「`a/b` 恰好不是
 * 路径」这一类，只有这台机器上的服务端答得准。相对路径也由它按这场会话自己的工作目录解。
 */
export async function probeSessionPath(sessionId: string, path: string): Promise<PathProbe> {
  return fetchApi<PathProbe>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/path?path=${encodeURIComponent(path)}`
  );
}

/**
 * 在**跑 frago 的那台机器**上打开这个路径：是文件就选中它，是目录就打开它。
 * 浏览器开不了本机目录，这一下绕服务端。
 */
export async function revealPath(path: string): Promise<{ status: string; opened: string }> {
  return fetchApi<{ status: string; opened: string }>(
    `/reveal?path=${encodeURIComponent(path)}`,
    { method: 'POST' }
  );
}

// ============================================================
// 会话标题（人类原地修改 & CoreAgent 单轮生成）
// ============================================================

export interface SessionTitleResult {
  session_id: string;
  title: string;
}

/** 把修改后的会话标题写进该会话在 `~/.frago/sessions` 下的同目录数据文件里。 */
export async function updateSessionTitle(
  sessionId: string,
  title: string
): Promise<SessionTitleResult> {
  return fetchApi<SessionTitleResult>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/title`,
    {
      method: 'PUT',
      body: JSON.stringify({ title }),
    }
  );
}

/** 调用 CoreAgent 单轮对话为该会话生成标题并落盘。 */
export async function generateSessionTitle(sessionId: string): Promise<SessionTitleResult> {
  return fetchApi<SessionTitleResult>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/title/generate`,
    { method: 'POST' }
  );
}

// ============================================================
// 会话终端视图（Terminal View）
// ============================================================

export type { SessionTerminalSnapshot } from '@/types/api';
import type { SessionTerminalSnapshot } from '@/types/api';

/** 抓取该会话在 tmux 窗格中的实时屏幕或留底终端日志。 */
export async function getSessionTerminal(
  sessionId: string,
  lines = 500
): Promise<SessionTerminalSnapshot> {
  return fetchApi<SessionTerminalSnapshot>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/terminal?lines=${lines}`
  );
}

export type {
  SessionChildProcess,
  SessionChildrenResponse,
  SessionChildrenSummary,
  SessionChildSession,
  SessionLaunchedBy,
} from '@/types/api';
import type { SessionChildrenResponse } from '@/types/api';

/** 查询该会话的启动来源、派生子会话与运行中子进程。 */
export async function getSessionChildren(sessionId: string): Promise<SessionChildrenResponse> {
  return fetchApi<SessionChildrenResponse>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/children`
  );
}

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
  DecisionInboxQueryParams,
  DecisionInboxRisk,
  DecisionInboxSource,
  DecisionInboxStatus,
  RejectDecisionRequest,
  ResolveDecisionRequest,
} from '@/types/api';
import type {
  CallbackInboxBlockedReason,
  CallbackInboxItem,
  CallbackInboxResponse,
  CallbackInboxSummary,
  DecisionInboxListResponse,
  DecisionInboxMutationResponse,
  DecisionInboxQueryParams,
  DrainCallbackInboxResponse,
  ProxyPathAdvisorySnapshot,
  RecheckProxyAdvisoryResponse,
  ReconcileSessionsResponse,
  RejectDecisionRequest,
  ResolveDecisionRequest,
  SessionDispatchesResponse,
  SessionDispatchesSummary,
  SessionIndexHealthSnapshot,
  TriggerSessionIndexSyncResponse,
} from '@/types/api';

export type {
  CallbackInboxBlockedReason,
  CallbackInboxItem,
  CallbackInboxResponse,
  CallbackInboxSummary,
  DrainCallbackInboxResponse,
  ProxyPathAdvisorySnapshot,
  RecheckProxyAdvisoryResponse,
  ReconcileSessionsResponse,
  SessionDispatchesResponse,
  SessionDispatchesSummary,
  SessionIndexHealthSnapshot,
  TriggerSessionIndexSyncResponse,
};

/** 拉取统一待拍板收件箱列表与同源聚合计数。 */
export async function getDecisionInbox(
  params?: DecisionInboxQueryParams
): Promise<DecisionInboxListResponse> {
  const sp = new URLSearchParams();
  if (params?.status) sp.set('status', params.status);
  if (params?.source) sp.set('source', params.source);
  if (params?.scope) sp.set('scope', params.scope);
  if (params?.sort) sp.set('sort', params.sort);
  if (params?.exclude_session_id) sp.set('exclude_session_id', params.exclude_session_id);
  if (typeof params?.limit === 'number' && Number.isFinite(params.limit)) {
    sp.set('limit', String(params.limit));
  }
  if (typeof params?.window_days === 'number' && Number.isFinite(params.window_days)) {
    sp.set('window_days', String(params.window_days));
  }
  const qs = sp.toString();
  return fetchApi<DecisionInboxListResponse>(`/workbench/decisions${qs ? `?${qs}` : ''}`);
}

/** 批准或选定方案批示一条待拍板事项。 */
export async function resolveDecisionItem(
  proposalId: string,
  body: ResolveDecisionRequest = {}
): Promise<DecisionInboxMutationResponse> {
  return fetchApi<DecisionInboxMutationResponse>(
    `/workbench/decisions/${encodeURIComponent(proposalId)}/resolve`,
    { method: 'POST', body: JSON.stringify(body) }
  );
}

/** 驳回一条待拍板事项。 */
export async function rejectDecisionItem(
  proposalId: string,
  body: RejectDecisionRequest = {}
): Promise<DecisionInboxMutationResponse> {
  return fetchApi<DecisionInboxMutationResponse>(
    `/workbench/decisions/${encodeURIComponent(proposalId)}/reject`,
    { method: 'POST', body: JSON.stringify(body) }
  );
}

/** 搁置一条待拍板事项（可逆）。 */
export async function snoozeDecisionItem(proposalId: string): Promise<DecisionInboxMutationResponse> {
  return fetchApi<DecisionInboxMutationResponse>(
    `/workbench/decisions/${encodeURIComponent(proposalId)}/snooze`,
    { method: 'POST', body: JSON.stringify({}) }
  );
}

/** 撤销搁置，恢复为 pending。 */
export async function unsnoozeDecisionItem(
  proposalId: string
): Promise<DecisionInboxMutationResponse> {
  return fetchApi<DecisionInboxMutationResponse>(
    `/workbench/decisions/${encodeURIComponent(proposalId)}/unsnooze`,
    { method: 'POST', body: JSON.stringify({}) }
  );
}

/** 撤销最近一次可逆状态切换（仅 pending <-> snoozed）。 */
export async function undoDecisionItem(proposalId: string): Promise<DecisionInboxMutationResponse> {
  return fetchApi<DecisionInboxMutationResponse>(
    `/workbench/decisions/${encodeURIComponent(proposalId)}/undo`,
    { method: 'POST', body: JSON.stringify({}) }
  );
}

/** 读取指定会话的异步回执收件箱摘要（只读，不改变状态）。 */
export async function fetchSessionCallbackInbox(
  sessionId: string
): Promise<CallbackInboxResponse> {
  return fetchApi<CallbackInboxResponse>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/callback-inbox`
  );
}

/** 受控触发指定会话的异步回执摘要并入（人工触发默认 immediate=true，后台唤醒传 immediate=false）。 */
export async function drainSessionCallbackInbox(
  sessionId: string,
  opts?: { immediate?: boolean }
): Promise<DrainCallbackInboxResponse> {
  const immediate = opts?.immediate ?? true;
  return fetchApi<DrainCallbackInboxResponse>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/callback-inbox/drain?immediate=${immediate ? 'true' : 'false'}`,
    { method: 'POST', body: JSON.stringify({ immediate }) }
  );
}

/** 读取指定会话的派遣运行投影与活跃运行中子会话清单（只读，按 created_at 升序）。 */
export async function fetchSessionDispatches(
  sessionId: string
): Promise<SessionDispatchesResponse> {
  return fetchApi<SessionDispatchesResponse>(
    `/workbench/sessions/${encodeURIComponent(sessionId)}/dispatches`
  );
}

/** 单条会话元数据兜底补拉（用于 OS 2.0 跳入无岗位后台 Worker 子会话时避免顶栏空白）。 */
export async function fetchWorkbenchSessionMeta<T = Record<string, unknown>>(
  sessionId: string
): Promise<T | null> {
  try {
    return await fetchApi<T>(`/workbench/sessions/${encodeURIComponent(sessionId)}`);
  } catch {
    return null;
  }
}

/** 只读读取会话索引同步健康状态快照（Top-1 · PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1）。 */
export async function getSessionIndexHealth(): Promise<SessionIndexHealthSnapshot | null> {
  try {
    return await fetchApi<SessionIndexHealthSnapshot>('/workbench/index-health');
  } catch {
    return null;
  }
}

/** 单飞触发会话索引增量/全量同步（Top-1 · PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1）。 */
export async function triggerSessionIndexSync(
  mode: 'incremental' | 'full' = 'incremental'
): Promise<TriggerSessionIndexSyncResponse> {
  return fetchApi<TriggerSessionIndexSyncResponse>('/workbench/index/sync', {
    method: 'POST',
    body: JSON.stringify({ mode }),
  });
}

/** 单条或批量核实归档疑似停滞会话（走服务端二次活体核验 + 单飞锁，绝不前端乐观假归档）。 */
export async function reconcileStalledSessions(
  sessionIds: string[]
): Promise<ReconcileSessionsResponse> {
  const uniqueIds = Array.from(new Set(sessionIds.map((s) => s.trim()).filter(Boolean)));
  return fetchApi<ReconcileSessionsResponse>('/workbench/sessions/reconcile', {
    method: 'POST',
    body: JSON.stringify({ session_ids: uniqueIds }),
  });
}

export type DesktopResolution = '1920×1080' | '1440×900' | '1280×720';
export type DesktopFps = 15 | 30 | 60;

export interface DesktopSettings {
  narration_mode: DesktopNarrationMode;
  continuous_listening: boolean;
  resolution: DesktopResolution;
  fps: DesktopFps;
  operator_agent: string | null;
}

export type DesktopSettingsPatch = Partial<DesktopSettings>;

export const DESKTOP_SETTINGS_UPDATED_EVENT = 'frago:desktop-settings-updated';

export function emitDesktopSettingsUpdated(settings: DesktopSettings): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent<DesktopSettings>(DESKTOP_SETTINGS_UPDATED_EVENT, { detail: settings }));
}

/** 读取全局「设置 → 桌面」持久化配置。 */
export async function getDesktopSettings(): Promise<DesktopSettings> {
  return fetchApi<DesktopSettings>('/settings/desktop');
}

/** 更新并持久化全局「设置 → 桌面」配置，同步广播给保活的桌面页。 */
export async function updateDesktopSettings(
  patch: DesktopSettingsPatch
): Promise<DesktopSettings> {
  const updated = await fetchApi<DesktopSettings>('/settings/desktop', {
    method: 'PUT',
    body: JSON.stringify(patch),
  });
  emitDesktopSettingsUpdated(updated);
  return updated;
}

/** 读取虚拟桌面旁白播报模式（broadcast / mute_audio / silent）。 */
export async function getDesktopNarrationMode(): Promise<DesktopNarrationModeResponse> {
  return fetchApi<DesktopNarrationModeResponse>('/workbench/desktop-voice/narration-mode');
}

/** 更新虚拟桌面旁白播报模式并持久化至服务端配置。 */
export async function setDesktopNarrationMode(
  narration_mode: DesktopNarrationMode
): Promise<DesktopNarrationModeResponse> {
  return fetchApi<DesktopNarrationModeResponse>('/workbench/desktop-voice/narration-mode', {
    method: 'PUT',
    body: JSON.stringify({ narration_mode }),
  });
}

export interface DesktopVoiceCapabilities {
  active_tier: 'tier0_local_or_browser' | 'tier1_profile_asr_tts' | 'tier2_realtime_duplex';
  stt_backend: string;
  tier1_profile_configured: boolean;
  tier1_model?: string;
  local_stt: {
    available: boolean;
    backend: string;
    model?: string;
    model_cached?: boolean;
    cache_dir?: string;
  };
  browser_speech_fallback: boolean;
  tts_primary: string;
  tts_local_fallback: {
    available: boolean;
    backend: string;
    reason?: string;
  };
  echo_window_sec: number;
  barge_in_supported: boolean;
  streaming_captions_supported: boolean;
  cache_dir?: string;
}

/** 查询虚拟桌面三档自适应语音前厅能力（Tier 0 零密钥离线/浏览器 + Tier 1 连接档）。 */
export async function getDesktopVoiceCapabilities(): Promise<DesktopVoiceCapabilities> {
  return fetchApi<DesktopVoiceCapabilities>('/workbench/desktop-voice/capabilities');
}

export interface DesktopVoiceInterruptResult {
  ok: boolean;
  session_id?: string | null;
  elapsed_ms?: number;
  scene_preserved?: boolean;
  broker?: Record<string, unknown>;
  session?: Record<string, unknown>;
}

/** 亚秒级急停桌面活动批处理、静音语音队列并温和停轮（绝不销毁终端与浏览器现场）。 */
export async function interruptDesktopExecution(params?: {
  session_id?: string | null;
  reason?: string;
  abort_batch?: boolean;
  stop_speech?: boolean;
  interrupt_session?: boolean;
  follow_up_text?: string | null;
}): Promise<DesktopVoiceInterruptResult> {
  return fetchApi<DesktopVoiceInterruptResult>('/workbench/desktop-voice/interrupt', {
    method: 'POST',
    body: JSON.stringify({
      session_id: params?.session_id ?? null,
      reason: params?.reason ?? 'toolbar_emergency_stop',
      abort_batch: params?.abort_batch ?? true,
      stop_speech: params?.stop_speech ?? true,
      interrupt_session: params?.interrupt_session ?? true,
      follow_up_text: params?.follow_up_text ?? null,
    }),
  });
}





