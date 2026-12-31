/**
 * Frago Client Readonly Surface Projections Runtime (v2.1.0 · PM-RELEASE-20261219-MODEL-RANKING).
 *
 * 严格遵守单向零侵入红线：
 * - 仅依赖纯 TypeScript，不引入 react / zustand / IndexedDB / fetch / window / document / @/stores / @/hooks / @/components / @/api；
 * - 严禁硬编码面向用户的中文/英文提示文案，只输出结构化状态枚举、脱敏掩码与分区结果；
 * - 后端 frago.json 仍是唯一权威真源，本模块仅做只读投影守卫：
 *   1) 单调水标防倒退与 server_boot_id 重置（acceptMonotonicReadonlySnapshot）
 *   2) API Key 与诊断文本双层脱敏兜底（sanitizeMaskedApiKey / sanitizeDiagnosticText）
 *   3) 订阅判定铁律（isHarnessOfficiallySubscribed）与单行局部重试隔离（mergeHarnessSubscriptionProbeSnapshot）
 *   4) 未订阅 / 缺密钥 / 退役 workbuddy / ASR 非对话通道硬隔离（partitionModelRankingItems）
 */

export interface ReadonlySnapshotWatermark {
  serverBootId: string | null;
  rev: number;
}

export interface MonotonicSnapshotEnvelope<T> {
  serverBootId?: string | null;
  rev?: number | null;
  payload: T;
}

export type MonotonicSnapshotRejectReason = 'stale_rev' | 'invalid_rev';

export interface MonotonicSnapshotDecision<T> {
  accepted: boolean;
  bootReset: boolean;
  reason?: MonotonicSnapshotRejectReason;
  watermark: ReadonlySnapshotWatermark;
  payload: T;
}

function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0;
}

export function emptyReadonlyWatermark(): ReadonlySnapshotWatermark {
  return { serverBootId: null, rev: 0 };
}

/**
 * 契约护栏：只读快照单调水标裁决纯函数。
 * - 若 server_boot_id 变更，重置水标并接受新快照（bootReset=true）；
 * - 同 server_boot_id 下，若入参携带 rev < current.rev，拒绝慢回包覆盖新 WS/手动刷新结果；
 * - 若入参未携带 rev（后端兼容缺省），仅当 current.rev === 0 或 bootReset 时接受，避免无水标旧响应倒退高水标快照。
 */
export function acceptMonotonicReadonlySnapshot<T>(
  currentWatermark: ReadonlySnapshotWatermark | null,
  currentPayload: T,
  incoming: MonotonicSnapshotEnvelope<T>
): MonotonicSnapshotDecision<T> {
  const prevWm = currentWatermark ?? emptyReadonlyWatermark();
  const incomingBoot =
    typeof incoming.serverBootId === 'string' && incoming.serverBootId.trim().length > 0
      ? incoming.serverBootId.trim()
      : null;

  const bootReset = Boolean(
    incomingBoot && prevWm.serverBootId && incomingBoot !== prevWm.serverBootId
  );

  const hasExplicitRev = incoming.rev !== undefined && incoming.rev !== null;
  if (hasExplicitRev && !isNonNegativeInteger(incoming.rev)) {
    return {
      accepted: false,
      bootReset: false,
      reason: 'invalid_rev',
      watermark: prevWm,
      payload: currentPayload,
    };
  }

  const incomingRev = hasExplicitRev ? (incoming.rev as number) : 0;

  if (!bootReset && currentWatermark !== null) {
    if (hasExplicitRev && incomingRev < prevWm.rev) {
      return {
        accepted: false,
        bootReset: false,
        reason: 'stale_rev',
        watermark: prevWm,
        payload: currentPayload,
      };
    }
    if (!hasExplicitRev && prevWm.rev > 0) {
      return {
        accepted: false,
        bootReset: false,
        reason: 'stale_rev',
        watermark: prevWm,
        payload: currentPayload,
      };
    }
  }

  const nextWatermark: ReadonlySnapshotWatermark = {
    serverBootId: incomingBoot ?? (bootReset ? null : prevWm.serverBootId),
    rev: bootReset ? incomingRev : Math.max(prevWm.rev, incomingRev),
  };

  return {
    accepted: true,
    bootReset,
    watermark: nextWatermark,
    payload: incoming.payload,
  };
}

export interface MaskedKeyResult {
  masked: string;
  forcedRedaction: boolean;
}

const ALREADY_MASKED_RE = /(?:\*{3,}|•{3,})/;
const KNOWN_SECRET_PREFIX_RE =
  /^(?:sk-[a-zA-Z0-9_-]{8,}|Bearer\s+\S+|AIza[0-9A-Za-z_-]{12,}|gsk_[0-9A-Za-z_-]{12,}|ghp_[0-9A-Za-z_-]{12,}|xox[baprs]-[0-9A-Za-z_-]{10,}|hf_[0-9A-Za-z_-]{12,}|ant-[0-9A-Za-z_-]{12,})$/i;
const CONTINUOUS_SECRET_RE = /^[A-Za-z0-9._:/+=_-]{16,}$/;

/**
 * 双层 API Key 客户端脱敏兜底纯函数。
 * 正常情况服务端已下发如 `sk-o****9048` / `••••3998`；若意外透出明文长密钥或 Bearer Token，
 * 客户端强制折叠为 `<prefix>****<suffix>`，绝不把明文写进 DOM 或任何内存视图。
 */
export function sanitizeMaskedApiKey(raw: string | null | undefined): MaskedKeyResult {
  if (typeof raw !== 'string') {
    return { masked: '', forcedRedaction: false };
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return { masked: '', forcedRedaction: false };
  }

  // 若已带脱敏掩码且不包含连续 12 位以上疑似未掩明文段，直接放行
  if (ALREADY_MASKED_RE.test(trimmed)) {
    const cleaned = trimmed.replace(/^Bearer\s+/i, '');
    const segments = cleaned.split(/\*{3,}|•{3,}/);
    const hasOverlongUnmaskedSegment = segments.some((seg) => seg.length >= 12);
    if (!hasOverlongUnmaskedSegment) {
      return { masked: cleaned, forcedRedaction: false };
    }
  }

  const strippedBearer = trimmed.replace(/^Bearer\s+/i, '').trim();
  const looksLikeRawSecret =
    /^Bearer\s+/i.test(trimmed) ||
    KNOWN_SECRET_PREFIX_RE.test(trimmed) ||
    CONTINUOUS_SECRET_RE.test(strippedBearer);

  if (!looksLikeRawSecret && strippedBearer.length < 12) {
    return { masked: strippedBearer, forcedRedaction: false };
  }

  if (strippedBearer.length <= 8) {
    return { masked: '****', forcedRedaction: true };
  }
  const prefixLen = Math.min(4, Math.max(2, Math.floor(strippedBearer.length / 6)));
  const suffixLen = 4;
  return {
    masked: `${strippedBearer.slice(0, prefixLen)}****${strippedBearer.slice(-suffixLen)}`,
    forcedRedaction: true,
  };
}

