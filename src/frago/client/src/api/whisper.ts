/**
 * HTTP API client for Friends (`frago friends` / `/api/friends/*`, legacy compatible `/api/whisper/*`).
 *
 * 严格遵循 PM-RELEASE-20261228-SOCIAL-ASSIST-1 契约：
 * - 主前缀统一使用 `/api/friends/*`（与后端双挂完全对齐）；
 * - 所有通道、名片、策略、消息、告警响应一律立即经 `projectWhisper*` / `projectFriendProfile` 白名单投影净化；
 * - 统一解析后端结构化错误 `{ detail, trouble, error_code }`，前端按 `trouble` 枚举分支，绝不猜中文报错字眼；
 * - 严禁日志打印或浏览器存储任何 GitHub 令牌与一次性好友邀请码。
 */

import {
  emptyFriendProfile,
  isLegacyUnsafeWhisperChange,
  projectFriendProfile,
  projectWhisperChannelSnapshot,
  projectWhisperMessage,
  projectWhisperPolicySnapshot,
  projectWhisperSecurityAlert,
  type FriendProfileProjection,
  type WhisperChannelProjection,
  type WhisperMessageKind,
  type WhisperMessageProjection,
  type WhisperPolicyChange,
  type WhisperPolicyProjection,
  type WhisperPolicyRead,
  type WhisperSecurityAlertProjection,
  type WhisperUiPolicyChange,
} from '@/ontology/readonlyProjection';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

export type WhisperTrouble =
  | 'auth_required'
  | 'auth_invalid'
  | 'fine_grained_pat'
  | 'permission_denied'
  | 'rate_limited'
  | 'gist_not_found'
  | 'network_error'
  | 'crypto_error'
  | 'refused';

const VALID_TROUBLES: ReadonlySet<string> = new Set<WhisperTrouble>([
  'auth_required',
  'auth_invalid',
  'fine_grained_pat',
  'permission_denied',
  'rate_limited',
  'gist_not_found',
  'network_error',
  'crypto_error',
  'refused',
]);

export class WhisperApiError extends Error {
  readonly status: number;
  readonly trouble: WhisperTrouble;
  readonly errorCode: string | null;

  constructor(
    message: string,
    status: number,
    trouble: WhisperTrouble,
    errorCode: string | null = null
  ) {
    super(message);
    this.name = 'WhisperApiError';
    this.status = status;
    this.trouble = trouble;
    this.errorCode = errorCode;
  }
}

export interface WhisperAuthStatus {
  configured: boolean;
  source: string | null;
  token_type: string | null;
  has_env: boolean;
  has_file: boolean;
  fine_grained_warning: string | null;
  guidance: string | null;
}

export interface WhisperAuthCheckResult {
  ok: boolean;
  login: string;
  user_id: number | null;
  source: string;
  token_type: string;
  scopes: string[];
  has_gist_scope: boolean | null;
  fine_grained_warning: string | null;
  warnings: string[];
}

export interface WhisperSaveTokenResponse {
  saved: boolean;
  check: WhisperAuthCheckResult;
  status: WhisperAuthStatus;
}

export interface WhisperClearTokenResponse {
  cleared_local_file: boolean;
  env_still_active: boolean;
  status: WhisperAuthStatus;
}

export interface WhisperStateSnapshot {
  auth: WhisperAuthStatus;
  policy: WhisperPolicyProjection;
  legacy_unsafe_change: boolean;
  ui_allowed_change: WhisperUiPolicyChange[];
  my_profile: FriendProfileProjection;
  interval_seconds: number;
  channels: WhisperChannelProjection[];
}

export interface WhisperPolicyUpdateResponse {
  policy: WhisperPolicyProjection;
  legacy_unsafe_change: boolean;
  ui_allowed_change: WhisperUiPolicyChange[];
}

export interface WhisperOpenChannelRequest {
  session_id?: string;
  expected_peer?: string;
  ttl_seconds?: number;
}

