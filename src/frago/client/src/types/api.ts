/**
 * HTTP API type definitions (matching server models).
 *
 * Extracted from `api/client.ts` so the client module holds only HTTP logic.
 * `api/client.ts` re-exports these to preserve the existing import contract
 * (`import type { ... } from '@/api/client'` and the unified `api` barrel).
 */

import type {
  EmployeeAvatarResolved,
  EmployeeAvatarSpec,
} from '@/utils/employeeAvatar';
import type {
  EmployeeWorkSummaryProjection,
  ProxyAdvisoryAffectedConnection,
  ProxyAdvisoryCheckStatus,
  ProxyAdvisoryMigrationStepCode,
  ProxyAdvisoryReasonCode,
  ProxyAdvisorySeverity,
  ProxyAdvisoryStatus,
  ProxyPathAdvisorySnapshot,
  RecordGuardBlockProjection,
  SessionIndexHealthReasonCode,
  SessionIndexHealthSnapshot,
  SessionIndexHealthStatus,
  SessionLivenessFields,
  SessionLivenessTier,
  StalledReasonCode,
} from '@/ontology/runtime';

export interface ServerInfo {
  version: string;
  host: string;
  port: number;
  started_at: string;
}

export interface ServerStatus {
  cpu_percent: number;
  memory_percent: number;
  browser_available: boolean;
  browser_connected: boolean;
  projects_count: number;
  tasks_running: number;
  tab_count: number;
  session_index_sync?: SessionIndexHealthSnapshot | null;
  proxy_advisory?: ProxyPathAdvisorySnapshot | null;
}

export interface RecipeItem {
  name: string;
  /** 作者起的中英标题；空着表示还没起过名，界面回落到 name。一律走 `recipeTitle()`。 */
  title: Record<string, string>;
  /** 主人把它摆进了哪个文件夹；没摆过是 null。归属记在服务端那张表里，不在配方文件里。 */
  folder: string | null;
  description: string | null;
  category: string;
  icon: string | null;
  tags: string[];
  path: string | null;
  source: string | null;
  runtime: string | null;
  has_page?: boolean;
}

/**
 * 桌面上的一个配方文件夹。
 *
 * `recipes` 的顺序就是文件夹里图标的顺序；文件夹在数组里的位置就是它在网格上的位
 * 置，不另设 order 字段，省得两处打架。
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
  /** 表读坏了的那句人话。表坏了照样给空列表让界面能开，但不能不吭声。 */
  trouble: string | null;
}

export interface TaskItem {
  id: string;
  title: string;
  status: string;
  project_path: string | null;
  agent_type: string;
  started_at: string;
  completed_at: string | null;
  duration_ms: number | null;
  step_count: number;
  tool_call_count: number;
  source: string;  // terminal, web, or unknown
}

export interface TaskStep {
  timestamp: string;
  type: 'user' | 'assistant' | 'tool_call' | 'tool_result' | 'system';
  content: string;
  tool_name: string | null;
  tool_call_id: string | null;
  tool_result: string | null;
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
  id: string;
  title: string;
  status: string;
  project_path: string | null;
  started_at: string | null;
  completed_at: string | null;
  duration_ms: number | null;
  step_count: number;
  tool_call_count: number;
  steps: TaskStep[];
  steps_total: number;
  steps_offset: number;
  has_more_steps: boolean;
  summary: TaskSummary | null;
}

export interface TaskListResponse {
  tasks: TaskItem[];
  total: number;
}

export interface TaskStepsResponse {
  steps: TaskStep[];
  total: number;
  has_more: boolean;
}

export interface UserConfig {
  theme: string;
  language: string;
  language_configured?: boolean;
  agent_language?: string;
  max_history_items: number;
  shortcuts: Record<string, string>;
}

export interface SystemDirectories {
  home: string;
  cwd: string | null;
}

export interface DirectoryEntry {
  name: string;
  path: string;
}

export interface DirectoryListing {
  path: string;
  parent: string | null;
  entries: DirectoryEntry[];
}

export interface GenerateTitleResponse {
  status: 'ok' | 'error';
  title?: string;
  error?: string;
}

export interface AgentAttachedStartResponse {
  session_id: string | null;  // Real Claude session ID, comes later via WebSocket
  internal_id: string;  // Internal ID for API calls
  status: string;
  project_path: string;
}

export interface AgentAttachedInfo {
  internal_id: string;
  session_id: string | null;
  project_path: string;
  attached: boolean;
  running: boolean;
}

export interface SkillItem {
  name: string;
  description: string | null;
  file_path: string | null;
  /** 原件在哪一家 agent 的目录里（frago 集中副本是从这里扫进来的）。 */
  source_path?: string | null;
  /** 哪几家 agent 原生看得见它。 */
  agents?: string[];
}

export interface EmployeeItem {
  member_post_id: string;
  title?: string;
  agent_kernel?: string;
  /**
   * 岗位绑定方式：`follow_main`（随设置页的「默认主 Agent」联动）或 `pinned`
   * （长期固定用 `agent_kernel`）。历史员工文件没有这个字段，服务端读出来是
   * `follow_main`——所以它跟随默认主 Agent，不被当年随手填的 `agent_kernel` 顶掉。
   */
  kernel_mode?: 'follow_main' | 'pinned';
  description?: string | null;
  work_scope?: string | null;
  cwd?: string | null;
  skills?: string[];
  recipes?: string[];
  knowledge_domains?: string[];
  color?: string | null;
  avatar?: EmployeeAvatarSpec | null;
  avatar_resolved?: EmployeeAvatarResolved | null;
  last_used_at?: string | null;
  work_summary?: EmployeeWorkSummaryProjection;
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
  /** A usable credential exists. Stays true offline — see `verified`. */
  authenticated: boolean;
  version?: string | null;
  username?: string | null;
  /** GitHub confirmed the credential just now. False + authenticated = could not reach GitHub. */
  verified?: boolean;
  verify_error?: string | null;
  /** Present only while nobody is logged in — the 60-per-hour anonymous budget. */
  rate_limit?: GhRateLimit | null;
}

// ---- 数据仓库 (~/.frago backed up to the user's own private repo) ----

export type AutoInitState =
  | 'idle'
  | 'initializing'
  | 'ready'
  | 'conflict'
  | 'needs_scope'
  | 'error';

export interface AutoInitStatus {
  state: AutoInitState;
  message?: string | null;
  error?: string | null;
  remote_url?: string | null;
  conflict_reason?: 'public_repo' | 'non_empty_remote' | string | null;
  recommended_command?: string | null;
  updated_at?: string | null;
}

export interface PendingFile {
  path: string;
  status: 'modified' | 'added' | 'deleted' | 'renamed' | 'copied' | 'conflicted' | 'untracked';
}

/** Pending count for one top-level area. What makes five figures of files legible. */
export interface AreaCount {
  area: string;
  count: number;
  /** Per-kind breakdown for this area alone. Absent from servers older than this field. */
  counts?: Record<string, number>;
  /** This area's first few paths, independent of the capped `files` sample. */
  sample?: PendingFile[];
}

export interface LastCommit {
  sha: string;
  subject: string;
  committed_at: string;
}

export interface DataRepoStatus {
  /** False when ~/.frago is not a git repository yet — a setup state, not an error. */
  configured: boolean;
  has_origin?: boolean;
  repo_path: string;
  remote_url?: string | null;
  branch?: string | null;
  /** Commits made locally but never pushed, and the reverse. */
  ahead: number;
  behind: number;
  pending_total: number;
  counts: Record<string, number>;
  rollup: AreaCount[];
  /** A capped sample of paths — see `truncated`. */
  files: PendingFile[];
  truncated: boolean;
  last_commit?: LastCommit | null;
  error?: string | null;
  auto_init?: AutoInitStatus | null;
}

export interface ExcludedCategory {
  key: string;
  title: string;
  examples: string[];
  why: string;
}

export interface IncludedArea {
  path: string;
  note: string;
}

export interface DataRepoPolicy {
  excluded: ExcludedCategory[];
  included: IncludedArea[];
}

export interface SyncTask {
  task_id?: string | null;
  session_id?: string | null;
  pid?: number | null;
  mode?: string | null;
  instruction?: string | null;
  started_at?: string | null;
}