const INLINE_SECRET_PATTERNS: ReadonlyArray<RegExp> = [
  /Bearer\s+[A-Za-z0-9._~+/=-]{8,}/gi,
  /\bsk-[A-Za-z0-9_-]{12,}\b/g,
  /\b(?:AIza|gsk_|ghp_|hf_|xox[baprs]-)[A-Za-z0-9_-]{10,}\b/g,
  /((?:api[_-]?key|token|secret|authorization)\s*[:=]\s*["']?)([A-Za-z0-9._~+/=-]{10,})(["']?)/gi,
];

/**
 * 诊断文本 / 命令回执二次清洗（防敏感凭据渗漏至终端回执展开框）。
 */
export function sanitizeDiagnosticText(
  raw: string | null | undefined,
  maxLength = 240
): string {
  if (typeof raw !== 'string') return '';
  let text = raw.trim();
  if (!text) return '';
  for (const pattern of INLINE_SECRET_PATTERNS) {
    text = text.replace(pattern, (match, p1?: string, _p2?: string, p3?: string) => {
      if (typeof p1 === 'string' && typeof p3 === 'string') {
        return `${p1}****${p3}`;
      }
      return sanitizeMaskedApiKey(match).masked || '****';
    });
  }
  if (text.length > maxLength) {
    return `${text.slice(0, Math.max(0, maxLength - 1))}…`;
  }
  return text;
}

/**
 * 仅展示协议+主机名的安全端点摘要，剥离任何 query token 或内嵌用户信息。
 */
export function sanitizeEndpointHost(rawUrl: string | null | undefined): string {
  if (typeof rawUrl !== 'string' || !rawUrl.trim()) return '';
  const trimmed = rawUrl.trim();
  const withoutScheme = trimmed.replace(/^https?:\/\//i, '');
  const withoutCreds = withoutScheme.replace(/^[^/@]+@/, '');
  const withoutQuery = withoutCreds.split(/[?#]/)[0] ?? '';
  return withoutQuery.replace(/\/+$/, '');
}

export type ReadonlyHarnessSubscriptionStatus =
  | 'subscribed'
  | 'unsubscribed'
  | 'api_key_only'
  | 'not_installed'
  | 'probe_timeout'
  | 'probe_unsupported'
  | 'probe_error';

export interface HarnessSubscriptionProjectionLike {
  agent_type: string;
  subscription_status: ReadonlyHarnessSubscriptionStatus | string;
  has_official_subscription: boolean;
  binding_mode?: string;
  diagnostic_note?: string | null;
  probe_output_preview?: string | null;
}

/**
 * 订阅判定铁律纯函数：
 * 严格仅当 subscription_status === 'subscribed' 且 has_official_subscription === true 时才判为已订阅；
 * 严禁从 installed、supports_native_login、api_key_only 或 probe_timeout 推断为已订阅。
 */
export function isHarnessOfficiallySubscribed(
  item: Pick<HarnessSubscriptionProjectionLike, 'subscription_status' | 'has_official_subscription'> | null | undefined
): boolean {
  if (!item) return false;
  return item.subscription_status === 'subscribed' && item.has_official_subscription === true;
}

export function isHarnessProbeDegraded(
  item: Pick<HarnessSubscriptionProjectionLike, 'subscription_status' | 'binding_mode'> | null | undefined
): boolean {
  if (!item) return false;
  return (
    item.subscription_status === 'probe_timeout' ||
    item.subscription_status === 'probe_error' ||
    item.binding_mode === 'official_unverified_or_missing'
  );
}

/**
 * 单行重试隔离合并纯函数：
 * 当针对单个 Harness（例如 claude）触发单行重探并局部返回时，仅更新目标 Harness 条目，
 * 绝不清空或破坏其余健康 Harness 的订阅投影态。
 */
export function mergeHarnessSubscriptionItems<T extends HarnessSubscriptionProjectionLike>(
  currentItems: readonly T[],
  incomingItems: readonly T[],
  isPartialTarget: boolean
): T[] {
  const sanitizeRow = (row: T): T => ({
    ...row,
    has_official_subscription: isHarnessOfficiallySubscribed(row),
    diagnostic_note:
      typeof row.diagnostic_note === 'string'
        ? sanitizeDiagnosticText(row.diagnostic_note, 240)
        : row.diagnostic_note,
    probe_output_preview:
      typeof row.probe_output_preview === 'string'
        ? sanitizeDiagnosticText(row.probe_output_preview, 600)
        : row.probe_output_preview,
  });

  if (!isPartialTarget || currentItems.length === 0) {
    return incomingItems.map(sanitizeRow);
  }

  const incomingMap = new Map<string, T>();
  for (const item of incomingItems) {
    incomingMap.set(item.agent_type, sanitizeRow(item));
  }

  const merged = currentItems.map((existing) => incomingMap.get(existing.agent_type) ?? existing);
  for (const item of incomingItems) {
    if (!currentItems.some((existing) => existing.agent_type === item.agent_type)) {
      merged.push(sanitizeRow(item));
    }
  }
  return merged;
}

export interface RankingItemProjectionLike {
  candidate_key: string;
  display_name: string;
  model_id: string;
  source_kind: string;
  source_label?: string | null;
  profile_id?: string | null;
  profile_name?: string | null;
  profile_kind?: string | null;
  primary_harness?: string | null;
  compatible_harnesses?: string[];
  health_status?: string | null;
  category?: string | null;
  api_key_masked?: string | null;
  unavailable_reason_code?: string | null;
  error_code?: string | null;
  error_message?: string | null;
}

export interface UnavailableItemProjectionLike {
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

export interface PartitionedRankingResult<
  TReady extends RankingItemProjectionLike,
  TUnavailable extends UnavailableItemProjectionLike,
> {
  readyItems: TReady[];
  unavailableItems: TUnavailable[];
  forcedRedactionCount: number;
  demotedCount: number;
}

const EXCLUDED_UNAVAILABLE_CODES = new Set([
  'unsubscribed',
  'api_key_only',
  'not_installed',
  'probe_timeout',
  'probe_error',
  'no_key',
  'retired',
  'asr_excluded',
  'unreachable',
]);

/**
 * 铁律硬隔离纯函数：
 * 1) 非 subscribed 官方模型、缺密钥 Profile、退役 workbuddy、非对话 ASR 通道、unreachable 条目一律物理踢出 readyItems，收归 unavailableItems；
 * 2) 全量条目执行双层 API Key 脱敏兜底与错误报文清洗；
 * 3) 按 candidate_key 去重 unavailableItems，保证展示层无重复项。
 */
export function partitionModelRankingItems<
  TReady extends RankingItemProjectionLike,
  TUnavailable extends UnavailableItemProjectionLike = UnavailableItemProjectionLike,
>(
  items: readonly TReady[],
  backendUnavailableItems: readonly TUnavailable[] = [],
  subscribedHarnesses?: ReadonlySet<string> | readonly string[] | null
): PartitionedRankingResult<TReady, TUnavailable> {
  const subscribedSet =
    subscribedHarnesses == null
      ? null
      : subscribedHarnesses instanceof Set
        ? subscribedHarnesses
        : new Set(subscribedHarnesses);

  const readyItems: TReady[] = [];
  const unavailableByKey = new Map<string, TUnavailable>();
  let forcedRedactionCount = 0;
  let demotedCount = 0;

  const maskKey = (raw: string | null | undefined): string | null | undefined => {
    if (raw === undefined || raw === null) return raw;
    const res = sanitizeMaskedApiKey(raw);
    if (res.forcedRedaction) forcedRedactionCount += 1;
    return res.masked;
  };

  for (const item of items) {
    const safeKey = maskKey(item.api_key_masked);
    const safeErrorMsg =
      typeof item.error_message === 'string'
        ? sanitizeDiagnosticText(item.error_message, 200)
        : item.error_message;

    let demoteReason: string | null = null;
    if (item.unavailable_reason_code && EXCLUDED_UNAVAILABLE_CODES.has(item.unavailable_reason_code)) {
      demoteReason = item.unavailable_reason_code;
    } else if (item.profile_kind === 'workbuddy') {
      demoteReason = 'retired';
    } else if (item.category === 'asr_excluded') {
      demoteReason = 'asr_excluded';
    } else if (item.health_status === 'unreachable') {
      demoteReason = item.error_code === 'no_key' ? 'no_key' : 'unreachable';
    } else if (item.source_kind === 'official_subscription' && subscribedSet !== null) {
      const harnessKey = item.primary_harness || item.compatible_harnesses?.[0] || '';
      if (!harnessKey || !subscribedSet.has(harnessKey)) {
        demoteReason = 'unsubscribed';
      }
    }

    if (demoteReason) {
      demotedCount += 1;
      unavailableByKey.set(item.candidate_key, {
        candidate_key: item.candidate_key,
        display_name: item.display_name,
        model_id: item.model_id,
        source_kind: item.source_kind,
        source_label: item.source_label ?? null,
        profile_id: item.profile_id ?? null,
        profile_name: item.profile_name ?? null,
        primary_harness: item.primary_harness ?? null,
        unavailable_reason_code: demoteReason,
        api_key_masked: safeKey ?? null,
        diagnostic_note: safeErrorMsg ?? null,
      } as TUnavailable);
    } else {
      readyItems.push({
        ...item,
        api_key_masked: safeKey,
        error_message: safeErrorMsg,
      });
    }
  }

  for (const u of backendUnavailableItems) {
    if (!unavailableByKey.has(u.candidate_key)) {
      const safeKey = maskKey(u.api_key_masked);
      unavailableByKey.set(u.candidate_key, {
        ...u,
        api_key_masked: safeKey ?? null,
        diagnostic_note:
          typeof u.diagnostic_note === 'string'
            ? sanitizeDiagnosticText(u.diagnostic_note, 200)
            : u.diagnostic_note ?? null,
      });
    }
  }

  return {
    readyItems,
    unavailableItems: [...unavailableByKey.values()],
    forcedRedactionCount,
    demotedCount,
  };
}

/* ============================================================================
 * EmployeeWorkSummaryProjection (v2.2.0 · PM-RELEASE-20261220-OS2-EMP-CARDS-A1)
 *
 * 只读投影后端权威本体 `EmployeeWorkSourceState` 与 `EmployeeActivityState`：
 * - 严禁硬编码任何面向界面的中文/英文提示文案，仅输出受控枚举、计数与筛选判定；
 * - 严禁使用滞留的 active_session_ids 推断员工运转态。
 * ============================================================================ */

export const EMPLOYEE_WORK_SOURCES = [
  'human',
  'dispatch',
  'channel',
  'schedule',
  'clone',
] as const;
export type EmployeeWorkSource = (typeof EMPLOYEE_WORK_SOURCES)[number];

export const EMPLOYEE_ACTIVITY_STATES = [
  'awaiting_decision',
  'running',
  'recent_active',
  'idle',
] as const;
export type EmployeeActivityState = (typeof EMPLOYEE_ACTIVITY_STATES)[number];

export const EMPLOYEE_SOURCE_FILTER_BUCKETS = [
  'all',
  'direct',
  'dispatch',
  'channel_or_schedule',
] as const;
export type EmployeeSourceFilterBucket = (typeof EMPLOYEE_SOURCE_FILTER_BUCKETS)[number];

export const EMPLOYEE_SOURCE_FILTER_MAP: Readonly<
  Record<EmployeeSourceFilterBucket, readonly EmployeeWorkSource[]>
> = {
  all: ['human', 'dispatch', 'channel', 'schedule', 'clone'],
  direct: ['human', 'clone'],
  dispatch: ['dispatch'],
  channel_or_schedule: ['channel', 'schedule'],
};

const EMPLOYEE_WORK_SOURCE_SET: ReadonlySet<string> = new Set(EMPLOYEE_WORK_SOURCES);
const EMPLOYEE_ACTIVITY_STATE_SET: ReadonlySet<string> = new Set(EMPLOYEE_ACTIVITY_STATES);

export interface EmployeeWorkSourceCounts {
  human: number;
  dispatch: number;
  channel: number;
  schedule: number;
  clone: number;
}

export interface EmployeeActiveTaskProjection {
  session_id: string;
  title: string;
  status: string;
  lifecycle_state: string;
  need_decision: boolean;
  waiting_reason?: string | null;
  work_source: EmployeeWorkSource;
  work_source_label: string;
  origin?: string | null;
  caller_employee_id?: string | null;
  caller_employee_title?: string | null;
  channel_label?: string | null;
  clone_label?: string | null;
  schedule_id?: string | null;
  schedule_name?: string | null;
  has_running_worker?: boolean;
  running_worker_count: number;
  running_collab_count: number;
  last_active_at: number;
  liveness_tier?: SessionLivenessTier | null;
  stalled_reason_code?: StalledReasonCode | null;
  stalled_since_ms?: number | null;
  silent_seconds?: number | null;
  is_placeholder_handle?: boolean | null;
  can_reconcile_close?: boolean | null;
}

export interface EmployeeTodayCompletedTaskProjection {
  session_id: string;
  title: string;
  digest_done?: string | null;
  summary?: string | null;
  work_source?: EmployeeWorkSource;
  work_source_label?: string | null;
  caller_employee_id?: string | null;
  caller_employee_title?: string | null;
  channel_label?: string | null;
  schedule_name?: string | null;
  clone_label?: string | null;
  last_reply_at?: number | null;
  last_active_at?: number | null;
}

export interface EmployeeWorkSummaryProjection {
  activity_state: EmployeeActivityState;
  active_task_count: number;
  pending_decision_count: number;
  total_session_count: number;
  running_worker_count: number;
  running_collab_count: number;
  active_source_counts: EmployeeWorkSourceCounts;
  active_tasks: EmployeeActiveTaskProjection[];
  /** 预留后端自然日权威字段钩子（PM-RELEASE-20261228-OS2-MENU-CREW-L2-1）：后端补齐后前端优先直接只读投影。 */
  today_date?: string | null;
  today_delivered_count?: number;
  today_completed_tasks?: EmployeeTodayCompletedTaskProjection[];
}

export interface EmployeesGlobalSummaryProjection {
  total_employees: number;
  awaiting_decision_employees: number;
  running_employees: number;
  recent_active_employees: number;
  idle_employees: number;
  active_task_count: number;
  pending_decision_count: number;
  active_source_counts: EmployeeWorkSourceCounts;
}

export function isEmployeeWorkSource(value: unknown): value is EmployeeWorkSource {
  return typeof value === 'string' && EMPLOYEE_WORK_SOURCE_SET.has(value);
}

export function isEmployeeActivityState(value: unknown): value is EmployeeActivityState {
  return typeof value === 'string' && EMPLOYEE_ACTIVITY_STATE_SET.has(value);
}

export function emptyEmployeeWorkSourceCounts(): EmployeeWorkSourceCounts {
  return {
    human: 0,
    dispatch: 0,
    channel: 0,
    schedule: 0,
    clone: 0,
  };
}

/**
 * 依据后端本体四档互斥优先级推导员工活跃质量态：
 * awaiting_decision > running > recent_active > idle
 */
export function deriveEmployeeActivityState(input: {
  pendingDecisionCount: number;
  activeTaskCount: number;
  totalSessionCount: number;
}): EmployeeActivityState {
  if (input.pendingDecisionCount > 0) return 'awaiting_decision';
  if (input.activeTaskCount > 0) return 'running';
  if (input.totalSessionCount > 0) return 'recent_active';
  return 'idle';
}

export function isActiveEmployeeState(state: EmployeeActivityState): boolean {
  return state === 'awaiting_decision' || state === 'running';
}

export function matchesTaskSourceFilter(
  workSource: EmployeeWorkSource | string | null | undefined,
  filter: EmployeeSourceFilterBucket
): boolean {
  if (filter === 'all') return true;
  if (!isEmployeeWorkSource(workSource)) return false;
  return EMPLOYEE_SOURCE_FILTER_MAP[filter].includes(workSource);
}

export function matchesEmployeeSourceCountsFilter(
  counts: Partial<EmployeeWorkSourceCounts> | null | undefined,
  filter: EmployeeSourceFilterBucket
): boolean {
  if (filter === 'all') return true;
  if (!counts) return false;
  const allowed = EMPLOYEE_SOURCE_FILTER_MAP[filter];
  return allowed.some((src) => (counts[src] ?? 0) > 0);
}

/* ============================================================================
 * ModelRoutingLampProjection (v2.4.0 · PM-RELEASE-20261221-MODEL-ROUTING-DECLAUDE)
 *
 * 只读投影后端权威本体 `ModelRoutingModeState`、`HarnessQuotaStatus`、`RuntimeQuotaSignal`
 * 与 `AgentKernel.disabled_values`：
 * - 100% 采信服务端权威下发的 routing_mode 与 routing_reason_code，绝不在前端私自重算；
 * - 严禁硬编码面向用户的中文/英文提示文案，仅输出受控枚举、脱敏摘要与结构化投影；
 * - 旧版后端缺失 routing_mode 字段时返回 null 静默降级，零报错、零伪造状态灯。
 * ============================================================================ */

export const MODEL_ROUTING_MODES = [
  'subscription_first',
  'hybrid_overflow',
  'api_fallback',
] as const;
export type ModelRoutingMode = (typeof MODEL_ROUTING_MODES)[number];

export const MODEL_ROUTING_REASON_CODES = [
  'routing.subscriptionAbundant',
  'routing.primaryQuotaTight',
  'routing.primaryQuotaExhausted',
  'routing.runtimeCooldownActive',
  'routing.noActiveSubscription',
  'routing.allSubscriptionsExhausted',
  'routing.neverProbed',
] as const;
export type ModelRoutingReasonCode = (typeof MODEL_ROUTING_REASON_CODES)[number];

export const HARNESS_QUOTA_STATUSES = [
  'abundant',
  'tight',
  'exhausted',
  'unsubscribed',
] as const;
export type HarnessQuotaStatus = (typeof HARNESS_QUOTA_STATUSES)[number];

export const RUNTIME_QUOTA_SIGNAL_KINDS = [
  'rate_limited',
  'quota_exhausted',
] as const;
export type RuntimeQuotaSignalKind = (typeof RUNTIME_QUOTA_SIGNAL_KINDS)[number];

const MODEL_ROUTING_MODE_SET: ReadonlySet<string> = new Set(MODEL_ROUTING_MODES);
const MODEL_ROUTING_REASON_CODE_SET: ReadonlySet<string> = new Set(MODEL_ROUTING_REASON_CODES);
const HARNESS_QUOTA_STATUS_SET: ReadonlySet<string> = new Set(HARNESS_QUOTA_STATUSES);
const RUNTIME_QUOTA_SIGNAL_KIND_SET: ReadonlySet<string> = new Set(RUNTIME_QUOTA_SIGNAL_KINDS);

export const QUOTA_WEEKLY_TIGHT_THRESHOLD = 20;
export const QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD = 15;
export const QUOTA_EXHAUSTED_THRESHOLD = 5;

export function isModelRoutingMode(value: unknown): value is ModelRoutingMode {
  return typeof value === 'string' && MODEL_ROUTING_MODE_SET.has(value);
}

export function isModelRoutingReasonCode(value: unknown): value is ModelRoutingReasonCode {
  return typeof value === 'string' && MODEL_ROUTING_REASON_CODE_SET.has(value);
}

export function isHarnessQuotaStatus(value: unknown): value is HarnessQuotaStatus {
  return typeof value === 'string' && HARNESS_QUOTA_STATUS_SET.has(value);
}

export function isRuntimeQuotaSignalKind(value: unknown): value is RuntimeQuotaSignalKind {
  return typeof value === 'string' && RUNTIME_QUOTA_SIGNAL_KIND_SET.has(value);
}

/**
 * 将前端会话家族或工具代号归一为后端标准内核标识（如 claude-code -> claude）。
 */
export function normalizeHarnessId(raw: string | null | undefined): string {
  const s = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
  if (s === 'claude-code' || s === 'claude_code') return 'claude';
  return s;
}

/**
 * 依据后端权威下发的 disabled_harnesses 判定某工具或会话家族是否处于临时禁用态。
 * 前端严禁自建第二套硬编码黑名单。
 */
export function isHarnessDisabled(
  harnessOrFamily: string | null | undefined,
  disabledHarnesses: readonly string[] | null | undefined,
): boolean {
  if (!harnessOrFamily || !disabledHarnesses || disabledHarnesses.length === 0) {
    return false;
  }
  const target = normalizeHarnessId(harnessOrFamily);
  if (!target) return false;
  return disabledHarnesses.some((item) => normalizeHarnessId(item) === target);
}

/**
 * 统一低水位告警判定（对齐后端双窗口径：周 < 20% 或 5h 短窗 < 15%）。
 */
export function isQuotaGroupLow(
  weeklyPct: number | null | undefined,
  shortWindowPct?: number | null | undefined,
): boolean {
  const weeklyLow =
    typeof weeklyPct === 'number' &&
    Number.isFinite(weeklyPct) &&
    weeklyPct < QUOTA_WEEKLY_TIGHT_THRESHOLD;
  const shortLow =
    typeof shortWindowPct === 'number' &&
    Number.isFinite(shortWindowPct) &&
    shortWindowPct < QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD;
  return weeklyLow || shortLow;
}

export function isQuotaPctExhausted(pct: number | null | undefined): boolean {
  return typeof pct === 'number' && Number.isFinite(pct) && pct <= QUOTA_EXHAUSTED_THRESHOLD;
}

export interface HarnessQuotaGroupProjection {
  group_name: string;
  weekly_remaining_pct: number | null;
  short_window_remaining_pct: number | null;
  effective_remaining_pct: number | null;
  quota_status: HarnessQuotaStatus;
  reset_at: string | null;
}

export interface HarnessQuotaProjection {
  agent_type: string;
  display_name: string;
  installed: boolean;
  subscription_status: string;
  quota_status: HarnessQuotaStatus;
  effective_remaining_pct: number | null;
  weekly_remaining_pct: number | null;
  short_window_remaining_pct: number | null;
  reset_at: string | null;
  quota_source: string;
  active_signal_count: number;
  quota_groups: HarnessQuotaGroupProjection[];
}

export interface RuntimeQuotaSignalProjection {
  signal_id: string;
  harness: string;
  display_name: string;
  model_group: string | null;
  kind: RuntimeQuotaSignalKind;
  source: string;
  observed_at: string | null;
  cooldown_until: string | null;
  remaining_seconds: number | null;
  hit_count: number;
  summary: string;
}

export interface ModelRoutingLampProjectionState {
  main_harness: string;
  disabled_harnesses: string[];
  routing_mode: ModelRoutingMode;
  routing_reason_code: ModelRoutingReasonCode | null;
  routing_reason: string;
  harness_quotas: HarnessQuotaProjection[];
  quota_signals: RuntimeQuotaSignalProjection[];
}

export interface RawHarnessQuotaGroupLike {
  group_name?: string | null;
  weekly_remaining_pct?: number | null;
  short_window_remaining_pct?: number | null;
  effective_remaining_pct?: number | null;
  quota_status?: string | null;
  reset_at?: string | null;
}

export interface RawHarnessQuotaLike {
  agent_type?: string | null;
  display_name?: string | null;
  installed?: boolean;
  subscription_status?: string | null;
  quota_status?: string | null;
  effective_remaining_pct?: number | null;
  weekly_remaining_pct?: number | null;
  short_window_remaining_pct?: number | null;
  reset_at?: string | null;
  quota_source?: string | null;
  active_signal_count?: number | null;
  quota_groups?: readonly RawHarnessQuotaGroupLike[] | null;
}

export interface RawRuntimeQuotaSignalLike {
  signal_id?: string | null;
  harness?: string | null;
  display_name?: string | null;
  model_group?: string | null;
  kind?: string | null;
  source?: string | null;
  observed_at?: string | null;
  cooldown_until?: string | null;
  remaining_seconds?: number | null;
  hit_count?: number | null;
  summary?: string | null;
}

export interface RawModelRoutingEnvelopeLike {
  main_harness?: string | null;
  disabled_harnesses?: readonly string[] | null;
  routing_mode?: string | null;
  routing_reason_code?: string | null;
  routing_reason?: string | null;
  harness_quotas?: readonly RawHarnessQuotaLike[] | null;
  quota_signals?: readonly RawRuntimeQuotaSignalLike[] | null;
}

function toFinitePct(val: unknown): number | null {
  if (typeof val !== 'number' || !Number.isFinite(val)) return null;
  return Math.max(0, Math.min(100, Math.round(val)));
}

function toSafeNonNegInt(val: unknown, fallback = 0): number {
  if (typeof val !== 'number' || !Number.isFinite(val)) return fallback;
  return Math.max(0, Math.floor(val));
}

/**
 * 路由状态灯只读投影纯函数：
 * 1) 严格要求后端提供合法闭集 routing_mode；旧后端缺省时返回 null 静默降级；
 * 2) 过滤非法/禁用底座条目与畸形冷却信号；
 * 3) 对 routing_reason 与 quota_signals[].summary 施加二次脱敏清洗，绝不外泄凭据。
 */
export function projectModelRoutingLamp(
  raw: RawModelRoutingEnvelopeLike | null | undefined,
): ModelRoutingLampProjectionState | null {
  if (!raw || !isModelRoutingMode(raw.routing_mode)) {
    return null;
  }

  const disabledHarnesses = Array.isArray(raw.disabled_harnesses)
    ? Array.from(
        new Set(
          raw.disabled_harnesses
            .map((h) => normalizeHarnessId(h))
            .filter((h) => h.length > 0),
        ),
      )
    : [];

  const mainHarness = normalizeHarnessId(raw.main_harness);
  const reasonCode = isModelRoutingReasonCode(raw.routing_reason_code)
    ? raw.routing_reason_code
    : null;
  const reasonText = sanitizeDiagnosticText(raw.routing_reason, 240);

  const harnessQuotas: HarnessQuotaProjection[] = [];
  if (Array.isArray(raw.harness_quotas)) {
    for (const h of raw.harness_quotas) {
      const agentType = normalizeHarnessId(h?.agent_type);
      if (!agentType || isHarnessDisabled(agentType, disabledHarnesses)) continue;
      const qStatus: HarnessQuotaStatus = isHarnessQuotaStatus(h.quota_status)
        ? h.quota_status
        : 'unsubscribed';
      const groups: HarnessQuotaGroupProjection[] = [];
      if (Array.isArray(h.quota_groups)) {
        for (const g of h.quota_groups) {
          const gName = typeof g?.group_name === 'string' ? g.group_name.trim() : '';
          if (!gName) continue;
          groups.push({
            group_name: gName,
            weekly_remaining_pct: toFinitePct(g.weekly_remaining_pct),
            short_window_remaining_pct: toFinitePct(g.short_window_remaining_pct),
            effective_remaining_pct: toFinitePct(g.effective_remaining_pct),
            quota_status: isHarnessQuotaStatus(g.quota_status) ? g.quota_status : qStatus,
            reset_at: typeof g.reset_at === 'string' && g.reset_at.trim() ? g.reset_at.trim() : null,
          });
        }
      }
      harnessQuotas.push({
        agent_type: agentType,
        display_name:
          typeof h.display_name === 'string' && h.display_name.trim()
            ? h.display_name.trim()
            : agentType,
        installed: Boolean(h.installed),
        subscription_status:
          typeof h.subscription_status === 'string' ? h.subscription_status : 'unsubscribed',
        quota_status: qStatus,
        effective_remaining_pct: toFinitePct(h.effective_remaining_pct),
        weekly_remaining_pct: toFinitePct(h.weekly_remaining_pct),
        short_window_remaining_pct: toFinitePct(h.short_window_remaining_pct),
        reset_at: typeof h.reset_at === 'string' && h.reset_at.trim() ? h.reset_at.trim() : null,
        quota_source: typeof h.quota_source === 'string' ? h.quota_source : 'none',
        active_signal_count: toSafeNonNegInt(h.active_signal_count, 0),
        quota_groups: groups,
      });
    }
  }

  const quotaSignals: RuntimeQuotaSignalProjection[] = [];
  const seenSignalIds = new Set<string>();
  if (Array.isArray(raw.quota_signals)) {
    for (const s of raw.quota_signals) {
      const signalId = typeof s?.signal_id === 'string' ? s.signal_id.trim() : '';
      const harness = normalizeHarnessId(s?.harness);
      if (!signalId || !harness || !isRuntimeQuotaSignalKind(s?.kind)) continue;
      if (isHarnessDisabled(harness, disabledHarnesses)) continue;
      if (seenSignalIds.has(signalId)) continue;
      seenSignalIds.add(signalId);

      const remSec =
        typeof s.remaining_seconds === 'number' && Number.isFinite(s.remaining_seconds)
          ? Math.max(0, Math.floor(s.remaining_seconds))
          : null;
      quotaSignals.push({
        signal_id: signalId,
        harness,
        display_name:
          typeof s.display_name === 'string' && s.display_name.trim()
            ? s.display_name.trim()
            : harness,
        model_group:
          typeof s.model_group === 'string' && s.model_group.trim() ? s.model_group.trim() : null,
        kind: s.kind,
        source: typeof s.source === 'string' && s.source.trim() ? s.source.trim() : 'runtime',
        observed_at:
          typeof s.observed_at === 'string' && s.observed_at.trim() ? s.observed_at.trim() : null,
        cooldown_until:
          typeof s.cooldown_until === 'string' && s.cooldown_until.trim()
            ? s.cooldown_until.trim()
            : null,
        remaining_seconds: remSec,
        hit_count: Math.max(1, toSafeNonNegInt(s.hit_count, 1)),
        summary: sanitizeDiagnosticText(s.summary, 200),
      });
    }
  }

  return {
    main_harness: mainHarness,
    disabled_harnesses: disabledHarnesses,
    routing_mode: raw.routing_mode,
    routing_reason_code: reasonCode,
    routing_reason: reasonText,
    harness_quotas: harnessQuotas,
    quota_signals: quotaSignals,
  };
}

/* ============================================================================
 * SessionLaunchStageProjection (v2.9.0 · PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1)
 *
 * 只读投影后端权威本体 `SessionLaunchStage`（5 阶段 + 17 受控错误码 + 6 人工介入码 + 17 标准投影字段）：
 * - 严禁重算服务端 `stage` 或通过正则匹配 `error` 文本猜 `error_code`；
 * - 严禁硬编码面向用户的中/英文提示文案，只输出受控状态枚举、步进态与结构化投影。
 * ============================================================================ */

export const SESSION_LAUNCH_STAGES = [
  'launching',
  'submitting',
  'claiming',
  'ready',
  'failed',
] as const;
export type SessionLaunchStage = (typeof SESSION_LAUNCH_STAGES)[number];

export const SESSION_LAUNCH_FAILURE_CODES = [
  'claim_timeout',
  'startup_not_ready',
  'startup_auth_required',
  'startup_trust_required',
  'submit_view_drifted',
  'submit_unconfirmed',
  'terminal_busy',
  'process_terminated_mid_turn',
  'upstream_stream_error',
  'kernel_unavailable',
  'launch_failed',
  'startup_onboarding_required',
  'startup_modal_blocked',
  'startup_single_writer_locked',
  'startup_process_exited',
  'startup_session_missing',
  'startup_quota_or_billing_blocked',
] as const;
export type SessionLaunchFailureCode = (typeof SESSION_LAUNCH_FAILURE_CODES)[number];

export const SESSION_LAUNCH_HUMAN_ACTION_CODES = [
  'startup_onboarding_required',
  'startup_auth_required',
  'startup_trust_required',
  'startup_quota_or_billing_blocked',
  'startup_single_writer_locked',
  'startup_modal_blocked',
] as const satisfies readonly SessionLaunchFailureCode[];
export type SessionLaunchHumanActionCode = (typeof SESSION_LAUNCH_HUMAN_ACTION_CODES)[number];

export const SESSION_LAUNCH_PROJECTION_FIELDS = [
  'handle',
  'agent',
  'display_name',
  'cwd',
  'session_id',
  'stage',
  'stage_label',
  'stage_started_at',
  'elapsed_ms',
  'stage_elapsed_ms',
  'claim_budget_s',
  'claim_elapsed_ms',
  'liveness_guard_active',
  'error',
  'error_code',
  'finished',
  'employee_id',
] as const;

export const SESSION_LAUNCH_REALTIME_EVENTS = [
  'session_launch_stage',
  'session_launch_resolved',
] as const;

export type LaunchProgressStage = 'launching' | 'submitting' | 'claiming';
export type LaunchStepVisualState = 'waiting' | 'active' | 'done' | 'failed';

const SESSION_LAUNCH_STAGE_SET: ReadonlySet<string> = new Set(SESSION_LAUNCH_STAGES);
const SESSION_LAUNCH_FAILURE_CODE_SET: ReadonlySet<string> = new Set(
  SESSION_LAUNCH_FAILURE_CODES
);
const SESSION_LAUNCH_HUMAN_ACTION_CODE_SET: ReadonlySet<string> = new Set(
  SESSION_LAUNCH_HUMAN_ACTION_CODES
);

export function isSessionLaunchStage(value: unknown): value is SessionLaunchStage {
  return typeof value === 'string' && SESSION_LAUNCH_STAGE_SET.has(value);
}

export function isSessionLaunchFailureCode(value: unknown): value is SessionLaunchFailureCode {
  return typeof value === 'string' && SESSION_LAUNCH_FAILURE_CODE_SET.has(value);
}

export function isSessionLaunchHumanActionCode(
  value: unknown
): value is SessionLaunchHumanActionCode {
  return typeof value === 'string' && SESSION_LAUNCH_HUMAN_ACTION_CODE_SET.has(value);
}

export function isLaunchProgressStage(value: unknown): value is LaunchProgressStage {
  return value === 'launching' || value === 'submitting' || value === 'claiming';
}

export interface SessionLaunchPayloadLike {
  handle?: unknown;
  agent?: unknown;
  agent_type?: unknown;
  display_name?: unknown;
  cwd?: unknown;
  session_id?: unknown;
  stage?: unknown;
  stage_label?: unknown;
  stage_started_at?: unknown;
  elapsed_ms?: unknown;
  stage_elapsed_ms?: unknown;
  claim_budget_s?: unknown;
  claim_elapsed_ms?: unknown;
  liveness_guard_active?: unknown;
  error?: unknown;
  error_code?: unknown;
  finished?: unknown;
  employee_id?: unknown;
  employee_title?: unknown;
  employee_color?: unknown;
}

export interface SessionLaunchReadonlyProjection {
  handle: string;
  agent: string;
  display_name: string;
  cwd: string;
  session_id: string | null;
  stage: SessionLaunchStage;
  stage_label: string | null;
  stage_started_at: number | null;
  elapsed_ms: number | null;
  stage_elapsed_ms: number | null;
  claim_budget_s: number | null;
  claim_elapsed_ms: number | null;
  liveness_guard_active: boolean;
  error: string | null;
  error_code: SessionLaunchFailureCode | null;
  finished: boolean;
  employee_id: string;
}

function asTrimmedStringOrNull(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function asNonNegativeNumberOrNull(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null;
  return value;
}

/**
 * 严格按服务端权威契约归一 17 字段启动投影（WebSocket 实时事件与 HTTP 轮询共用）：
 * - 当服务端显式下发合法 `stage` 时 100% 原样采信，严禁前端重新推断或覆盖；
 * - 仅在旧版服务端缺省 `stage` 字段时，按 `error != null -> failed` / `session_id != null -> ready` / `claiming` 做最简向后兼容；
 * - 严格按受控 17 码闭集校验 `error_code`，严禁对 `error` 文本跑正则猜错误码。
 */
export function normalizeSessionLaunchProjection(
  raw: SessionLaunchPayloadLike | null | undefined
): SessionLaunchReadonlyProjection | null {
  if (!raw || typeof raw !== 'object') return null;
  const handle = asTrimmedStringOrNull(raw.handle);
  if (!handle) return null;

  const sessionId = asTrimmedStringOrNull(raw.session_id);
  const error = asTrimmedStringOrNull(raw.error);
  const errorCode = isSessionLaunchFailureCode(raw.error_code) ? raw.error_code : null;
  const stage: SessionLaunchStage = isSessionLaunchStage(raw.stage)
    ? raw.stage
    : error
      ? 'failed'
      : sessionId
        ? 'ready'
        : 'claiming';

  return {
    handle,
    agent: asTrimmedStringOrNull(raw.agent) ?? asTrimmedStringOrNull(raw.agent_type) ?? '',
    display_name: asTrimmedStringOrNull(raw.display_name) ?? '',
    cwd: typeof raw.cwd === 'string' ? raw.cwd : '',
    session_id: sessionId,
    stage,
    stage_label: asTrimmedStringOrNull(raw.stage_label),
    stage_started_at: asNonNegativeNumberOrNull(raw.stage_started_at),
    elapsed_ms: asNonNegativeNumberOrNull(raw.elapsed_ms),
    stage_elapsed_ms: asNonNegativeNumberOrNull(raw.stage_elapsed_ms),
    claim_budget_s: asNonNegativeNumberOrNull(raw.claim_budget_s),
    claim_elapsed_ms:
      raw.claim_elapsed_ms === null ? null : asNonNegativeNumberOrNull(raw.claim_elapsed_ms),
    liveness_guard_active: Boolean(raw.liveness_guard_active),
    error,
    error_code: errorCode,
    finished: Boolean(raw.finished),
    employee_id: typeof raw.employee_id === 'string' ? raw.employee_id.trim() : '',
  };
}

/** 仅依据受控 error_code 枚举（非文本正则）映射失败所属的准备步进阶段，供缺失前序 stage 时兜底。 */
export function inferFailedStepStageFromCode(
  errorCode: SessionLaunchFailureCode | null | undefined
): LaunchProgressStage {
  switch (errorCode) {
    case 'startup_not_ready':
    case 'startup_auth_required':
    case 'startup_trust_required':
    case 'startup_onboarding_required':
    case 'startup_modal_blocked':
    case 'startup_single_writer_locked':
    case 'startup_quota_or_billing_blocked':
    case 'startup_process_exited':
    case 'startup_session_missing':
    case 'kernel_unavailable':
      return 'launching';
    case 'submit_view_drifted':
    case 'submit_unconfirmed':
    case 'terminal_busy':
      return 'submitting';
    default:
      return 'claiming';
  }
}

export interface LaunchThreeStepProjection {
  step1: LaunchStepVisualState;
  step2: LaunchStepVisualState;
  step3: LaunchStepVisualState;
  line12: 'idle' | 'done' | 'failed';
  line23: 'idle' | 'done' | 'failed';
  activeStepIndex: 1 | 2 | 3;
}

/**
 * 将服务端权威 `SessionLaunchStage` 投影为 3 段式准备进度条结构态（零文案）：
 * ① launching（启动进程） → ② submitting（发送首句） → ③ claiming（认领会话）。
 */
export function projectLaunchStepStates(
  stage: SessionLaunchStage,
  lastProgressStage?: LaunchProgressStage | null,
  errorCode?: SessionLaunchFailureCode | null
): LaunchThreeStepProjection {
  if (stage === 'launching') {
    return {
      step1: 'active',
      step2: 'waiting',
      step3: 'waiting',
      line12: 'idle',
      line23: 'idle',
      activeStepIndex: 1,
    };
  }
  if (stage === 'submitting') {
    return {
      step1: 'done',
      step2: 'active',
      step3: 'waiting',
      line12: 'done',
      line23: 'idle',
      activeStepIndex: 2,
    };
  }
  if (stage === 'claiming') {
    return {
      step1: 'done',
      step2: 'done',
      step3: 'active',
      line12: 'done',
      line23: 'done',
      activeStepIndex: 3,
    };
  }
  if (stage === 'ready') {
    return {
      step1: 'done',
      step2: 'done',
      step3: 'done',
      line12: 'done',
      line23: 'done',
      activeStepIndex: 3,
    };
  }

  // failed：优先使用受控 error_code 精确归属，否则回退到失败前记录的权威阶段
  const failAt: LaunchProgressStage = errorCode
    ? inferFailedStepStageFromCode(errorCode)
    : lastProgressStage ?? 'claiming';

  if (failAt === 'launching') {
    return {
      step1: 'failed',
      step2: 'waiting',
      step3: 'waiting',
      line12: 'failed',
      line23: 'idle',
      activeStepIndex: 1,
    };
  }
  if (failAt === 'submitting') {
    return {
      step1: 'done',
      step2: 'failed',
      step3: 'waiting',
      line12: 'failed',
      line23: 'idle',
      activeStepIndex: 2,
    };
  }
  return {
    step1: 'done',
    step2: 'done',
    step3: 'failed',
    line12: 'done',
    line23: 'failed',
    activeStepIndex: 3,
  };
}

/* ============================================================================
 * DispatchRunProjection (v2.5.0 · PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1)
 *
 * 只读投影后端权威本体 `DispatchRunProcess` 与 `DispatchRunState`：
 * - 严格字段白名单投影（硬性剥离 env_list 等任何敏感或未声明字段）；
 * - 严禁在前端靠扫描分页对话文本反推「尚未回传」运行中清单；
 * - 严禁硬编码面向用户的中文/英文 UI 文案，仅输出受控枚举、结构化计数与优先分组；
 * - 跨会话隔离：严格过滤 caller_session_id 与目标会话不匹配的条目。
 * ============================================================================ */

export const DISPATCH_RUN_STATES = [
  'running',
  'awaiting_child_decision',
  'awaiting_callback_delivery',
  'stalled',
  'callback_delivered',
  'cancelled',
  'superseded',
  'failed_no_callback',
  'sync_finished',
] as const;
export type DispatchRunState = (typeof DISPATCH_RUN_STATES)[number];

export const ACTIVE_DISPATCH_RUN_STATES = [
  'running',
  'awaiting_child_decision',
  'awaiting_callback_delivery',
  'stalled',
] as const;
export type ActiveDispatchRunState = (typeof ACTIVE_DISPATCH_RUN_STATES)[number];

export const TERMINAL_DISPATCH_RUN_STATES = [
  'callback_delivered',
  'cancelled',
  'superseded',
  'failed_no_callback',
  'sync_finished',
] as const;
export type TerminalDispatchRunState = (typeof TERMINAL_DISPATCH_RUN_STATES)[number];

export const DISPATCH_KINDS = ['worker', 'employee', 'clone', 'drive_send'] as const;
export type DispatchKind = (typeof DISPATCH_KINDS)[number];

export const DISPATCH_MODES = [
  'new',
  'resume',
  'invoke',
  'ask',
  'clone',
  'clone_resume',
  'send',
] as const;
export type DispatchMode = (typeof DISPATCH_MODES)[number];

export const DISPATCH_MODEL_SOURCES = [
  'explicit',
  'profile_default',
  'role_default',
  'harness_default',
  'unknown',
] as const;
export type DispatchModelSource = (typeof DISPATCH_MODEL_SOURCES)[number];

export const DISPATCH_PROMPT_SOURCES = ['inline', 'file'] as const;
export type DispatchPromptSource = (typeof DISPATCH_PROMPT_SOURCES)[number];

export const DISPATCH_EXECUTION_OUTCOMES = [
  'succeeded',
  'failed',
  'timeout',
  'needs_input',
] as const;
export type DispatchExecutionOutcome = (typeof DISPATCH_EXECUTION_OUTCOMES)[number];

const DISPATCH_RUN_STATE_SET: ReadonlySet<string> = new Set(DISPATCH_RUN_STATES);
const ACTIVE_DISPATCH_RUN_STATE_SET: ReadonlySet<string> = new Set(ACTIVE_DISPATCH_RUN_STATES);
const TERMINAL_DISPATCH_RUN_STATE_SET: ReadonlySet<string> = new Set(TERMINAL_DISPATCH_RUN_STATES);
const DISPATCH_KIND_SET: ReadonlySet<string> = new Set(DISPATCH_KINDS);
const DISPATCH_MODE_SET: ReadonlySet<string> = new Set(DISPATCH_MODES);
const DISPATCH_MODEL_SOURCE_SET: ReadonlySet<string> = new Set(DISPATCH_MODEL_SOURCES);
const DISPATCH_PROMPT_SOURCE_SET: ReadonlySet<string> = new Set(DISPATCH_PROMPT_SOURCES);
const DISPATCH_EXECUTION_OUTCOME_SET: ReadonlySet<string> = new Set(DISPATCH_EXECUTION_OUTCOMES);

export function isDispatchRunState(value: unknown): value is DispatchRunState {
  return typeof value === 'string' && DISPATCH_RUN_STATE_SET.has(value);
}

export function isActiveDispatchRunState(value: unknown): value is ActiveDispatchRunState {
  return typeof value === 'string' && ACTIVE_DISPATCH_RUN_STATE_SET.has(value);
}

export function isTerminalDispatchRunState(value: unknown): value is TerminalDispatchRunState {
  return typeof value === 'string' && TERMINAL_DISPATCH_RUN_STATE_SET.has(value);
}

export interface DispatchRunProjection {
  job_id: string;
  caller_session_id: string;
  target_session_id: string | null;
  launch_handle: string | null;
  session_jump_ready: boolean;
  kind: DispatchKind;
  mode: DispatchMode;
  employee_id: string | null;
  employee_title: string | null;
  clone_label: string | null;
  clone_depth: number | null;
  target_turn_seq: number | null;
  harness: string;
  profile_id: string | null;
  profile_name: string | null;
  model: string | null;
  model_source: DispatchModelSource;
  prompt_source: DispatchPromptSource;
  prompt_file: string | null;
  user_prompt: string;
  task_summary: string;
  expects_callback: boolean;
  state: DispatchRunState;
  awaiting_callback: boolean;
  execution_outcome: DispatchExecutionOutcome | null;
  wait_disposition: string | null;
  delivery_state: string | null;
  blocked_reason: string | null;
  report_file: string | null;
  cwd: string | null;
  caller_tool_call_id: string | null;
  created_at: string;
  claimed_at: string | null;
  execution_completed_at: string | null;
  callback_delivered_at: string | null;
  updated_at: string;
}

export interface SessionDispatchesProjection {
  dispatch_rev: number;
  active_count: number;
  awaiting_decision_count: number;
  stalled_count: number;
  awaiting_delivery_count: number;
  items: DispatchRunProjection[];
}

export function emptySessionDispatchesProjection(): SessionDispatchesProjection {
  return {
    dispatch_rev: 0,
    active_count: 0,
    awaiting_decision_count: 0,
    stalled_count: 0,
    awaiting_delivery_count: 0,
    items: [],
  };
}

function asNullableInt(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) ? value : null;
}

/**
 * 严格白名单安全投影：仅提取契约 §3.2 授权字段，硬性剔除 env_list 或任何未声明敏感字段。
 */
export function sanitizeDispatchRunProjection(
  raw: Record<string, unknown> | DispatchRunProjection | null | undefined
): DispatchRunProjection | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const jobId = asTrimmedStringOrNull(r.job_id);
  if (!jobId) return null;

  const state: DispatchRunState = isDispatchRunState(r.state) ? r.state : 'running';
  const expectsCallback = typeof r.expects_callback === 'boolean' ? r.expects_callback : true;
  const awaitingCallback =
    typeof r.awaiting_callback === 'boolean'
      ? r.awaiting_callback
      : expectsCallback && isActiveDispatchRunState(state);

  const targetSessionId = asTrimmedStringOrNull(r.target_session_id);
  const sessionJumpReady =
    typeof r.session_jump_ready === 'boolean'
      ? r.session_jump_ready && Boolean(targetSessionId)
      : Boolean(targetSessionId);

  const kind: DispatchKind =
    typeof r.kind === 'string' && DISPATCH_KIND_SET.has(r.kind) ? (r.kind as DispatchKind) : 'worker';
  const mode: DispatchMode =
    typeof r.mode === 'string' && DISPATCH_MODE_SET.has(r.mode) ? (r.mode as DispatchMode) : 'new';
  const modelSource: DispatchModelSource =
    typeof r.model_source === 'string' && DISPATCH_MODEL_SOURCE_SET.has(r.model_source)
      ? (r.model_source as DispatchModelSource)
      : 'unknown';
  const promptFile = asTrimmedStringOrNull(r.prompt_file);
  const promptSource: DispatchPromptSource =
    typeof r.prompt_source === 'string' && DISPATCH_PROMPT_SOURCE_SET.has(r.prompt_source)
      ? (r.prompt_source as DispatchPromptSource)
      : promptFile
        ? 'file'
        : 'inline';
  const executionOutcome: DispatchExecutionOutcome | null =
    typeof r.execution_outcome === 'string' && DISPATCH_EXECUTION_OUTCOME_SET.has(r.execution_outcome)
      ? (r.execution_outcome as DispatchExecutionOutcome)
      : null;

  return {
    job_id: jobId,
    caller_session_id: asTrimmedStringOrNull(r.caller_session_id) ?? '',
    target_session_id: targetSessionId,
    launch_handle: asTrimmedStringOrNull(r.launch_handle),
    session_jump_ready: sessionJumpReady,
    kind,
    mode,
    employee_id: asTrimmedStringOrNull(r.employee_id),
    employee_title: asTrimmedStringOrNull(r.employee_title),
    clone_label: asTrimmedStringOrNull(r.clone_label),
    clone_depth: asNullableInt(r.clone_depth),
    target_turn_seq: asNullableInt(r.target_turn_seq),
    harness: asTrimmedStringOrNull(r.harness) ?? '',
    profile_id: asTrimmedStringOrNull(r.profile_id),
    profile_name: asTrimmedStringOrNull(r.profile_name),
    model: asTrimmedStringOrNull(r.model),
    model_source: modelSource,
    prompt_source: promptSource,
    prompt_file: promptFile,
    user_prompt: typeof r.user_prompt === 'string' ? r.user_prompt : '',
    task_summary: typeof r.task_summary === 'string' ? r.task_summary : '',
    expects_callback: expectsCallback,
    state,
    awaiting_callback: awaitingCallback,
    execution_outcome: executionOutcome,
    wait_disposition: asTrimmedStringOrNull(r.wait_disposition),
    delivery_state: asTrimmedStringOrNull(r.delivery_state),
    blocked_reason: asTrimmedStringOrNull(r.blocked_reason),
    report_file: asTrimmedStringOrNull(r.report_file),
    cwd: asTrimmedStringOrNull(r.cwd),
    caller_tool_call_id: asTrimmedStringOrNull(r.caller_tool_call_id),
    created_at: typeof r.created_at === 'string' ? r.created_at : '',
    claimed_at: asTrimmedStringOrNull(r.claimed_at),
    execution_completed_at: asTrimmedStringOrNull(r.execution_completed_at),
    callback_delivered_at: asTrimmedStringOrNull(r.callback_delivered_at),
    updated_at: typeof r.updated_at === 'string' ? r.updated_at : '',
  };
}

/**
 * 规范化整场会话的派遣投影切片并执行跨会话 caller_session_id 隔离。
 */
export function normalizeSessionDispatchesProjection(
  raw: {
    dispatch_rev?: unknown;
    active_count?: unknown;
    awaiting_decision_count?: unknown;
    stalled_count?: unknown;
    awaiting_delivery_count?: unknown;
    items?: ReadonlyArray<Record<string, unknown> | DispatchRunProjection> | null;
  } | null | undefined,
  targetSessionId?: string | null
): {
  projection: SessionDispatchesProjection;
  rejectedForeignCount: number;
} {
  if (!raw || typeof raw !== 'object') {
    return { projection: emptySessionDispatchesProjection(), rejectedForeignCount: 0 };
  }
  const sid = typeof targetSessionId === 'string' ? targetSessionId.trim() : '';
  const items: DispatchRunProjection[] = [];
  let rejectedForeignCount = 0;

  if (Array.isArray(raw.items)) {
    const seen = new Set<string>();
    for (const item of raw.items) {
      const sanitized = sanitizeDispatchRunProjection(item);
      if (!sanitized) continue;
      if (sid && sanitized.caller_session_id && sanitized.caller_session_id !== sid) {
        rejectedForeignCount += 1;
        continue;
      }
      if (seen.has(sanitized.job_id)) continue;
      seen.add(sanitized.job_id);
      items.push(sanitized);
    }
  }

  let activeCount = 0;
  let awaitingDecisionCount = 0;
  let stalledCount = 0;
  let awaitingDeliveryCount = 0;
  for (const it of items) {
    if (it.awaiting_callback) {
      activeCount += 1;
      if (it.state === 'awaiting_child_decision') awaitingDecisionCount += 1;
      else if (it.state === 'stalled') stalledCount += 1;
      else if (it.state === 'awaiting_callback_delivery') awaitingDeliveryCount += 1;
    }
  }

  const dispatchRev = isNonNegativeInteger(raw.dispatch_rev) ? raw.dispatch_rev : 0;
  // 若 items 非空或无异会话过滤，优先与 sanitized items 保持一致，避免跨会话过滤后计数虚高
  const useBackendCounts = rejectedForeignCount === 0 && items.length === 0;
  return {
    projection: {
      dispatch_rev: dispatchRev,
      active_count:
        useBackendCounts && isNonNegativeInteger(raw.active_count) ? raw.active_count : activeCount,
      awaiting_decision_count:
        useBackendCounts && isNonNegativeInteger(raw.awaiting_decision_count)
          ? raw.awaiting_decision_count
          : awaitingDecisionCount,
      stalled_count:
        useBackendCounts && isNonNegativeInteger(raw.stalled_count)
          ? raw.stalled_count
          : stalledCount,
      awaiting_delivery_count:
        useBackendCounts && isNonNegativeInteger(raw.awaiting_delivery_count)
          ? raw.awaiting_delivery_count
          : awaitingDeliveryCount,
      items,
    },
    rejectedForeignCount,
  };
}

/**
 * 统计仍在执行/等待子决策/卡滞的在途派遣数，严格排除已完工仅待回传（awaiting_callback_delivery）的回执，
 * 避免待回传回执通过 `active_count` 污染运行态或 `hasRunningWorker` 判定。
 */
export function countInFlightDispatches(
  dispatches:
    | Pick<SessionDispatchesProjection, 'active_count' | 'awaiting_delivery_count'>
    | null
    | undefined
): number {
  if (!dispatches) return 0;
  const active =
    typeof dispatches.active_count === 'number' && Number.isFinite(dispatches.active_count)
      ? Math.max(0, dispatches.active_count)
      : 0;
  const awaitingDelivery =
    typeof dispatches.awaiting_delivery_count === 'number' &&
    Number.isFinite(dispatches.awaiting_delivery_count)
      ? Math.max(0, dispatches.awaiting_delivery_count)
      : 0;
  return Math.max(0, active - awaitingDelivery);
}

export interface ActiveDispatchPriorityGroups {
  attention: DispatchRunProjection[];
  running: DispatchRunProjection[];
  awaitingDelivery: DispatchRunProjection[];
}

/**
 * 底栏展开抽屉的纯优先分组：
 * ① 优先介入：awaiting_child_decision 置顶，其次 stalled；
 * ② 正在执行：running；
 * ③ 已完结待并入：awaiting_callback_delivery。
 */
export function partitionActiveDispatches(
  items: readonly DispatchRunProjection[]
): ActiveDispatchPriorityGroups {
  const decisionItems: DispatchRunProjection[] = [];
  const stalledItems: DispatchRunProjection[] = [];
  const running: DispatchRunProjection[] = [];
  const awaitingDelivery: DispatchRunProjection[] = [];

  for (const it of items) {
    if (!it.awaiting_callback) continue;
    if (it.state === 'awaiting_child_decision') {
      decisionItems.push(it);
    } else if (it.state === 'stalled') {
      stalledItems.push(it);
    } else if (it.state === 'awaiting_callback_delivery') {
      awaitingDelivery.push(it);
    } else if (it.state === 'running') {
      running.push(it);
    }
  }

  return {
    attention: [...decisionItems, ...stalledItems],
    running,
    awaitingDelivery,
  };
}

/* ============================================================================
 * 统一会话运行态与六值来源只读投影 (PM-RELEASE-20261223-ARCH-PERF-OVERHAUL-1)
 *
 * 收口全站 7 套分裂的 running 判定与六值 SessionOrigin，严格纯 TypeScript 零外部依赖：
 * - 优先采信前端即时在途信号与活跃子任务/派遣计数，随后优先采信后端权威 running 字段；
 * - 无显式 running 字段时统一执行 tool_aborted / done / idle / error / cancelled 终态冲突保护；
 * - 升级六值 SessionOrigin (+ unknown 兜底)，严禁再以标题正则猜测 Cron/Pair/Hook。
 * ============================================================================ */

export const SESSION_ORIGINS = [
  'human',
  'terminal',
  'web',
  'worker',
  'schedule',
  'channel',
  'unknown',
] as const;
export type SessionOrigin = (typeof SESSION_ORIGINS)[number];

const SESSION_ORIGIN_SET: ReadonlySet<string> = new Set(SESSION_ORIGINS);

export function isSessionOrigin(value: unknown): value is SessionOrigin {
  return typeof value === 'string' && SESSION_ORIGIN_SET.has(value);
}

export function normalizeSessionOrigin(
  value: unknown,
  fallback: SessionOrigin = 'human'
): SessionOrigin {
  if (typeof value !== 'string') return fallback;
  const clean = value.trim().toLowerCase();
  if (SESSION_ORIGIN_SET.has(clean)) {
    return clean as SessionOrigin;
  }
  return fallback;
}

/** 面向人类等待交互的来源集合（直连/终端/网页/外部消息渠道；不含后台 worker 与定时排程）。 */
export function isHumanFacingSessionOrigin(origin: unknown): boolean {
  const norm = normalizeSessionOrigin(origin, 'unknown');
  return norm === 'human' || norm === 'terminal' || norm === 'web' || norm === 'channel';
}

export interface SessionRunningProjectionInput {
  /** 后端权威直接下发的 running 布尔（优先采信，向后兼容旧回包缺省）。 */
  running?: boolean | null;
  status?: string | null;
  lifecycle_state?: string | null;
  tool_aborted?: boolean | null;
  /** 后端权威活性分层（PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1）。 */
  liveness_tier?: SessionLivenessTier | string | null;
  /** 后端权威非派发占位句柄标记（占位句柄绝不算运行中）。 */
  is_placeholder_handle?: boolean | null;
  has_running_worker?: boolean | null;
  running_worker_count?: number | null;
  running_collab_count?: number | null;
  /** 仅指仍在执行中的活跃派遣数（pending / running），不含已完工待回传回执（delivering）。 */
  running_dispatch_count?: number | null;
  /** 前端展示侧即时覆盖态（本轮刚发起在途发信 / 预热空窗）。 */
  sending?: boolean;
  agentOnIt?: boolean;
  awaitingAgent?: boolean;
  inFlight?: boolean;
  isWarming?: boolean;
  hasRunningWorkerOverride?: boolean;
}

/**
 * 全站唯一 `running` 只读投影纯函数：
 * 1. 前端本地即时在途态（sending / agentOnIt / awaitingAgent / inFlight / isWarming）直接为 true；
 * 2. 后端权威活性分层判定为 suspect_stalled 或占位句柄（is_placeholder_handle === true）直接为 false，严禁虚报运行中；
 * 3. 活跃后台子任务 / 跨岗协同 / 执行中派遣（has_running_worker / running_worker_count / running_collab_count / running_dispatch_count，仅指执行中 pending/running、不含已完工待回传回执 delivering）为 true；
 * 4. 若后端显式下发权威布尔 `running`，直接采信；
 * 5. 否则基于 `status`、`lifecycle_state` 与 `tool_aborted` / `done` / `idle` / `error` / `cancelled` 冲突保护得出唯一结果。
 */
export function isSessionRunningProjection(
  input: SessionRunningProjectionInput | null | undefined
): boolean {
  if (!input) return false;
  if (
    input.sending ||
    input.agentOnIt ||
    input.awaitingAgent ||
    input.inFlight ||
    input.isWarming
  ) {
    return true;
  }

  if (isSessionSuspectStalled(input) || isSessionPlaceholderHandle(input)) {
    return false;
  }

  const hasActiveSub =
    Boolean(input.hasRunningWorkerOverride) ||
    Boolean(input.has_running_worker) ||
    (typeof input.running_worker_count === 'number' && input.running_worker_count > 0) ||
    (typeof input.running_collab_count === 'number' && input.running_collab_count > 0) ||
    (typeof input.running_dispatch_count === 'number' && input.running_dispatch_count > 0);
  if (hasActiveSub) {
    return true;
  }

  if (typeof input.running === 'boolean') {
    return input.running;
  }

  if (input.status === 'running') {
    return true;
  }
  if (input.tool_aborted === true) {
    return false;
  }
  // 仅当 status 明确为 done / error 终态时压过陈旧 lifecycle_state；
  // status === 'idle'（默认空态）时应采信显式的 lifecycle_state === 'running' | 'queued'。
  if (input.status === 'done' || input.status === 'error') {
    return false;
  }

  const ontoState =
    typeof input.lifecycle_state === 'string' ? input.lifecycle_state.trim().toLowerCase() : '';
  if (ontoState === 'completed' || ontoState === 'error' || ontoState === 'cancelled') {
    return false;
  }
  return ontoState === 'running' || ontoState === 'queued';
}

/* ==========================================================================
   ChannelSessionRolloverProjection（PM-SPEC-20261225-SESSION-AVATAR-CHANNEL-FOLD）
   ========================================================================== */

export const CHANNEL_ROLLOVER_KINDS = ['auto', 'manual_handoff', 'manual_new'] as const;
export type ChannelRolloverKind = (typeof CHANNEL_ROLLOVER_KINDS)[number];

const CHANNEL_ROLLOVER_KIND_SET: ReadonlySet<string> = new Set(CHANNEL_ROLLOVER_KINDS);
const VALID_ROLLOVER_REASON_RE = /^[a-z0-9][a-z0-9_:-]{0,63}$/i;

export function normalizeChannelRolloverKind(raw: unknown): ChannelRolloverKind | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().toLowerCase();
  return CHANNEL_ROLLOVER_KIND_SET.has(trimmed) ? (trimmed as ChannelRolloverKind) : null;
}

export function normalizeChannelRolloverReason(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed || !VALID_ROLLOVER_REASON_RE.test(trimmed)) return null;
  return trimmed;
}

export interface ChannelSessionProjectionLike {
  session_id: string;
  origin?: string | null;
  work_source?: string | null;
  title?: string | null;
  created_at: number;
  last_active_at: number;
  last_reply_at: number | null;
  parent_session_id: string | null;
  relation?: { kind?: string | null; closed?: boolean } | null;
  channel_conv_key?: string | null;
  channel_generation?: number | null;
  channel_rollover_kind?: string | null;
  channel_rollover_reason?: string | null;
}

export function isChannelSessionProjection(
  session: Pick<ChannelSessionProjectionLike, 'origin' | 'work_source'> | null | undefined
): boolean {
  if (!session) return false;
  return session.origin === 'channel' || session.work_source === 'channel';
}

export interface ChannelConversationGroup<T extends ChannelSessionProjectionLike> {
  convKey: string;
  latest: T;
  prevs: T[];
  all: T[];
  totalGenerations: number;
}

function sessionActivityOrderTs(s: ChannelSessionProjectionLike): number {
  return s.last_reply_at ?? s.last_active_at ?? s.created_at ?? 0;
}

function parseHandoffTitleNumber(title: string | null | undefined): number {
  if (!title) return 0;
  const m = /#(\d+)\s*$/.exec(title);
  return m ? Number(m[1]) : 0;
}

/**
 * 外部消息通道会话按对话归组纯函数（零 UI 文案、零标题猜测）：
 * - 严格按后端权威 `channel_conv_key` 聚合；仅当旧后端缺省该字段时，沿通道内 `parent_session_id` 退回到根编号；
 * - 组内按 `channel_generation` 降序（缺省回退 `created_at` / 活跃时间降序），`latest = all[0]`，`prevs = all.slice(1)`；
 * - 组间按各对话最新活跃代的活跃/创建时间降序排列。
 */
export function groupChannelConversations<T extends ChannelSessionProjectionLike>(
  sessions: readonly T[]
): ChannelConversationGroup<T>[] {
  const channelItems = sessions.filter((s) => isChannelSessionProjection(s));
  if (channelItems.length === 0) return [];

  const byId = new Map<string, T>();
  for (const s of channelItems) {
    if (!byId.has(s.session_id)) byId.set(s.session_id, s);
  }

  const resolveLegacyRootKey = (s: T): string => {
    let cur: T = s;
    const seen = new Set<string>([cur.session_id]);
    while (cur.parent_session_id && byId.has(cur.parent_session_id) && !seen.has(cur.parent_session_id)) {
      seen.add(cur.parent_session_id);
      cur = byId.get(cur.parent_session_id)!;
      if (typeof cur.channel_conv_key === 'string' && cur.channel_conv_key.trim()) {
        return cur.channel_conv_key.trim();
      }
    }
    return cur.session_id;
  };

  const groups = new Map<string, T[]>();
  for (const s of channelItems) {
    const rawKey = typeof s.channel_conv_key === 'string' ? s.channel_conv_key.trim() : '';
    const key = rawKey || resolveLegacyRootKey(s);
    const bucket = groups.get(key);
    if (bucket) bucket.push(s);
    else groups.set(key, [s]);
  }

  const result: ChannelConversationGroup<T>[] = [];
  for (const [convKey, items] of groups.entries()) {
    const sorted = [...items].sort((a, b) => {
      const genA =
        typeof a.channel_generation === 'number' && Number.isInteger(a.channel_generation) && a.channel_generation > 0
          ? a.channel_generation
          : 0;
      const genB =
        typeof b.channel_generation === 'number' && Number.isInteger(b.channel_generation) && b.channel_generation > 0
          ? b.channel_generation
          : 0;
      if (genB !== genA) return genB - genA;
      if (b.created_at !== a.created_at) return b.created_at - a.created_at;
      const actDiff = sessionActivityOrderTs(b) - sessionActivityOrderTs(a);
      if (actDiff !== 0) return actDiff;
      return b.session_id.localeCompare(a.session_id);
    });
    const latest = sorted[0];
    const maxGen = sorted.reduce((acc, item) => {
      const g =
        typeof item.channel_generation === 'number' &&
        Number.isInteger(item.channel_generation) &&
        item.channel_generation > 0
          ? item.channel_generation
          : 0;
      return g > acc ? g : acc;
    }, 0);
    result.push({
      convKey,
      latest,
      prevs: sorted.slice(1),
      all: sorted,
      totalGenerations: Math.max(sorted.length, maxGen),
    });
  }

  result.sort((a, b) => {
    const actDiff = sessionActivityOrderTs(b.latest) - sessionActivityOrderTs(a.latest);
    if (actDiff !== 0) return actDiff;
    if (b.latest.created_at !== a.latest.created_at) return b.latest.created_at - a.latest.created_at;
    return b.convKey.localeCompare(a.convKey);
  });

  return result;
}

export interface DesktopHandoffChainLayout<T extends ChannelSessionProjectionLike> {
  /** 每个最新接棒主卡编号对应的「已交棒」前代列表（按由新到旧排列，挂在主卡正下方）。 */
  supersededBelowOf: Map<string, T[]>;
  /** 已被归入最新接棒主卡下方的已交棒前代编号集合（不再独立占主干顶层行）。 */
  supersededIds: Set<string>;
}

/**
 * 桌面/终端普通手动交接链正向排布纯函数（彻底消除倒挂缩进）：
 * - 仅处理非外部渠道会话（跨 origin 从渠道手动交接出来的桌面会话独立留作桌面主卡，不拖出渠道链）；
 * - 以最新接棒代（如 `#3`）作为顶格主卡，其承接的已交棒前代（`#2 → #1`）按由新到旧挂在主卡下方；
 * - 若某前代已被人类显式置顶（`pinRank.has(id)`），尊重置顶独立留在置顶区，不被拖下。
 */
export function buildDesktopHandoffLayout<T extends ChannelSessionProjectionLike>(
  desktopSessions: readonly T[],
  pinRank: ReadonlyMap<string, number>
): DesktopHandoffChainLayout<T> {
  const byId = new Map<string, T>();
  for (const s of desktopSessions) {
    if (!isChannelSessionProjection(s) && !byId.has(s.session_id)) {
      byId.set(s.session_id, s);
    }
  }

  // 找出所有被非渠道同链后代承接的父节点，便于定位每条链的最新接棒末端（head）。
  const handoffChildrenByParent = new Map<string, T[]>();
  for (const s of byId.values()) {
    if (s.relation?.kind !== 'handoff') continue;
    const p = s.parent_session_id;
    if (!p || p === s.session_id || !byId.has(p)) continue;
    const list = handoffChildrenByParent.get(p);
    if (list) list.push(s);
    else handoffChildrenByParent.set(p, [s]);
  }

  // 所有可能是某条手交链最新接棒代的候选：自身是 handoff 且没有更晚的未置顶 handoff 子代（或按最新顺序优先认领）。
  const candidates = [...byId.values()]
    .filter((s) => s.relation?.kind === 'handoff' && s.parent_session_id && byId.has(s.parent_session_id))
    .sort((a, b) => {
      const aHasChild = (handoffChildrenByParent.get(a.session_id)?.length ?? 0) > 0 ? 1 : 0;
      const bHasChild = (handoffChildrenByParent.get(b.session_id)?.length ?? 0) > 0 ? 1 : 0;
      if (aHasChild !== bHasChild) return aHasChild - bHasChild;
      const numDiff = parseHandoffTitleNumber(b.title) - parseHandoffTitleNumber(a.title);
      if (numDiff !== 0) return numDiff;
      if (b.created_at !== a.created_at) return b.created_at - a.created_at;
      return sessionActivityOrderTs(b) - sessionActivityOrderTs(a);
    });

  const supersededBelowOf = new Map<string, T[]>();
  const supersededIds = new Set<string>();

  for (const head of candidates) {
    if (supersededIds.has(head.session_id)) continue;
    const chainPrevs: T[] = [];
    let cur: T = head;
    const seen = new Set<string>([head.session_id]);
    while (cur.relation?.kind === 'handoff' && cur.parent_session_id) {
      const pid = cur.parent_session_id;
      if (seen.has(pid) || supersededIds.has(pid)) break;
      const parent = byId.get(pid);
      if (!parent) break;
      // 若前代被人类显式置顶而当前 head 未置顶，不把置顶会话硬拉下主干
      if (pinRank.has(pid) && !pinRank.has(head.session_id)) break;
      seen.add(pid);
      supersededIds.add(pid);
      chainPrevs.push(parent);
      cur = parent;
    }
    if (chainPrevs.length > 0) {
      supersededBelowOf.set(head.session_id, chainPrevs);
    }
  }

  return { supersededBelowOf, supersededIds };
}

/* ==========================================================================
   ServerlessGistChannelProjection (v2.8.0 · PM-RELEASE-20261228-SOCIAL-ASSIST-1)

   只读投影与边界净化守卫（非双真源，一轻源）：
   - 唯一权威真源为后端 src/frago/ontology/frago.json#ServerlessGistChannel；
   - 收包即按严格白名单重建对象，物理剥离全部 15 个禁用密钥字段及任何未声明字段；
   - 严禁硬编码面向用户的中文/英文提示文案，只返回受控枚举与结构化字段。
   ========================================================================== */

export const WHISPER_CHANNEL_STATES = [
  'awaiting_handshake',
  'awaiting_confirmation',
  'active',
  'closed',
  'revoked',
  'expired',
] as const;
export type WhisperChannelState = (typeof WHISPER_CHANNEL_STATES)[number];

export const WHISPER_LOCAL_CHANNEL_STATES = [
  'awaiting_handshake',
  'awaiting_confirmation',
  'pending_activation',
  'active',
  'closed',
  'revoked',
  'expired',
] as const;
export type WhisperLocalChannelState = (typeof WHISPER_LOCAL_CHANNEL_STATES)[number];

export const WHISPER_CHANNEL_ROLES = ['creator', 'acceptor'] as const;
export type WhisperChannelRole = (typeof WHISPER_CHANNEL_ROLES)[number];

export const WHISPER_POLICY_READ_CHOICES = ['allow', 'ask'] as const;
export type WhisperPolicyRead = (typeof WHISPER_POLICY_READ_CHOICES)[number];

export const WHISPER_POLICY_CHANGE_CHOICES = ['ask', 'allow', 'deny'] as const;
export type WhisperPolicyChange = (typeof WHISPER_POLICY_CHANGE_CHOICES)[number];

export const WHISPER_UI_ALLOWED_POLICY_CHANGE = ['deny', 'ask'] as const;
export type WhisperUiPolicyChange = (typeof WHISPER_UI_ALLOWED_POLICY_CHANGE)[number];

export const WHISPER_LEGACY_UNSAFE_POLICY_CHANGE = ['allow'] as const;

export const WHISPER_MESSAGE_KINDS = ['chat', 'agent_guidance', 'profile_card'] as const;
export type WhisperMessageKind = (typeof WHISPER_MESSAGE_KINDS)[number];

export const WHISPER_GUIDANCE_TOPICS = ['prompt', 'employee', 'debug', 'general'] as const;
export type WhisperGuidanceTopic = (typeof WHISPER_GUIDANCE_TOPICS)[number];

export const WHISPER_EXTENDED_PUBLIC_FIELDS = [
  'friend_alias',
  'friend_tags',
  'friend_note',
  'peer_profile',
  'last_message_preview',
  'last_message_at',
  'message_kind',
  'guidance_topic',
] as const;

export const WHISPER_FORBIDDEN_FIELDS = [
  'a_eph_priv',
  'a_eph_priv_b64',
  'b_eph_priv',
  'b_eph_priv_b64',
  'github_token',
  'hs_key',
  'hs_key_b64',
  'invite_token',
  'k_a2b',
  'k_a2b_b64',
  'k_b2a',
  'k_b2a_b64',
  'private_key',
  'secret',
  'token',
] as const;

const WHISPER_CHANNEL_STATE_SET: ReadonlySet<string> = new Set(WHISPER_CHANNEL_STATES);
const WHISPER_LOCAL_CHANNEL_STATE_SET: ReadonlySet<string> = new Set(WHISPER_LOCAL_CHANNEL_STATES);
const WHISPER_CHANNEL_ROLE_SET: ReadonlySet<string> = new Set(WHISPER_CHANNEL_ROLES);
const WHISPER_POLICY_READ_SET: ReadonlySet<string> = new Set(WHISPER_POLICY_READ_CHOICES);
const WHISPER_POLICY_CHANGE_SET: ReadonlySet<string> = new Set(WHISPER_POLICY_CHANGE_CHOICES);
const WHISPER_MESSAGE_KIND_SET: ReadonlySet<string> = new Set(WHISPER_MESSAGE_KINDS);

export interface FriendProfileProjection {
  display_name: string;
  specialties: string[];
  bio: string;
  updated_at: number | null;
}

export interface WhisperChannelProjection {
  channel_id: string;
  role: WhisperChannelRole;
  state: WhisperChannelState;
  local_state: WhisperLocalChannelState;
  own_login: string | null;
  peer_login: string | null;
  expected_peer: string | null;
  own_gist_id: string | null;
  peer_gist_id: string | null;
  session_id: string | null;
  sas_code: string | null;
  expires_at: number | null;
  last_own_seq: number;
  last_peer_seq: number;
  created_at: number | null;
  updated_at: number | null;
  friend_alias: string | null;
  friend_tags: string[];
  friend_note: string | null;
  peer_profile: FriendProfileProjection | null;
  last_message_preview: string;
  last_message_at: number | null;
  pending_deliveries: number;
  delivered_count: number;
  message_count: number;
  unacked_cloud_frames: number;
  peer_acked_own_seq: number;
  unread_inbound_count: number;
  rejected_unauthorized_count: number;
  has_gap_warning: boolean;
}

export interface WhisperPolicyProjection {
  read: WhisperPolicyRead;
  change: WhisperPolicyChange;
}

export interface WhisperSecurityAlertProjection {
  event_type: 'handshake_rejected_unauthorized' | 'sequence_gap_detected' | 'frame_rejected';
  occurred_at: number;
  comment_author?: string | null;
  reason?: string | null;
  error_code?: string | null;
  expected_seq?: number | null;
  observed_seq?: number | null;
  seq?: number | null;
}

export interface WhisperMessageProjection {
  direction: 'inbound' | 'outbound';
  seq: number;
  sender_role: 'human' | 'agent';
  sender_login: string;
  text: string;
  message_kind: WhisperMessageKind;
  guidance_topic: string;
  sent_at: number;
  recorded_at: number;
}

function asWhisperInt(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isInteger(value) ? value : fallback;
}

function asWhisperNonNegInt(value: unknown, fallback = 0): number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : fallback;
}

function asWhisperNullablePositiveInt(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : null;
}

function sanitizeTagList(raw: unknown, maxItems = 6, maxLen = 32): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  for (const item of raw) {
    if (typeof item !== 'string') continue;
    const cleaned = item.trim().slice(0, maxLen);
    if (cleaned && !out.includes(cleaned)) {
      out.push(cleaned);
    }
    if (out.length >= maxItems) break;
  }
  return out;
}

export function emptyFriendProfile(): FriendProfileProjection {
  return {
    display_name: '',
    specialties: [],
    bio: '',
    updated_at: null,
  };
}

export function projectFriendProfile(
  raw: unknown,
  options?: { allowEmpty?: boolean }
): FriendProfileProjection | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return options?.allowEmpty ? emptyFriendProfile() : null;
  }
  const r = raw as Record<string, unknown>;
  const displayName = (asTrimmedStringOrNull(r.display_name) ?? '').slice(0, 64);
  const specialties = sanitizeTagList(r.specialties, 6, 32);
  const bio = (asTrimmedStringOrNull(r.bio) ?? '').slice(0, 280);
  const updatedAt = asWhisperNullablePositiveInt(r.updated_at);
  if (!options?.allowEmpty && !displayName && specialties.length === 0 && !bio) {
    return null;
  }
  return {
    display_name: displayName,
    specialties,
    bio,
    updated_at: updatedAt,
  };
}