export interface WhisperOpenChannelResponse {
  channel: WhisperChannelProjection;
  invite_token: string;
  a_pub_fingerprint: string;
  expires_at: number;
}

export interface WhisperJoinChannelRequest {
  invite_token: string;
  session_id?: string;
}

export interface WhisperJoinChannelResponse {
  channel: WhisperChannelProjection;
  sas_code: string;
}

export interface WhisperChannelDetailResponse {
  channel: WhisperChannelProjection;
  security_alerts: WhisperSecurityAlertProjection[];
}

export interface WhisperMessagesResponse {
  channel_id: string;
  messages: WhisperMessageProjection[];
  unread_inbound_count: number;
  peer_acked_own_seq: number;
  unacked_cloud_frames: number;
}

export interface WhisperSendMessageOptions {
  senderRole?: 'human' | 'agent';
  messageKind?: 'chat' | 'agent_guidance';
  guidanceTopic?: string;
}

export interface WhisperSendMessageResponse {
  channel_id: string;
  seq: number;
  sender_role: 'human' | 'agent';
  message_kind: WhisperMessageKind;
  guidance_topic: string;
  sent_at: number;
  channel: WhisperChannelProjection;
}

export interface FriendSendProfileResponse {
  channel_id: string;
  seq: number;
  message_kind: WhisperMessageKind;
  sent_at: number;
  channel: WhisperChannelProjection;
}

export interface FriendProfileUpdatePayload {
  display_name?: string;
  specialties?: string[];
  bio?: string;
}

export interface FriendChannelMetaPayload {
  friend_alias?: string;
  friend_tags?: string[];
  friend_note?: string;
  session_id?: string;
}

export interface FriendAdoptGuidancePayload {
  text: string;
  target_type: 'session' | 'employee';
  session_id?: string;
  employee_id?: string;
  note?: string;
  cwd?: string;
}

export interface FriendAdoptGuidanceResponse {
  ok: boolean;
  target_type: 'session' | 'employee';
  session_id: string | null;
  employee_id: string | null;
  handle: string | null;
  result: Record<string, unknown>;
}

export interface FriendSessionSnippetResponse {
  session_id: string;
  title: string;
  turns_included: number;
  snippet_text: string;
  redacted_count: number;
}

export interface WhisperSyncOutcome {
  channel_id: string;
  state: string;
  not_modified: boolean;
  activated: boolean;
  rejected_unauthorized: number;
  received: number;
  delivered: number;
  waiting: boolean;
  swept_acked_frames: number;
  gap_detected: boolean;
  errors: string[];
}

export interface WhisperSyncChannelResponse {
  outcome: WhisperSyncOutcome;
  channel: WhisperChannelProjection;
}

export interface WhisperCheckReport {
  channel_id: string;
  state: string;
  not_modified: boolean;
  activated: boolean;
  received: number;
  swept_acked_frames: number;
  gap_detected: boolean;
  unread_messages: WhisperMessageProjection[];
  errors: string[];
}

export interface WhisperCheckChannelResponse {
  report: WhisperCheckReport;
  channel: WhisperChannelProjection;
}

export interface WhisperSyncAllResponse {
  outcomes: WhisperSyncOutcome[];
  channels: WhisperChannelProjection[];
}

function inferFallbackTrouble(status: number): WhisperTrouble {
  if (status === 401) return 'auth_required';
  if (status === 403) return 'permission_denied';
  if (status === 404) return 'gist_not_found';
  if (status === 429) return 'rate_limited';
  if (status === 0 || status >= 502) return 'network_error';
  return 'refused';
}

