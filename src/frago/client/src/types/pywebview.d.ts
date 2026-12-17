/**
 * PyWebview API TypeScript Type Definitions
 *
 * Defines all methods and return types exposed by window.pywebview.api.
 * Keep in sync with the Python backend fragoGuiApi class.
 */

// ============================================================
// Base Types
// ============================================================

export type TaskStatus = 'running' | 'completed' | 'error' | 'cancelled';

export type StepType =
  | 'user'
  | 'assistant'
  | 'tool_call'
  | 'tool_result'
  | 'system';

export type RecipeCategory = 'atomic' | 'workflow';

export type RecipeSource = 'User' | 'Project' | 'System';

export type RecipeRuntime = 'js' | 'python' | 'shell';

export type Theme = 'dark' | 'light';

export type Language = 'en' | 'zh';

/** Language agents reply in; '' follows `language`. */
export type AgentLanguage = '' | 'en' | 'zh-Hans' | 'zh-Hant' | 'de' | 'fr' | 'es' | 'ja';

export type ToastType = 'info' | 'success' | 'warning' | 'error';

// ============================================================
// Data Models
// ============================================================

export type SessionSource = 'terminal' | 'web' | 'unknown';

export interface TaskItem {
  session_id: string;
  name: string;
  status: TaskStatus;
  started_at: string;
  ended_at: string | null;
  duration_ms: number;
  step_count: number;
  tool_call_count: number;
  last_activity: string;
  project_path: string;
  source: SessionSource;
}

export interface TaskStep {
  step_id: number;
  type: StepType;
  timestamp: string;
  content: string;
  tool_name: string | null;
  tool_status: string | null;
  tool_call_id?: string;
}

export interface ToolUsageStat {
  name: string;
  count: number;
}

export interface TaskSummary {
  total_duration_ms: number;
  user_message_count: number;
  assistant_message_count: number;
  tool_call_count: number;
  tool_success_count: number;
  tool_error_count: number;
  most_used_tools: ToolUsageStat[];
}

export interface TaskDetail {
  session_id: string;
  name: string;
  status: TaskStatus;
  started_at: string;
  ended_at: string | null;
  duration_ms: number;
  project_path: string;
  step_count: number;
  tool_call_count: number;
  user_message_count: number;
  assistant_message_count: number;
  steps: TaskStep[];
  steps_total: number;
  steps_offset: number;
  has_more_steps: boolean;
  summary: TaskSummary | null;
  error?: string;
}

export interface TaskStepsResponse {
  steps: TaskStep[];
  total: number;
  offset: number;
  has_more: boolean;
  error?: string;
}

export interface RecipeItem {
  name: string;
  /**
   * 作者起的中英标题。`name` 是标识（进目录名、进命令行、进依赖声明），这个是给人
   * 看的名字。空着表示还没起过名，回落到 name —— 一律走 `recipeTitle()`，别在各处
   * 自己拼回落规则。
   */
  title?: Record<string, string>;
  /** 主人把它摆进了哪个文件夹；没摆过是 null。归属记在服务端那张表里，不在配方文件里。 */
  folder?: string | null;
  description: string | null;
  category: RecipeCategory;
  icon: string | null;
  tags: string[];
  path: string | null;
  source: RecipeSource | null;
  runtime: RecipeRuntime | null;
  has_page?: boolean;
}

export interface RecipeInput {
  type: string;
  required: boolean;
  default?: string | number | boolean;
  description?: string;
}

export interface RecipeOutput {
  type: string;
  description?: string;
}

export interface RecipeFlowStep {
  step: number;
  action: string;
  description: string;
  recipe?: string;
  inputs?: Array<{ source: string }>;
  outputs?: Array<{ name: string; type: string }>;
}