export function isWhisperTerminalState(state: string | null | undefined): boolean {
  return state === 'closed' || state === 'revoked' || state === 'expired';
}

export function isWhisperChannelState(value: unknown): value is WhisperChannelState {
  return typeof value === 'string' && WHISPER_CHANNEL_STATE_SET.has(value);
}

export function isWhisperLocalChannelState(value: unknown): value is WhisperLocalChannelState {
  return typeof value === 'string' && WHISPER_LOCAL_CHANNEL_STATE_SET.has(value);
}

export function isLegacyUnsafeWhisperChange(
  policy: Pick<WhisperPolicyProjection, 'change'> | null | undefined
): boolean {
  return policy?.change === 'allow';
}

/**
 * 严格白名单投影与边界净化器：
 * - 逐字段按 SERVERLESS_CHANNEL_PUBLIC_FIELDS + 安全 UI 计数重建新对象；
 * - 任何禁用密钥字段（hs_key_b64 / k_a2b_b64 / k_b2a_b64 / a_eph_priv_b64 / github_token / invite_token 等）
 *   与未声明字段在入口处彻底丢弃，绝不进入前端状态树。
 */
export function projectWhisperChannelSnapshot(raw: unknown): WhisperChannelProjection | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  const r = raw as Record<string, unknown>;
  const channelId = asTrimmedStringOrNull(r.channel_id);
  if (!channelId) return null;

  const rawLocal = typeof r.local_state === 'string' ? r.local_state.trim().toLowerCase() : '';
  const rawState = typeof r.state === 'string' ? r.state.trim().toLowerCase() : '';

  const localState: WhisperLocalChannelState | null = WHISPER_LOCAL_CHANNEL_STATE_SET.has(rawLocal)
    ? (rawLocal as WhisperLocalChannelState)
    : WHISPER_LOCAL_CHANNEL_STATE_SET.has(rawState)
      ? (rawState as WhisperLocalChannelState)
      : null;
  if (!localState) return null;

  const canonicalCandidate =
    rawState || (localState === 'pending_activation' ? 'awaiting_confirmation' : localState);
  const canonicalState: WhisperChannelState | null = WHISPER_CHANNEL_STATE_SET.has(canonicalCandidate)
    ? (canonicalCandidate as WhisperChannelState)
    : localState === 'pending_activation'
      ? 'awaiting_confirmation'
      : WHISPER_CHANNEL_STATE_SET.has(localState)
        ? (localState as WhisperChannelState)
        : null;
  if (!canonicalState) return null;

  const rawRole = typeof r.role === 'string' ? r.role.trim().toLowerCase() : '';
  if (!WHISPER_CHANNEL_ROLE_SET.has(rawRole)) return null;

  return {
    channel_id: channelId,
    role: rawRole as WhisperChannelRole,
    state: canonicalState,
    local_state: localState,
    own_login: asTrimmedStringOrNull(r.own_login ?? r.local_login),
    peer_login: asTrimmedStringOrNull(r.peer_login),
    expected_peer: asTrimmedStringOrNull(r.expected_peer ?? r.expected_peer_login),
    own_gist_id: asTrimmedStringOrNull(r.own_gist_id),
    peer_gist_id: asTrimmedStringOrNull(r.peer_gist_id),
    session_id: asTrimmedStringOrNull(r.session_id),
    sas_code: asTrimmedStringOrNull(r.sas_code),
    expires_at: asWhisperNullablePositiveInt(r.expires_at),
    last_own_seq: asWhisperInt(r.last_own_seq, -1),
    last_peer_seq: asWhisperInt(r.last_peer_seq, -1),
    created_at: asWhisperNullablePositiveInt(r.created_at),
    updated_at: asWhisperNullablePositiveInt(r.updated_at),
    friend_alias: asTrimmedStringOrNull(r.friend_alias),
    friend_tags: sanitizeTagList(r.friend_tags, 6, 32),
    friend_note: asTrimmedStringOrNull(r.friend_note),
    peer_profile: projectFriendProfile(r.peer_profile),
    last_message_preview:
      typeof r.last_message_preview === 'string' ? r.last_message_preview.slice(0, 160) : '',
    last_message_at: asWhisperNullablePositiveInt(r.last_message_at),
    pending_deliveries: asWhisperNonNegInt(r.pending_deliveries, 0),
    delivered_count: asWhisperNonNegInt(r.delivered_count, 0),
    message_count: asWhisperNonNegInt(r.message_count, 0),
    unacked_cloud_frames: asWhisperNonNegInt(r.unacked_cloud_frames, 0),
    peer_acked_own_seq: asWhisperInt(r.peer_acked_own_seq, -1),
    unread_inbound_count: asWhisperNonNegInt(r.unread_inbound_count, 0),
    rejected_unauthorized_count: asWhisperNonNegInt(r.rejected_unauthorized_count, 0),
    has_gap_warning: r.has_gap_warning === true,
  };
}