async function requestFriends<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...init,
      headers: {
        'Content-Type': 'application/json',
        ...(init?.headers ?? {}),
      },
    });
  } catch (err) {
    throw new WhisperApiError(
      err instanceof Error ? err.message : 'Network error',
      0,
      'network_error'
    );
  }

  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const obj = body && typeof body === 'object' ? (body as Record<string, unknown>) : null;
    const nestedDetail =
      obj && obj.detail && typeof obj.detail === 'object'
        ? (obj.detail as Record<string, unknown>)
        : null;
    const rawTrouble =
      typeof obj?.trouble === 'string'
        ? obj.trouble
        : typeof nestedDetail?.trouble === 'string'
          ? nestedDetail.trouble
          : '';
    const trouble: WhisperTrouble = VALID_TROUBLES.has(rawTrouble)
      ? (rawTrouble as WhisperTrouble)
      : inferFallbackTrouble(response.status);
    const detail =
      typeof obj?.detail === 'string'
        ? obj.detail
        : typeof nestedDetail?.detail === 'string'
          ? nestedDetail.detail
          : 'Request failed';
    const errorCode =
      typeof obj?.error_code === 'string'
        ? obj.error_code
        : typeof nestedDetail?.error_code === 'string'
          ? nestedDetail.error_code
          : null;
    throw new WhisperApiError(detail, response.status, trouble, errorCode);
  }

  return body as T;
}

function requireProjectedChannel(raw: unknown): WhisperChannelProjection {
  const projected = projectWhisperChannelSnapshot(raw);
  if (!projected) {
    throw new WhisperApiError('Invalid friend channel projection payload', 500, 'refused');
  }
  return projected;
}

function sanitizeChannelList(raw: unknown): WhisperChannelProjection[] {
  if (!Array.isArray(raw)) return [];
  const out: WhisperChannelProjection[] = [];
  for (const item of raw) {
    const projected = projectWhisperChannelSnapshot(item);
    if (projected) out.push(projected);
  }
  return out;
}

function sanitizeAlerts(raw: unknown): WhisperSecurityAlertProjection[] {
  if (!Array.isArray(raw)) return [];
  const out: WhisperSecurityAlertProjection[] = [];
  for (const item of raw) {
    const projected = projectWhisperSecurityAlert(item);
    if (projected) out.push(projected);
  }
  return out;
}

function sanitizeMessages(raw: unknown): WhisperMessageProjection[] {
  if (!Array.isArray(raw)) return [];
  const out: WhisperMessageProjection[] = [];
  for (const item of raw) {
    const projected = projectWhisperMessage(item);
    if (projected) out.push(projected);
  }
  return out;
}

function sanitizeUiAllowedChange(raw: unknown): WhisperUiPolicyChange[] {
  if (!Array.isArray(raw)) return ['deny', 'ask'];
  const out = raw.filter(
    (item): item is WhisperUiPolicyChange => item === 'deny' || item === 'ask'
  );
  return out.length > 0 ? out : ['deny', 'ask'];
}

function sanitizeAuthStatus(raw: unknown): WhisperAuthStatus {
  const r = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  return {
    configured: r.configured === true,
    source: typeof r.source === 'string' ? r.source : null,
    token_type: typeof r.token_type === 'string' ? r.token_type : null,
    has_env: r.has_env === true,
    has_file: r.has_file === true,
    fine_grained_warning:
      typeof r.fine_grained_warning === 'string' ? r.fine_grained_warning : null,
    guidance: typeof r.guidance === 'string' ? r.guidance : null,
  };
}

function sanitizeAuthCheck(raw: unknown): WhisperAuthCheckResult {
  const r = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  return {
    ok: r.ok === true,
    login: typeof r.login === 'string' ? r.login : '',
    user_id: typeof r.user_id === 'number' ? r.user_id : null,
    source: typeof r.source === 'string' ? r.source : '',
    token_type: typeof r.token_type === 'string' ? r.token_type : 'unknown',
    scopes: Array.isArray(r.scopes) ? r.scopes.filter((s): s is string => typeof s === 'string') : [],
    has_gist_scope: typeof r.has_gist_scope === 'boolean' ? r.has_gist_scope : null,
    fine_grained_warning:
      typeof r.fine_grained_warning === 'string' ? r.fine_grained_warning : null,
    warnings: Array.isArray(r.warnings)
      ? r.warnings.filter((w): w is string => typeof w === 'string')
      : [],
  };
}