export interface SyncStartResult {
  status: string;
  already_running: boolean;
  task?: SyncTask | null;
  error?: string | null;
}

export interface SyncRunStatus {
  running: boolean;
  task?: SyncTask | null;
}

export interface SyncPrompt {
  prompt: string;
}

export interface APIEndpointConfig {
  type: string;
  url?: string | null;
  api_key: string;
  default_model?: string | null;
  sonnet_model?: string | null;
  haiku_model?: string | null;
}

export interface MainConfig {
  working_directory: string;
  auth_method: string;
  api_endpoint?: APIEndpointConfig | null;
  resources_installed: boolean;
  resources_version?: string | null;
  init_completed: boolean;
}

export interface ApiResponse {
  status: 'ok' | 'error';
  message?: string;
  error?: string;
}

export interface APIEndpointRequest {
  type: string;
  api_key: string;
  url?: string;
  default_model?: string;
  sonnet_model?: string;
  haiku_model?: string;
}

export interface AuthUpdateRequest {
  auth_method: 'official' | 'custom';
  api_endpoint?: APIEndpointRequest;
}

/** Global cli-agent core preference (spec 20260725-opencode-core-support). */
export interface AgentCoreSettings {
  agent_core: string;
  /** Which cores are installed on this machine — the backend decides, never the UI. */
  available: Record<string, boolean>;
}

export interface RecipeSecretsFieldHttp {
  key: string;
  type: string;
  required: boolean;
  description: string;
  has_value: boolean;
  default?: unknown;
}

export interface RecipeSecretsResponseHttp {
  recipe_name: string;
  fields: RecipeSecretsFieldHttp[];
  is_ref: boolean;
  ref_target: string | null;
}

export interface VSCodeStatus {
  available: boolean;  // True only if VSCode installed AND settings.json exists
  vscode_installed?: boolean;
  configs?: Record<string, { path: string; exists: boolean }>;
}

export interface RunningTaskSummary {
  id: string;
  name: string | null;
  project_path: string;
  started_at: string;
  elapsed_seconds: number;
  current_step: string | null;
  step_count: number;
}

export interface RecentTaskSummary {
  id: string;
  name: string | null;
  status: string;
  duration_ms: number | null;
  ended_at: string | null;
  error_summary: string | null;
}

export interface QuickRecipeItem {
  name: string;
  description: string | null;
  runtime: string | null;
  run_count: number;
  last_used: string | null;
}

export interface DashboardResourceCounts {
  tasks: number;
  recipes: number;
  skills: number;
}

export interface DashboardStatus {
  browser_connected: boolean;
  tab_count: number;
  error_count: number;
  last_synced_at: string | null;
}

export interface DashboardData {
  running_tasks: RunningTaskSummary[];
  recent_tasks: RecentTaskSummary[];
  quick_recipes: QuickRecipeItem[];
  resource_counts: DashboardResourceCounts;
  system_status: DashboardStatus;
}

export interface DependencyStatus {
  name: string;
  installed: boolean;
  version: string | null;
  path: string | null;
  version_sufficient: boolean;
  required_version: string;
  error: string | null;
  install_guide: string;
  /** Absent means nothing frago does is blocked by this being missing. Node.js
   *  is the case: the agent CLIs ship as native binaries now, so npm — and
   *  therefore Node — is one install route among several, not a prerequisite. */
  optional?: boolean;
}

export interface InitStatus {
  init_completed: boolean;
  node: DependencyStatus;
  claude_code: DependencyStatus;
  resources_installed: boolean;
  resources_version: string | null;
  resources_update_available: boolean;
  current_frago_version: string;
  auth_configured: boolean;
  auth_method: string | null;
  resources_info: {
    commands?: { installed: number; available: number; path: string; files: string[] };
    skills?: { installed: number; available: number; path: string };
    recipes?: { installed: number; available: number; path: string };
    frago_version?: string;
  };
}

export interface DependencyCheckResult {
  node: DependencyStatus;
  claude_code: DependencyStatus;
  all_satisfied: boolean;
}

export interface InstallResultSummary {
  installed: number;
  skipped: number;
  errors: string[];
}

export interface ResourceInstallResult {
  status: 'ok' | 'partial' | 'error';
  commands: InstallResultSummary;
  skills: InstallResultSummary;
  recipes: InstallResultSummary;
  total_installed: number;
  total_skipped: number;
  errors: string[];
  frago_version: string | null;
  message: string | null;
}

export interface DependencyInstallResult {
  status: 'ok' | 'error';
  message: string;
  requires_restart: boolean;
  warning: string | null;
  install_guide: string | null;
  error_code: string | null;
  details: string | null;
}

export interface InitCompleteResult {
  status: 'ok' | 'error';
  message: string;
  init_completed: boolean;
}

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

/**
 * Project info from the API.
 */
export interface ProjectInfo {
  run_id: string;
  theme_description: string;
  created_at: string;
  last_accessed: string;
  status: string;
}

/**
 * Detailed project info.
 */
export interface ProjectDetail extends ProjectInfo {
  file_count: number;
  total_size: number;
  subdirectories: string[];
}

/**
 * File info from the API.
 */
export interface FileInfo {
  name: string;
  path: string;
  is_directory: boolean;
  size: number;
  modified: string;
  mime_type: string | null;
}

/**
 * Response for open/view operations.
 */
export interface FileOperationResponse {
  success: boolean;
  message: string;
  url?: string;
}

export interface OfficialSyncStatus {
  enabled: boolean;
  last_sync: string | null;
  last_commit: string | null;
  repo: string;
  branch: string;
}

export interface OfficialSyncResourceResult {
  type: string;
  files_synced: number;
  dirs_synced: number;
  items: string[];
  error?: string;
}

export interface OfficialSyncResult {
  status: 'ok' | 'running' | 'idle' | 'error' | 'partial';
  started_at?: string;
  completed_at?: string;
  commit?: string;
  commands?: OfficialSyncResourceResult;
  skills?: OfficialSyncResourceResult;
  error?: string;
  message?: string;
}