export function projectWhisperPolicySnapshot(raw: unknown): WhisperPolicyProjection {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { read: 'allow', change: 'deny' };
  }
  const r = raw as Record<string, unknown>;
  const rawRead = typeof r.read === 'string' ? r.read.trim().toLowerCase() : '';
  const rawChange = typeof r.change === 'string' ? r.change.trim().toLowerCase() : '';
  return {
    read: WHISPER_POLICY_READ_SET.has(rawRead) ? (rawRead as WhisperPolicyRead) : 'allow',
    change: WHISPER_POLICY_CHANGE_SET.has(rawChange) ? (rawChange as WhisperPolicyChange) : 'deny',
  };
}

const WHISPER_ALERT_TYPE_SET: ReadonlySet<string> = new Set([
  'handshake_rejected_unauthorized',
  'sequence_gap_detected',
  'frame_rejected',
]);

export function projectWhisperSecurityAlert(raw: unknown): WhisperSecurityAlertProjection | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const eventType = typeof r.event_type === 'string' ? r.event_type.trim() : '';
  if (!WHISPER_ALERT_TYPE_SET.has(eventType)) return null;
  return {
    event_type: eventType as WhisperSecurityAlertProjection['event_type'],
    occurred_at: asWhisperNonNegInt(r.occurred_at, 0),
    comment_author: asTrimmedStringOrNull(r.comment_author),
    reason: typeof r.reason === 'string' ? sanitizeDiagnosticText(r.reason, 240) : null,
    error_code: asTrimmedStringOrNull(r.error_code),
    expected_seq: asNullableInt(r.expected_seq),
    observed_seq: asNullableInt(r.observed_seq),
    seq: asNullableInt(r.seq),
  };
}