// ── `/api/friends/*` endpoints ──────────────────────────────────────────────

export async function getWhisperAuthStatus(): Promise<WhisperAuthStatus> {
  const raw = await requestFriends<unknown>('/api/friends/auth/status');
  return sanitizeAuthStatus(raw);
}

export async function checkWhisperAuth(): Promise<WhisperAuthCheckResult> {
  const raw = await requestFriends<unknown>('/api/friends/auth/check');
  return sanitizeAuthCheck(raw);
}

export async function saveWhisperToken(token: string): Promise<WhisperSaveTokenResponse> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/auth/token', {
    method: 'POST',
    body: JSON.stringify({ token }),
  });
  return {
    saved: raw.saved === true,
    check: sanitizeAuthCheck(raw.check),
    status: sanitizeAuthStatus(raw.status),
  };
}

export async function clearWhisperToken(): Promise<WhisperClearTokenResponse> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/auth/token', {
    method: 'DELETE',
  });
  return {
    cleared_local_file: raw.cleared_local_file === true,
    env_still_active: raw.env_still_active === true,
    status: sanitizeAuthStatus(raw.status),
  };
}

export async function getWhisperState(): Promise<WhisperStateSnapshot> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/state');
  const policy = projectWhisperPolicySnapshot(raw.policy);
  const legacyUnsafe =
    raw.legacy_unsafe_change === true || isLegacyUnsafeWhisperChange(policy);
  const myProfile =
    projectFriendProfile(raw.my_profile, { allowEmpty: true }) ?? emptyFriendProfile();
  return {
    auth: sanitizeAuthStatus(raw.auth),
    policy,
    legacy_unsafe_change: legacyUnsafe,
    ui_allowed_change: sanitizeUiAllowedChange(raw.ui_allowed_change),
    my_profile: myProfile,
    interval_seconds:
      typeof raw.interval_seconds === 'number' && raw.interval_seconds > 0
        ? raw.interval_seconds
        : 10,
    channels: sanitizeChannelList(raw.channels),
  };
}

export async function updateMyProfile(
  payload: FriendProfileUpdatePayload
): Promise<FriendProfileProjection> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/profile', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
  return projectFriendProfile(raw.my_profile, { allowEmpty: true }) ?? emptyFriendProfile();
}

export async function updateWhisperPolicy(patch: {
  read?: WhisperPolicyRead;
  change?: WhisperPolicyChange;
}): Promise<WhisperPolicyUpdateResponse> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/policy', {
    method: 'PUT',
    body: JSON.stringify(patch),
  });
  const policy = projectWhisperPolicySnapshot(raw.policy);
  return {
    policy,
    legacy_unsafe_change:
      raw.legacy_unsafe_change === true || isLegacyUnsafeWhisperChange(policy),
    ui_allowed_change: sanitizeUiAllowedChange(raw.ui_allowed_change),
  };
}

export async function openWhisperChannel(
  req: WhisperOpenChannelRequest
): Promise<WhisperOpenChannelResponse> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/channels/open', {
    method: 'POST',
    body: JSON.stringify({
      session_id: req.session_id ?? '',
      expected_peer: req.expected_peer ?? '',
      ttl_seconds: req.ttl_seconds ?? 86400,
    }),
  });
  return {
    channel: requireProjectedChannel(raw.channel),
    invite_token: typeof raw.invite_token === 'string' ? raw.invite_token : '',
    a_pub_fingerprint: typeof raw.a_pub_fingerprint === 'string' ? raw.a_pub_fingerprint : '',
    expires_at: typeof raw.expires_at === 'number' ? raw.expires_at : 0,
  };
}

export async function joinWhisperChannel(
  req: WhisperJoinChannelRequest
): Promise<WhisperJoinChannelResponse> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/channels/join', {
    method: 'POST',
    body: JSON.stringify({
      invite_token: req.invite_token,
      session_id: req.session_id ?? '',
    }),
  });
  return {
    channel: requireProjectedChannel(raw.channel),
    sas_code: typeof raw.sas_code === 'string' ? raw.sas_code : '',
  };
}