export interface RecipeDetail extends RecipeItem {
  metadata_content: string | null;
  recipe_dir: string | null;
  // Rich metadata fields
  version?: string;
  base_dir?: string;
  script_path?: string;
  metadata_path?: string;
  use_cases?: string[];
  output_targets?: string[];
  inputs?: Record<string, RecipeInput>;
  outputs?: Record<string, RecipeOutput>;
  dependencies?: string[];
  env?: Record<string, unknown>;
  source_code?: string;
  flow?: RecipeFlowStep[];
  /** 有页面（/app/<名字>/ 开得出东西）才给「打开页面」。 */
  has_page?: boolean;
}

/**
 * 桌面上的一个配方文件夹。
 *
 * `recipes` 的顺序就是文件夹里图标的顺序；文件夹在列表里的位置就是它在网格上的位
 * 置，不另设 order 字段。初装一个文件夹都没有——配方能分的角度太多，系统不替人
 * 预设，第一个由主人亲手建。
 */
export interface RecipeFolder {
  id: string;
  name: Record<string, string>;
  icon: string;
  recipes: string[];
}

export interface RecipeFoldersPayload {
  folders: RecipeFolder[];
  max_folders: number;
  /** 表读坏了的那句人话。表坏了照样给空列表让界面能开，但要说出来。 */
  trouble: string | null;
}

// ============================================================
// Community Recipe Types
// ============================================================

export interface CommunityRecipeItem {
  name: string;
  url: string;
  description: string | null;
  version: string | null;
  type: 'atomic' | 'workflow';
  runtime: string | null;
  tags: string[];
  installed: boolean;
  installed_version: string | null;
  has_update: boolean;
}

export interface CommunityRecipeInstallResponse {
  status: 'ok' | 'error';
  recipe_name?: string;
  message?: string;
  error?: string;
}

export interface SkillItem {
  name: string;
  description: string | null;
  icon: string | null;
  file_path: string;
}

export interface UserConfig {
  theme: Theme;
  language: Language;
  language_configured?: boolean;
  agent_language?: AgentLanguage;
  max_history_items: number;
  shortcuts: Record<string, string>;
}

export interface SystemStatus {
  cpu_percent: number;
  memory_percent: number;
  browser_connected: boolean;
}

export interface ConnectionStatus {
  connected: boolean;
  message: string;
}

// ============================================================
// Settings Page Related Types (Main Config, Environment Variables, GitHub)
// ============================================================

export interface APIEndpoint {
  type: 'deepseek' | 'aliyun' | 'kimi' | 'minimax' | 'custom';
  url?: string;
  api_key: string;
  default_model?: string;  // Maps to ANTHROPIC_MODEL
  sonnet_model?: string;   // Maps to ANTHROPIC_DEFAULT_SONNET_MODEL
  haiku_model?: string;    // Maps to ANTHROPIC_DEFAULT_HAIKU_MODEL
}

export interface MainConfig {
  schema_version: string;
  // Dependency information
  node_version?: string;
  node_path?: string;
  npm_version?: string;
  claude_code_version?: string;
  claude_code_path?: string;
  // Authentication configuration
  auth_method: 'official' | 'custom';
  api_endpoint?: APIEndpoint;
  // Optional features
  ccr_enabled: boolean;
  ccr_config_path?: string;
  // Working directory (read-only, calculated by backend)
  working_directory_display?: string;
  // Resource status
  resources_installed: boolean;
  resources_version?: string;
  last_resource_update?: string;
  // Metadata
  created_at: string;
  updated_at: string;
  init_completed: boolean;
}

export interface RecipeSecretsField {
  key: string;
  type: string;
  required: boolean;
  description: string;
  has_value: boolean;
  default?: unknown;
}

export interface RecipeSecretsResponse {
  recipe_name: string;
  fields: RecipeSecretsField[];
  is_ref: boolean;
  ref_target: string | null;
}

export interface RecipeSecretsUpdateResponse {
  status: 'ok' | 'error';
  message?: string;
  error?: string;
}

export interface GhRateLimit {
  limit: number;
  remaining: number;
  used: number;
  reset_in_seconds: number;
  authenticated: boolean;
}