export function projectWhisperMessage(raw: unknown): WhisperMessageProjection | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const dir = typeof r.direction === 'string' ? r.direction.trim().toLowerCase() : '';
  if (dir !== 'inbound' && dir !== 'outbound') return null;
  const seq = asWhisperNonNegInt(r.seq, -1);
  if (seq < 0) return null;
  const role =
    typeof r.sender_role === 'string' && r.sender_role.trim().toLowerCase() === 'agent'
      ? 'agent'
      : 'human';
  const rawKind = typeof r.message_kind === 'string' ? r.message_kind.trim().toLowerCase() : '';
  const messageKind: WhisperMessageKind = WHISPER_MESSAGE_KIND_SET.has(rawKind)
    ? (rawKind as WhisperMessageKind)
    : 'chat';
  const guidanceTopic = typeof r.guidance_topic === 'string' ? r.guidance_topic.trim().toLowerCase() : '';
  return {
    direction: dir,
    seq,
    sender_role: role,
    sender_login: asTrimmedStringOrNull(r.sender_login) ?? '',
    text: typeof r.text === 'string' ? r.text : '',
    message_kind: messageKind,
    guidance_topic: guidanceTopic,
    sent_at: asWhisperNonNegInt(r.sent_at, 0),
    recorded_at: asWhisperNonNegInt(r.recorded_at, 0),
  };
}