export async function getWhisperChannel(channelId: string): Promise<WhisperChannelDetailResponse> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}`
  );
  return {
    channel: requireProjectedChannel(raw.channel),
    security_alerts: sanitizeAlerts(raw.security_alerts),
  };
}

export async function updateChannelMeta(
  channelId: string,
  payload: FriendChannelMetaPayload
): Promise<WhisperChannelProjection> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/meta`,
    {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }
  );
  return requireProjectedChannel(raw.channel);
}

export async function confirmWhisperChannel(channelId: string): Promise<WhisperChannelProjection> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/confirm`,
    { method: 'POST' }
  );
  return requireProjectedChannel(raw.channel);
}

export async function rejectWhisperChannel(channelId: string): Promise<WhisperChannelProjection> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/reject`,
    { method: 'POST' }
  );
  return requireProjectedChannel(raw.channel);
}

export async function closeWhisperChannel(channelId: string): Promise<WhisperChannelProjection> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/close`,
    { method: 'POST' }
  );
  return requireProjectedChannel(raw.channel);
}

export async function getWhisperMessages(
  channelId: string,
  options?: { limit?: number; unread_only?: boolean; mark_read?: boolean }
): Promise<WhisperMessagesResponse> {
  const params = new URLSearchParams();
  if (options?.limit !== undefined) params.set('limit', String(options.limit));
  if (options?.unread_only) params.set('unread_only', 'true');
  if (options?.mark_read) params.set('mark_read', 'true');
  const qs = params.toString();
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/messages${qs ? `?${qs}` : ''}`
  );
  return {
    channel_id: typeof raw.channel_id === 'string' ? raw.channel_id : channelId,
    messages: sanitizeMessages(raw.messages),
    unread_inbound_count:
      typeof raw.unread_inbound_count === 'number' ? raw.unread_inbound_count : 0,
    peer_acked_own_seq:
      typeof raw.peer_acked_own_seq === 'number' ? raw.peer_acked_own_seq : -1,
    unacked_cloud_frames:
      typeof raw.unacked_cloud_frames === 'number' ? raw.unacked_cloud_frames : 0,
  };
}

export async function sendWhisperMessage(
  channelId: string,
  text: string,
  optionsOrRole: 'human' | 'agent' | WhisperSendMessageOptions = 'human'
): Promise<WhisperSendMessageResponse> {
  const opts: WhisperSendMessageOptions =
    typeof optionsOrRole === 'string' ? { senderRole: optionsOrRole } : optionsOrRole;
  const senderRole = opts.senderRole ?? 'human';
  const messageKind = opts.messageKind ?? 'chat';
  const guidanceTopic = opts.guidanceTopic ?? '';
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/send`,
    {
      method: 'POST',
      body: JSON.stringify({
        text,
        sender_role: senderRole,
        message_kind: messageKind,
        guidance_topic: guidanceTopic,
      }),
    }
  );
  const rawKind = raw.message_kind;
  const resolvedKind: WhisperMessageKind =
    rawKind === 'agent_guidance' || rawKind === 'profile_card' ? rawKind : 'chat';
  return {
    channel_id: typeof raw.channel_id === 'string' ? raw.channel_id : channelId,
    seq: typeof raw.seq === 'number' ? raw.seq : 0,
    sender_role: raw.sender_role === 'agent' ? 'agent' : 'human',
    message_kind: resolvedKind,
    guidance_topic: typeof raw.guidance_topic === 'string' ? raw.guidance_topic : guidanceTopic,
    sent_at: typeof raw.sent_at === 'number' ? raw.sent_at : 0,
    channel: requireProjectedChannel(raw.channel),
  };
}

export async function sendMyProfile(channelId: string): Promise<FriendSendProfileResponse> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/send-profile`,
    { method: 'POST' }
  );
  return {
    channel_id: typeof raw.channel_id === 'string' ? raw.channel_id : channelId,
    seq: typeof raw.seq === 'number' ? raw.seq : 0,
    message_kind: 'profile_card',
    sent_at: typeof raw.sent_at === 'number' ? raw.sent_at : 0,
    channel: requireProjectedChannel(raw.channel),
  };
}