export interface GhCliStatus {
  installed: boolean;
  version?: string;
  /** A usable credential exists. Stays true offline — see `verified`. */
  authenticated: boolean;
  username?: string;
  /** GitHub confirmed the credential just now. False + authenticated = could not reach GitHub. */
  verified?: boolean;
  verify_error?: string;
  /** Present only while nobody is logged in — the 60-per-hour anonymous budget. */
  rate_limit?: GhRateLimit | null;
}

export interface VersionInfo {
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  auto_update_eligible?: boolean;
  eligibility_reason?: string | null;
  checked_at: string | null;
  error: string | null;
}

export type UpdateStatusType =
  | 'idle'
  | 'checking'
  | 'downloading'
  | 'installing'
  | 'ready_to_restart'
  | 'restarting'
  | 'updating'
  | 'completed'
  | 'error';

export interface UpdateStatus {
  status: UpdateStatusType;
  progress: number;
  message: string;
  error: string | null;
  current_version?: string | null;
  target_version?: string | null;
  installed_version?: string | null;
  installed_at?: string | null;
  downloaded_bytes?: number;
  total_bytes?: number;
  auto_update_eligible?: boolean;
  eligibility_reason?: string | null;
  retry_count?: number;
  next_retry_at?: string | null;
  silent_failure?: boolean;
}

export interface MainConfigUpdateResponse {
  status: 'ok' | 'error';
  config?: MainConfig;
  error?: string;
}

export interface AuthUpdateRequest {
  auth_method: 'official' | 'custom';
  api_endpoint?: APIEndpoint;
}

// ============================================================
// API Response Types
// ============================================================

export interface ApiResponse<T = void> {
  status: 'ok' | 'error';
  error?: string;
  message?: string;
  data?: T;
}

export interface RecipeRunResponse {
  status: 'ok' | 'error';
  output: string | null;
  error: string | null;
  /** 配方交回来的结果。里面可能写着「拒绝」，见 utils/recipeOutcome。 */
  data?: unknown;
}

export interface ConfigUpdateResponse {
  status: 'ok' | 'error';
  config?: UserConfig;
  error?: string;
}

export interface TaskStartResponse {
  status: 'ok' | 'error';
  task_id?: string;
  message?: string;
  error?: string;
}

export interface RecipeDeleteResponse {
  status: 'ok' | 'error';
  message?: string;
}

export interface TutorialResponse {
  status: 'ok' | 'error';
  tutorial_id?: string;
  lang?: string;
  error?: string;
}

// ============================================================
// PyWebview API Interface
// ============================================================

export interface PyWebviewApi {
  // ============================================================
  // Tasks API (011-gui-tasks-redesign)
  // ============================================================

  /**
   * Get task list
   * @param limit Maximum number to return (1-100, default 50)
   * @param status Filter by status (optional)
   */
  get_tasks(limit?: number, status?: TaskStatus): Promise<TaskItem[]>;

  /**
   * Get task details
   * @param session_id Session ID
   * @param steps_limit Step count limit (1-100, default 50)
   * @param steps_offset Step offset (default 0)
   */
  get_task_detail(
    session_id: string,
    steps_limit?: number,
    steps_offset?: number
  ): Promise<TaskDetail>;

  /**
   * Get task steps with pagination
   * @param session_id Session ID
   * @param offset Offset
   * @param limit Count limit (1-100, default 50)
   */
  get_task_steps(
    session_id: string,
    offset?: number,
    limit?: number
  ): Promise<TaskStepsResponse>;

  /**
   * Start agent task
   * @param prompt Task description
   */
  start_agent_task(prompt: string): Promise<TaskStartResponse>;

  // ============================================================
  // Recipes API
  // ============================================================

  /**
   * Get recipe list
   */
  get_recipes(): Promise<RecipeItem[]>;

  /**
   * Refresh recipe list
   */
  refresh_recipes(): Promise<RecipeItem[]>;

  /**
   * Get recipe details
   * @param name Recipe name
   */
  get_recipe_detail(name: string): Promise<RecipeDetail>;

