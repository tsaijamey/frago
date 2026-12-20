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