export async function adoptFriendGuidance(
  channelId: string,
  payload: FriendAdoptGuidancePayload
): Promise<FriendAdoptGuidanceResponse> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/adopt`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    }
  );
  return {
    ok: raw.ok === true,
    target_type: raw.target_type === 'employee' ? 'employee' : 'session',
    session_id: typeof raw.session_id === 'string' ? raw.session_id : null,
    employee_id: typeof raw.employee_id === 'string' ? raw.employee_id : null,
    handle: typeof raw.handle === 'string' ? raw.handle : null,
    result:
      raw.result && typeof raw.result === 'object'
        ? (raw.result as Record<string, unknown>)
        : {},
  };
}

export async function getSessionSnippet(
  sessionId: string,
  turns = 3
): Promise<FriendSessionSnippetResponse> {
  const safeTurns = Math.min(5, Math.max(1, Math.round(turns)));
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/sessions/${encodeURIComponent(sessionId)}/snippet?turns=${safeTurns}`
  );
  const rawSnippetText =
    typeof raw.snippet_text === 'string' && raw.snippet_text.length > 0
      ? raw.snippet_text
      : typeof raw.snippet === 'string'
        ? raw.snippet
        : '';
  return {
    session_id: typeof raw.session_id === 'string' ? raw.session_id : sessionId,
    title: typeof raw.title === 'string' ? raw.title : '',
    turns_included: typeof raw.turns_included === 'number' ? raw.turns_included : 0,
    snippet_text: rawSnippetText,
    redacted_count: typeof raw.redacted_count === 'number' ? raw.redacted_count : 0,
  };
}

export async function syncWhisperChannel(channelId: string): Promise<WhisperSyncChannelResponse> {
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/sync`,
    { method: 'POST' }
  );
  return {
    outcome: raw.outcome as WhisperSyncOutcome,
    channel: requireProjectedChannel(raw.channel),
  };
}

export async function checkWhisperChannel(
  channelId: string,
  markRead = true
): Promise<WhisperCheckChannelResponse> {
  const qs = markRead ? '?mark_read=true' : '?mark_read=false';
  const raw = await requestFriends<Record<string, unknown>>(
    `/api/friends/channels/${encodeURIComponent(channelId)}/check${qs}`,
    { method: 'POST' }
  );
  const rawReport = (raw.report ?? {}) as Record<string, unknown>;
  return {
    report: {
      channel_id: typeof rawReport.channel_id === 'string' ? rawReport.channel_id : channelId,
      state: typeof rawReport.state === 'string' ? rawReport.state : '',
      not_modified: rawReport.not_modified === true,
      activated: rawReport.activated === true,
      received: typeof rawReport.received === 'number' ? rawReport.received : 0,
      swept_acked_frames:
        typeof rawReport.swept_acked_frames === 'number' ? rawReport.swept_acked_frames : 0,
      gap_detected: rawReport.gap_detected === true,
      unread_messages: sanitizeMessages(rawReport.unread_messages),
      errors: Array.isArray(rawReport.errors)
        ? rawReport.errors.filter((e): e is string => typeof e === 'string')
        : [],
    },
    channel: requireProjectedChannel(raw.channel),
  };
}

export async function syncAllWhisperChannels(): Promise<WhisperSyncAllResponse> {
  const raw = await requestFriends<Record<string, unknown>>('/api/friends/sync', {
    method: 'POST',
  });
  return {
    outcomes: Array.isArray(raw.outcomes) ? (raw.outcomes as WhisperSyncOutcome[]) : [],
    channels: sanitizeChannelList(raw.channels),
  };
}