/**
 * 活跃通道列表优先级分档（纯数字，不含 UI 文案）：
 * 待你核对确认 / 有越权抢注告警 > 有未读来信 > 等待对方加入 / 等待对方确认 > 已连通
 */
export function getWhisperChannelPriorityTier(ch: WhisperChannelProjection): number {
  if (ch.local_state === 'awaiting_confirmation' || ch.rejected_unauthorized_count > 0) return 4;
  if (ch.unread_inbound_count > 0) return 3;
  if (ch.local_state === 'awaiting_handshake' || ch.local_state === 'pending_activation') return 2;
  return 1;
}

/* ==========================================================================
   RemoteAssistSessionProjection (v2.8.0 · PM-RELEASE-20261228-SOCIAL-ASSIST-1)

   只读投影后端权威本体 `TeamSyncProcess` / `TeamPeerRole` / `TeamPairingSecurityPolicy`：
   - 严格消费结构化 `relay_health`、`assist_role`、`peer_rules` 与 `trouble`，绝不靠正则猜报错文案；
   - 兼容老服务端缺少 `assist_role` 或 `relay_health` 字段时的无损映射；
   - 严禁硬编码面向用户的中文/英文 UI 文案，且剥离任何本地密钥字段。
   ========================================================================== */

export const REMOTE_ASSIST_ROLES = ['requester', 'helper'] as const;
export type RemoteAssistRole = (typeof REMOTE_ASSIST_ROLES)[number];

export const RELAY_LINK_HEALTH_STATES = [
  'connected',
  'transient_retrying',
  'expired_or_invalid',
  'disconnected',
] as const;
export type RelayLinkHealthState = (typeof RELAY_LINK_HEALTH_STATES)[number];

export const REMOTE_ASSIST_RULE_READ_CHOICES = ['do', 'ask'] as const;
export type RemoteAssistRuleRead = (typeof REMOTE_ASSIST_RULE_READ_CHOICES)[number];

export const REMOTE_ASSIST_RULE_CHANGE_CHOICES = ['do', 'ask', 'refuse'] as const;
export type RemoteAssistRuleChange = (typeof REMOTE_ASSIST_RULE_CHANGE_CHOICES)[number];

const REMOTE_ASSIST_ROLE_SET: ReadonlySet<string> = new Set(REMOTE_ASSIST_ROLES);
const RELAY_LINK_HEALTH_SET: ReadonlySet<string> = new Set(RELAY_LINK_HEALTH_STATES);

export interface RemoteAssistBindingProjection {
  code: string;
  session_id: string;
  side: 'A' | 'B';
  assist_role: RemoteAssistRole;
  active: boolean;
  pushed_seq: number;
  relay_health: RelayLinkHealthState;
  consecutive_not_found: number;
  next_sync_after: number | null;
  push_trouble: string;
  push_trouble_transient: boolean;
}

export function resolveAssistRole(assistRole: unknown, side?: unknown): RemoteAssistRole {
  if (typeof assistRole === 'string') {
    const cleaned = assistRole.trim().toLowerCase();
    if (REMOTE_ASSIST_ROLE_SET.has(cleaned)) {
      return cleaned as RemoteAssistRole;
    }
  }
  const s = typeof side === 'string' ? side.trim().toLowerCase() : '';
  if (s === 'a' || s === 'owner' || s === 'requester') return 'requester';
  return 'helper';
}

export function isRelayHealthExpired(health: unknown): boolean {
  return typeof health === 'string' && health.trim().toLowerCase() === 'expired_or_invalid';
}

export function projectRemoteAssistBinding(raw: unknown): RemoteAssistBindingProjection | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  const r = raw as Record<string, unknown>;
  const code = asTrimmedStringOrNull(r.code);
  if (!code) return null;

  const active = r.active !== false;
  const rawSide = typeof r.side === 'string' ? r.side.trim().toLowerCase() : '';
  const assistRole = resolveAssistRole(r.assist_role, r.side);
  const side: 'A' | 'B' =
    rawSide === 'b' || rawSide === 'guest' || rawSide === 'helper'
      ? 'B'
      : rawSide === 'a' || rawSide === 'owner' || rawSide === 'requester'
        ? 'A'
        : assistRole === 'requester'
          ? 'A'
          : 'B';

  const rawHealth =
    typeof r.relay_health === 'string' ? r.relay_health.trim().toLowerCase() : '';
  const relayHealth: RelayLinkHealthState = RELAY_LINK_HEALTH_SET.has(rawHealth)
    ? (rawHealth as RelayLinkHealthState)
    : active
      ? 'connected'
      : 'disconnected';

  const rawNextSync = r.next_sync_after;
  const nextSyncAfter =
    typeof rawNextSync === 'number' && Number.isFinite(rawNextSync) && rawNextSync > 0
      ? rawNextSync
      : null;

  return {
    code: code.toUpperCase(),
    session_id: asTrimmedStringOrNull(r.session_id) ?? '',
    side,
    assist_role: assistRole,
    active,
    pushed_seq: asWhisperInt(r.pushed_seq, 0),
    relay_health: relayHealth,
    consecutive_not_found: asWhisperNonNegInt(r.consecutive_not_found, 0),
    next_sync_after: nextSyncAfter,
    push_trouble:
      typeof r.push_trouble === 'string' ? sanitizeDiagnosticText(r.push_trouble, 300) : '',
    push_trouble_transient: r.push_trouble_transient === true,
  };
}