export interface UpdateStatus {
  status:
    | 'idle'
    | 'checking'
    | 'downloading'
    | 'installing'
    | 'ready_to_restart'
    | 'restarting'
    | 'updating'
    | 'completed'
    | 'error';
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

export interface RestartImpactRecipe {
  id: string;
  name: string;
  started_at?: string | null;
  elapsed_seconds?: number | null;
}

export interface RestartImpactSchedule {
  id: string;
  name: string;
}

export interface RestartImpactUpgrade {
  id: string;
  name: string;
  state: string;
}

export interface RestartImpactDaemon {
  name: string;
  recipe?: string;
  pid?: number | null;
}

export interface RestartImpactResponse {
  can_restart: boolean;
  has_blocking_tasks: boolean;
  blocking_count: number;
  running_recipes: RestartImpactRecipe[];
  active_schedules: RestartImpactSchedule[];
  active_upgrades: RestartImpactUpgrade[];
  running_daemons: RestartImpactDaemon[];
  tmux_sessions_count: number;
}

export interface StarredStatus {
  status: 'ok' | 'error';
  is_starred: boolean | null;
  gh_configured: boolean;
  error?: string;
}

export interface StarResult {
  status: 'ok' | 'error';
  is_starred: boolean | null;
  error?: string;
}

/**
 * A built-in endpoint, served by the backend so this file never has to
 * transcribe the provider table again. Earlier copies drifted: the Tencent
 * endpoints were missing from every picker, and the model names shown next to
 * each provider had gone stale.
 */
export interface EndpointPreset {
  id: string;
  display_name: string;
  base_url: string;
  default_model: string;
  sonnet_model: string;
  haiku_model: string;
  /** The vendor's OpenAI Responses address (what Codex speaks), when frago knows one. */
  responses_url?: string | null;
  /** Empty means the same model names as the Anthropic address. */
  responses_models?: string[];
}

export interface EndpointPresetListResponse {
  presets: EndpointPreset[];
}

/**
 * What supplies a connection's credential.
 *
 * - `endpoint` — a vendor reached with a key frago holds: an Anthropic-protocol
 *   address, plus optional other protocol channels (OpenAI Responses, for Codex).
 * - `official` — the CLI's own subscription login. Built in, never saved,
 *   never deleted; it is what a role falls back to when nothing is bound.
 * - `vendor_cli` — a vendor's own CLI on its own account (Antigravity). frago
 *   has no key to hand it, so what the connection carries is which core to
 *   run and which model to ask it for.
 */
// workbuddy: retired 2026-10-09 — the client encrypted its login file and kept the
// key to itself, so frago can no longer read the credential. Kept in the union so
// rows saved before then still typecheck, and can be shown as unusable.
export type ConnectionKind = 'endpoint' | 'official' | 'vendor_cli' | 'workbuddy';
export type AgyContextWindowTier = '256K' | '512K' | '900K';

export interface ProfileItem {
  id: string;
  name: string;
  kind: ConnectionKind;
  endpoint_type: string;
  api_key_masked: string;
  url?: string | null;
  /** vendor_cli only: which core this connection runs. */
  agent_type?: string | null;
  default_model?: string | null;
  sonnet_model?: string | null;
  haiku_model?: string | null;
  /** The model's context window in tokens; null means "let each CLI decide". */
  context_window?: number | null;
  /** Antigravity CLI (agy 1.4.12) fixed context window tier ("256K" | "512K" | "900K"). */
  agy_context_window?: AgyContextWindowTier | null;
  /** Every protocol door this connection opens, Anthropic first. */
  channels?: ProfileChannel[];
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

/** One protocol door of a connection. Claude Code / opencode use `anthropic`, Codex uses `responses`. */
export interface ProfileChannel {
  protocol: string;
  url?: string | null;
  models: string[];
  /** `profile` — saved on this connection; `preset` — filled in from the vendor table. */
  source?: 'profile' | 'preset';
}

/** A door other than Anthropic, as the form saves it. */
export interface ProfileChannelInput {
  protocol: string;
  url?: string | null;
  models?: string[];
}

export interface ProfileListResponse {
  profiles: ProfileItem[];
  active_profile_id: string | null;
  /** Which agent CLIs the active profile was written into. */
  active_targets: string[];
  /** What the worker role is bound to; null means the plain subscription. */
  worker_profile_id?: string | null;
  /** What the desktop speech recognition (ASR) role is explicitly bound to. */
  asr_profile_id?: string | null;
}

/**
 * The roles that consume a connection. `main` and `worker` run on an agent CLI;
 * `lightagent` (the hook's review passes) and `observer` (the session page's side
 * panel) are served by frago-core, which can only call a connection that carries
 * its own key. So is `coreagent`, frago-core's own agent loop, and `asr` (virtual
 * desktop speech-to-text).
 */
export type ConnectionRole = 'main' | 'worker' | 'lightagent' | 'observer' | 'coreagent' | 'asr';

/**
 * A core that runs on its own account rather than on a key frago holds.
 *
 * These are the cores a vendor_cli connection can name. The list is derived
 * from the driver registry — a CLI that takes no frago profile is exactly a
 * CLI whose credential is its own.
 */
export interface VendorCore {
  agent_type: string;
  display_name: string;
  installed: boolean;
  path?: string | null;
  /** Candidates for the model field, not a whitelist. */
  known_models: string[];
  /** Why it takes no frago profile, in the driver's own words. */
  reason?: string | null;
}

/** One role and the connection it is running on right now. */
export interface RoleBinding {
  role: ConnectionRole;
  /** null means nothing bound: the subscription for main and worker, the
   *  fallback for the light agent, not running for the observer. */
  profile_id: string | null;
  /** null only for an unbound observer — it runs on nothing. */
  connection: ProfileItem | null;
  /** main only: the agent CLIs this connection was written into. */
  targets: string[];
}

export interface HarnessBinding {
  agent_type: string;
  display_name: string;
  protocol: string;
  protocol_label: string;
  config_path: string;
  installed: boolean;
  main_profile_id: string;
  worker_profile_id: string;
  supports_native_login?: boolean;
  main_native_model?: string | null;
  worker_native_model?: string | null;
  detected_native_model?: string | null;
  /**
   * The window the kernel reads for this harness's daily sessions, taken off the
   * connection the row names. `null` means that connection declares none — for
   * the built-in kernel that means it falls back to the model name.
   */
  context_window?: number | null;
  /** Lightweight read-only subscription summary projected from disk snapshot (<20ms). */
  subscription?: HarnessSubscriptionSummary | null;
}

export type HarnessSubscriptionStatus =
  | 'subscribed'
  | 'unsubscribed'
  | 'api_key_only'
  | 'not_installed'
  | 'probe_timeout'
  | 'probe_unsupported'
  | 'probe_error';

export type HarnessSubscriptionCapability = 'native' | 'adapted' | 'fallback' | 'unsupported';

export interface HarnessQuotaGroup {
  group_name: string;
  weekly_remaining_pct?: number | null;
  weekly_reset_at?: string | null;
  short_window_remaining_pct?: number | null;
  short_window_reset_at?: string | null;
  effective_remaining_pct?: number | null;
  quota_status?: 'abundant' | 'tight' | 'exhausted' | 'unsubscribed' | string;
  reset_at?: string | null;
}

export interface HarnessSubscriptionSummary {
  subscription_status: HarnessSubscriptionStatus;
  has_official_subscription: boolean;
  binding_mode?: string | null;
  probed_at?: string | null;
  account_summary?: string | null;
  official_models_count?: number;
}

export interface HarnessSubscriptionItem {
  agent_type: string;
  display_name: string;
  installed: boolean;
  supports_native_login?: boolean;
  protocol?: string | null;
  protocol_label?: string | null;
  subscription_capability?: HarnessSubscriptionCapability;
  subscription_status: HarnessSubscriptionStatus;
  has_official_subscription: boolean;
  binding_mode: string;
  bound_profile_id?: string | null;
  bound_profile_name?: string | null;
  bound_model?: string | null;
  probe_command?: string | null;
  probe_exit_code?: number | null;
  probe_latency_ms?: number | null;
  probed_at?: string | null;
  account_summary?: string | null;
  quota_groups?: HarnessQuotaGroup[];
  quota_status?: 'abundant' | 'tight' | 'exhausted' | 'unsubscribed' | string;
  effective_remaining_pct?: number | null;
  active_signal_count?: number;
  official_models_count?: number;
  official_models_sample?: HarnessNativeModelOption[];
  free_tier_models_count?: number;
  diagnostic_note?: string | null;
  probe_output_preview?: string | null;
  last_verified_state?: HarnessSubscriptionStatus | null;
  last_verified_at?: string | null;
}

export interface HarnessSubscriptionsResponse {
  server_boot_id?: string | null;
  probe_rev?: number;
  probing?: boolean;
  snapshot_at: string | null;
  never_probed: boolean;
  harnesses: HarnessSubscriptionItem[];
}

export interface RefreshHarnessSubscriptionsRequest {
  harnesses?: string[] | null;
  wait?: boolean;
}

export type ModelRankingSourceKind = 'official_subscription' | 'profile_api' | 'official_free' | string;
export type ModelRankingHealthStatus = 'verified' | 'degraded' | 'unreachable' | 'estimated' | string;
export type ModelRankingScene = 'efficiency' | 'fast' | 'reasoning' | 'long_context';

export interface ModelCapabilityBreakdown {
  coding?: number | null;
  reasoning?: number | null;
  tool_use?: number | null;
  long_context?: number | null;
  coding_reasoning?: number | null;
  latency_stability?: number | null;
  [key: string]: number | null | undefined;
}

export interface ModelRankingItem {
  candidate_key: string;
  rank: number;
  scene_ranks?: Record<string, number>;
  display_name: string;
  model_id: string;
  model_family?: string | null;
  source_kind: ModelRankingSourceKind;
  source_label?: string | null;
  profile_id?: string | null;
  profile_name?: string | null;
  profile_kind?: string | null;
  api_key_masked?: string | null;
  compatible_harnesses?: string[];
  primary_harness?: string | null;
  protocol?: string | null;
  health_status?: ModelRankingHealthStatus;
  supports_vision?: boolean;
  capability_score: number | null;
  capability_source?: string | null;
  speed_score: number | null;
  ttft_ms: number | null;
  tps: number | null;
  latency_source?: string | null;
  cost_tier?: string | null;
  cost_score?: number | null;
  quota_remaining_pct?: number | null;
  efficiency_score: number | null;
  cap_speed_ratio?: number | null;
  context_window?: number | null;
  recommended_tiers?: string[];
  capability_breakdown?: ModelCapabilityBreakdown | null;
  category?: string | null;
  unavailable_reason_code?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  probed_at?: string | null;
  clone_command?: string | null;
}

export interface ModelRankingUnavailableItem {
  candidate_key: string;
  display_name: string;
  model_id?: string | null;
  source_kind?: string;
  source_label?: string | null;
  profile_id?: string | null;
  profile_name?: string | null;
  primary_harness?: string | null;
  unavailable_reason_code: string;
  api_key_masked?: string | null;
  diagnostic_note?: string | null;
}

export interface ModelRankingSummary {
  total_candidates: number;
  verified_count: number;
  degraded_count: number;
  unreachable_count: number;
  subscribed_harnesses: string[];
  profile_count: number;
  active_count?: number;
}

export type ModelRoutingModeType = 'subscription_first' | 'hybrid_overflow' | 'api_fallback';

export type ModelRoutingReasonCodeType =
  | 'routing.subscriptionAbundant'
  | 'routing.primaryQuotaTight'
  | 'routing.primaryQuotaExhausted'
  | 'routing.runtimeCooldownActive'
  | 'routing.noActiveSubscription'
  | 'routing.allSubscriptionsExhausted'
  | 'routing.neverProbed';

export type HarnessQuotaStatusType = 'abundant' | 'tight' | 'exhausted' | 'unsubscribed';
export type RuntimeQuotaSignalKindType = 'rate_limited' | 'quota_exhausted';

export interface HarnessQuotaGroupItem {
  group_name: string;
  weekly_remaining_pct?: number | null;
  short_window_remaining_pct?: number | null;
  effective_remaining_pct?: number | null;
  quota_status?: HarnessQuotaStatusType | string;
  reset_at?: string | null;
}

export interface HarnessQuotaItem {
  agent_type: string;
  display_name?: string;
  installed?: boolean;
  subscription_status?: HarnessSubscriptionStatus | string;
  quota_status: HarnessQuotaStatusType | string;
  effective_remaining_pct?: number | null;
  weekly_remaining_pct?: number | null;
  short_window_remaining_pct?: number | null;
  reset_at?: string | null;
  quota_source?: string;
  active_signal_count?: number;
  quota_groups?: HarnessQuotaGroupItem[];
}

export interface RuntimeQuotaSignalItem {
  signal_id: string;
  harness: string;
  display_name?: string;
  model_group?: string | null;
  kind: RuntimeQuotaSignalKindType | string;
  source?: string;
  observed_at?: string | null;
  cooldown_until?: string | null;
  remaining_seconds?: number | null;
  hit_count?: number;
  summary?: string | null;
}

export interface ClearQuotaSignalsRequest {
  signal_id?: string;
  harness?: string;
  model_group?: string;
}

export interface ClearQuotaSignalsResponse {
  ok: boolean;
  cleared_count: number;
  server_boot_id?: string | null;
  ranking_rev?: number;
  probe_rev?: number;
  main_harness?: string;
  disabled_harnesses?: string[];
  routing_mode?: ModelRoutingModeType | string;
  routing_reason_code?: ModelRoutingReasonCodeType | string;
  routing_reason?: string;
  harness_quotas?: HarnessQuotaItem[];
  quota_signals?: RuntimeQuotaSignalItem[];
}

export interface ModelRankingRecommendations {
  best_efficiency: string | null;
  fastest_lookup: string | null;
  strongest_reasoning: string | null;
  long_context: string | null;
  concrete_execution?: string | null;
  hybrid_overflow_api?: string | null;
}

export interface ModelRankingsResponse {
  server_boot_id?: string | null;
  ranking_rev?: number;
  probe_rev?: number;
  schema_version?: string;
  snapshot_date: string | null;
  generated_at: string | null;
  trigger_source?: string | null;
  status?: string;
  stale?: boolean;
  refreshing?: boolean;
  next_scheduled_at?: string | null;
  schedule_id?: string | null;
  main_harness?: string;
  disabled_harnesses?: string[];
  routing_mode?: ModelRoutingModeType | string;
  routing_reason_code?: ModelRoutingReasonCodeType | string;
  routing_reason?: string;
  harness_quotas?: HarnessQuotaItem[];
  quota_signals?: RuntimeQuotaSignalItem[];
  proxy_advisory?: ProxyPathAdvisorySnapshot | null;
  summary: ModelRankingSummary;
  recommendations: ModelRankingRecommendations;
  items: ModelRankingItem[];
  unavailable_items?: ModelRankingUnavailableItem[];
}

export interface RefreshModelRankingsRequest {
  include_endpoint_probe?: boolean;
  harnesses?: string[] | null;
  force?: boolean;
}

export interface ModelRankingRefreshResponse {
  status: string;
  already_running?: boolean;
  run_id?: string | null;
  started_at?: string | null;
  message?: string | null;
}

export interface ModelRankingStatusResponse {
  status: 'idle' | 'running' | 'completed' | 'partial' | 'failed' | string;
  run_id?: string | null;
  stage?: string | null;
  completed_items?: number;
  total_items?: number;
  error_code?: string | null;
  error_message?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface HarnessNativeModelOption {
  id: string;
  label: string;
}

export interface HarnessModelsResponse {
  agent_type: string;
  models: HarnessNativeModelOption[];
  source: 'live' | 'cache' | 'fallback';
}

export interface BindHarnessOptions {
  nativeModel?: string | null;
  updateNativeModel?: boolean;
}

export interface ConnectionsResponse {
  /** Every bindable connection, subscription first. */
  connections: ProfileItem[];
  bindings: RoleBinding[];
  vendor_cores: VendorCore[];
  harnesses?: HarnessBinding[];
  proxy_advisory?: ProxyPathAdvisorySnapshot | null;
}

/**
 * 一个默认内核槽位此刻的实况。
 *
 * `agent_kernel` 是这个槽位**自己存**的那一家；跟随默认主 Agent 时为 `null`
 * （不是主槽位值的副本——存副本会造出两个会各自漂移的真源）。
 */
export interface RoleKernelDefaultView {
  role: 'main' | 'worker';
  agent_kernel: string | null;
  follows_main: boolean;
  /** 这一档实际会落到哪一家（跟随已解析）。 */
  effective_kernel: string;
  /** ready / not_installed / no_connection / unknown。 */
  availability: string;
  /** 命中历史失效默认。true 时界面回显该失效值并亮警示条，而不是把它藏起来。 */
  blocked: boolean;
  /** 失效原因代号，见 `agent.defaultNotInstalled` / `agent.defaultNoConnection` / `agent.defaultDisabled`。 */
  block_reason: string | null;
  /** 若由已临时禁用的存量默认优雅回退而来，标明原默认内核（如 `claude`）。 */
  fallback_from?: string | null;
  /** 服务端附带的只读说明。 */
  note?: string | null;
}

export interface AgentDefaultsResponse {
  main: RoleKernelDefaultView;
  worker: RoleKernelDefaultView;
  /** 每一家活跃内核的可用性，供下拉把用不了的项置灰。 */
  availability: Record<string, string>;
  /** worker 下拉首项的取值（「跟随默认主 Agent」）。 */
  follow_main_value: string;
}

/**
 * One agent CLI's standing as a place to activate a profile.
 *
 * Unofferable ones are listed too, disabled and with their reason — a checkbox
 * that is simply absent reads as an oversight rather than a decision.
 */
export interface ActivationTarget {
  agent_type: string;
  display_name: string;
  /** Whether frago can translate a profile into this CLI's config at all. */
  supported: boolean;
  installed: boolean;
  selectable: boolean;
  path?: string | null;
  unsupported_reason?: string | null;
  /** Which of a profile's channels this CLI uses; a profile without it cannot go here. */
  protocol?: string;
}

export interface ActivationTargetListResponse {
  targets: ActivationTarget[];
  /** Used when the caller names none — Claude Code, as activation always meant. */
  default_targets: string[];
}

export interface CreateProfileRequest {
  name: string;
  kind?: ConnectionKind;
  endpoint_type: string;
  /** Empty for a vendor CLI: its credential is that CLI's own login. */
  api_key?: string;
  url?: string | null;
  agent_type?: string | null;
  default_model?: string | null;
  sonnet_model?: string | null;
  haiku_model?: string | null;
  /** Model context window in tokens; null means "let each CLI decide". */
  context_window?: number | null;
  /** Antigravity CLI (agy 1.4.12) fixed context window tier ("256K" | "512K" | "900K"). */
  agy_context_window?: AgyContextWindowTier | null;
  channels?: ProfileChannelInput[];
}

/**
 * Only the keys present are touched, and an empty string clears that field —
 * that is how a model override gets removed. `api_key` is the exception: it is
 * never prefilled in the form, so blank there means "keep the saved key".
 */
export interface UpdateProfileRequest {
  name?: string;
  kind?: ConnectionKind;
  endpoint_type?: string;
  api_key?: string;
  url?: string | null;
  agent_type?: string | null;
  default_model?: string | null;
  sonnet_model?: string | null;
  haiku_model?: string | null;
  /** Sent as null to clear the window; omitted keeps what is saved. */
  context_window?: number | null;
  /** Sent as null to clear the agy tier; omitted keeps what is saved. */
  agy_context_window?: AgyContextWindowTier | null;
  /** Omitted keeps the saved channels; `[]` drops them. */
  channels?: ProfileChannelInput[];
}

export interface GuideCategory {
  id: string;
  title: {
    en: string;
    'zh-CN': string;
  };
  description: {
    en: string;
    'zh-CN': string;
  };
  order: number;
  icon: string;
}

export interface GuideChapter {
  id: string;
  category: string;
  order: number;
  files: {
    en: string;
    'zh-CN': string;
  };
  question_count: number;
}

export interface GuideMeta {
  version: string;
  last_updated: string;
  languages: string[];
  categories: GuideCategory[];
  chapters: GuideChapter[];
}

export interface GuideTocItem {
  level: number;
  title: string;
  anchor: string;
}

export interface GuideContent {
  id: string;
  title: string;
  category: string;
  content: string;
  metadata: {
    version: string;
    last_updated: string;
    tags: string[];
    order: number;
  };
  toc: GuideTocItem[];
}

export interface GuideSearchMatch {
  question: string;
  snippet: string;
  anchor: string;
}

export interface GuideSearchResult {
  chapter_id: string;
  chapter_title: string;
  matches: GuideSearchMatch[];
}

export interface GuideSearchResponse {
  query: string;
  total: number;
  results: GuideSearchResult[];
}

export interface TaskIngestionChannel {
  name: string;
  poll_recipe: string;
  notify_recipe: string;
  poll_interval_seconds: number;
  poll_timeout_seconds: number;
}

export interface TaskIngestionGetResponse {
  enabled: boolean;
  channels: TaskIngestionChannel[];
  available_recipes: string[];
  restart_supported: boolean;
}

export interface TaskIngestionPutResponse {
  status: string;
  requires_restart: boolean;
  message?: string;
}

export type ClaudeSessionHuman = 'human' | 'maybe' | 'agent';

export interface ClaudeSessionItem {
  sid: string;
  human: ClaudeSessionHuman;
  human_reason: string;
  name: string | null;
  title: string | null;
  recap: string | null;
  ai_title: string | null;
  last_prompt: string | null;
  first_user_preview: string;
  first_user_full: string;
  last_assistant_preview: string;
  first_interaction_at: string | null;
  first_interaction_ts: number | null;
  last_interaction_at: string | null;
  last_interaction_ts: number | null;
  cwd: string | null;
  branch: string | null;
  project: string;
  n_user_messages: number;
  n_assistant_messages: number;
  resume_command: string;
}

export interface ClaudeSessionsResponse {
  scanned_at: string;
  range: {
    since: string | null;
    until: string | null;
    since_ts: number;
    until_ts: number;
  };
  projects_root: string;
  scanned_files: number;
  matched_sessions: number;
  sessions: ClaudeSessionItem[];
}

export interface ClaudeSessionBlock {
  type: 'text' | 'thinking' | 'tool_use' | 'tool_result' | 'image';
  text?: string;
  // tool_use
  name?: string;
  tool_input?: unknown;
  tool_id?: string | null;
  // tool_result
  content?: string;
  is_error?: boolean;
}

export interface ClaudeSessionMessage {
  role: 'user' | 'assistant';
  text: string;
  blocks?: ClaudeSessionBlock[];
  timestamp: string | null;
}

export interface ClaudeSessionDetail {
  sid: string;
  path: string;
  total_messages: number;
  returned_messages: number;
  truncated: boolean;
  messages: ClaudeSessionMessage[];
  resume_command: string;
  // Phase 1: transcript_completion probe — whether the latest turn finished
  // (collapse the progress bar) or is still streaming / tool-using.
  done?: boolean;
  stop_reason?: string | null;
  // Marker (terminal record uuid). The composer records it before sending and
  // polls until done with a *changed* marker, so a stale prior-turn done can't
  // collapse the progress bar before the new reply lands.
  last_uuid?: string | null;
}

// PA (Primary Agent) resident sessions — the conversations PA itself is
// holding open (one per conv_key, e.g. a Feishu chat), distinct from the
// general ~/.claude/projects scan above. `sid` is the same uuid5-derived
// claude session id the resident tmux session and transcript watcher use,
// so it lines up with /api/claude-sessions/{sid} and `claude --resume`.
export interface PaSessionItem {
  conv_key: string;
  channel: string;
  group_name: string;
  sid: string;
  resume_command: string;
}

export interface PaSessionsResponse {
  sessions: PaSessionItem[];
}

export interface PaSessionSendResponse {
  sid: string;
  status: 'ready' | 'activating' | string;
  msg_id: string;
}

export interface TokenDayBucket {
  input: number;
  output: number;
  cache_creation: number;
  cache_read: number;
  total: number;
}

export interface TokenCalendarResponse {
  month: string;
  days: Record<string, TokenDayBucket>;
  month_total: TokenDayBucket;
  computed_at: string;
}

/** 一档订阅额度。`resets_at` 是 Claude Code 的原话，带着人自己的时区名。 */
export interface ClaudeUsageBucket {
  percent: number;
  resets_at: string | null;
  /** 型号那一档才有：Fable / Opus / … */
  label?: string | null;
}

/**
 * 本机 Claude Code 的订阅额度。`available` 为假就是这台机器答不出这件事——没装
 * Claude Code，或者用的是 API key 而不是订阅。
 */
export interface ClaudeUsage {
  available: boolean;
  disabled?: boolean;
  session: ClaudeUsageBucket | null;
  week_all: ClaudeUsageBucket | null;
  week_model: ClaudeUsageBucket | null;
  checked_at: string | null;
  error: string | null;
}

/** 一场 agent 会话由什么承载：tmux 里的 CLI agent，还是只有常驻进程的 CoreAgent。 */
export type AgentSessionKind = 'tmux' | 'coreagent';

/**
 * 本机一场 agent 会话进程。
 *
 * `idle_secs` 说的是「自最后一次把话说完起过了多久」，不是 tmux 那边的活动时间——
 * 后者被 claude 界面自己的重绘推着走，实测同一批会话两个口径能差出四个多小时。
 * 判不出来（找不到记录、这一轮还没说完）为 null，界面显示「—」而不是编一个 0。
 */
export interface TmuxSessionItem {
  /** 清单里的唯一把手：tmux 行是会话名，CoreAgent 行是会话编号 */
  name: string;
  /** 界面上显示的名字 */
  label: string;
  session_id: string | null;
  stop_reason: string | null;
  last_stop_at: string | null;
  idle_secs: number | null;
  /** 最后一段回答的截取，够认出这是哪一场会话 */
  excerpt: string;
  memory_mb: number;
  /** 此刻仍在干活（转轮在转，或派出去的后台 shell 没回来）——不许批量关 */
  busy: boolean;
  /** 归工作台那个会话池管 */
  managed: boolean;
  /** 窗格前台跑的不是登录 shell（agent 还在）；问不出为 null。旧服务端不给 */
  client_alive?: boolean | null;
  /** 停在待输入态等人说下一句；判不出（不是 Claude Code）为 null。旧服务端不给 */
  awaiting_input?: boolean | null;
  /** 收尾原话：保留句末，超长截开头。旧服务端不给 */
  closing_text?: string;
  /** 承载方式。旧服务端不给时按 tmux 处理 */
  kind?: AgentSessionKind;
  /** CoreAgent 的运行状态（starting / idle / busy）；tmux 行恒为 null */
  state?: string | null;
  /** 工作目录，CoreAgent 行用来认出这是哪一场 */
  directory?: string | null;
}

/**
 * 会话页「For you」要的一行（`GET /api/system/tmux-sessions/waiting`）。
 *
 * 与清点浮窗同源同判据，少了内存与截取。`awaiting_input` 只对认得出记录的 Claude Code
 * 会话判，别家客户端与非 frago 起的 tmux 一律 null，界面一律不挂。
 */
export interface TmuxWaitingItem {
  name: string;
  session_id: string | null;
  client_alive: boolean | null;
  awaiting_input: boolean | null;
  stop_reason: string | null;
  last_stop_at: string | null;
  closing_text: string;
}

export interface TmuxWaitingResponse {
  sessions: TmuxWaitingItem[];
}

export interface TmuxSessionsResponse {
  sessions: TmuxSessionItem[];
  total: number;
  total_memory_mb: number;
  /** 「闲了多久算该清」的门槛，小时。跟后台自动回收那条线是两回事 */
  cleanup_idle_hours: number;
}

export interface CloseTmuxSessionResult {
  name: string;
  ok: boolean;
  via: string;
  error: string | null;
}

export interface CloseTmuxSessionsResponse {
  results: CloseTmuxSessionResult[];
  closed: number;
  failed: number;
}

/** 左下角那个数字：只有个数和内存，不带任何一场会话的内容。 */
export interface TmuxSessionsCount {
  total: number;
  total_memory_mb: number;
}

/**
 * 环境仪表盘的一格。
 *
 * 两个版本号都可能为空，含义不同：`current` 空是这台机器上没装，`latest` 空是外面
 * 没有可查的版本源（WorkBuddy 只发桌面版）。界面两种都画成「—」，但前者要标成缺失。
 */
export interface EnvironmentItem {
  id: string;
  name: string;
  /** frago 本体 / 必装 / 选装 / agent 命令行，决定它排在哪一组 */
  group: 'frago' | 'required' | 'optional' | 'agent';
  required: boolean;
  installed: boolean;
  current: string | null;
  latest: string | null;
  outdated: boolean;
}

export interface EnvironmentResponse {
  items: EnvironmentItem[];
  os: string;
  /** frago 自己从哪儿装的：local 本地构建、index 索引、unknown */
  frago_source: 'local' | 'index' | 'unknown' | string;
  /** 外面那批版本号上次问到的时间，unix 秒 */
  checked_at: number | null;
}

/**
 * 一样东西这一轮升级到哪一步了。
 *
 * 五档：pending 排着队、running 正在跑、ok 升成了、skipped 不用升、failed 没升成。
 * `message` 是给人看的那句结论，失败时它说的是卡在哪。
 */
export interface EnvironmentUpgradeItemState {
  state: 'pending' | 'running' | 'ok' | 'skipped' | 'failed' | string;
  message: string;
  before: string | null;
  after: string | null;
}

export interface EnvironmentUpgradeResponse {
  /** 提交时才有意义：已经有一批在跑时为 false，返回的是那一批的进度 */
  accepted: boolean;
  running: boolean;
  order: string[];
  items: Record<string, EnvironmentUpgradeItemState>;
  started_at: number | null;
  finished_at: number | null;
}

// ============================================================
// 会话页标注 — 记录流里被引用或暂存过的文字
// ============================================================

/**
 * quote＝点过「引用」；stack＝点过「暂存」，进右栏下半的列表；branch＝从这段原文起过分支会话
 * （spec 20260928-webui-session-branch）。branch 只由服务端在起分支时追加，页面不新建。
 */
export type WorkbenchMarkKind = 'quote' | 'stack' | 'branch';

/**
 * 记录流里被引用或暂存过的一段文字。存在该会话备份目录的 `workbench-marks.json` 里，
 * 换浏览器、刷新都还在。
 */
export interface WorkbenchMark {
  /** 页面生成，`mk_` 加一串随机字。 */
  id: string;
  kind: WorkbenchMarkKind;
  /** 圈选起点所在那条记录的编号。编号来自原始会话，刷新后不变。 */
  record_id: string;
  /** 圈中的原文，去掉首尾空白。 */
  text: string;
  /** 这段文字在那条记录正文里第几次出现（从 0 起），区分同一条里的重复文字。 */
  occurrence: number;
  /** 暂存时写下的想法，可为空。引用不用。 */
  note: string;
  /** 只有暂存用：经列表「填入」进过输入框、随后发出去了。 */
  used: boolean;
  /** 毫秒时间戳。 */
  created_at: number;
  used_at: number | null;
  /** 只有分支用：分出去的那场会话。 */
  child_session_id?: string;
  /** 只有分支用：收口没有。与会话关系账里那一条由服务端同一个动作一起改，页面只读。 */
  closed?: boolean;
}

/** 一场会话的全部标注。数组顺序就是暂存列表的显示顺序（引用也在里面，只是不进列表）。 */
export interface SessionMarks {
  version: number;
  marks: WorkbenchMark[];
}

/**
 * 会话文件预览（FileViewer）里对某份文件代码行留下的批注。
 * 关联存入 `~/.frago/sessions/<family>/<session_id>/file-annotations.json`。
 */
export interface FileAnnotation {
  id: string;
  file: string;
  line_start: number;
  line_end: number;
  quote: string;
  note: string;
  created_at: number;
  /** 是否已打包填入对话框（已发送默认不再随下次打包带出，仍可手动切回待发送） */
  sent?: boolean;
}

export interface SessionFileAnnotations {
  version: number;
  trace_path?: string;
  annotations: FileAnnotation[];
}

// ============================================================
// 会话分支 — 圈一段原文起一场新会话处理旁支问题
// ============================================================

/** 起分支：从哪条记录、哪段原文分出去，人写的那句话与可选挂带的附件 / skill。 */
export interface BranchRequest {
  record_id: string;
  text: string;
  occurrence: number;
  note: string;
  images?: string[];
  documents?: { name: string; data: string }[];
  skills?: string[];
  employee?: string;
}

/**
 * 起分支的回执。前七项与新建会话同一个形状（编号要等认领时 `session_id` 为 null，拿
 * `handle` 去问），外加第一句话、原地提示用的标题与记账结果。
 */
export interface BranchLaunch {
  handle: string;
  agent: string;
  display_name: string;
  cwd: string;
  session_id: string | null;
  error: string | null;
  finished: boolean;
  /** 服务端拼好、已经投给分支会话的第一句话。 */
  text: string;
  /** 原地提示里这场分支叫什么（人写的那句话开头）。 */
  title: string;
  /** 关系账记上没有。编号要等认领时起的那一刻还不知道，为 null。 */
  recorded: boolean | null;
  /** 主线的分支标注存下没有。存不了标注的那一家为 false；还不知道为 null。 */
  mark_saved: boolean | null;
  mark_id: string | null;
}

/** 收口的两种来路：分支里「带回主线」后发出，或主线上手动标记。 */
export type BranchCloseBy = 'bring-back' | 'manual';

export interface BranchCloseResult {
  parent_session_id: string;
  child_session_id: string;
  closed_at: number | null;
  closed_by: BranchCloseBy | null;
  /** 主线标注改上没有。那一家存不了标注时为 false，不算失败。 */
  mark_updated: boolean;
}

// ============================================================
// 会话里动过哪些文件
// ============================================================

/** 这一档的文件是这场会话新增的、改的、删掉的，还是仅在对话里引用打开预览的。 */
export type SessionFileAction = 'created' | 'modified' | 'deleted' | 'referenced';

/**
 * 这场会话写、改或删过的一个文件。
 *
 * 服务端从会话自己的记录里读出来的，页面只读。它是**下界**不是全集：经 shell 命令改的
 * 文件哪一家都不留结构化字段；会话工具自己的临时区不算在内。
 */
export interface SessionFileRow {
  /** 记录里写的那个路径，原样（可能是 `~` 开头；codex 补丁里那种相对的已按会话目录拼全）。 */
  path: string;
  /** 按这场会话**最后**动它那一下定档（详见 `session_files.py`）：最后是删算删，否则从未先删过且首写是写工具算新建，其余算改。 */
  action: SessionFileAction;
  /** 这场会话对它动了几次。 */
  count: number;
  /** 第一次动它的那条记录的序号，清单按它排。 */
  first_seq: number;
}

/**
 * 取一份文件的内容。读不到内容时 `text` 为 null，原因写在 `reason` 里——
 * 过大、读不成文本、无权限不可读各是一种，界面照实写出来，NEVER 给半份当整份。
 *
 * 文件已经不在了不是这一档：那一条服务端直接回 404。
 */
export interface SessionFileContent {
  path: string;
  /** 磁盘上的字节数。 */
  size: number;
  /** 文件内容。读不到时为 null，看 `reason`。 */
  text: string | null;
  /** 没给内容的原因。给了内容时为 null。 */
  reason: 'too-large' | 'not-text' | 'unreadable' | null;
  /** 服务端权威判定：当前会话是否允许通过编辑接口写入该文件。 */
  writable?: boolean;
}

/** 对照里的一格。`null` 表示这一侧这一行没有东西（整行删掉、或整份都是新增）。 */
export interface FileDiffCell {
  /** `" "` 没改、`"-"` 删掉、`"+"` 新增。 */
  sign: ' ' | '-' | '+';
  /** 行号。 */
  no: number;
  text: string;
}

/** 左边那一侧（改动之前）为什么没有。有左边时为 null。 */
export type FileDiffBefore = 'new' | 'not-git' | 'too-large';

/** 一份文件「改动之前」与「现在」两边的对照。 */
export interface SessionFileDiff {
  path: string;
  size: number;
  /** 现在这一份读不出来的缘由；正常时 null。 */
  reason: 'too-large' | 'not-text' | 'unreadable' | 'too-many-lines' | null;
  /** 左边那一侧为什么没有，见 {@link FileDiffBefore}。 */
  before: FileDiffBefore | null;
  /** 左边那一侧从哪儿来（例如 `git HEAD`）。没有左边时为 null。 */
  source: string | null;
  /** 对齐好的两列，每一行是一对格子；读不出来时为 null。 */
  rows: [FileDiffCell | null, FileDiffCell | null][] | null;
}

/** 在浮窗 Edit 模式保存文本文件后的返回结构，同时返回更新后的内容与最新对照。 */
export interface SessionFileWriteResult extends SessionFileContent {
  diff: SessionFileDiff;
}

// ============================================================
// 文件浏览器
// ============================================================

/**
 * 目录里的一条。读不到属性的条目（断链的符号链接之类）服务端已经跳过。
 *
 * 与 `DirectoryEntry` 不是一回事：那一条是「挑一个工作目录」用的，只有名字和路径、
 * 只报子目录；这一条是文件浏览器用的，文件也要、还要摆大小与时间。
 */
export interface FileEntry {
  name: string;
  is_dir: boolean;
  /** 目录为 null——它的大小是它这个条目本身的，不是里面那些东西加起来的。 */
  size: number | null;
  /** 本地时间的 ISO 字符串，秒精度。 */
  modified: string;
}

/** 一次目录列举。 */
export interface FileListing {
  /** 解析之后的绝对路径，页面照它摆面包屑。 */
  path: string;
  entries: FileEntry[];
}

/**
 * 一份文件交给 viewer 之后的结果。
 *
 * `url` 与 WebUI 同源，页面直接嵌它就行——渲染是服务端做的，前端不重做一遍。
 */
export interface ViewerPrep {
  content_id: string;
  url: string;
  title: string;
}

/**
 * 圈中的那段文字是不是这场会话这边的一份真文件。
 *
 * 服务端只回答在不在，不读内容。`resolved` 是它按这场会话自己的工作目录解出来的绝对
 * 路径——相对路径在界面这一侧解不出可信的答案，两边必须用同一个。
 */
export interface PathProbe {
  /** 界面交上去的那一段原样。 */
  path: string;
  /** 解出来的绝对路径；解不出（基准缺了、爬出了工作目录）时为 null。 */
  resolved: string | null;
  exists: boolean;
  is_file: boolean;
  is_dir?: boolean;
  /** 是文件时的字节数；否则 null。浮层拿它挡住过大的文件。 */
  size: number | null;
}

/**
 * 会话终端视图（Terminal View）抓屏快照。
 *
 * `source`:
 * - `"tmux"`：实时从存活的 `frago-agent-<sid>` tmux 窗格抓出的带 ANSI 屏幕文本
 * - `"saved_pane"`：tmux 会话已退出（如单轮 CoreAgent Worker 跑完），从留底终端日志读取
 * - `"none"`：既无活着的 tmux 会话，也没有留底终端日志
 */
export interface SessionTerminalSnapshot {
  session_id: string;
  alive: boolean;
  tmux_name: string | null;
  pane_command: string | null;
  client_alive: boolean | null;
  busy: boolean;
  memory_mb: number;
  source: 'tmux' | 'saved_pane' | 'none';
  content: string;
  hosting_mode?: 'tmux' | 'saved_pane' | 'headless_subprocess' | 'unmounted';
  resumable?: boolean;
  unmount_reason?:
    | 'session_gone'
    | 'not_resumable'
    | 'headless_running'
    | 'not_mounted'
    | string
    | null;
}

/** 当前会话自身的启动来源（如果它是由父会话派发/分支，或由定时任务触发）。 */
export interface SessionLaunchedBy {
  session_id: string | null;
  title: string | null;
  family: string | null;
  relation_kind: 'dispatch' | 'branch' | 'handoff' | string | null;
  origin: string;
  source: 'session_origin' | 'async_dispatch' | 'local_ops' | string;
  label: string;
}

export type SessionChildrenHostMode =
  | 'none'
  | 'managed_tmux'
  | 'managed_coreagent'
  | 'external_cli';

/** 派生子会话状态条目的汇总。 */
export interface SessionChildSession {
  session_id: string;
  title: string;
  family: string;
  relation_kind: 'dispatch' | 'branch' | 'handoff' | string;
  origin: string;
  status: 'running' | 'delivering' | 'done' | 'error' | 'idle' | 'awaiting_input';
  lifecycle_state?: string | null;
  depth?: number;
  is_running: boolean;
  alive: boolean;
  in_tmux: boolean;
  tmux_name: string | null;
  launched_by_session_id: string;
  launched_by_title: string;
  launched_by_label: string;
  source: 'session_origin' | 'async_dispatch' | 'both' | string;
  job_id: string | null;
  delivery_state: string | null;
  employee_id: string | null;
  prompt_head: string;
  started_at: number | null;
  last_active_at: number | null;
}

/** 折叠归并在顶层后台命令进程下的单个派生子进程明细。 */
export interface SessionChildSubprocess {
  pid: number;
  ppid: number;
  comm: string;
  command: string;
  elapsed: string;
  state: string;
  kind: 'agent_cli' | 'subshell' | 'command' | string;
  linked_session_id?: string | null;
}

/** 在本机 tmux 窗格或 claude --resume 进程树下探测到的活跃子进程（按顶层命令归并）。 */
export interface SessionChildProcess {
  pid: number;
  ppid: number;
  comm: string;
  command: string;
  elapsed: string;
  state: string;
  is_running: boolean;
  kind: 'agent_cli' | 'subshell' | 'command' | string;
  source: 'tmux_pane' | 'process_tree' | 'coreagent_runner' | string;
  tmux_name: string | null;
  host_session_id: string;
  launched_by_pid: number;
  launched_by_comm: string;
  launched_by_session_id: string;
  launched_by_label: string;
  linked_session_id: string | null;
  subprocess_count?: number;
  subprocesses?: SessionChildSubprocess[];
}

export interface SessionChildrenSummary {
  total_children: number;
  running_children: number;
  delivering_children: number;
  total_processes: number;
  running_processes: number;
  has_running: boolean;
  host_alive: boolean;
  host_mode?: SessionChildrenHostMode;
  external_host_alive?: boolean;
}

export interface SessionChildrenResponse {
  session_id: string;
  launched_by: SessionLaunchedBy | null;
  summary: SessionChildrenSummary;
  child_sessions: SessionChildSession[];
  child_processes: SessionChildProcess[];
}

// ============================================================
// 统一待拍板收件箱（Decision Inbox / PM-RELEASE-20261124-TODO-TOP2-1）
// ============================================================

export type DecisionInboxSource = 'schedule' | 'session' | 'channel_card';
export type DecisionInboxActionType =
  | 'single-choice'
  | 'multi-choice'
  | 'binary'
  | 'text-answer'
  | 'choice-and-text'
  | 'choice';
export type DecisionInboxRisk = 'low' | 'medium' | 'high';
export type DecisionInboxStatus =
  | 'pending'
  | 'snoozed'
  | 'resolved'
  | 'rejected'
  | 'expired'
  | 'superseded';

export interface DecisionInboxOption {
  key: string;
  label: string;
  effect?: string;
  recommended?: boolean;
  reversible?: boolean;
}

export interface DecisionInboxItem {
  proposal_id: string;
  dedup_key: string;
  source: DecisionInboxSource;
  source_label: string;
  action_type: DecisionInboxActionType;
  risk: DecisionInboxRisk;
  risk_label: string;
  irreversible: boolean;
  title: string;
  summary: string;
  why: string;
  skip_reason: string;
  impact_scope: string;
  evidence: string;
  options: DecisionInboxOption[];
  recommended: string | null;
  selected_opt: string | null;
  draft: string | null;
  suggestion: string | null;
  suggestions?: string[];
  multi?: boolean;
  session_id: string | null;
  session_title?: string | null;
  schedule_id: string | null;
  schedule_name: string | null;
  employee_id: string | null;
  employee_name: string | null;
  employee_color: string | null;
  employee_avatar?: EmployeeAvatarResolved | null;
  work_source?: string | null;
  channel_label?: string | null;
  status: DecisionInboxStatus;
  ttl_hours: number | null;
  created_at: number;
  card_created_at?: number;
  card_record_id?: string | null;
  card_record_ids?: string[];
  pending_card_count?: number;
  is_navigable_session?: boolean;
  updated_at: number;
  last_seen_at: number;
  expires_at: number | null;
  occurrence_count: number;
  last_reversible_from_state: string | null;
  resolution: Record<string, unknown> | null;
  schedule_notified_at?: number | null;
}

export interface DecisionInboxQueryParams {
  status?: 'all' | 'pending' | 'snoozed';
  source?: 'all' | 'schedule' | 'session';
  scope?: 'all' | 'navigable_sessions';
  sort?: 'updated_desc' | 'oldest_first';
  exclude_session_id?: string;
  limit?: number;
  window_days?: number;
}

export interface DecisionInboxCounts {
  pending: number;
  schedule: number;
  session: number;
  snoozed: number;
}

export interface DecisionInboxListResponse {
  items: DecisionInboxItem[];
  counts: DecisionInboxCounts;
  total?: number;
}

export interface DecisionInboxMutationResponse {
  item: DecisionInboxItem;
  counts: DecisionInboxCounts;
  dispatch?: Record<string, unknown> | null;
}

export interface ResolveDecisionRequest {
  choice?: string | null;
  choices?: string[] | null;
  answer_text?: string | null;
  note?: string | null;
  actor?: string;
}

export interface RejectDecisionRequest {
  note?: string | null;
  actor?: string;
}

export type CallbackInboxBlockedReason =
  | 'blocked_by_card'
  | 'human_queue_pending'
  | 'injecting'
  | 'session_busy'
  | 'not_stopped'
  | 'invalid_session'
  | string
  | null;

export interface CallbackInboxItem {
  job_id: string;
  kind: 'worker' | 'employee' | 'clone' | string;
  mode: string;
  target_session_id: string;
  target_name: string | null;
  employee_id: string | null;
  clone_depth?: number;
  clone_label?: string | null;
  cwd?: string | null;
  report_file?: string | null;
  task_summary: string;
  exit_code: number | null;
  delivery_state: 'queued' | 'delivering' | string;
  worker_finished_at: string | null;
  updated_at: string;
}

export interface CallbackInboxSummary {
  count: number;
  blocked_reason: CallbackInboxBlockedReason;
  items: CallbackInboxItem[];
  inbox_rev?: number;
}

export interface CallbackInboxResponse extends CallbackInboxSummary {
  sid: string;
}

export interface DrainCallbackInboxResponse extends CallbackInboxResponse {
  delivered?: boolean;
  reason?: string | null;
  delivered_job_ids?: string[];
}

export type {
  ActiveDispatchRunState,
  DispatchExecutionOutcome,
  DispatchKind,
  DispatchMode,
  DispatchModelSource,
  DispatchPromptSource,
  DispatchRunProjection,
  DispatchRunState,
  SessionDispatchesProjection,
  TerminalDispatchRunState,
} from '@/ontology/runtime';

export interface SessionDispatchesSummary {
  dispatch_rev: number;
  active_count: number;
  awaiting_decision_count: number;
  stalled_count: number;
  awaiting_delivery_count: number;
  items: import('@/ontology/runtime').DispatchRunProjection[];
}

export interface SessionDispatchesResponse extends SessionDispatchesSummary {
  session_id: string;
  server_boot_id?: string | null;
}

export type DesktopNarrationMode = 'broadcast' | 'mute_audio' | 'silent';

export interface DesktopNarrationModeResponse {
  narration_mode: DesktopNarrationMode;
}

export type {
  ProxyAdvisoryAffectedConnection,
  ProxyAdvisoryCheckStatus,
  ProxyAdvisoryMigrationStepCode,
  ProxyAdvisoryReasonCode,
  ProxyAdvisorySeverity,
  ProxyAdvisoryStatus,
  ProxyPathAdvisorySnapshot,
  RecordGuardBlockProjection,
  SessionIndexHealthReasonCode,
  SessionIndexHealthSnapshot,
  SessionIndexHealthStatus,
  SessionLivenessFields,
  SessionLivenessTier,
  StalledReasonCode,
};

export interface TriggerSessionIndexSyncRequest {
  mode?: 'incremental' | 'full';
}

export interface TriggerSessionIndexSyncResponse
  extends Partial<Omit<SessionIndexHealthSnapshot, 'status'>> {
  ok?: boolean;
  status?: SessionIndexHealthStatus | string;
  already_running?: boolean;
  health?: SessionIndexHealthSnapshot | null;
  session_index_sync?: SessionIndexHealthSnapshot | null;
  error?: string | null;
}

export interface ReconcileSessionsRequest {
  session_ids: string[];
}

export interface ReconcileSessionsResponse {
  ok?: boolean;
  reconciled_ids?: string[];
  still_alive_ids?: string[];
  still_live_ids?: string[];
  failed_ids?: string[];
  reconciled_count?: number;
  still_alive_count?: number;
  still_live_count?: number;
  error?: string | null;
}

export interface RecheckProxyAdvisoryResponse {
  ok?: boolean;
  proxy_advisory?: ProxyPathAdvisorySnapshot | null;
  server_boot_id?: string | null;
  advisory_rev?: number;
  status?: ProxyAdvisoryStatus;
  severity?: ProxyAdvisorySeverity;
  reason_code?: ProxyAdvisoryReasonCode;
  cutoff_date?: string | null;
  days_remaining?: number | null;
  checked_at?: string | null;
  affected_connections?: ProxyAdvisoryAffectedConnection[];
  migration_step_codes?: ProxyAdvisoryMigrationStepCode[];
  error?: string | null;
}