  /**
   * Execute recipe
   * @param name Recipe name
   * @param params Parameters (optional)
   */
  run_recipe(
    name: string,
    params?: Record<string, unknown>
  ): Promise<RecipeRunResponse>;

  /**
   * Delete recipe (user-level only)
   * @param name Recipe name
   */
  delete_recipe(name: string): Promise<RecipeDeleteResponse>;

  // ============================================================
  // Skills API
  // ============================================================

  /**
   * Get skill list
   */
  get_skills(): Promise<SkillItem[]>;

  /**
   * Refresh skill list
   */
  refresh_skills(): Promise<SkillItem[]>;

  // ============================================================
  // Config API
  // ============================================================

  /**
   * Get user configuration (GUI config)
   */
  get_config(): Promise<UserConfig>;

  /**
   * Update user configuration (GUI config)
   * @param config Config update
   */
  update_config(config: Partial<UserConfig>): Promise<ConfigUpdateResponse>;

  // ============================================================
  // Settings API - Main Config Management
  // ============================================================

  /**
   * Get main config (~/.frago/config.json)
   */
  get_main_config(): Promise<MainConfig>;

  /**
   * Update main config
   * @param updates Partial update dictionary
   */
  update_main_config(updates: Partial<MainConfig>): Promise<MainConfigUpdateResponse>;

  /**
   * Update authentication method and API endpoint
   * @param auth_data Authentication config
   */
  update_auth_method(auth_data: AuthUpdateRequest): Promise<MainConfigUpdateResponse>;

  /**
   * Get secrets schema and configured status for a recipe
   * @param recipe_name Recipe name
   */
  get_recipe_secrets(recipe_name: string): Promise<RecipeSecretsResponse>;

  /**
   * Update secrets for a recipe in recipes.local.json
   * @param recipe_name Recipe name
   * @param updates Key-value updates
   */
  update_recipe_secrets(recipe_name: string, updates: Record<string, unknown>): Promise<RecipeSecretsUpdateResponse>;

  // ============================================================
  // Settings API - GitHub Integration
  // ============================================================

  /**
   * Check gh CLI installation and login status
   */
  check_gh_cli(): Promise<GhCliStatus>;

  // ============================================================
  // System API
  // ============================================================

  /**
   * Get system status
   */
  get_system_status(): Promise<SystemStatus>;

  /**
   * Check Chrome connection status
   */
  check_connection(): Promise<ConnectionStatus>;

  /**
   * Open file or directory
   * @param path File or directory path
   * @param reveal Whether to reveal in Finder instead of opening
   */
  open_path(path: string, reveal?: boolean): Promise<ApiResponse>;

  // ============================================================
  // Legacy API (preserved for compatibility)
  // ============================================================

  /**
   * Get command history
   * @param limit Maximum number to return
   * @param offset Offset
   */
  get_history(limit?: number, offset?: number): Promise<unknown[]>;

  /**
   * Clear history
   */
  clear_history(): Promise<{ status: string; cleared_count: number }>;

  /**
   * Get task status (legacy)
   */
  get_task_status(): Promise<{
    status: string;
    task_id: string | null;
    progress: number;
    error: string | null;
  }>;

  /**
   * Run agent (legacy)
   */
  run_agent(prompt: string): Promise<string>;

  /**
   * Cancel agent task (legacy)
   */
  cancel_agent(): Promise<{ status: string; message: string }>;

  // ============================================================
  // Tutorial API
  // ============================================================

  /**
   * Open tutorial demo window
   * @param tutorial_id Tutorial ID, such as "intro", "guide", "best-practices", "videos"
   * @param lang Language, "auto" for auto-detect, "zh" for Chinese, "en" for English
   * @param anchor Anchor ID, used to jump to specific position on page, such as "concepts"
   */
  open_tutorial(tutorial_id: string, lang?: string, anchor?: string): Promise<TutorialResponse>;
}

// ============================================================
// Global Type Declarations
// ============================================================

declare global {
  interface Window {
    pywebview?: {
      api: PyWebviewApi;
      state?: unknown;
    };
  }
}

export {};