/* ============================================================================
 * RecipeDetailLoadErrorClassification (PM-RELEASE-20261228-RECIPE-INTRO-FIX-FE)
 *
 * 配方详情加载失败纯函数归类器：
 * - 不扩张 +R 刚性实体（Recipe 唯一权威真源仍在后端）；
 * - 严禁硬编码任何面向用户的中文/英文文案，只输出结构化受控枚举，
 *   全部展示文案统一在展示边界通过双语词表映射。
 * ============================================================================ */

export const RECIPE_DETAIL_LOAD_ERROR_KINDS = [
  'not_found',
  'timeout',
  'server_unreachable',
  'load_failed',
] as const;
export type RecipeDetailLoadErrorKind = (typeof RECIPE_DETAIL_LOAD_ERROR_KINDS)[number];

export interface RecipeDetailLoadErrorInput {
  status?: number | null;
  isTimeout?: boolean;
  isNetworkError?: boolean;
}

const RECIPE_SERVER_UNREACHABLE_STATUSES = new Set([502, 503, 504]);

/**
 * 将结构化 HTTP 状态码、超时标记与网络不可达标记归类为受控错误枚举：
 * - 显式超时或 HTTP 408 -> 'timeout'
 * - HTTP 404 -> 'not_found'
 * - HTTP 502 / 503 / 504 或网络不可达 -> 'server_unreachable'
 * - 其余服务端/解析失败（如 HTTP 500）-> 'load_failed'
 */
export function classifyRecipeDetailLoadError(
  input: RecipeDetailLoadErrorInput
): RecipeDetailLoadErrorKind {
  if (input.isTimeout === true) {
    return 'timeout';
  }
  const status =
    typeof input.status === 'number' && Number.isInteger(input.status) ? input.status : null;
  if (status === 404) {
    return 'not_found';
  }
  if (status === 408) {
    return 'timeout';
  }
  if (status !== null && RECIPE_SERVER_UNREACHABLE_STATUSES.has(status)) {
    return 'server_unreachable';
  }
  if (input.isNetworkError === true) {
    return 'server_unreachable';
  }
  return 'load_failed';
}

/**
 * 判断该加载失败态在后端重连后是否应自动发起重试（配方不存在无需随重连盲试）。
 */
export function isRecoverableRecipeDetailLoadError(
  kind: RecipeDetailLoadErrorKind | null
): boolean {
  return kind === 'timeout' || kind === 'server_unreachable' || kind === 'load_failed';
}

/* ============================================================================
 * RightAsidePendingDecisionsProjection (PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2)
 *
 * WebUI 2.0 L3 右侧顶部「待确认决策卡」公共区只读投影（纯函数、零副作用）：
 * - 锚定后端真源 src/frago/ontology/frago.json#DecisionInboxItem，绝不扩张 +R 实体；
 * - 严格过滤可进入对应对话会话的未答交互卡（排除 snoozed 与无会话 schedule 提案）；
 * - 客户端零抖动执行：按 session_id 去重（保最早卡）→ 过滤本地实时已答/运行态消退 →
 *   排除 currentSessionId → 按 (card_created_at, proposal_id) 严格最老升序 → 截取前 3 条；
 * - 其余为 0 时返回 totalOthers = 0 与空 visibleItems，由展示层整块隐藏零占位。
 * ============================================================================ */

export const DECISION_INBOX_SCOPES = ['all', 'navigable_sessions'] as const;
export type DecisionInboxScope = (typeof DECISION_INBOX_SCOPES)[number];

export const DECISION_INBOX_SORT_MODES = ['updated_desc', 'oldest_first'] as const;
export type DecisionInboxSortMode = (typeof DECISION_INBOX_SORT_MODES)[number];

export const RIGHT_ASIDE_DECISIONS_MAX_VISIBLE = 3;
export const RIGHT_ASIDE_DECISIONS_WINDOW_DAYS = 7;

export const RIGHT_ASIDE_DECISIONS_PROJECTION_FIELDS = [
  'proposal_id',
  'session_id',
  'session_title',
  'title',
  'card_created_at',
  'card_record_id',
  'card_record_ids',
  'pending_card_count',
  'is_navigable_session',
  'employee_id',
  'employee_name',
  'employee_color',
  'employee_avatar',
  'work_source',
  'channel_label',
] as const;

export const RIGHT_ASIDE_DECISIONS_REALTIME_EVENTS = [
  'decision_inbox_update',
  'session_updated',
] as const;

export interface RightAsideDecisionItemLike {
  proposal_id: string;
  source?: string | null;
  status?: string | null;
  session_id?: string | null;
  session_title?: string | null;
  title?: string | null;
  summary?: string | null;
  why?: string | null;
  card_created_at?: number | null;
  created_at?: number | null;
  updated_at?: number | null;
  card_record_id?: string | null;
  card_record_ids?: readonly string[] | null;
  pending_card_count?: number | null;
  is_navigable_session?: boolean | null;
  employee_id?: string | null;
  employee_name?: string | null;
  employee_color?: string | null;
  employee_avatar?: unknown;
  work_source?: string | null;
  channel_label?: string | null;
}

export interface RightAsidePendingDecisionsProjectionResult<
  T extends RightAsideDecisionItemLike = RightAsideDecisionItemLike,
> {
  /** 全站未消退的可进会话待确认总数（含 currentSessionId）。 */
  totalGlobalPending: number;
  /** 排除 currentSessionId 后的其余待确认总数（区头胶囊口径）。 */
  totalOthers: number;
  /** 按最老升序截取的可见条目（最多 maxVisible 条，默认 3 条）。 */
  visibleItems: T[];
  /** 其余待确认超出可见上限的溢出条数（totalOthers > maxVisible 时 > 0）。 */
  overflowCount: number;
  /** 排除 currentSessionId 后的完整有序队列（便于自动递补核验）。 */
  allOthers: T[];
}

export function normalizeEpochSeconds(ts: number | null | undefined): number {
  if (typeof ts !== 'number' || !Number.isFinite(ts) || ts <= 0) return 0;
  return ts > 1e12 ? ts / 1000 : ts;
}

export function resolveDecisionCardCreatedAtSec(
  item: Pick<RightAsideDecisionItemLike, 'card_created_at' | 'created_at' | 'updated_at'>
): number {
  const cardTs = normalizeEpochSeconds(item.card_created_at);
  if (cardTs > 0) return cardTs;
  const createdTs = normalizeEpochSeconds(item.created_at);
  if (createdTs > 0) return createdTs;
  return normalizeEpochSeconds(item.updated_at);
}

export function resolveDecisionCardCreatedAtMs(
  item: Pick<RightAsideDecisionItemLike, 'card_created_at' | 'created_at' | 'updated_at'>
): number {
  const sec = resolveDecisionCardCreatedAtSec(item);
  return sec > 0 ? Math.round(sec * 1000) : 0;
}

export function isNavigablePendingDecisionItem(item: RightAsideDecisionItemLike): boolean {
  if (!item || typeof item !== 'object') return false;
  if (item.status !== 'pending') return false;
  const sid = typeof item.session_id === 'string' ? item.session_id.trim() : '';
  if (!sid) return false;
  if (item.source === 'schedule') return false;
  if (item.is_navigable_session === false) return false;
  return true;
}

function compareDecisionItemsOldestFirst(
  a: RightAsideDecisionItemLike,
  b: RightAsideDecisionItemLike
): number {
  const tsDiff = resolveDecisionCardCreatedAtSec(a) - resolveDecisionCardCreatedAtSec(b);
  if (tsDiff !== 0) return tsDiff;
  return (a.proposal_id || '').localeCompare(b.proposal_id || '');
}

/**
 * WebUI 2.0 L3 右侧顶部「待确认决策卡」公共区纯函数只读投影。
 */
export function projectRightAsidePendingDecisions<T extends RightAsideDecisionItemLike>(
  items: readonly T[],
  options?: {
    currentSessionId?: string | null;
    isItemCleared?: (item: T) => boolean;
    maxVisible?: number;
  }
): RightAsidePendingDecisionsProjectionResult<T> {
  const currentSid = (options?.currentSessionId ?? '').trim();
  const maxVisible = Math.max(
    1,
    Math.floor(options?.maxVisible ?? RIGHT_ASIDE_DECISIONS_MAX_VISIBLE)
  );
  const isItemCleared = options?.isItemCleared;

  // 1. 收录可进会话待决卡，并按 session_id 去重（同会话多条锚定最早 card_created_at）
  const dedupBySession = new Map<string, T>();
  for (const item of items) {
    if (!isNavigablePendingDecisionItem(item)) continue;
    const sid = (item.session_id ?? '').trim();
    if (!sid) continue;
    const prev = dedupBySession.get(sid);
    if (!prev || compareDecisionItemsOldestFirst(item, prev) < 0) {
      dedupBySession.set(sid, item);
    }
  }

  // 2. 过滤本地已答 / 实时态已消退的会话
  const activeGlobal: T[] = [];
  for (const item of dedupBySession.values()) {
    if (isItemCleared?.(item)) continue;
    activeGlobal.push(item);
  }

  // 3. 排除当前正在查看的会话，按 (card_created_at, proposal_id) 严格升序排列并截取前 3 条
  const others = activeGlobal
    .filter((item) => {
      const sid = (item.session_id ?? '').trim();
      return !currentSid || sid !== currentSid;
    })
    .sort(compareDecisionItemsOldestFirst);

  const visibleItems = others.slice(0, maxVisible);
  return {
    totalGlobalPending: activeGlobal.length,
    totalOthers: others.length,
    visibleItems,
    overflowCount: Math.max(0, others.length - visibleItems.length),
    allOthers: others,
  };
}

/* ============================================================================
 * SessionLivenessProjection (v2.9.0 · PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1)
 *
 * 只读投影后端权威本体 `AgentSessionProcess` 活性分层：
 * - 严禁前端以 Date.now() - last_active_at 自算停滞/僵尸阈值；
 * - 旧版后端缺省 liveness_tier / is_placeholder_handle 时恒定安全降级为 false。
 * ============================================================================ */

export const SESSION_LIVENESS_TIERS = [
  'active_running',
  'awaiting_decision',
  'suspect_stalled',
  'terminal',
] as const;
export type SessionLivenessTier = (typeof SESSION_LIVENESS_TIERS)[number];

export const STALLED_REASON_CODES = [
  'no_live_process',
  'heartbeat_stale',
  'orphan_handle',
  'handle_unclosed',
] as const;
export type StalledReasonCode = (typeof STALLED_REASON_CODES)[number];

const SESSION_LIVENESS_TIER_SET: ReadonlySet<string> = new Set(SESSION_LIVENESS_TIERS);
const STALLED_REASON_CODE_SET: ReadonlySet<string> = new Set(STALLED_REASON_CODES);

export interface SessionLivenessFields {
  liveness_tier?: SessionLivenessTier | string | null;
  stalled_reason_code?: StalledReasonCode | string | null;
  stalled_since_ms?: number | null;
  silent_seconds?: number | null;
  is_placeholder_handle?: boolean | null;
  can_reconcile_close?: boolean | null;
}

export function isSessionLivenessTier(value: unknown): value is SessionLivenessTier {
  return typeof value === 'string' && SESSION_LIVENESS_TIER_SET.has(value);
}

export function isStalledReasonCode(value: unknown): value is StalledReasonCode {
  return typeof value === 'string' && STALLED_REASON_CODE_SET.has(value);
}

export function normalizeStalledReasonCode(value: unknown): StalledReasonCode | null {
  if (typeof value !== 'string') return null;
  const cleaned = value.trim();
  return STALLED_REASON_CODE_SET.has(cleaned) ? (cleaned as StalledReasonCode) : null;
}

/** 唯一权威疑似停滞判定：仅采信后端权威 liveness_tier === 'suspect_stalled'。 */
export function isSessionSuspectStalled(
  input: Pick<SessionLivenessFields, 'liveness_tier'> | null | undefined
): boolean {
  return input?.liveness_tier === 'suspect_stalled';
}

/** 唯一权威非派发占位句柄判定：仅采信后端权威 is_placeholder_handle === true。 */
export function isSessionPlaceholderHandle(
  input: Pick<SessionLivenessFields, 'is_placeholder_handle'> | null | undefined
): boolean {
  return input?.is_placeholder_handle === true;
}

/** 该停滞会话是否可经服务端核实归档（缺省 true 当且仅当为 suspect_stalled 且未显式禁归档）。 */
export function canReconcileStalledSession(
  input: Pick<SessionLivenessFields, 'liveness_tier' | 'can_reconcile_close'> | null | undefined
): boolean {
  if (!isSessionSuspectStalled(input)) return false;
  return input?.can_reconcile_close !== false;
}

/* ============================================================================
 * SessionIndexHealthProjection (v2.9.0 · PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1)
 *
 * 只读投影后端权威本体 `SyncProcess` 索引同步健康状态：
 * - 单调水标 (server_boot_id, sync_rev) 防乱序倒退；
 * - status === 'healthy' 或缺省时 projectSessionIndexHealth 返回 null，确保双壳零噪音零占位。
 * ============================================================================ */

export const SESSION_INDEX_HEALTH_STATUSES = [
  'healthy',
  'lagging',
  'stalled',
  'syncing',
] as const;
export type SessionIndexHealthStatus = (typeof SESSION_INDEX_HEALTH_STATUSES)[number];

export const SESSION_INDEX_HEALTH_REASON_CODES = [
  'index.healthy',
  'index.lagging',
  'index.syncDisabled',
  'index.pollError',
] as const;
export type SessionIndexHealthReasonCode = (typeof SESSION_INDEX_HEALTH_REASON_CODES)[number];

const SESSION_INDEX_HEALTH_STATUS_SET: ReadonlySet<string> = new Set(
  SESSION_INDEX_HEALTH_STATUSES
);
const SESSION_INDEX_HEALTH_REASON_CODE_SET: ReadonlySet<string> = new Set(
  SESSION_INDEX_HEALTH_REASON_CODES
);

export interface SessionIndexHealthSnapshot {
  server_boot_id: string | null;
  sync_rev: number;
  status: SessionIndexHealthStatus;
  reason_code: SessionIndexHealthReasonCode;
  lag_seconds: number | null;
  last_indexed_at: string | null;
  missing_session_estimate: number | null;
  ledger_cursor_lagging: boolean;
  ledger_unclaimed_ratio_pct: number | null;
  stalled_total_count: number | null;
  can_trigger_sync: boolean;
}

export function isSessionIndexHealthStatus(value: unknown): value is SessionIndexHealthStatus {
  return typeof value === 'string' && SESSION_INDEX_HEALTH_STATUS_SET.has(value);
}

export function isSessionIndexHealthReasonCode(
  value: unknown
): value is SessionIndexHealthReasonCode {
  return typeof value === 'string' && SESSION_INDEX_HEALTH_REASON_CODE_SET.has(value);
}

function asNonNegFiniteFloatOrNull(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null;
  return value;
}

/** 规范化任意索引健康快照（包含 healthy 态，供单调水标状态存储收敛清空横幅）。 */
export function normalizeSessionIndexHealthSnapshot(
  raw: unknown
): SessionIndexHealthSnapshot | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  if (!isSessionIndexHealthStatus(r.status)) return null;

  const reasonCode: SessionIndexHealthReasonCode = isSessionIndexHealthReasonCode(r.reason_code)
    ? r.reason_code
    : r.status === 'healthy'
      ? 'index.healthy'
      : 'index.lagging';

  const rawRatio = asNonNegFiniteFloatOrNull(r.ledger_unclaimed_ratio_pct);
  const ratioPct = rawRatio === null ? null : Math.min(100, Math.round(rawRatio * 10) / 10);

  return {
    server_boot_id: asTrimmedStringOrNull(r.server_boot_id),
    sync_rev: isNonNegativeInteger(r.sync_rev) ? r.sync_rev : 0,
    status: r.status,
    reason_code: reasonCode,
    lag_seconds:
      typeof r.lag_seconds === 'number' && Number.isFinite(r.lag_seconds) && r.lag_seconds >= 0
        ? Math.floor(r.lag_seconds)
        : null,
    last_indexed_at: asTrimmedStringOrNull(r.last_indexed_at),
    missing_session_estimate:
      typeof r.missing_session_estimate === 'number' &&
      Number.isFinite(r.missing_session_estimate) &&
      r.missing_session_estimate >= 0
        ? Math.floor(r.missing_session_estimate)
        : null,
    ledger_cursor_lagging: r.ledger_cursor_lagging === true,
    ledger_unclaimed_ratio_pct: ratioPct,
    stalled_total_count:
      typeof r.stalled_total_count === 'number' &&
      Number.isFinite(r.stalled_total_count) &&
      r.stalled_total_count >= 0
        ? Math.floor(r.stalled_total_count)
        : null,
    can_trigger_sync: r.can_trigger_sync !== false,
  };
}

/** 可见提示条只读投影：健康态或旧后端缺省严格返回 null（双壳静默零渲染）。 */
export function projectSessionIndexHealth(raw: unknown): SessionIndexHealthSnapshot | null {
  const normalized = normalizeSessionIndexHealthSnapshot(raw);
  if (!normalized || normalized.status === 'healthy') return null;
  return normalized;
}

/* ============================================================================
 * ProxyPathAdvisoryProjection (v2.9.0 · PM-RELEASE-20261229-TOP2-SECURITY-GATE-1)
 *
 * 只读投影后端权威本体 `ApiProfile` 本地代理路径临期预警：
 * - 严禁前端硬编码截止日期（如 2027-01-05）或剩 <= 10 天阈值；
 * - 单调水标 (server_boot_id, advisory_rev) 防乱序倒退；
 * - host_masked 强制经 sanitizeEndpointHost 二次脱敏。
 * ============================================================================ */

export const PROXY_ADVISORY_STATUSES = [
  'ok',
  'expiring_soon',
  'expired',
  'check_degraded',
] as const;
export type ProxyAdvisoryStatus = (typeof PROXY_ADVISORY_STATUSES)[number];

export const PROXY_ADVISORY_SEVERITIES = [
  'none',
  'advisory',
  'urgent',
  'expired',
] as const;
export type ProxyAdvisorySeverity = (typeof PROXY_ADVISORY_SEVERITIES)[number];

export const PROXY_ADVISORY_REASON_CODES = [
  'proxy.pathChangeUpcoming',
  'proxy.pathChangeUrgent',
  'proxy.pathChangeOverdue',
  'proxy.probeDegraded',
  'proxy.ok',
] as const;
export type ProxyAdvisoryReasonCode = (typeof PROXY_ADVISORY_REASON_CODES)[number];

export const PROXY_ADVISORY_CHECK_STATUSES = [
  'legacy_path',
  'migrated_ok',
  'unreachable',
] as const;
export type ProxyAdvisoryCheckStatus = (typeof PROXY_ADVISORY_CHECK_STATUSES)[number];

export const PROXY_ADVISORY_MIGRATION_STEP_CODES = [
  'verify_guard_active',
  'switch_proxy_path_and_rotate',
  'recheck_probe_clear',
] as const;
export type ProxyAdvisoryMigrationStepCode =
  (typeof PROXY_ADVISORY_MIGRATION_STEP_CODES)[number];

const PROXY_ADVISORY_STATUS_SET: ReadonlySet<string> = new Set(PROXY_ADVISORY_STATUSES);
const PROXY_ADVISORY_SEVERITY_SET: ReadonlySet<string> = new Set(PROXY_ADVISORY_SEVERITIES);
const PROXY_ADVISORY_REASON_CODE_SET: ReadonlySet<string> = new Set(PROXY_ADVISORY_REASON_CODES);
const PROXY_ADVISORY_CHECK_STATUS_SET: ReadonlySet<string> = new Set(PROXY_ADVISORY_CHECK_STATUSES);
const PROXY_ADVISORY_STEP_CODE_SET: ReadonlySet<string> = new Set(
  PROXY_ADVISORY_MIGRATION_STEP_CODES
);

export interface ProxyAdvisoryAffectedConnection {
  profile_id: string;
  profile_name: string;
  host_masked: string;
  bound_roles: string[];
  check_status: ProxyAdvisoryCheckStatus;
}

export interface ProxyPathAdvisorySnapshot {
  server_boot_id: string | null;
  advisory_rev: number;
  status: ProxyAdvisoryStatus;
  severity: ProxyAdvisorySeverity;
  reason_code: ProxyAdvisoryReasonCode;
  cutoff_date: string | null;
  days_remaining: number | null;
  checked_at: string | null;
  affected_connections: ProxyAdvisoryAffectedConnection[];
  migration_step_codes: ProxyAdvisoryMigrationStepCode[];
}

export function isProxyAdvisoryStatus(value: unknown): value is ProxyAdvisoryStatus {
  return typeof value === 'string' && PROXY_ADVISORY_STATUS_SET.has(value);
}

export function isProxyAdvisorySeverity(value: unknown): value is ProxyAdvisorySeverity {
  return typeof value === 'string' && PROXY_ADVISORY_SEVERITY_SET.has(value);
}

export function isProxyAdvisoryReasonCode(value: unknown): value is ProxyAdvisoryReasonCode {
  return typeof value === 'string' && PROXY_ADVISORY_REASON_CODE_SET.has(value);
}

export function isProxyAdvisoryCheckStatus(value: unknown): value is ProxyAdvisoryCheckStatus {
  return typeof value === 'string' && PROXY_ADVISORY_CHECK_STATUS_SET.has(value);
}

export function isProxyAdvisoryMigrationStepCode(
  value: unknown
): value is ProxyAdvisoryMigrationStepCode {
  return typeof value === 'string' && PROXY_ADVISORY_STEP_CODE_SET.has(value);
}

/** 规范化任意代理临期快照（包含 ok 态，供单调水标状态存储清零预警）。 */
export function normalizeProxyPathAdvisorySnapshot(
  raw: unknown
): ProxyPathAdvisorySnapshot | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  if (!isProxyAdvisoryStatus(r.status)) return null;

  const severity: ProxyAdvisorySeverity = isProxyAdvisorySeverity(r.severity)
    ? r.severity
    : r.status === 'expired'
      ? 'expired'
      : r.status === 'ok'
        ? 'none'
        : 'advisory';

  const reasonCode: ProxyAdvisoryReasonCode = isProxyAdvisoryReasonCode(r.reason_code)
    ? r.reason_code
    : r.status === 'ok'
      ? 'proxy.ok'
      : r.status === 'expired'
        ? 'proxy.pathChangeOverdue'
        : r.status === 'check_degraded'
          ? 'proxy.probeDegraded'
          : severity === 'urgent'
            ? 'proxy.pathChangeUrgent'
            : 'proxy.pathChangeUpcoming';

  const affected: ProxyAdvisoryAffectedConnection[] = [];
  const seenProfileIds = new Set<string>();
  if (Array.isArray(r.affected_connections)) {
    for (const item of r.affected_connections) {
      if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
      const c = item as Record<string, unknown>;
      const profileId = asTrimmedStringOrNull(c.profile_id);
      if (!profileId || seenProfileIds.has(profileId)) continue;
      seenProfileIds.add(profileId);
      const hostRaw = asTrimmedStringOrNull(c.host_masked) ?? '';
      const hostSafe = sanitizeDiagnosticText(sanitizeEndpointHost(hostRaw), 120);
      const roles = Array.isArray(c.bound_roles)
        ? c.bound_roles
            .filter((role): role is string => typeof role === 'string' && role.trim().length > 0)
            .map((role) => role.trim())
        : [];
      const checkStatus: ProxyAdvisoryCheckStatus = isProxyAdvisoryCheckStatus(c.check_status)
        ? c.check_status
        : 'legacy_path';
      affected.push({
        profile_id: profileId,
        profile_name: sanitizeDiagnosticText(
          asTrimmedStringOrNull(c.profile_name) ?? profileId,
          120
        ),
        host_masked: hostSafe,
        bound_roles: roles,
        check_status: checkStatus,
      });
    }
  }

  const steps: ProxyAdvisoryMigrationStepCode[] = [];
  if (Array.isArray(r.migration_step_codes)) {
    for (const code of r.migration_step_codes) {
      if (isProxyAdvisoryMigrationStepCode(code) && !steps.includes(code)) {
        steps.push(code);
      }
    }
  }

  const daysRemaining =
    typeof r.days_remaining === 'number' && Number.isFinite(r.days_remaining)
      ? Math.trunc(r.days_remaining)
      : null;

  return {
    server_boot_id: asTrimmedStringOrNull(r.server_boot_id),
    advisory_rev: isNonNegativeInteger(r.advisory_rev) ? r.advisory_rev : 0,
    status: r.status,
    severity,
    reason_code: reasonCode,
    cutoff_date: asTrimmedStringOrNull(r.cutoff_date),
    days_remaining: daysRemaining,
    checked_at: asTrimmedStringOrNull(r.checked_at),
    affected_connections: affected,
    migration_step_codes:
      steps.length > 0 ? steps : [...PROXY_ADVISORY_MIGRATION_STEP_CODES],
  };
}

/** 可见临期预警只读投影：旧后端缺省或 status === 'ok' 且 severity === 'none' 返回 null。 */
export function projectProxyPathAdvisory(raw: unknown): ProxyPathAdvisorySnapshot | null {
  const normalized = normalizeProxyPathAdvisorySnapshot(raw);
  if (!normalized) return null;
  if (normalized.status === 'ok' && normalized.severity === 'none') return null;
  return normalized;
}

/** 设置页左侧导航 `models` 旁是否挂载轻橙徽点（仅 severity === 'urgent' | 'expired'）。 */
export function shouldShowSettingsProxyBadge(
  advisory: Pick<ProxyPathAdvisorySnapshot, 'status' | 'severity'> | null | undefined
): boolean {
  if (!advisory || advisory.status === 'ok') return false;
  return advisory.severity === 'urgent' || advisory.severity === 'expired';
}

/* ============================================================================
 * RecordGuardBlockProjection (v2.9.0 · PM-RELEASE-20261229-TOP2-SECURITY-GATE-1)
 *
 * 只读投影后端权威本体 `HookEvaluationProcess` 写入的 `UnifiedRecord.payload.guard_block`：
 * - 严禁前端对英文报错文本跑正则猜测安全拦截；
 * - secret_leak_guard 强制锁死 can_expand_raw = false 且 hide_call_args = true。
 * ============================================================================ */

export const GUARD_BLOCK_CATEGORIES = [
  'secret_leak_guard',
  'high_risk_fail_closed',
  'engine_unavailable_fail_closed',
  'policy_deny',
] as const;
export type GuardBlockCategory = (typeof GUARD_BLOCK_CATEGORIES)[number];

export const GUARD_ACTION_SUMMARY_CODES = [
  'read_secret_file',
  'print_env_secret',
  'dump_credentials',
  'destructive_shell',
  'external_send',
  'other',
] as const;
export type GuardActionSummaryCode = (typeof GUARD_ACTION_SUMMARY_CODES)[number];

export const GUARD_GUIDANCE_CODES = [
  'avoid_secret_dump',
  'retry_after_guard_ready',
  'confirm_high_risk_action',
  'use_safe_alternative',
  'none',
] as const;
export type GuardGuidanceCode = (typeof GUARD_GUIDANCE_CODES)[number];

export const GUARD_TARGET_KINDS = [
  'shell',
  'file',
  'network',
  'env',
  'other',
] as const;
export type GuardTargetKind = (typeof GUARD_TARGET_KINDS)[number];

const GUARD_BLOCK_CATEGORY_SET: ReadonlySet<string> = new Set(GUARD_BLOCK_CATEGORIES);
const GUARD_ACTION_SUMMARY_CODE_SET: ReadonlySet<string> = new Set(GUARD_ACTION_SUMMARY_CODES);
const GUARD_GUIDANCE_CODE_SET: ReadonlySet<string> = new Set(GUARD_GUIDANCE_CODES);
const GUARD_TARGET_KIND_SET: ReadonlySet<string> = new Set(GUARD_TARGET_KINDS);
const VALID_GUARD_RULE_CODE_RE = /^[a-z0-9][a-z0-9._:-]{0,79}$/i;

export interface RecordGuardBlockProjection {
  category: GuardBlockCategory;
  action_summary_code: GuardActionSummaryCode;
  guidance_code: GuardGuidanceCode;
  target_kind: GuardTargetKind;
  rule_code: string | null;
  can_expand_raw: boolean;
  hide_call_args: boolean;
}

export function isGuardBlockCategory(value: unknown): value is GuardBlockCategory {
  return typeof value === 'string' && GUARD_BLOCK_CATEGORY_SET.has(value);
}

/**
 * 从记录 payload（或直接传入 guard_block 对象）提取权威安全拦截只读投影。
 * 绝不从自由报错文本中正则猜测；命中 secret_leak_guard 时物理锁死 can_expand_raw=false 与 hide_call_args=true。
 */
export function projectGuardBlock(
  payloadOrBlock: Record<string, unknown> | null | undefined
): RecordGuardBlockProjection | null {
  if (!payloadOrBlock || typeof payloadOrBlock !== 'object' || Array.isArray(payloadOrBlock)) {
    return null;
  }
  const rawCandidate =
    payloadOrBlock.guard_block &&
    typeof payloadOrBlock.guard_block === 'object' &&
    !Array.isArray(payloadOrBlock.guard_block)
      ? (payloadOrBlock.guard_block as Record<string, unknown>)
      : isGuardBlockCategory(payloadOrBlock.category)
        ? payloadOrBlock
        : null;

  if (!rawCandidate || !isGuardBlockCategory(rawCandidate.category)) {
    return null;
  }

  const category = rawCandidate.category;
  const actionSummaryCode: GuardActionSummaryCode =
    typeof rawCandidate.action_summary_code === 'string' &&
    GUARD_ACTION_SUMMARY_CODE_SET.has(rawCandidate.action_summary_code)
      ? (rawCandidate.action_summary_code as GuardActionSummaryCode)
      : 'other';

  const guidanceCode: GuardGuidanceCode =
    typeof rawCandidate.guidance_code === 'string' &&
    GUARD_GUIDANCE_CODE_SET.has(rawCandidate.guidance_code)
      ? (rawCandidate.guidance_code as GuardGuidanceCode)
      : category === 'secret_leak_guard'
        ? 'avoid_secret_dump'
        : category === 'engine_unavailable_fail_closed'
          ? 'retry_after_guard_ready'
          : category === 'high_risk_fail_closed'
            ? 'confirm_high_risk_action'
            : 'none';

  const targetKind: GuardTargetKind =
    typeof rawCandidate.target_kind === 'string' &&
    GUARD_TARGET_KIND_SET.has(rawCandidate.target_kind)
      ? (rawCandidate.target_kind as GuardTargetKind)
      : 'other';

  const rawRuleCode = asTrimmedStringOrNull(rawCandidate.rule_code);
  const safeRuleCode =
    rawRuleCode && VALID_GUARD_RULE_CODE_RE.test(rawRuleCode) ? rawRuleCode : null;

  const isSecretGuard = category === 'secret_leak_guard';
  const canExpandRaw = isSecretGuard ? false : rawCandidate.can_expand_raw === true;
  const hideCallArgs = isSecretGuard ? true : rawCandidate.hide_call_args === true;

  return {
    category,
    action_summary_code: actionSummaryCode,
    guidance_code: guidanceCode,
    target_kind: targetKind,
    rule_code: safeRuleCode,
    can_expand_raw: canExpandRaw,
    hide_call_args: hideCallArgs,
  };
}

export function hasGuardBlockProjection(
  payload: Record<string, unknown> | null | undefined
): boolean {
  return projectGuardBlock(payload) !== null;
}

/** 物理禁止渲染「查看原文」按钮与原文输出。 */
export function shouldHideGuardRaw(guard: RecordGuardBlockProjection | null | undefined): boolean {
  if (!guard) return false;
  return guard.category === 'secret_leak_guard' || guard.can_expand_raw === false;
}

/** 物理禁止渲染配对 ToolCall / ToolRunLine / ToolRun 折箱头 / describeActivity 的命令入参预览。 */
export function shouldHideGuardCallArgs(
  guard: RecordGuardBlockProjection | null | undefined
): boolean {
  if (!guard) return false;
  return guard.category === 'secret_leak_guard' || guard.hide_call_args === true;
}
