// @vitest-environment node
/**
 * Gate 1：前端本体公理自省测试（PM-RELEASE-20261216-SESSION-LEDGER-3）。
 * 纯 Node 环境零 DOM/React/Zustand/IndexedDB/fetch 依赖运行。
 */

import { describe, expect, it } from 'vitest';
import runtimeSource from '../runtime.ts?raw';
import readonlyProjectionSource from '../readonlyProjection.ts?raw';
import {
  CLIENT_ONTOLOGY_SCHEMA,
  ACTIVE_DISPATCH_RUN_STATES,
  CHANNEL_ROLLOVER_KINDS,
  DECISION_INBOX_SCOPES,
  DECISION_INBOX_SORT_MODES,
  DISPATCH_EXECUTION_OUTCOMES,
  OPTIMISTIC_ANSWERED_CARD_GUARD_MS,
  RIGHT_ASIDE_DECISIONS_MAX_VISIBLE,
  RIGHT_ASIDE_DECISIONS_PROJECTION_FIELDS,
  RIGHT_ASIDE_DECISIONS_REALTIME_EVENTS,
  RIGHT_ASIDE_DECISIONS_WINDOW_DAYS,
  evaluateTrailingDecisionCardState,
  isDecisionItemClearedByOverlay,
  projectRightAsidePendingDecisions,
  projectSessionWithRealtimeOverlay,
  projectSessionsWithRealtimeOverlay,
  GUARD_ACTION_SUMMARY_CODES,
  GUARD_BLOCK_CATEGORIES,
  GUARD_GUIDANCE_CODES,
  GUARD_TARGET_KINDS,
  PROXY_ADVISORY_CHECK_STATUSES,
  PROXY_ADVISORY_MIGRATION_STEP_CODES,
  PROXY_ADVISORY_REASON_CODES,
  PROXY_ADVISORY_SEVERITIES,
  PROXY_ADVISORY_STATUSES,
  SESSION_INDEX_HEALTH_REASON_CODES,
  SESSION_INDEX_HEALTH_STATUSES,
  SESSION_LIVENESS_TIERS,
  STALLED_REASON_CODES,
  WHISPER_CHANNEL_ROLES,
  WHISPER_CHANNEL_STATES,
  WHISPER_EXTENDED_PUBLIC_FIELDS,
  WHISPER_FORBIDDEN_FIELDS,
  WHISPER_LEGACY_UNSAFE_POLICY_CHANGE,
  WHISPER_LOCAL_CHANNEL_STATES,
  WHISPER_MESSAGE_KINDS,
  WHISPER_POLICY_CHANGE_CHOICES,
  WHISPER_POLICY_READ_CHOICES,
  WHISPER_UI_ALLOWED_POLICY_CHANGE,
  REMOTE_ASSIST_ROLES,
  RELAY_LINK_HEALTH_STATES,
  REMOTE_ASSIST_RULE_READ_CHOICES,
  REMOTE_ASSIST_RULE_CHANGE_CHOICES,
  canReconcileStalledSession,
  hasGuardBlockProjection,
  isSessionPlaceholderHandle,
  isSessionRunningProjection,
  isSessionSuspectStalled,
  normalizeProxyPathAdvisorySnapshot,
  normalizeSessionIndexHealthSnapshot,
  projectGuardBlock,
  projectProxyPathAdvisory,
  projectSessionIndexHealth,
  shouldHideGuardCallArgs,
  shouldHideGuardRaw,
  shouldShowSettingsProxyBadge,
  buildDesktopHandoffLayout,
  getWhisperChannelPriorityTier,
  groupChannelConversations,
  isChannelSessionProjection,
  isLegacyUnsafeWhisperChange,
  isRelayHealthExpired,
  isWhisperTerminalState,
  normalizeChannelRolloverKind,
  normalizeChannelRolloverReason,
  projectFriendProfile,
  projectRemoteAssistBinding,
  projectWhisperChannelSnapshot,
  projectWhisperMessage,
  projectWhisperPolicySnapshot,
  projectWhisperSecurityAlert,
  resolveAssistRole,
  DISPATCH_KINDS,
  DISPATCH_MODES,
  DISPATCH_MODEL_SOURCES,
  DISPATCH_PROMPT_SOURCES,
  DISPATCH_RUN_STATES,
  EMPLOYEE_ACTIVITY_STATES,
  TERMINAL_DISPATCH_RUN_STATES,
  normalizeSessionDispatchesProjection,
  partitionActiveDispatches,
  sanitizeDispatchRunProjection,
  EMPLOYEE_SOURCE_FILTER_MAP,
  EMPLOYEE_WORK_SOURCES,
  HARNESS_QUOTA_STATUSES,
  INTENT_LIFECYCLE_STATES,
  LEDGER_MAX_BYTES,
  LEDGER_MAX_RECORD_TAILS,
  LEDGER_MAX_SESSIONS,
  LEDGER_TOOL_RESULT_MAX_BYTES,
  MODEL_ROUTING_MODES,
  MODEL_ROUTING_REASON_CODES,
  NOTICE_ARBITRATION_STATES,
  OPTIMISTIC_LIST_SETTLE_GUARD_MS,
  QUEUE_CIRCUIT_BREAKER_BLOCK_REASONS,
  RECONCILE_MAX_BATCH_SESSIONS,
  RUNTIME_QUOTA_SIGNAL_KINDS,
  SESSION_LAUNCH_FAILURE_CODES,
  SESSION_LAUNCH_HUMAN_ACTION_CODES,
  SESSION_LAUNCH_PROJECTION_FIELDS,
  SESSION_LAUNCH_REALTIME_EVENTS,
  SESSION_LAUNCH_STAGES,
  STALLED_SOFT_THRESHOLD_MS,
  TERMINAL_INTENT_LIFECYCLE_STATES,
  acceptMonotonicReadonlySnapshot,
  applyAuthoritativeDelta,
  applyReadOnlyReconcileCheckOutcome,
  arbitrateWorkbenchNotice,
  buildReconcileBatches,
  canTransitionIntentLifecycle,
  deriveEmployeeActivityState,
  emptyReadonlyWatermark,
  emptyWatermark,
  evictLedgerGc,
  getIntentLifecycleState,
  getNextOptimisticProjectionExpiryMs,
  hasOptimisticRunningProjection,
  inferFailedStepStageFromCode,
  isHarnessDisabled,
  isHarnessOfficiallySubscribed,
  isQuotaGroupLow,
  isQueueCircuitBreakerBlockReason,
  isSessionLaunchFailureCode,
  isSessionLaunchHumanActionCode,
  matchesEmployeeSourceCountsFilter,
  matchesTaskSourceFilter,
  mergeHarnessSubscriptionItems,
  normalizeHarnessId,
  normalizeSessionLaunchProjection,
  partitionModelRankingItems,
  projectEmployeeWorkSummaryWithOptimistic,
  projectLaunchStepStates,
  projectModelRoutingLamp,
  projectSessionWithOptimistic,
  projectSessionsWithOptimistic,
  reconcileCausalInvariant,
  sanitizeDiagnosticText,
  sanitizeEndpointHost,
  sanitizeMaskedApiKey,
  sanitizeRecordForCache,
  submitOptimisticIntent,
  type LedgerGcCandidate,
  type MinimalRecordLike,
  type OptimisticIntent,
} from '../runtime';

function mkIntent(over: Partial<OptimisticIntent> = {}): OptimisticIntent {
  return {
    clientIntentId: 'ci-1',
    sessionId: 's-1',
    kind: 'outbound',
    text: '继续推进',
    lifecycleState: 'in_flight',
    baselineRecordMaxSeq: 10,
    baselineAbortEpoch: 0,
    baselineServerBootId: 'boot-1',
    createdAt: 10_000,
    updatedAt: 10_000,
    ...over,
  };
}

describe('Rev.3 Gate 1 · 前端本体公理自省与零侵入隔离', () => {
  it('严格维持 3 个 +R 刚性对象、演进为 4 个 ~R 反刚性态与 4 条动力学契约，并绑定 Rev.3 放行号', () => {
    expect(CLIENT_ONTOLOGY_SCHEMA.release_ref).toBe('PM-RELEASE-20261216-SESSION-LEDGER-3');
    const rigidIds = CLIENT_ONTOLOGY_SCHEMA.domain_classes.RigidEntity.map((c) => c.class_id);
    const stateIds = CLIENT_ONTOLOGY_SCHEMA.domain_classes.QualityState.map((c) => c.class_id);
    const actionIds = CLIENT_ONTOLOGY_SCHEMA.kinetic_action_contracts.map((c) => c.action_id);

    expect(rigidIds).toEqual(['SessionProjection', 'OptimisticIntent', 'BrowserLedgerStore']);
    expect(stateIds).toEqual([
      'ProjectionSyncState',
      'CacheRetentionState',
      'IntentLifecycleState',
      'NoticeArbitrationState',
    ]);
    expect(actionIds).toEqual([
      'apply_authoritative_delta',
      'submit_optimistic_intent',
      'reconcile_causal_invariant',
      'evict_ledger_gc',
    ]);
    expect(CLIENT_ONTOLOGY_SCHEMA.domain_classes.RigidEntity.every((c) => c.rigidity === '+R')).toBe(
      true
    );
    expect(
      CLIENT_ONTOLOGY_SCHEMA.domain_classes.QualityState.every((c) => c.rigidity === '~R')
    ).toBe(true);

    const intentStateSchema = CLIENT_ONTOLOGY_SCHEMA.domain_classes.QualityState.find(
      (c) => c.class_id === 'IntentLifecycleState'
    );
    const noticeStateSchema = CLIENT_ONTOLOGY_SCHEMA.domain_classes.QualityState.find(
      (c) => c.class_id === 'NoticeArbitrationState'
    );
    expect(intentStateSchema?.allowed_values).toEqual([...INTENT_LIFECYCLE_STATES]);
    expect(noticeStateSchema?.allowed_values).toEqual([...NOTICE_ARBITRATION_STATES]);
  });

  it('静态依赖检查：ontology/ 运行时与只读投影零反向导入 React / Zustand / IndexedDB / 网络 / DOM', () => {
    const forbiddenImportRe =
      /from\s+['"](react|zustand|@\/stores|@\/hooks|@\/components|@\/api)/g;
    for (const src of [runtimeSource, readonlyProjectionSource]) {
      expect(src.match(forbiddenImportRe)).toBeNull();
      expect(src).not.toMatch(/\b(indexedDB|window\.|document\.|fetch\()\b/);
    }
  });

  it('v2.9.0 轻投影增量声明：+R 严格锁定 3 个不新增，14 项只读表面投影登记表与后端 frago.json v1.9.0 对齐并通过全部自省与零密钥剥离验证', () => {
    expect(CLIENT_ONTOLOGY_SCHEMA.ontology_version).toBe('2.9.0');
    expect(CLIENT_ONTOLOGY_SCHEMA.authority_ontology_version).toBe('1.9.0');
    expect(CLIENT_ONTOLOGY_SCHEMA.projection_release_ref).toBe(
      'PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2 / PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1 / PM-RELEASE-20261229-TOP2-SECURITY-GATE-1 / PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1',
    );
    expect(CLIENT_ONTOLOGY_SCHEMA.cross_layer_bridge.watermark_fields).toContain('dispatch_rev');
    expect(CLIENT_ONTOLOGY_SCHEMA.cross_layer_bridge.watermark_fields).toContain('sync_rev');
    expect(CLIENT_ONTOLOGY_SCHEMA.cross_layer_bridge.watermark_fields).toContain('advisory_rev');
    expect(CLIENT_ONTOLOGY_SCHEMA.domain_classes.RigidEntity).toHaveLength(3);
    const projIds = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.map((p) => p.projection_id);
    expect(projIds).toEqual([
      'HarnessSubscriptionProjection',
      'ModelRankingProjection',
      'EmployeeWorkSummaryProjection',
      'SessionLaunchStageProjection',
      'ModelRoutingLampProjection',
      'DispatchRunProjection',
      'ChannelSessionRolloverProjection',
      'ServerlessGistChannelProjection',
      'RemoteAssistSessionProjection',
      'RightAsidePendingDecisionsProjection',
      'SessionLivenessProjection',
      'SessionIndexHealthProjection',
      'ProxyPathAdvisoryProjection',
      'RecordGuardBlockProjection',
    ]);

    const rightAsideProjSchema = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'RightAsidePendingDecisionsProjection',
    ) as
      | {
          authority_source?: string;
          release_ref?: string;
          allowed_scopes?: string[];
          allowed_sort_modes?: string[];
          max_visible_items?: number;
          default_session_window_days?: number;
          projection_fields?: string[];
          realtime_events?: string[];
        }
      | undefined;
    expect(rightAsideProjSchema?.authority_source).toBe(
      'src/frago/ontology/frago.json#DecisionInboxItem',
    );
    expect(rightAsideProjSchema?.release_ref).toBe(
      'PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2',
    );
    expect(rightAsideProjSchema?.allowed_scopes).toEqual([...DECISION_INBOX_SCOPES]);
    expect(rightAsideProjSchema?.allowed_sort_modes).toEqual([...DECISION_INBOX_SORT_MODES]);
    expect(rightAsideProjSchema?.max_visible_items).toBe(RIGHT_ASIDE_DECISIONS_MAX_VISIBLE);
    expect(rightAsideProjSchema?.default_session_window_days).toBe(
      RIGHT_ASIDE_DECISIONS_WINDOW_DAYS,
    );
    expect(rightAsideProjSchema?.projection_fields).toEqual([
      ...RIGHT_ASIDE_DECISIONS_PROJECTION_FIELDS,
    ]);
    expect(rightAsideProjSchema?.realtime_events).toEqual([
      ...RIGHT_ASIDE_DECISIONS_REALTIME_EVENTS,
    ]);

    const whisperProjSchema = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'ServerlessGistChannelProjection',
    ) as
      | {
          authority_source?: string;
          release_ref?: string;
          allowed_states?: string[];
          allowed_local_states?: string[];
          allowed_roles?: string[];
          allowed_policy_read?: string[];
          allowed_policy_change?: string[];
          ui_allowed_policy_change?: string[];
          legacy_unsafe_policy_change?: string[];
          allowed_message_kinds?: string[];
          extended_public_fields?: string[];
          forbidden_fields?: string[];
        }
      | undefined;
    expect(whisperProjSchema?.authority_source).toBe(
      'src/frago/ontology/frago.json#ServerlessGistChannel',
    );
    expect(whisperProjSchema?.release_ref).toBe('PM-RELEASE-20261228-SOCIAL-ASSIST-1');
    expect(whisperProjSchema?.allowed_states).toEqual([...WHISPER_CHANNEL_STATES]);
    expect(whisperProjSchema?.allowed_local_states).toEqual([...WHISPER_LOCAL_CHANNEL_STATES]);
    expect(whisperProjSchema?.allowed_roles).toEqual([...WHISPER_CHANNEL_ROLES]);
    expect(whisperProjSchema?.allowed_policy_read).toEqual([...WHISPER_POLICY_READ_CHOICES]);
    expect(whisperProjSchema?.allowed_policy_change).toEqual([...WHISPER_POLICY_CHANGE_CHOICES]);
    expect(whisperProjSchema?.ui_allowed_policy_change).toEqual([...WHISPER_UI_ALLOWED_POLICY_CHANGE]);
    expect(whisperProjSchema?.legacy_unsafe_policy_change).toEqual([
      ...WHISPER_LEGACY_UNSAFE_POLICY_CHANGE,
    ]);
    expect(whisperProjSchema?.allowed_message_kinds).toEqual([...WHISPER_MESSAGE_KINDS]);
    expect(whisperProjSchema?.extended_public_fields).toEqual([...WHISPER_EXTENDED_PUBLIC_FIELDS]);
    expect(whisperProjSchema?.forbidden_fields).toEqual([...WHISPER_FORBIDDEN_FIELDS]);

    const assistProjSchema = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'RemoteAssistSessionProjection',
    ) as
      | {
          authority_source?: string;
          release_ref?: string;
          allowed_assist_roles?: string[];
          allowed_relay_health_states?: string[];
          allowed_rule_read?: string[];
          allowed_rule_change?: string[];
        }
      | undefined;
    expect(assistProjSchema?.authority_source).toBe(
      'src/frago/ontology/frago.json#TeamSyncProcess',
    );
    expect(assistProjSchema?.release_ref).toBe('PM-RELEASE-20261228-SOCIAL-ASSIST-1');
    expect(assistProjSchema?.allowed_assist_roles).toEqual([...REMOTE_ASSIST_ROLES]);
    expect(assistProjSchema?.allowed_relay_health_states).toEqual([...RELAY_LINK_HEALTH_STATES]);
    expect(assistProjSchema?.allowed_rule_read).toEqual([...REMOTE_ASSIST_RULE_READ_CHOICES]);
    expect(assistProjSchema?.allowed_rule_change).toEqual([...REMOTE_ASSIST_RULE_CHANGE_CHOICES]);

    // 正向投影 + 好友扩展公开字段 + 恶意注入全部禁用密钥字段与未知字段时被彻底剥离
    const poisoned = {
      channel_id: 'ch_abc123',
      role: 'creator',
      state: 'awaiting_confirmation',
      local_state: 'awaiting_confirmation',
      own_login: 'alice',
      peer_login: 'bob',
      expected_peer: '',
      own_gist_id: 'g_own_1',
      peer_gist_id: 'g_peer_2',
      session_id: 'sess-1',
      sas_code: '482917',
      expires_at: 1798500000,
      last_own_seq: 3,
      last_peer_seq: 2,
      created_at: 1798400000,
      updated_at: 1798401000,
      friend_alias: '老陈 · 提示词顾问',
      friend_tags: ['提示词工程', '员工设计', '提示词工程'],
      friend_note: '擅长拆解复杂职责',
      peer_profile: {
        display_name: 'Alex',
        specialties: ['提示词工程', '排障诊断'],
        bio: '专注代理设计',
        github_token: 'ghp_SHOULD_STRIP_FROM_PROFILE',
      },
      last_message_preview: '看懂了，给你发一张代理指导建议卡',
      last_message_at: 1798401100,
      pending_deliveries: 0,
      delivered_count: 2,
      message_count: 5,
      unacked_cloud_frames: 1,
      peer_acked_own_seq: 2,
      unread_inbound_count: 1,
      rejected_unauthorized_count: 2,
      has_gap_warning: true,
      // 恶意注入的全部禁用密钥字段
      github_token: 'ghp_LEAKED_TOKEN_123456',
      token: 'ghp_LEAKED_ALIAS_TOKEN',
      hs_key: 'RAW_HS_KEY',
      hs_key_b64: 'SE9TVF9IU19LRVk=',
      a_eph_priv: 'RAW_A_PRIV',
      a_eph_priv_b64: 'QV9FUEhfUFJJVg==',
      b_eph_priv: 'RAW_B_PRIV',
      b_eph_priv_b64: 'Ql9FUEhfUFJJVg==',
      k_a2b: 'RAW_KA2B',
      k_a2b_b64: 'S19BMkJfU0VDUkVU',
      k_b2a: 'RAW_KB2A',
      k_b2a_b64: 'S19CMkFfU0VDUkVU',
      invite_token: 'fgw1_SHOULD_BE_STRIPPED',
      secret: 'SUPER_SECRET',
      private_key: 'PEM_PRIVATE_KEY',
      extra_unlisted_field: 'should_not_pass',
    };
    const projectedWhisper = projectWhisperChannelSnapshot(poisoned);
    expect(projectedWhisper).not.toBeNull();
    expect(projectedWhisper?.channel_id).toBe('ch_abc123');
    expect(projectedWhisper?.sas_code).toBe('482917');
    expect(projectedWhisper?.friend_alias).toBe('老陈 · 提示词顾问');
    expect(projectedWhisper?.friend_tags).toEqual(['提示词工程', '员工设计']);
    expect(projectedWhisper?.friend_note).toBe('擅长拆解复杂职责');
    expect(projectedWhisper?.peer_profile).toEqual({
      display_name: 'Alex',
      specialties: ['提示词工程', '排障诊断'],
      bio: '专注代理设计',
      updated_at: null,
    });
    expect(projectedWhisper?.last_message_preview).toBe('看懂了，给你发一张代理指导建议卡');
    expect(projectedWhisper?.last_message_at).toBe(1798401100);
    expect(projectedWhisper?.rejected_unauthorized_count).toBe(2);
    expect(projectedWhisper?.has_gap_warning).toBe(true);
    for (const forbidden of WHISPER_FORBIDDEN_FIELDS) {
      expect(projectedWhisper).not.toHaveProperty(forbidden);
    }
    expect(projectedWhisper).not.toHaveProperty('extra_unlisted_field');
    const serialized = JSON.stringify(projectedWhisper);
    for (const leaked of [
      'ghp_LEAKED',
      'ghp_SHOULD_STRIP',
      'SE9TVF9IU19LRVk',
      'QV9FUEhfUFJJVg',
      'S19BMkJfU0VDUkVU',
      'S19CMkFfU0VDUkVU',
      'fgw1_SHOULD_BE_STRIPPED',
      'SUPER_SECRET',
      'PEM_PRIVATE_KEY',
    ]) {
      expect(serialized).not.toContain(leaked);
    }

    // FriendProfileProjection 净化校验
    expect(projectFriendProfile(null)).toBeNull();
    expect(projectFriendProfile({ display_name: '', specialties: [], bio: '' })).toBeNull();
    expect(
      projectFriendProfile({ display_name: '', specialties: [], bio: '' }, { allowEmpty: true }),
    ).toEqual({ display_name: '', specialties: [], bio: '', updated_at: null });

    // 负向校验：缺 channel_id、非法状态或非法角色一律拒收返回 null
    expect(projectWhisperChannelSnapshot(null)).toBeNull();
    expect(projectWhisperChannelSnapshot({ role: 'creator', state: 'active' })).toBeNull();
    expect(
      projectWhisperChannelSnapshot({ channel_id: 'ch_1', role: 'hacker', state: 'active' }),
    ).toBeNull();
    expect(
      projectWhisperChannelSnapshot({ channel_id: 'ch_1', role: 'creator', state: 'bogus_state' }),
    ).toBeNull();

    // acceptor pending_activation 规范化与低权策略/旧版高危判定/消息/告警净化
    const acceptorProj = projectWhisperChannelSnapshot({
      channel_id: 'ch_acc',
      role: 'acceptor',
      state: 'awaiting_confirmation',
      local_state: 'pending_activation',
      peer_login: 'alice',
      sas_code: '619405',
    });
    expect(acceptorProj?.state).toBe('awaiting_confirmation');
    expect(acceptorProj?.local_state).toBe('pending_activation');
    expect(isWhisperTerminalState('closed')).toBe(true);
    expect(isWhisperTerminalState('revoked')).toBe(true);
    expect(isWhisperTerminalState('expired')).toBe(true);
    expect(isWhisperTerminalState('active')).toBe(false);
    expect(getWhisperChannelPriorityTier(projectedWhisper!)).toBe(4);
    expect(projectWhisperPolicySnapshot({ read: 'ask', change: 'deny' })).toEqual({
      read: 'ask',
      change: 'deny',
    });
    // 缺省或非法 change 强制收敛为安全默认 deny
    expect(projectWhisperPolicySnapshot({ read: 'invalid', change: 'invalid' })).toEqual({
      read: 'allow',
      change: 'deny',
    });
    expect(isLegacyUnsafeWhisperChange({ change: 'allow' })).toBe(true);
    expect(isLegacyUnsafeWhisperChange({ change: 'deny' })).toBe(false);
    expect(isLegacyUnsafeWhisperChange({ change: 'ask' })).toBe(false);

    const alertProj = projectWhisperSecurityAlert({
      event_type: 'handshake_rejected_unauthorized',
      occurred_at: 1798401000,
      comment_author: 'mallory',
      reason: 'blocked token ghp_secret123456789012',
    });
    expect(alertProj?.comment_author).toBe('mallory');
    expect(alertProj?.reason).not.toContain('ghp_secret123456789012');
    expect(
      projectWhisperMessage({
        direction: 'outbound',
        seq: 1,
        sender_role: 'human',
        sender_login: 'alice',
        text: 'hello',
        message_kind: 'agent_guidance',
        guidance_topic: 'prompt',
        sent_at: 1798401000,
        recorded_at: 1798401000,
        k_a2b_b64: 'SHOULD_STRIP',
      }),
    ).toEqual({
      direction: 'outbound',
      seq: 1,
      sender_role: 'human',
      sender_login: 'alice',
      text: 'hello',
      message_kind: 'agent_guidance',
      guidance_topic: 'prompt',
      sent_at: 1798401000,
      recorded_at: 1798401000,
    });

    // RemoteAssistSessionProjection 纯函数验证（角色兼容、健康态投影、密钥剥离）
    expect(resolveAssistRole('requester', 'B')).toBe('requester');
    expect(resolveAssistRole('helper', 'A')).toBe('helper');
    expect(resolveAssistRole(undefined, 'A')).toBe('requester');
    expect(resolveAssistRole(undefined, 'owner')).toBe('requester');
    expect(resolveAssistRole(undefined, 'B')).toBe('helper');
    expect(resolveAssistRole(undefined, 'guest')).toBe('helper');
    expect(isRelayHealthExpired('expired_or_invalid')).toBe(true);
    expect(isRelayHealthExpired('transient_retrying')).toBe(false);
    expect(isRelayHealthExpired('connected')).toBe(false);

    const projectedAssist = projectRemoteAssistBinding({
      code: 'w4k9r7t2p8',
      session_id: 'sess-assist-1',
      side: 'owner',
      active: true,
      pushed_seq: 12,
      relay_health: 'transient_retrying',
      consecutive_not_found: 0,
      next_sync_after: 1798500030,
      push_trouble: 'retry with Bearer sk-secret-123456789012',
      push_trouble_transient: true,
      secret: 'LOCAL_SECRET_NEVER_PROJECT',
    });
    expect(projectedAssist).toEqual({
      code: 'W4K9R7T2P8',
      session_id: 'sess-assist-1',
      side: 'A',
      assist_role: 'requester',
      active: true,
      pushed_seq: 12,
      relay_health: 'transient_retrying',
      consecutive_not_found: 0,
      next_sync_after: 1798500030,
      push_trouble: expect.not.stringContaining('sk-secret-123456789012'),
      push_trouble_transient: true,
    });
    expect(projectedAssist).not.toHaveProperty('secret');

    // 老服务端缺 assist_role 和 relay_health 时无损兼容
    expect(
      projectRemoteAssistBinding({
        code: 'ABCD234567',
        session_id: 's-legacy',
        side: 'B',
        active: true,
        pushed_seq: 3,
      }),
    ).toMatchObject({
      code: 'ABCD234567',
      side: 'B',
      assist_role: 'helper',
      relay_health: 'connected',
    });
    expect(projectRemoteAssistBinding({ code: '' })).toBeNull();

    const routingProj = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'ModelRoutingLampProjection',
    ) as
      | {
          allowed_routing_modes?: string[];
          allowed_routing_reason_codes?: string[];
          allowed_quota_statuses?: string[];
          allowed_signal_kinds?: string[];
        }
      | undefined;
    expect(routingProj?.allowed_routing_modes).toEqual([...MODEL_ROUTING_MODES]);
    expect(routingProj?.allowed_routing_reason_codes).toEqual([...MODEL_ROUTING_REASON_CODES]);
    expect(routingProj?.allowed_quota_statuses).toEqual([...HARNESS_QUOTA_STATUSES]);
    expect(routingProj?.allowed_signal_kinds).toEqual([...RUNTIME_QUOTA_SIGNAL_KINDS]);

    // 旧后端缺省 routing_mode 或非法枚举静默降级为 null
    expect(projectModelRoutingLamp(null)).toBeNull();
    expect(projectModelRoutingLamp({ main_harness: 'agy' })).toBeNull();
    expect(projectModelRoutingLamp({ routing_mode: 'invalid_mode' })).toBeNull();

    // 禁用底座过滤、家族归一与敏感凭据二次脱敏（默认空禁用表恢复放行 claude，动态返回禁用表才过滤）
    expect(normalizeHarnessId('claude-code')).toBe('claude');
    expect(isHarnessDisabled('claude-code', [])).toBe(false);
    expect(isHarnessDisabled('claude-code', ['claude'])).toBe(true);
    expect(isHarnessDisabled('agy', ['claude'])).toBe(false);

    // 统一双窗告警阈值（周 < 20% 或 5h < 15%）
    expect(isQuotaGroupLow(60, 12)).toBe(true);
    expect(isQuotaGroupLow(18, 90)).toBe(true);
    expect(isQuotaGroupLow(20, 15)).toBe(false);

    // 恢复态（disabled_harnesses: []）下 claude 额度与冷却信号均完整保留，零硬编码过滤
    const projectedRestored = projectModelRoutingLamp({
      main_harness: 'agy',
      disabled_harnesses: [],
      routing_mode: 'subscription_first',
      routing_reason_code: 'routing.subscriptionAbundant',
      harness_quotas: [
        {
          agent_type: 'claude',
          display_name: 'Claude Code',
          installed: true,
          subscription_status: 'subscribed',
          quota_status: 'abundant',
          effective_remaining_pct: 92,
        },
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: true,
          subscription_status: 'subscribed',
          quota_status: 'abundant',
          effective_remaining_pct: 85,
        },
      ],
      quota_signals: [
        {
          signal_id: 'claude:default:rate_limited',
          harness: 'claude',
          kind: 'rate_limited',
          summary: 'claude rate limited',
        },
      ],
    });
    expect(projectedRestored?.disabled_harnesses).toEqual([]);
    expect(projectedRestored?.harness_quotas.map((h) => h.agent_type)).toEqual(['claude', 'agy']);
    expect(projectedRestored?.quota_signals.map((s) => s.signal_id)).toEqual([
      'claude:default:rate_limited',
    ]);

    // 队列故障熔断白名单严禁被冷启动瞬态 409 失败码污染（PM-RELEASE-20261225-COLD-START-RESUME-2）
    expect(isQueueCircuitBreakerBlockReason('session_record_missing')).toBe(false);
    expect(isQueueCircuitBreakerBlockReason('startup_auth_or_trust_blocked')).toBe(false);
    expect(isQueueCircuitBreakerBlockReason('startup_process_exited')).toBe(false);

    const projected = projectModelRoutingLamp({
      main_harness: 'agy',
      disabled_harnesses: ['claude'],
      routing_mode: 'hybrid_overflow',
      routing_reason_code: 'routing.runtimeCooldownActive',
      routing_reason: '捕获 Bearer sk-secret-token-12345678901234 触发限流',
      harness_quotas: [
        {
          agent_type: 'claude',
          display_name: 'Claude Code',
          quota_status: 'abundant',
          effective_remaining_pct: 99,
        },
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: true,
          subscription_status: 'subscribed',
          quota_status: 'tight',
          effective_remaining_pct: 12,
          weekly_remaining_pct: 38,
          short_window_remaining_pct: 12,
        },
      ],
      quota_signals: [
        {
          signal_id: 'claude:default:rate_limited',
          harness: 'claude',
          kind: 'rate_limited',
          summary: 'should be filtered out',
        },
        {
          signal_id: 'agy:gemini:rate_limited',
          harness: 'agy',
          display_name: 'Antigravity CLI',
          model_group: 'gemini',
          kind: 'rate_limited',
          hit_count: 2,
          remaining_seconds: 1200,
          summary: '429 with api_key=sk-abcdef1234567890',
        },
      ],
    });
    expect(projected).not.toBeNull();
    expect(projected?.routing_mode).toBe('hybrid_overflow');
    expect(projected?.routing_reason).not.toContain('sk-secret-token-12345678901234');
    expect(projected?.harness_quotas.map((h) => h.agent_type)).toEqual(['agy']);
    expect(projected?.quota_signals).toHaveLength(1);
    expect(projected?.quota_signals[0].signal_id).toBe('agy:gemini:rate_limited');
    expect(projected?.quota_signals[0].summary).not.toContain('sk-abcdef1234567890');

    const launchProj = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'SessionLaunchStageProjection',
    ) as
      | {
          authority_ontology_version?: string;
          release_ref?: string;
          allowed_stages?: string[];
          allowed_failure_codes?: string[];
          human_action_required_codes?: string[];
          projection_fields?: string[];
          realtime_events?: string[];
        }
      | undefined;
    expect(launchProj?.authority_ontology_version).toBe('1.9.0');
    expect(launchProj?.release_ref).toBe('PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1');
    expect(launchProj?.allowed_stages).toEqual([...SESSION_LAUNCH_STAGES]);
    expect(launchProj?.allowed_failure_codes).toEqual([...SESSION_LAUNCH_FAILURE_CODES]);
    expect(launchProj?.human_action_required_codes).toEqual([...SESSION_LAUNCH_HUMAN_ACTION_CODES]);
    expect(launchProj?.projection_fields).toEqual([...SESSION_LAUNCH_PROJECTION_FIELDS]);
    expect(launchProj?.projection_fields).toHaveLength(17);
    expect(launchProj?.allowed_failure_codes).toHaveLength(17);
    expect(launchProj?.human_action_required_codes).toHaveLength(6);
    expect(launchProj?.realtime_events).toEqual([...SESSION_LAUNCH_REALTIME_EVENTS]);
    for (const humanCode of SESSION_LAUNCH_HUMAN_ACTION_CODES) {
      expect(isSessionLaunchFailureCode(humanCode)).toBe(true);
      expect(isSessionLaunchHumanActionCode(humanCode)).toBe(true);
    }
    expect(isSessionLaunchHumanActionCode('startup_process_exited')).toBe(false);
    expect(isSessionLaunchHumanActionCode('startup_session_missing')).toBe(false);
    expect(isSessionLaunchHumanActionCode('kernel_unavailable')).toBe(false);

    // PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1：新增 6 码受控投影与 launching 阶段映射
    const addedSixCodes = [
      'startup_onboarding_required',
      'startup_modal_blocked',
      'startup_single_writer_locked',
      'startup_process_exited',
      'startup_session_missing',
      'startup_quota_or_billing_blocked',
    ] as const;
    for (const code of addedSixCodes) {
      expect(isSessionLaunchFailureCode(code)).toBe(true);
      expect(inferFailedStepStageFromCode(code)).toBe('launching');
      const proj = normalizeSessionLaunchProjection({
        handle: `webui-${code}`,
        stage: 'failed',
        error: '启动受阻',
        error_code: code,
      });
      expect(proj?.error_code).toBe(code);
      expect(projectLaunchStepStates('failed', null, code)).toMatchObject({
        step1: 'failed',
        step2: 'waiting',
        step3: 'waiting',
        line12: 'failed',
        activeStepIndex: 1,
      });
    }

    // 严格只读投影：原样采信服务端 stage 与 error_code，绝不靠正则从 error 文本猜 error_code
    const normalized = normalizeSessionLaunchProjection({
      handle: 'webui-abc',
      agent: 'agy',
      display_name: 'Antigravity CLI',
      cwd: '/Users/frago/repos/frago',
      session_id: null,
      stage: 'claiming',
      stage_label: '正在认领会话编号',
      stage_started_at: 1797834300123,
      elapsed_ms: 41200,
      stage_elapsed_ms: 40100,
      claim_budget_s: 40,
      claim_elapsed_ms: 40100,
      liveness_guard_active: true,
      error: null,
      error_code: null,
      finished: false,
      employee_id: 'frago-developer',
    });
    expect(normalized).toEqual({
      handle: 'webui-abc',
      agent: 'agy',
      display_name: 'Antigravity CLI',
      cwd: '/Users/frago/repos/frago',
      session_id: null,
      stage: 'claiming',
      stage_label: '正在认领会话编号',
      stage_started_at: 1797834300123,
      elapsed_ms: 41200,
      stage_elapsed_ms: 40100,
      claim_budget_s: 40,
      claim_elapsed_ms: 40100,
      liveness_guard_active: true,
      error: null,
      error_code: null,
      finished: false,
      employee_id: 'frago-developer',
    });

    // 非法/未受控 error_code 即使 error 含 "login / timeout" 字样也绝不靠正则猜码
    const unknownCodeProj = normalizeSessionLaunchProjection({
      handle: 'webui-err',
      stage: 'failed',
      error: 'login required timeout',
      error_code: 'not_in_closed_set',
    });
    expect(unknownCodeProj?.stage).toBe('failed');
    expect(unknownCodeProj?.error_code).toBeNull();

    expect(projectLaunchStepStates('launching')).toMatchObject({
      step1: 'active',
      step2: 'waiting',
      step3: 'waiting',
      activeStepIndex: 1,
    });
    expect(projectLaunchStepStates('submitting')).toMatchObject({
      step1: 'done',
      step2: 'active',
      step3: 'waiting',
      activeStepIndex: 2,
    });
    expect(projectLaunchStepStates('claiming')).toMatchObject({
      step1: 'done',
      step2: 'done',
      step3: 'active',
      activeStepIndex: 3,
    });
    expect(projectLaunchStepStates('failed', 'submitting', 'submit_unconfirmed')).toMatchObject({
      step1: 'done',
      step2: 'failed',
      step3: 'waiting',
      line12: 'failed',
      activeStepIndex: 2,
    });

    const empProj = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'EmployeeWorkSummaryProjection',
    ) as
      | {
          allowed_work_sources?: string[];
          allowed_activity_states?: string[];
          source_filter_buckets?: Record<string, string[]>;
        }
      | undefined;
    expect(empProj?.allowed_work_sources).toEqual([...EMPLOYEE_WORK_SOURCES]);
    expect(empProj?.allowed_activity_states).toEqual([...EMPLOYEE_ACTIVITY_STATES]);
    expect(empProj?.source_filter_buckets).toEqual(EMPLOYEE_SOURCE_FILTER_MAP);

    expect(
      deriveEmployeeActivityState({
        pendingDecisionCount: 1,
        activeTaskCount: 2,
        totalSessionCount: 5,
      }),
    ).toBe('awaiting_decision');
    expect(
      deriveEmployeeActivityState({
        pendingDecisionCount: 0,
        activeTaskCount: 1,
        totalSessionCount: 5,
      }),
    ).toBe('running');
    expect(
      deriveEmployeeActivityState({
        pendingDecisionCount: 0,
        activeTaskCount: 0,
        totalSessionCount: 5,
      }),
    ).toBe('recent_active');
    expect(
      deriveEmployeeActivityState({
        pendingDecisionCount: 0,
        activeTaskCount: 0,
        totalSessionCount: 0,
      }),
    ).toBe('idle');

    expect(
      matchesEmployeeSourceCountsFilter(
        { human: 0, dispatch: 1, channel: 0, schedule: 1, clone: 0 },
        'dispatch',
      ),
    ).toBe(true);
    expect(
      matchesEmployeeSourceCountsFilter(
        { human: 0, dispatch: 1, channel: 0, schedule: 1, clone: 0 },
        'channel_or_schedule',
      ),
    ).toBe(true);
    expect(
      matchesEmployeeSourceCountsFilter(
        { human: 0, dispatch: 1, channel: 0, schedule: 1, clone: 0 },
        'direct',
      ),
    ).toBe(false);
    expect(matchesTaskSourceFilter('clone', 'direct')).toBe(true);
    expect(matchesTaskSourceFilter('schedule', 'channel_or_schedule')).toBe(true);

    // 1) 单调水标拦截慢回包 & server_boot_id 变更重置
    const d1 = acceptMonotonicReadonlySnapshot(null, null, {
      serverBootId: 'boot-A',
      rev: 5,
      payload: { tag: 'ws-rev-5' },
    });
    expect(d1.accepted).toBe(true);
    expect(d1.watermark).toEqual({ serverBootId: 'boot-A', rev: 5 });

    const dStale = acceptMonotonicReadonlySnapshot(d1.watermark, d1.payload, {
      serverBootId: 'boot-A',
      rev: 4,
      payload: { tag: 'slow-http-rev-4' },
    });
    expect(dStale.accepted).toBe(false);
    expect(dStale.reason).toBe('stale_rev');
    expect(dStale.payload).toEqual({ tag: 'ws-rev-5' });

    const dReset = acceptMonotonicReadonlySnapshot(d1.watermark, d1.payload, {
      serverBootId: 'boot-B',
      rev: 1,
      payload: { tag: 'restarted-rev-1' },
    });
    expect(dReset.accepted).toBe(true);
    expect(dReset.bootReset).toBe(true);
    expect(dReset.watermark).toEqual({ serverBootId: 'boot-B', rev: 1 });
    expect(emptyReadonlyWatermark()).toEqual({ serverBootId: null, rev: 0 });

    // 2) 订阅判定铁律：仅 subscribed + has_official_subscription===true 才算已订阅
    expect(
      isHarnessOfficiallySubscribed({
        subscription_status: 'subscribed',
        has_official_subscription: true,
      }),
    ).toBe(true);
    expect(
      isHarnessOfficiallySubscribed({
        subscription_status: 'api_key_only',
        has_official_subscription: false,
      }),
    ).toBe(false);
    expect(
      isHarnessOfficiallySubscribed({
        subscription_status: 'probe_timeout',
        has_official_subscription: true,
      }),
    ).toBe(false);

    // 3) 单行局部重试合并：仅更新目标行，绝不拖垮其他健康行
    const baseSubs = [
      { agent_type: 'claude', subscription_status: 'subscribed', has_official_subscription: true },
      { agent_type: 'agy', subscription_status: 'probe_timeout', has_official_subscription: false },
    ];
    const mergedPartial = mergeHarnessSubscriptionItems(
      baseSubs,
      [{ agent_type: 'agy', subscription_status: 'subscribed', has_official_subscription: true }],
      true,
    );
    expect(mergedPartial).toHaveLength(2);
    expect(mergedPartial[0].agent_type).toBe('claude');
    expect(mergedPartial[0].subscription_status).toBe('subscribed');
    expect(mergedPartial[1].agent_type).toBe('agy');
    expect(mergedPartial[1].subscription_status).toBe('subscribed');

    // 4) 未订阅 / workbuddy / ASR / 缺密钥硬隔离 + 双层 API Key 脱敏兜底
    const leakedKey = 'sk-ant-api03-SUPERSECRETPLAINTEXTKEY99887766';
    const part = partitionModelRankingItems(
      [
        {
          candidate_key: 'official:claude:sonnet',
          display_name: 'Claude Sonnet',
          model_id: 'claude-sonnet-4-6',
          source_kind: 'official_subscription',
          primary_harness: 'claude',
          health_status: 'verified',
        },
        {
          candidate_key: 'official:codex:gpt',
          display_name: 'Codex GPT',
          model_id: 'gpt-5.3-codex',
          source_kind: 'official_subscription',
          primary_harness: 'codex',
          health_status: 'verified',
        },
        {
          candidate_key: 'profile:wb:ds',
          display_name: 'WorkBuddy Legacy',
          model_id: 'ds-legacy',
          source_kind: 'profile_api',
          profile_kind: 'workbuddy',
          health_status: 'verified',
        },
        {
          candidate_key: 'profile:asr:whisper',
          display_name: 'Whisper ASR',
          model_id: 'whisper-large',
          source_kind: 'profile_api',
          category: 'asr_excluded',
          health_status: 'verified',
        },
        {
          candidate_key: 'profile:or:deepseek',
          display_name: 'OpenRouter DeepSeek',
          model_id: 'deepseek-v4.1-flash',
          source_kind: 'profile_api',
          health_status: 'verified',
          api_key_masked: leakedKey,
        },
      ],
      undefined,
      new Set(['claude']),
    );
    expect(part.readyItems.map((i) => i.candidate_key)).toEqual([
      'official:claude:sonnet',
      'profile:or:deepseek',
    ]);
    expect(part.unavailableItems.map((u) => [u.candidate_key, u.unavailable_reason_code])).toEqual([
      ['official:codex:gpt', 'unsubscribed'],
      ['profile:wb:ds', 'retired'],
      ['profile:asr:whisper', 'asr_excluded'],
    ]);
    expect(part.forcedRedactionCount).toBe(1);
    expect(part.readyItems[1].api_key_masked).not.toContain('SUPERSECRET');
    expect(part.readyItems[1].api_key_masked).toBe('sk-a****7766');

    expect(sanitizeMaskedApiKey('sk-o****9048')).toEqual({
      masked: 'sk-o****9048',
      forcedRedaction: false,
    });
    expect(sanitizeDiagnosticText(`auth failed with ${leakedKey}`)).not.toContain('SUPERSECRET');
    expect(sanitizeEndpointHost('https://user:pass@openrouter.ai/api?api_key=RAWTOKEN#frag')).toBe(
      'openrouter.ai/api',
    );
  });
});

describe('Rev.3 Gate 1 · 契约 1 apply_authoritative_delta（单调闸门 + 跨会话记录隔离）', () => {
  it('拦截慢 HTTP 回包（rev=1 < rev=2）并在 boot_id 变化时重置水标', () => {
    const wm0 = { ...emptyWatermark(), serverBootId: 'boot-1', queueRev: 0 };

    const afterWs = applyAuthoritativeDelta(wm0, [], {
      targetSessionId: 's-1',
      serverBootId: 'boot-1',
      nowMs: 1000,
      queue: { queueRev: 2, items: [] },
    });
    expect(afterWs.acceptedSlices).toContain('queue');
    expect(afterWs.watermark.queueRev).toBe(2);

    const afterStaleHttp = applyAuthoritativeDelta(afterWs.watermark, [], {
      targetSessionId: 's-1',
      serverBootId: 'boot-1',
      nowMs: 1200,
      queue: {
        queueRev: 1,
        items: [{ id: 'q-stale', text: '停止监控', created_at: 900 }],
      },
    });
    expect(afterStaleHttp.rejectedSlices).toContain('queue');
    expect(afterStaleHttp.queue).toBeUndefined();
    expect(afterStaleHttp.watermark.queueRev).toBe(2);

    const afterRestart = applyAuthoritativeDelta(afterWs.watermark, [], {
      targetSessionId: 's-1',
      serverBootId: 'boot-2',
      nowMs: 2000,
      queue: { queueRev: 0, items: [] },
    });
    expect(afterRestart.bootReset).toBe(true);
    expect(afterRestart.watermark.serverBootId).toBe('boot-2');
    expect(afterRestart.watermark.queueRev).toBe(0);
  });

  it('跨会话记录归属隔离硬不变量：异会话记录在本体闸门直接拦截，绝不污染目标会话投影与水标', () => {
    const childSeed: MinimalRecordLike[] = [
      {
        id: 'child-r1',
        session_id: '1dfc716f',
        seq: 1,
        ts: 1000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '子会话原始消息' },
      },
    ];
    const wm = {
      ...emptyWatermark(),
      serverBootId: 'boot-1',
      recordMaxSeq: 1,
      recordTailId: 'child-r1',
    };

    // 活跃父会话 e6930012 的增量误投至子会话 1dfc716f：全量拦截，records 切片被拒，水标不动
    const pureForeign = applyAuthoritativeDelta(wm, childSeed, {
      targetSessionId: '1dfc716f',
      serverBootId: 'boot-1',
      nowMs: 2000,
      records: {
        items: [
          {
            id: 'parent-r99',
            session_id: 'e6930012',
            seq: 99,
            ts: 2000,
            kind: 'agent.say',
            agent_path: [],
            payload: { text: '父会话活跃输出' },
          },
        ],
      },
    });
    expect(pureForeign.rejectedSlices).toContain('records');
    expect(pureForeign.rejectedForeignRecordCount).toBe(1);
    expect(pureForeign.rejectedForeignRecordIds).toEqual(['parent-r99']);
    expect(pureForeign.records).toBeUndefined();
    expect(pureForeign.watermark.recordMaxSeq).toBe(1);

    // 混合批次中仅放行归属 1dfc716f 的记录，过滤掉 e6930012
    const mixed = applyAuthoritativeDelta(wm, childSeed, {
      targetSessionId: '1dfc716f',
      serverBootId: 'boot-1',
      nowMs: 3000,
      records: {
        items: [
          {
            id: 'parent-r100',
            session_id: 'e6930012',
            seq: 100,
            ts: 2500,
            kind: 'agent.say',
            agent_path: [],
            payload: { text: '父会话串台消息' },
          },
          {
            id: 'child-r2',
            session_id: '1dfc716f',
            seq: 2,
            ts: 2600,
            kind: 'agent.say',
            agent_path: [],
            payload: { text: '子会话正常收尾' },
          },
        ],
      },
    });
    expect(mixed.acceptedSlices).toContain('records');
    expect(mixed.rejectedForeignRecordCount).toBe(1);
    expect(mixed.records?.map((r) => r.id)).toEqual(['child-r1', 'child-r2']);
    expect(mixed.watermark.recordMaxSeq).toBe(2);
  });
});

describe('Rev.3 Gate 1 · 单调流转矩阵与终态严格不可逆（R3-C4）', () => {
  it('终态 settled / superseded_or_aborted / failed 严禁流转回任何其他状态或被迟到回包/错误倒盖', () => {
    for (const terminal of TERMINAL_INTENT_LIFECYCLE_STATES) {
      for (const next of INTENT_LIFECYCLE_STATES) {
        expect(canTransitionIntentLifecycle(terminal, next)).toBe(false);
      }
    }

    // 正常单调推进：queued_local -> in_flight -> settled
    const s1 = submitOptimisticIntent([], {
      type: 'add',
      intent: mkIntent({ clientIntentId: 'ci-mono', lifecycleState: 'queued_local' }),
    });
    const s2 = submitOptimisticIntent(s1.intents, {
      type: 'transition',
      clientIntentId: 'ci-mono',
      to: 'in_flight',
      nowMs: 10_500,
    });
    const s3 = submitOptimisticIntent(s2.intents, {
      type: 'transition',
      clientIntentId: 'ci-mono',
      to: 'settled',
      nowMs: 12_000,
    });
    expect(getIntentLifecycleState(s3.intents[0])).toBe('settled');

    // 迟到的 HTTP 500 尝试覆写为 failed -> 被严格拒绝
    const lateFail = submitOptimisticIntent(s3.intents, {
      type: 'transition',
      clientIntentId: 'ci-mono',
      to: 'failed',
      errorCode: 'server_unavailable',
      nowMs: 25_000,
    });
    expect(lateFail.rejectedClientIntentIds).toEqual(['ci-mono']);
    expect(getIntentLifecycleState(lateFail.intents[0])).toBe('settled');

    // 迟到的 add 尝试用同 ID 复活 -> 被严格拒绝
    const lateReAdd = submitOptimisticIntent(s3.intents, {
      type: 'add',
      intent: mkIntent({ clientIntentId: 'ci-mono', lifecycleState: 'in_flight' }),
    });
    expect(lateReAdd.rejectedClientIntentIds).toEqual(['ci-mono']);
    expect(getIntentLifecycleState(lateReAdd.intents[0])).toBe('settled');

    // stalled_checkable 严禁倒退回 in_flight 或 queued_local
    expect(canTransitionIntentLifecycle('stalled_checkable', 'in_flight')).toBe(false);
    expect(canTransitionIntentLifecycle('stalled_checkable', 'queued_local')).toBe(false);
    expect(canTransitionIntentLifecycle('stalled_checkable', 'settled')).toBe(true);
    expect(canTransitionIntentLifecycle('stalled_checkable', 'failed')).toBe(true);
    expect(canTransitionIntentLifecycle('stalled_checkable', 'superseded_or_aborted')).toBe(true);
  });
});

describe('Rev.3 Gate 1 · 五类运行边界独立纯函数单测（R3-C2 / R3-C4）', () => {
  it('边界 ①：慢后端 30s 存活锁零误报 + 45s 软阈值转 stalled_checkable + 一键只读核对三态落点', () => {
    const start = 100_000;
    const base = submitOptimisticIntent([], {
      type: 'add',
      intent: mkIntent({
        clientIntentId: 'ci-slow',
        kind: 'decision_answer',
        text: '【answer】A · 先打样',
        lifecycleState: 'in_flight',
        createdAt: start,
      }),
    }).intents;

    // 30s（远超旧 5s 阈值）仍持有存活锁：零误报、不转 stalled、不转 failed
    const at30s = submitOptimisticIntent(base, {
      type: 'sweep_stalled',
      nowMs: start + 30_000,
      aliveIntentIds: new Set(['ci-slow']),
      stallThresholdMs: STALLED_SOFT_THRESHOLD_MS,
    });
    expect(at30s.stalled).toHaveLength(0);
    expect(at30s.orphaned).toHaveLength(0);
    expect(getIntentLifecycleState(at30s.intents[0])).toBe('in_flight');

    // 45s 达到软阈值：平稳转 stalled_checkable（原草稿与拍板卡锁态均不提前丢失）
    const at45s = submitOptimisticIntent(at30s.intents, {
      type: 'sweep_stalled',
      nowMs: start + STALLED_SOFT_THRESHOLD_MS,
      aliveIntentIds: new Set(['ci-slow']),
      stallThresholdMs: STALLED_SOFT_THRESHOLD_MS,
    });
    expect(at45s.stalled).toHaveLength(1);
    expect(getIntentLifecycleState(at45s.intents[0])).toBe('stalled_checkable');

    // 核对落点 A：服务端已落盘 -> settled 静默收口
    const resSettled = applyReadOnlyReconcileCheckOutcome(
      at45s.intents,
      ['ci-slow'],
      'settled',
      start + 46_000
    );
    expect(resSettled.escalateOfflineReconciling).toBe(false);
    expect(getIntentLifecycleState(resSettled.intents[0])).toBe('settled');

    // 核对落点 B：只读对账证实服务端未收到 -> failed + reconcile_unconfirmed（保留草稿/解锁卡片）
    const resMissing = applyReadOnlyReconcileCheckOutcome(
      at45s.intents,
      ['ci-slow'],
      'confirmed_missing',
      start + 46_000
    );
    expect(resMissing.escalateOfflineReconciling).toBe(false);
    expect(getIntentLifecycleState(resMissing.intents[0])).toBe('failed');
    expect(resMissing.intents[0].errorCode).toBe('reconcile_unconfirmed');

    // 核对落点 C：只读对账本身断连 -> 严禁谎报失败，升格 P2 offline_reconciling
    const resOffline = applyReadOnlyReconcileCheckOutcome(
      at45s.intents,
      ['ci-slow'],
      'reconcile_offline',
      start + 46_000
    );
    expect(resOffline.escalateOfflineReconciling).toBe(true);
    expect(getIntentLifecycleState(resOffline.intents[0])).toBe('stalled_checkable');
  });

  it('边界 ②：用户主动中断（abort_epoch 推进）将在途直发/拍板意图收口为 superseded_or_aborted 且不可逆', () => {
    const intents = [
      mkIntent({
        clientIntentId: 'ci-abort',
        sessionId: 's-1',
        kind: 'outbound',
        lifecycleState: 'in_flight',
        baselineAbortEpoch: 2,
      }),
      mkIntent({
        clientIntentId: 'ci-q',
        sessionId: 's-1',
        kind: 'queue_add',
        lifecycleState: 'accepted_queued',
        baselineAbortEpoch: 2,
      }),
    ];

    const aborted = submitOptimisticIntent(intents, {
      type: 'abort_epoch_advanced',
      sessionId: 's-1',
      abortEpoch: 3,
      nowMs: 20_000,
    });
    expect(aborted.superseded.map((it) => it.clientIntentId)).toEqual(['ci-abort']);
    expect(getIntentLifecycleState(aborted.intents[0])).toBe('superseded_or_aborted');
    // 人工队列条目不受本次中止影响
    expect(getIntentLifecycleState(aborted.intents[1])).toBe('accepted_queued');

    // 迟到的失败回包不得把 superseded_or_aborted 改写成 failed
    const lateErr = submitOptimisticIntent(aborted.intents, {
      type: 'transition',
      clientIntentId: 'ci-abort',
      to: 'failed',
      errorCode: 'network_error',
      nowMs: 22_000,
    });
    expect(lateErr.rejectedClientIntentIds).toEqual(['ci-abort']);
    expect(getIntentLifecycleState(lateErr.intents[0])).toBe('superseded_or_aborted');
  });

  it('边界 ③：页面刷新冷接续（存活锁丢失）识别为 orphaned，不盲判失败，交由只读对账裁决', () => {
    const persisted = [
      mkIntent({
        clientIntentId: 'ci-reloaded',
        lifecycleState: 'in_flight',
        createdAt: 10_000,
      }),
    ];
    // 刷新后浏览器内存 aliveIntentIds 为空
    const swept = submitOptimisticIntent(persisted, {
      type: 'sweep_stalled',
      nowMs: 14_000,
      aliveIntentIds: new Set<string>(),
    });
    expect(swept.orphaned.map((it) => it.clientIntentId)).toEqual(['ci-reloaded']);
    expect(getIntentLifecycleState(swept.intents[0])).toBe('in_flight');

    // 只读对账后若证实服务端未收到，才转 failed 保留草稿
    const missing = applyReadOnlyReconcileCheckOutcome(
      swept.intents,
      ['ci-reloaded'],
      'confirmed_missing',
      15_000
    );
    expect(getIntentLifecycleState(missing.intents[0])).toBe('failed');
    expect(missing.intents[0].text).toBe('继续推进');
  });

  it('边界 ④：多标签页/他处已答替代将本地在途拍板意图转为 superseded_or_aborted', () => {
    const intents = [
      mkIntent({
        clientIntentId: 'ci-card-tabA',
        sessionId: 's-1',
        kind: 'decision_answer',
        text: '【answer】A · 先打样',
        lifecycleState: 'in_flight',
        baselineRecordMaxSeq: 5,
      }),
    ];

    // 另一标签页已答复，记录流落入他处答复且卡片已关闭
    const causal = reconcileCausalInvariant({
      records: [
        {
          id: 'r6',
          session_id: 's-1',
          seq: 6,
          ts: 15_000,
          kind: 'user.say',
          agent_path: [],
          payload: { text: '【answer】B · 直接上线' },
        },
      ],
      queueItems: [],
      optimisticIntents: intents,
      hasPendingCard: false,
      lastObservedUserSeq: 5,
    });
    expect(causal.supersededIntentIds).toEqual(['ci-card-tabA']);
    expect(causal.pendingDecisionAnswer).toBeNull();

    // 同理通过显式多标签页广播动作也可立刻收口
    const superseded = submitOptimisticIntent(intents, {
      type: 'supersede_decision_answers',
      sessionId: 's-1',
      nowMs: 15_100,
    });
    expect(superseded.superseded.map((it) => it.clientIntentId)).toEqual(['ci-card-tabA']);
    expect(getIntentLifecycleState(superseded.intents[0])).toBe('superseded_or_aborted');
  });

  it('边界 ⑤：服务实例重启（server_boot_id 变更）触发水标重置并标出需重对账在途意图', () => {
    const intents = [
      mkIntent({
        clientIntentId: 'ci-before-restart',
        baselineServerBootId: 'boot-old',
        baselineRecordMaxSeq: 12,
      }),
    ];

    const causal = reconcileCausalInvariant({
      records: [],
      queueItems: [],
      optimisticIntents: intents,
      hasPendingCard: false,
      lastObservedUserSeq: 0,
      serverBootId: 'boot-new',
    });
    expect(causal.needsReconcileIntentIds).toEqual(['ci-before-restart']);
    expect(causal.matchedIntentIds).toEqual([]);
  });
});

describe('Rev.3 Gate 1 · 直发/拍板通道防误核销护栏（R3-C3）与六级互斥仲裁（R3-C1）', () => {
  it('R3-C3：严禁历史相同短文本误核销（必须 record.seq > baselineRecordMaxSeq），同文多意图严格 FIFO 一对一核销', () => {
    const records: MinimalRecordLike[] = [
      {
        id: 'r-hist',
        session_id: 's-1',
        seq: 5,
        ts: 5_000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '继续' },
      },
      {
        id: 'r-new-1',
        session_id: 's-1',
        seq: 11,
        ts: 11_000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '继续' },
      },
    ];

    // 历史 seq=5 不能核销 baselineRecordMaxSeq=10 的新意图；
    // 只有一条新记录 seq=11 时，仅按 FIFO 核销第一条 ci-1，绝不同时核销 ci-2
    const res = reconcileCausalInvariant({
      records,
      queueItems: [],
      optimisticIntents: [
        mkIntent({
          clientIntentId: 'ci-2',
          text: '继续',
          baselineRecordMaxSeq: 10,
          createdAt: 10_200,
        }),
        mkIntent({
          clientIntentId: 'ci-1',
          text: '继续',
          baselineRecordMaxSeq: 10,
          createdAt: 10_100,
        }),
      ],
      hasPendingCard: false,
      lastObservedUserSeq: 5,
    });
    expect(res.matchedIntentIds).toEqual(['ci-1']);
    expect(res.matchedRecordByIntentId['ci-1']).toEqual({ id: 'r-new-1', seq: 11, ts: 11_000 });
    expect(res.matchedRecordByIntentId['ci-2']).toBeUndefined();

    // 当记录流没有任何 seq > 10 的新消息时，即使历史有 seq=5「继续」，也绝不误核销
    const noNew = reconcileCausalInvariant({
      records: [records[0]],
      queueItems: [],
      optimisticIntents: [
        mkIntent({
          clientIntentId: 'ci-only',
          text: '继续',
          baselineRecordMaxSeq: 10,
          createdAt: 10_100,
        }),
      ],
      hasPendingCard: false,
      lastObservedUserSeq: 5,
    });
    expect(noNew.matchedIntentIds).toEqual([]);

    // P1-5：直发转排队（accepted_queued）条目被人工撤销后，自动归入 supersededIntentIds 不留僵尸信封
    const cancelledQueued = reconcileCausalInvariant({
      records: [],
      queueItems: [],
      queueLoaded: true,
      optimisticIntents: [
        mkIntent({
          clientIntentId: 'ci-queued-cancelled',
          kind: 'outbound',
          lifecycleState: 'accepted_queued',
          acceptedQueueItemId: 'q-removed-by-user',
          baselineRecordMaxSeq: 5,
        }),
      ],
      hasPendingCard: false,
      lastObservedUserSeq: 5,
    });
    expect(cancelledQueued.supersededIntentIds).toEqual(['ci-queued-cancelled']);
  });

  it('R3-C1：六级互斥优先级全组合覆盖（failed > offline_reconciling > decision_blocked > stalled_checkable > delivering > idle）', () => {
    const failedIntent = mkIntent({
      clientIntentId: 'ci-fail',
      lifecycleState: 'failed',
      errorCode: 'send_rejected',
    });
    const stalledIntent = mkIntent({
      clientIntentId: 'ci-stall',
      lifecycleState: 'stalled_checkable',
    });
    const deliveringIntent = mkIntent({
      clientIntentId: 'ci-live',
      lifecycleState: 'in_flight',
    });

    // P1 failed 压过一切，且压过 branchNotice
    const p1 = arbitrateWorkbenchNotice({
      intents: [deliveringIntent, stalledIntent, failedIntent],
      wsConnected: false,
      wsReconciling: true,
      effectiveBlockedByCard: true,
      hasActiveDecisionAnswer: false,
      checkingStalled: false,
    });
    expect(p1.state).toBe('failed');
    expect(p1.composerSlot).toBe('error');
    expect(p1.overridesBranchNotice).toBe(true);
    expect(p1.errorCode).toBe('send_rejected');

    // P2 offline_reconciling 压过 decision_blocked / stalled / delivering，且压过 branchNotice
    const p2 = arbitrateWorkbenchNotice({
      intents: [deliveringIntent, stalledIntent],
      wsConnected: false,
      wsReconciling: false,
      effectiveBlockedByCard: true,
      hasActiveDecisionAnswer: false,
      checkingStalled: false,
    });
    expect(p2.state).toBe('offline_reconciling');
    expect(p2.composerSlot).toBe('plain');
    expect(p2.overridesBranchNotice).toBe(true);

    // P3 decision_blocked 压过 stalled_checkable 与 delivering
    const p3 = arbitrateWorkbenchNotice({
      intents: [deliveringIntent, stalledIntent],
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: true,
      hasActiveDecisionAnswer: false,
      checkingStalled: false,
    });
    expect(p3.state).toBe('decision_blocked');
    expect(p3.composerSlot).toBe('plain');

    // P4 stalled_checkable（当已有在途拍板答复或无卡阻塞时）
    const p4 = arbitrateWorkbenchNotice({
      intents: [deliveringIntent, stalledIntent],
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: true,
      hasActiveDecisionAnswer: true,
      checkingStalled: true,
    });
    expect(p4.state).toBe('stalled_checkable');
    expect(p4.composerSlot).toBe('plain');
    expect(p4.stalledIntentIds).toEqual(['ci-stall']);
    expect(p4.checkingStalled).toBe(true);

    // P5 delivering：严禁占 ComposerNotice（composerSlot === 'none'），不压过 branchNotice
    const p5 = arbitrateWorkbenchNotice({
      intents: [deliveringIntent],
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
      hasActiveDecisionAnswer: false,
      checkingStalled: false,
    });
    expect(p5.state).toBe('delivering');
    expect(p5.composerSlot).toBe('none');
    expect(p5.overridesBranchNotice).toBe(false);
    expect(p5.deliveringCount).toBe(1);

    // P6 idle：静默零输出
    const p6 = arbitrateWorkbenchNotice({
      intents: [],
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
      hasActiveDecisionAnswer: false,
      checkingStalled: false,
    });
    expect(p6.state).toBe('idle');
    expect(p6.composerSlot).toBe('none');
  });

  it('契约 3 既有护栏回归：案例 A 新 user.say 触发队列对账；案例 B 队首【answer】放行卡片阻塞且锁卡', () => {
    const recordsA: MinimalRecordLike[] = [
      { id: 'r1', seq: 1, ts: 1000, kind: 'agent.say', agent_path: [], payload: { text: '已派发' } },
      {
        id: 'r2',
        seq: 2,
        ts: 2000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '停止监控，整理今天事务' },
      },
    ];
    const resA = reconcileCausalInvariant({
      records: recordsA,
      queueItems: [{ id: 'q-1', text: '停止监控，整理今天事务', created_at: 1500 }],
      optimisticIntents: [],
      hasPendingCard: false,
      lastObservedUserSeq: 0,
    });
    expect(resA.needsQueueReconcile).toBe(true);
    expect(resA.matchedQueueItemIds).toEqual(['q-1']);

    const recordsB: MinimalRecordLike[] = [
      {
        id: 'c1',
        seq: 1,
        ts: 1000,
        kind: 'tool.result',
        agent_path: [],
        payload: { status: 'ok', body: '{"frago_ui_component":"decision-card"}' },
      },
      { id: 'c2', seq: 2, ts: 1100, kind: 'agent.say', agent_path: [], payload: { text: '请拍板' } },
    ];
    const resB = reconcileCausalInvariant({
      records: recordsB,
      queueItems: [{ id: 'q-ans', text: '【answer】A · 先打样', created_at: 2000 }],
      optimisticIntents: [],
      hasPendingCard: true,
      lastObservedUserSeq: 0,
    });
    expect(resB.headIsCardAnswer).toBe(true);
    expect(resB.effectiveBlockedByCard).toBe(false);
    expect(resB.unansweredHostIds).toEqual(['c1', 'c2']);
    expect(resB.pendingDecisionAnswer).toEqual({ text: '【answer】A · 先打样', at: 2000 });
  });

  it('契约 4 evict_ledger_gc、32KB 裁剪禁区与超 30 场优先级分片', () => {
    const mk = (id: string, over: Partial<LedgerGcCandidate> = {}): LedgerGcCandidate => ({
      sessionId: id,
      dayKey: '2026-12-16',
      viewedDayKey: null,
      lastViewedAt: 1000,
      running: false,
      hasRunningWorker: false,
      needDecision: false,
      queueCount: 0,
      inboxCount: 0,
      hasDraftOrOptimistic: false,
      isActiveSession: false,
      hasRecordTail: true,
      tailBytes: 1024,
      ...over,
    });

    const plan = evictLedgerGc(
      [
        mk('old-normal', { dayKey: '2026-12-15' }),
        mk('old-need-decision', { dayKey: '2026-12-15', needDecision: true }),
        mk('old-draft', { dayKey: '2026-12-15', hasDraftOrOptimistic: true }),
        mk('old-viewed-today', { dayKey: '2026-12-10', viewedDayKey: '2026-12-16' }),
        mk('today-big-old', { lastViewedAt: 100, tailBytes: 20 * 1024 * 1024 }),
        mk('today-big-new', { lastViewedAt: 900, tailBytes: 15 * 1024 * 1024 }),
      ],
      {
        todayKey: '2026-12-16',
        maxSessions: LEDGER_MAX_SESSIONS,
        maxRecordTails: LEDGER_MAX_RECORD_TAILS,
        maxTailBytes: LEDGER_MAX_BYTES,
      }
    );
    expect(plan.deleteSessionIds).toEqual(['old-normal']);
    expect(plan.retentionBySession['old-need-decision']).toBe('pinned_active');
    expect(plan.retentionBySession['old-draft']).toBe('pinned_active');
    expect(plan.retentionBySession['old-viewed-today']).toBe('viewed_today');
    expect(plan.evictTailSessionIds).toEqual(['today-big-old']);

    const huge = 'X'.repeat(LEDGER_TOOL_RESULT_MAX_BYTES + 2048);
    const toolRec: MinimalRecordLike = {
      id: 't1',
      seq: 1,
      ts: 1,
      kind: 'tool.result',
      agent_path: [],
      payload: { body: huge },
    };
    const cardRec: MinimalRecordLike = {
      id: 'c1',
      seq: 2,
      ts: 2,
      kind: 'tool.result',
      agent_path: [],
      payload: { body: `{"frago_ui_component":"decision-card","pad":"${huge}"}` },
    };
    const userRec: MinimalRecordLike = {
      id: 'u1',
      seq: 3,
      ts: 3,
      kind: 'user.say',
      agent_path: [],
      payload: { text: huge },
    };
    expect(sanitizeRecordForCache(toolRec).payload._cache_truncated).toBe(true);
    expect(sanitizeRecordForCache(cardRec).payload._cache_truncated).toBeUndefined();
    expect(sanitizeRecordForCache(userRec).payload.text).toBe(huge);

    const cands = Array.from({ length: 35 }, (_, i) => ({
      sessionId: `s-${i}`,
      isActiveSession: i === 34,
      running: i === 20,
      hasRunningWorker: false,
      needDecision: i === 15,
      queueCount: 0,
      inboxCount: 0,
      hasOptimistic: false,
      lastViewedAt: i * 100,
    }));
    const batches = buildReconcileBatches(cands, RECONCILE_MAX_BATCH_SESSIONS);
    expect(batches).toHaveLength(2);
    expect(batches[0]).toHaveLength(30);
    expect(batches[1]).toHaveLength(5);
    expect(batches[0][0]).toBe('s-34');
  });

  it('PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1-FE：只读识别故障熔断阻断码且 queue_resume 意图不误匹配对话记录', () => {
    expect([...QUEUE_CIRCUIT_BREAKER_BLOCK_REASONS]).toEqual([
      'submit_view_drifted',
      'queue_retry_circuit_open',
    ]);
    expect(isQueueCircuitBreakerBlockReason('submit_view_drifted')).toBe(true);
    expect(isQueueCircuitBreakerBlockReason('queue_retry_circuit_open')).toBe(true);
    expect(isQueueCircuitBreakerBlockReason('queue_suspended')).toBe(false);
    expect(isQueueCircuitBreakerBlockReason(null)).toBe(false);
    expect(isQueueCircuitBreakerBlockReason(undefined)).toBe(false);

    const resumeIntent = mkIntent({
      clientIntentId: 'res-1',
      kind: 'queue_resume',
      text: '',
      baselineRecordMaxSeq: 1,
    });
    const res = reconcileCausalInvariant({
      records: [
        {
          id: 'u-2',
          seq: 2,
          ts: 20_000,
          kind: 'user.say',
          agent_path: [],
          payload: { text: '' },
        },
      ],
      queueItems: [],
      optimisticIntents: [resumeIntent],
      hasPendingCard: false,
      lastObservedUserSeq: 1,
      serverBootId: 'boot-1',
      abortEpoch: 0,
    });
    expect(res.matchedIntentIds).not.toContain('res-1');
  });

  it('PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1：列表与员工工位轻本体乐观态投影（活跃态、短收敛保护窗、新快照收敛与失败无条件撤回）', () => {
    const snapTs = 100_000;
    const submitTs = 105_000;
    const settledTs = 105_400;
    const baseSession = {
      session_id: 'sid-card',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: true,
      last_active_at: snapTs,
      last_reply_at: snapTs,
    };

    // 1. 活跃 decision_answer 意图 -> 立即投影为 running 且 need_decision: false
    const inFlightIntent = mkIntent({
      clientIntentId: 'dec-1',
      sessionId: 'sid-card',
      kind: 'decision_answer',
      lifecycleState: 'in_flight',
      createdAt: submitTs,
      updatedAt: submitTs,
    });
    expect(hasOptimisticRunningProjection([inFlightIntent], snapTs, submitTs + 200)).toBe(true);
    const projActive = projectSessionWithOptimistic(baseSession, [inFlightIntent], submitTs + 200);
    expect(projActive.status).toBe('running');
    expect(projActive.lifecycle_state).toBe('running');
    expect(projActive.need_decision).toBe(false);

    // 2. 刚 settled 且提交时间晚于旧快照 last_active_at（30s 收敛保护窗内）-> 保持运转中吸收 SWR 旧快照
    const settledIntent: OptimisticIntent = {
      ...inFlightIntent,
      lifecycleState: 'settled',
      updatedAt: settledTs,
    };
    expect(hasOptimisticRunningProjection([settledIntent], snapTs, settledTs + 5_000)).toBe(true);
    expect(
      getNextOptimisticProjectionExpiryMs({ 'sid-card': [settledIntent] }, settledTs + 5_000)
    ).toBe(OPTIMISTIC_LIST_SETTLE_GUARD_MS - 5_000);

    // 3. 后端新快照到达（last_active_at >= createdAt）-> 无条件撤回，完全以服务端真源为准
    const freshServerSnapshot = {
      ...baseSession,
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: false,
      waiting_reason: 'end_turn',
      last_active_at: submitTs + 100,
      last_reply_at: submitTs + 100,
    };
    const afterFresh = projectSessionWithOptimistic(
      freshServerSnapshot,
      [settledIntent],
      settledTs + 5_000
    );
    expect(afterFresh).toBe(freshServerSnapshot);
    expect(afterFresh.status).toBe('done');
    expect(afterFresh.need_decision).toBe(false);

    // 4. 超过 30s 收敛保护窗 -> 无条件撤回
    const afterExpiry = projectSessionWithOptimistic(
      baseSession,
      [settledIntent],
      settledTs + OPTIMISTIC_LIST_SETTLE_GUARD_MS + 1
    );
    expect(afterExpiry).toBe(baseSession);

    // 5. 意图失败（failed）或中止（superseded_or_aborted）-> 无条件撤回，保持待拍板真相
    const failedIntent: OptimisticIntent = {
      ...inFlightIntent,
      lifecycleState: 'failed',
      errorCode: 'server_unavailable',
      updatedAt: settledTs,
    };
    const afterFailed = projectSessionWithOptimistic(baseSession, [failedIntent], settledTs + 100);
    expect(afterFailed).toBe(baseSession);
    expect(afterFailed.need_decision).toBe(true);

    // 6. 列表投影无命中时严格原数组引用返回
    const list = [baseSession];
    expect(projectSessionsWithOptimistic(list, {}, submitTs)).toBe(list);

    // 7. L1 work_summary 乐观态投影：扣减 pending_decision_count，将 awaiting_decision 转为 running
    const summary = {
      activity_state: 'awaiting_decision' as const,
      active_task_count: 1,
      pending_decision_count: 1,
      total_session_count: 4,
      running_worker_count: 0,
      running_collab_count: 0,
      active_source_counts: { human: 1, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
      active_tasks: [
        {
          session_id: 'sid-card',
          title: '新建任务弹窗刷新修复',
          status: 'done',
          lifecycle_state: 'awaiting_input',
          need_decision: true,
          work_source: 'human' as const,
          work_source_label: '你安排的',
          running_worker_count: 0,
          running_collab_count: 0,
          last_active_at: snapTs,
        },
      ],
    };
    const projectedSummary = projectEmployeeWorkSummaryWithOptimistic(
      summary,
      { 'sid-card': [settledIntent] },
      { nowMs: settledTs + 1_000 }
    );
    expect(projectedSummary.activity_state).toBe('running');
    expect(projectedSummary.pending_decision_count).toBe(0);
    expect(projectedSummary.active_task_count).toBe(1);
    expect(projectedSummary.active_tasks[0].need_decision).toBe(false);
    expect(projectedSummary.active_tasks[0].status).toBe('running');

    // 提交失败时 work_summary 原引用返回（回退到 awaiting_decision）
    const revertedSummary = projectEmployeeWorkSummaryWithOptimistic(
      summary,
      { 'sid-card': [failedIntent] },
      { nowMs: settledTs + 1_000 }
    );
    expect(revertedSummary).toBe(summary);
  });
});

describe('v2.5.0 Gate 1 · DispatchRunProjection 只读投影、单调 dispatch_rev 水标与安全白名单', () => {
  it('校验 DispatchRunProjection 声明枚举与硬性剔除 env_list 等非白名单字段', () => {
    const dispProj = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'DispatchRunProjection',
    ) as
      | {
          allowed_dispatch_states?: string[];
          active_dispatch_states?: string[];
          terminal_dispatch_states?: string[];
          allowed_dispatch_kinds?: string[];
          allowed_dispatch_modes?: string[];
          allowed_model_sources?: string[];
          allowed_prompt_sources?: string[];
          allowed_execution_outcomes?: string[];
        }
      | undefined;

    expect(dispProj?.allowed_dispatch_states).toEqual([...DISPATCH_RUN_STATES]);
    expect(dispProj?.active_dispatch_states).toEqual([...ACTIVE_DISPATCH_RUN_STATES]);
    expect(dispProj?.terminal_dispatch_states).toEqual([...TERMINAL_DISPATCH_RUN_STATES]);
    expect(dispProj?.allowed_dispatch_kinds).toEqual([...DISPATCH_KINDS]);
    expect(dispProj?.allowed_dispatch_modes).toEqual([...DISPATCH_MODES]);
    expect(dispProj?.allowed_model_sources).toEqual([...DISPATCH_MODEL_SOURCES]);
    expect(dispProj?.allowed_prompt_sources).toEqual([...DISPATCH_PROMPT_SOURCES]);
    expect(dispProj?.allowed_execution_outcomes).toEqual([...DISPATCH_EXECUTION_OUTCOMES]);

    const sanitized = sanitizeDispatchRunProjection({
      job_id: 'disp-7a3e91c4',
      caller_session_id: 'parent-1',
      target_session_id: 'child-1',
      session_jump_ready: true,
      kind: 'employee',
      mode: 'ask',
      employee_id: 'frago-developer',
      harness: 'agy',
      model: 'gemini-4-hydrogen-xhigh',
      model_source: 'role_default',
      prompt_source: 'file',
      prompt_file: '/Users/frago/.frago/data/task-01.md',
      user_prompt: '只读审计后端派发账本',
      task_summary: '审计后端派发账本',
      expects_callback: true,
      state: 'awaiting_child_decision',
      awaiting_callback: true,
      env_list: ['OPENAI_API_KEY=sk-secret-never-leak'],
      raw_secret: 'SHOULD_NOT_EXIST',
    });

    expect(sanitized).not.toBeNull();
    expect('env_list' in (sanitized as unknown as Record<string, unknown>)).toBe(false);
    expect('raw_secret' in (sanitized as unknown as Record<string, unknown>)).toBe(false);
    expect(sanitized?.state).toBe('awaiting_child_decision');
    expect(sanitized?.awaiting_callback).toBe(true);
    expect(sanitized?.session_jump_ready).toBe(true);
  });

  it('applyAuthoritativeDelta 强制单调 dispatch_rev 防倒退、boot_id 重置与跨会话隔离', () => {
    const wm0 = { ...emptyWatermark(), serverBootId: 'boot-1', dispatchRev: 0 };

    const afterRev5 = applyAuthoritativeDelta(wm0, [], {
      targetSessionId: 'parent-1',
      serverBootId: 'boot-1',
      nowMs: 1000,
      dispatches: {
        dispatchRev: 5,
        items: [
          {
            job_id: 'disp-1',
            caller_session_id: 'parent-1',
            target_session_id: 'child-1',
            session_jump_ready: true,
            kind: 'employee',
            mode: 'ask',
            harness: 'agy',
            state: 'running',
            awaiting_callback: true,
          },
          {
            job_id: 'disp-foreign',
            caller_session_id: 'parent-OTHER',
            target_session_id: 'child-foreign',
            session_jump_ready: true,
            kind: 'worker',
            mode: 'new',
            harness: 'codex',
            state: 'running',
            awaiting_callback: true,
          },
        ],
      },
    });

    expect(afterRev5.acceptedSlices).toContain('dispatches');
    expect(afterRev5.watermark.dispatchRev).toBe(5);
    expect(afterRev5.rejectedForeignDispatchCount).toBe(1);
    expect(afterRev5.dispatches?.items.map((i) => i.job_id)).toEqual(['disp-1']);
    expect(afterRev5.dispatches?.active_count).toBe(1);

    // 迟到旧版本 rev=3 被拒绝
    const staleRev3 = applyAuthoritativeDelta(afterRev5.watermark, [], {
      targetSessionId: 'parent-1',
      serverBootId: 'boot-1',
      nowMs: 1200,
      dispatches: {
        dispatchRev: 3,
        items: [],
      },
    });
    expect(staleRev3.rejectedSlices).toContain('dispatches');
    expect(staleRev3.dispatches).toBeUndefined();
    expect(staleRev3.watermark.dispatchRev).toBe(5);

    // server_boot_id 变更重置水标并接纳 rev=1
    const afterBootReset = applyAuthoritativeDelta(afterRev5.watermark, [], {
      targetSessionId: 'parent-1',
      serverBootId: 'boot-2',
      nowMs: 2000,
      dispatches: {
        dispatchRev: 1,
        items: [],
      },
    });
    expect(afterBootReset.bootReset).toBe(true);
    expect(afterBootReset.acceptedSlices).toContain('dispatches');
    expect(afterBootReset.watermark.dispatchRev).toBe(1);
    expect(afterBootReset.dispatches?.active_count).toBe(0);
  });

  it('partitionActiveDispatches 严格按 等拍板 -> 卡滞 -> 运行中 -> 待并入 分组并排除终态', () => {
    const norm = normalizeSessionDispatchesProjection(
      {
        dispatch_rev: 8,
        items: [
          { job_id: 'd-run', caller_session_id: 'p1', state: 'running', awaiting_callback: true },
          { job_id: 'd-stall', caller_session_id: 'p1', state: 'stalled', awaiting_callback: true },
          {
            job_id: 'd-dec',
            caller_session_id: 'p1',
            state: 'awaiting_child_decision',
            awaiting_callback: true,
          },
          {
            job_id: 'd-rcpt',
            caller_session_id: 'p1',
            state: 'awaiting_callback_delivery',
            awaiting_callback: true,
          },
          {
            job_id: 'd-done',
            caller_session_id: 'p1',
            state: 'callback_delivered',
            awaiting_callback: false,
          },
          {
            job_id: 'd-cancel',
            caller_session_id: 'p1',
            state: 'cancelled',
            awaiting_callback: false,
          },
        ],
      },
      'p1'
    );
    expect(norm.projection.active_count).toBe(4);
    expect(norm.projection.awaiting_decision_count).toBe(1);
    expect(norm.projection.stalled_count).toBe(1);
    expect(norm.projection.awaiting_delivery_count).toBe(1);

    const grouped = partitionActiveDispatches(norm.projection.items);
    expect(grouped.attention.map((i) => i.job_id)).toEqual(['d-dec', 'd-stall']);
    expect(grouped.running.map((i) => i.job_id)).toEqual(['d-run']);
    expect(grouped.awaitingDelivery.map((i) => i.job_id)).toEqual(['d-rcpt']);
  });
});

describe('Gate 1–3：ChannelSessionRolloverProjection（事项 B 消息通道换代与桌面交接正向排布）', () => {
  it('本体契约精确登记 4 个只读字段与 3 个受控换代枚举值', () => {
    const chProj = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'ChannelSessionRolloverProjection'
    ) as
      | {
          projection_fields?: string[];
          allowed_rollover_kinds?: string[];
        }
      | undefined;
    expect(chProj?.projection_fields).toEqual([
      'channel_conv_key',
      'channel_generation',
      'channel_rollover_kind',
      'channel_rollover_reason',
    ]);
    expect(chProj?.allowed_rollover_kinds).toEqual([...CHANNEL_ROLLOVER_KINDS]);
    expect(normalizeChannelRolloverKind('auto')).toBe('auto');
    expect(normalizeChannelRolloverKind('MANUAL_NEW')).toBe('manual_new');
    expect(normalizeChannelRolloverKind('invalid')).toBeNull();
    expect(normalizeChannelRolloverReason('context_watermark')).toBe('context_watermark');
    expect(normalizeChannelRolloverReason('中文文案不允许透传')).toBeNull();
  });

  it('groupChannelConversations 严格按 channel_conv_key 归组并按代次倒序，隔离同员工多对话与非渠道会话', () => {
    const items = [
      {
        session_id: 'desktop-1',
        origin: 'web',
        work_source: 'human',
        created_at: 1000,
        last_active_at: 1000,
        last_reply_at: 1000,
        parent_session_id: null,
      },
      {
        session_id: 'stock-g1',
        origin: 'channel',
        work_source: 'channel',
        created_at: 100,
        last_active_at: 110,
        last_reply_at: 110,
        parent_session_id: null,
        channel_conv_key: 'feishu:bot1:oc_stock',
        channel_generation: 1,
      },
      {
        session_id: 'stock-g3',
        origin: 'channel',
        work_source: 'channel',
        created_at: 300,
        last_active_at: 350,
        last_reply_at: 350,
        parent_session_id: 'stock-g2',
        channel_conv_key: 'feishu:bot1:oc_stock',
        channel_generation: 3,
      },
      {
        session_id: 'stock-g2',
        origin: 'channel',
        work_source: 'channel',
        created_at: 200,
        last_active_at: 210,
        last_reply_at: 210,
        parent_session_id: 'stock-g1',
        channel_conv_key: 'feishu:bot1:oc_stock',
        channel_generation: 2,
      },
      {
        session_id: 'pa-g1',
        origin: 'channel',
        work_source: 'channel',
        created_at: 250,
        last_active_at: 260,
        last_reply_at: 260,
        parent_session_id: null,
        channel_conv_key: 'feishu:bot2:oc_pa',
        channel_generation: 1,
      },
    ];
    expect(isChannelSessionProjection(items[0])).toBe(false);
    expect(isChannelSessionProjection(items[1])).toBe(true);

    const groups = groupChannelConversations(items);
    expect(groups).toHaveLength(2);
    expect(groups[0].convKey).toBe('feishu:bot1:oc_stock');
    expect(groups[0].latest.session_id).toBe('stock-g3');
    expect(groups[0].prevs.map((s) => s.session_id)).toEqual(['stock-g2', 'stock-g1']);
    expect(groups[0].totalGenerations).toBe(3);
    expect(groups[1].convKey).toBe('feishu:bot2:oc_pa');
    expect(groups[1].latest.session_id).toBe('pa-g1');
  });

  it('buildDesktopHandoffLayout 把最新接棒放顶层主卡、已交棒前代挂在下方，且不拖出跨来源渠道父会话', () => {
    const desktop = [
      {
        session_id: 'd3',
        origin: 'human',
        title: '重构 #3',
        created_at: 300,
        last_active_at: 300,
        last_reply_at: 300,
        parent_session_id: 'd2',
        relation: { kind: 'handoff', closed: false },
      },
      {
        session_id: 'd2',
        origin: 'human',
        title: '重构 #2',
        created_at: 200,
        last_active_at: 200,
        last_reply_at: 200,
        parent_session_id: 'd1',
        relation: { kind: 'handoff', closed: false },
      },
      {
        session_id: 'd1',
        origin: 'human',
        title: '重构 #1',
        created_at: 100,
        last_active_at: 100,
        last_reply_at: 100,
        parent_session_id: null,
        relation: null,
      },
      {
        session_id: 'cross-desk',
        origin: 'terminal',
        title: '桌面手动接手飞书会话',
        created_at: 400,
        last_active_at: 400,
        last_reply_at: 400,
        parent_session_id: 'feishu-g5',
        relation: { kind: 'handoff', closed: false },
      },
    ];
    const layout = buildDesktopHandoffLayout(desktop, new Map());
    expect(layout.supersededBelowOf.get('d3')?.map((s) => s.session_id)).toEqual(['d2', 'd1']);
    expect(layout.supersededIds.has('d3')).toBe(false);
    expect(layout.supersededIds.has('d2')).toBe(true);
    expect(layout.supersededIds.has('d1')).toBe(true);
    expect(layout.supersededIds.has('cross-desk')).toBe(false);
    expect(layout.supersededBelowOf.get('cross-desk')).toBeUndefined();
  });

  it('PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2：右侧待确认决策公共区只读投影（排除 current、去重、最老前三排序、递补与空态收起）', () => {
    const items = [
      {
        proposal_id: 'session:s-4',
        source: 'session',
        status: 'pending',
        session_id: 's-4',
        title: '第四老问题',
        card_created_at: 1_798_500_400,
        card_record_id: 'rec-4',
        is_navigable_session: true,
      },
      {
        proposal_id: 'session:s-1',
        source: 'session',
        status: 'pending',
        session_id: 's-1',
        title: '最老问题',
        card_created_at: 1_798_500_100,
        card_record_id: 'rec-1',
        is_navigable_session: true,
      },
      {
        proposal_id: 'dec_dup_channel',
        source: 'channel_card',
        status: 'pending',
        session_id: 's-1',
        title: '同会话更晚的重复渠道卡（应去重丢弃）',
        card_created_at: 1_798_500_150,
        card_record_id: 'rec-1b',
        is_navigable_session: true,
      },
      {
        proposal_id: 'session:s-cur',
        source: 'session',
        status: 'pending',
        session_id: 's-cur',
        title: '当前会话待拍板',
        card_created_at: 1_798_500_050,
        card_record_id: 'rec-cur',
        is_navigable_session: true,
      },
      {
        proposal_id: 'session:s-3',
        source: 'session',
        status: 'pending',
        session_id: 's-3',
        title: '第三老问题',
        card_created_at: 1_798_500_300,
        card_record_id: 'rec-3',
        is_navigable_session: true,
      },
      {
        proposal_id: 'session:s-2',
        source: 'session',
        status: 'pending',
        session_id: 's-2',
        title: '第二老问题',
        card_created_at: 1_798_500_200,
        card_record_id: 'rec-2',
        is_navigable_session: true,
      },
      {
        proposal_id: 'dec_sched',
        source: 'schedule',
        status: 'pending',
        session_id: 's-sched',
        title: '定时提案不应入公共区',
        card_created_at: 1_798_500_010,
        is_navigable_session: false,
      },
      {
        proposal_id: 'session:s-snoozed',
        source: 'session',
        status: 'snoozed',
        session_id: 's-snoozed',
        title: '已搁置不应入公共区',
        card_created_at: 1_798_500_020,
        is_navigable_session: true,
      },
    ];

    // 1. 排除 currentSessionId 后其余 4 条 -> 严格最老升序截取前 3，overflowCount = 1
    const overflow = projectRightAsidePendingDecisions(items, { currentSessionId: 's-cur' });
    expect(overflow.totalGlobalPending).toBe(5);
    expect(overflow.totalOthers).toBe(4);
    expect(overflow.overflowCount).toBe(1);
    expect(overflow.visibleItems.map((i) => i.session_id)).toEqual(['s-1', 's-2', 's-3']);

    // 2. s-1 本地即时消退后，s-4 自动递补进前 3 且无溢出
    const afterClear = projectRightAsidePendingDecisions(items, {
      currentSessionId: 's-cur',
      isItemCleared: (item) => item.session_id === 's-1',
    });
    expect(afterClear.totalOthers).toBe(3);
    expect(afterClear.overflowCount).toBe(0);
    expect(afterClear.visibleItems.map((i) => i.session_id)).toEqual(['s-2', 's-3', 's-4']);

    // 3. 总 3 含 current -> 仅列其余 2 条
    const total3 = projectRightAsidePendingDecisions(
      items.filter((i) => ['s-cur', 's-1', 's-2'].includes(i.session_id ?? '')),
      { currentSessionId: 's-cur' },
    );
    expect(total3.totalGlobalPending).toBe(3);
    expect(total3.totalOthers).toBe(2);
    expect(total3.overflowCount).toBe(0);
    expect(total3.visibleItems.map((i) => i.session_id)).toEqual(['s-1', 's-2']);

    // 4. 仅 current 有卡 -> totalOthers = 0，整块隐藏
    const onlyCurrent = projectRightAsidePendingDecisions(
      items.filter((i) => i.session_id === 's-cur'),
      { currentSessionId: 's-cur' },
    );
    expect(onlyCurrent.totalGlobalPending).toBe(1);
    expect(onlyCurrent.totalOthers).toBe(0);
    expect(onlyCurrent.visibleItems).toEqual([]);
  });

  it('PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2：全站统一实时状态投影（runtime 鲜活切片、full_tail 流内已答硬护栏与卡片锚定防 30s 回弹）', () => {
    const cardTsMs = 1_798_518_000_000;
    const replyTsMs = cardTsMs + 10_000;
    const staleSession: {
      session_id: string;
      status: string;
      running?: boolean;
      lifecycle_state: string;
      need_decision: boolean;
      last_active_at: number;
      last_reply_at: number;
    } = {
      session_id: 'sid-stuck',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: true,
      last_active_at: cardTsMs,
      last_reply_at: cardTsMs,
    };

    // 1. 消费 session_updated / reconcile 实时 runtime 切片 -> 立即压制陈旧 need_decision 并投影 running
    const byRuntime = projectSessionWithRealtimeOverlay(
      staleSession,
      {
        runtime: {
          running: true,
          needDecision: false,
          status: 'running',
          realtimeUpdatedAtMs: replyTsMs,
        },
      },
      replyTsMs + 2_000,
    );
    expect(byRuntime.status).toBe('running');
    expect(byRuntime.running).toBe(true);
    expect(byRuntime.need_decision).toBe(false);

    // 2. L3 完整尾页（full_tail）流内已答硬护栏：即便列表快照滞留 need_decision: true，流内已答强制压制
    const fullTailRecords: MinimalRecordLike[] = [
      {
        id: 'card-rec-1',
        session_id: 'sid-stuck',
        seq: 46,
        ts: cardTsMs,
        kind: 'agent.say',
        agent_path: [],
        payload: {
          text: '请拍板：\n```answer-needed-by-human\ntype: single-choice\nquestion: 继续？\n```',
        },
      },
      {
        id: 'user-rec-2',
        session_id: 'sid-stuck',
        seq: 47,
        ts: replyTsMs,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '【answer】A · 继续 —— 推进阶段二' },
      },
    ];
    const evalFull = evaluateTrailingDecisionCardState(fullTailRecords, 'full_tail');
    expect(evalFull.trustworthy).toBe(true);
    expect(evalFull.hasTrailingUnansweredCard).toBe(false);
    expect(evalFull.answeredAfterCard).toBe(true);
    expect(evalFull.answeredCardRecordIds).toEqual(['card-rec-1']);

    // 非 full_tail（如 partial_probe）不误触发硬护栏
    const evalProbe = evaluateTrailingDecisionCardState(fullTailRecords, 'partial_probe');
    expect(evalProbe.trustworthy).toBe(false);

    const byFullTail = projectSessionWithRealtimeOverlay(
      staleSession,
      {
        records: { items: fullTailRecords, loaded: true, windowKind: 'full_tail' },
      },
      replyTsMs + 60_000,
    );
    expect(byFullTail.need_decision).toBe(false);

    // 3. 锚定卡片的 settled decision_answer 意图：
    //    - 即使 USER_INPUT 推高了 last_active_at (>= submittedAt) 且超过 30s（如 45s），同一张旧卡不回弹；
    //    - 一旦后端发出新一轮更晚的卡片（新 recordId 且更晚 card_created_at），立刻放行绝不误消。
    const settledCardIntent = mkIntent({
      clientIntentId: 'dec-anchor-1',
      sessionId: 'sid-stuck',
      kind: 'decision_answer',
      recordId: 'card-rec-1',
      lifecycleState: 'settled',
      createdAt: replyTsMs,
      updatedAt: replyTsMs + 500,
    });
    const oldCardItem = {
      proposal_id: 'session:sid-stuck',
      session_id: 'sid-stuck',
      status: 'pending',
      card_record_id: 'card-rec-1',
      card_created_at: cardTsMs / 1000,
    };
    const bumpedRawSession = {
      ...staleSession,
      last_active_at: replyTsMs + 2_000,
    };
    expect(
      isDecisionItemClearedByOverlay(
        oldCardItem,
        { optimistic: [settledCardIntent] },
        bumpedRawSession,
        replyTsMs + 45_000,
      ),
    ).toBe(true);
    // 超过 180s 安全上限后自动释放
    expect(
      isDecisionItemClearedByOverlay(
        oldCardItem,
        { optimistic: [settledCardIntent] },
        bumpedRawSession,
        replyTsMs + OPTIMISTIC_ANSWERED_CARD_GUARD_MS + 2_000,
      ),
    ).toBe(false);

    // 新一轮新卡（card_created_at > replyTsMs）立即展示不被误消
    const newerCardItem = {
      proposal_id: 'session:sid-stuck',
      session_id: 'sid-stuck',
      status: 'pending',
      card_record_id: 'card-rec-99',
      card_created_at: (replyTsMs + 12_000) / 1000,
    };
    expect(
      isDecisionItemClearedByOverlay(
        newerCardItem,
        { optimistic: [settledCardIntent] },
        bumpedRawSession,
        replyTsMs + 15_000,
      ),
    ).toBe(false);

    // 批量投影无命中时保持原引用不变
    const list = [staleSession];
    expect(projectSessionsWithRealtimeOverlay(list, {}, replyTsMs)).toBe(list);
  });
});

describe('v2.9.0 Gate 1 & Gate 3: Top-1/Top-2 readonly projections and anti-regression invariants', () => {
  it('registers all 4 new readonly projections with matching controlled enums and watermarks', () => {
    const livenessSchema = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'SessionLivenessProjection'
    ) as { allowed_liveness_tiers?: string[]; allowed_stalled_reason_codes?: string[] } | undefined;
    expect(livenessSchema?.allowed_liveness_tiers).toEqual([...SESSION_LIVENESS_TIERS]);
    expect(livenessSchema?.allowed_stalled_reason_codes).toEqual([...STALLED_REASON_CODES]);

    const indexSchema = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'SessionIndexHealthProjection'
    ) as
      | {
          watermark_fields?: string[];
          allowed_statuses?: string[];
          allowed_reason_codes?: string[];
        }
      | undefined;
    expect(indexSchema?.watermark_fields).toEqual(['server_boot_id', 'sync_rev']);
    expect(indexSchema?.allowed_statuses).toEqual([...SESSION_INDEX_HEALTH_STATUSES]);
    expect(indexSchema?.allowed_reason_codes).toEqual([...SESSION_INDEX_HEALTH_REASON_CODES]);

    const proxySchema = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'ProxyPathAdvisoryProjection'
    ) as
      | {
          watermark_fields?: string[];
          allowed_statuses?: string[];
          allowed_severities?: string[];
          allowed_reason_codes?: string[];
          allowed_check_statuses?: string[];
          allowed_migration_step_codes?: string[];
        }
      | undefined;
    expect(proxySchema?.watermark_fields).toEqual(['server_boot_id', 'advisory_rev']);
    expect(proxySchema?.allowed_statuses).toEqual([...PROXY_ADVISORY_STATUSES]);
    expect(proxySchema?.allowed_severities).toEqual([...PROXY_ADVISORY_SEVERITIES]);
    expect(proxySchema?.allowed_reason_codes).toEqual([...PROXY_ADVISORY_REASON_CODES]);
    expect(proxySchema?.allowed_check_statuses).toEqual([...PROXY_ADVISORY_CHECK_STATUSES]);
    expect(proxySchema?.allowed_migration_step_codes).toEqual([
      ...PROXY_ADVISORY_MIGRATION_STEP_CODES,
    ]);

    const guardSchema = CLIENT_ONTOLOGY_SCHEMA.readonly_surface_projections.find(
      (p) => p.projection_id === 'RecordGuardBlockProjection'
    ) as
      | {
          allowed_categories?: string[];
          allowed_action_summary_codes?: string[];
          allowed_guidance_codes?: string[];
          allowed_target_kinds?: string[];
        }
      | undefined;
    expect(guardSchema?.allowed_categories).toEqual([...GUARD_BLOCK_CATEGORIES]);
    expect(guardSchema?.allowed_action_summary_codes).toEqual([...GUARD_ACTION_SUMMARY_CODES]);
    expect(guardSchema?.allowed_guidance_codes).toEqual([...GUARD_GUIDANCE_CODES]);
    expect(guardSchema?.allowed_target_kinds).toEqual([...GUARD_TARGET_KINDS]);
  });

  it('SessionLivenessProjection excludes suspect_stalled and placeholder handles from running unless local optimistic intent overrides', () => {
    const stalled = {
      session_id: 's-stalled',
      status: 'running',
      running: true,
      lifecycle_state: 'running',
      liveness_tier: 'suspect_stalled' as const,
      stalled_reason_code: 'no_live_process' as const,
      can_reconcile_close: true,
    };
    expect(isSessionSuspectStalled(stalled)).toBe(true);
    expect(canReconcileStalledSession(stalled)).toBe(true);
    expect(isSessionRunningProjection(stalled)).toBe(false);
    // Local immediate user send overrides suspect_stalled until backend confirms
    expect(isSessionRunningProjection({ ...stalled, sending: true })).toBe(true);

    const placeholder = {
      session_id: 's-placeholder',
      status: 'running',
      running: true,
      is_placeholder_handle: true,
    };
    expect(isSessionPlaceholderHandle(placeholder)).toBe(true);
    expect(isSessionRunningProjection(placeholder)).toBe(false);

    // Legacy backend omitting liveness_tier degrades safely
    expect(isSessionSuspectStalled({ liveness_tier: undefined })).toBe(false);
    expect(isSessionPlaceholderHandle({ is_placeholder_handle: undefined })).toBe(false);

    // Optimistic outbound intent upgrades suspect_stalled session cleanly
    const projected = projectSessionWithOptimistic(
      { ...stalled, last_active_at: 5_000 },
      [mkIntent({ sessionId: 's-stalled', createdAt: 10_000 })],
      12_000
    );
    expect(projected.liveness_tier).toBe('active_running');
    expect(isSessionRunningProjection(projected)).toBe(true);

    // Employee work_summary strips suspect_stalled tasks defensively
    const empSummary = projectEmployeeWorkSummaryWithOptimistic(
      {
        activity_state: 'running',
        active_task_count: 1,
        pending_decision_count: 0,
        total_session_count: 3,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 1, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [
          {
            session_id: 's-stalled',
            title: 'Stale zombie',
            status: 'running',
            lifecycle_state: 'running',
            need_decision: false,
            work_source: 'human',
            work_source_label: '',
            running_worker_count: 0,
            running_collab_count: 0,
            last_active_at: 5_000,
            liveness_tier: 'suspect_stalled',
          },
        ],
      },
      {},
      { nowMs: 12_000 }
    );
    expect(empSummary.active_tasks).toHaveLength(0);
    expect(empSummary.active_task_count).toBe(0);
    expect(empSummary.activity_state).toBe('recent_active');
  });

  it('SessionIndexHealthProjection enforces monotonic (server_boot_id, sync_rev) watermark and silent healthy null', () => {
    expect(projectSessionIndexHealth(null)).toBeNull();
    expect(projectSessionIndexHealth({ status: 'healthy', sync_rev: 10 })).toBeNull();

    const lagging = normalizeSessionIndexHealthSnapshot({
      server_boot_id: 'boot-1',
      sync_rev: 42,
      status: 'lagging',
      reason_code: 'index.lagging',
      lag_seconds: 417564,
      last_indexed_at: '2026-12-24T13:02:14+08:00',
      missing_session_estimate: 733,
      ledger_cursor_lagging: true,
      ledger_unclaimed_ratio_pct: 80.9,
      stalled_total_count: 285,
      can_trigger_sync: true,
    });
    expect(lagging).not.toBeNull();
    expect(projectSessionIndexHealth(lagging)?.stalled_total_count).toBe(285);

    const d1 = acceptMonotonicReadonlySnapshot(null, null, {
      serverBootId: lagging!.server_boot_id,
      rev: lagging!.sync_rev,
      payload: lagging,
    });
    expect(d1.accepted).toBe(true);

    // Out-of-order lower sync_rev under same server_boot_id is rejected
    const dStale = acceptMonotonicReadonlySnapshot(d1.watermark, d1.payload, {
      serverBootId: 'boot-1',
      rev: 41,
      payload: normalizeSessionIndexHealthSnapshot({ status: 'healthy', sync_rev: 41 }),
    });
    expect(dStale.accepted).toBe(false);
    expect(dStale.reason).toBe('stale_rev');

    // New server_boot_id resets cleanly
    const dReset = acceptMonotonicReadonlySnapshot(d1.watermark, d1.payload, {
      serverBootId: 'boot-2',
      rev: 1,
      payload: normalizeSessionIndexHealthSnapshot({ status: 'healthy', sync_rev: 1 }),
    });
    expect(dReset.accepted).toBe(true);
    expect(dReset.bootReset).toBe(true);
    expect(projectSessionIndexHealth(dReset.payload)).toBeNull();
  });

  it('ProxyPathAdvisoryProjection enforces monotonic watermark, secondary host masking, and urgent/expired nav badge rule', () => {
    expect(projectProxyPathAdvisory(null)).toBeNull();
    expect(projectProxyPathAdvisory({ status: 'ok', severity: 'none' })).toBeNull();

    const urgent = normalizeProxyPathAdvisorySnapshot({
      server_boot_id: 'boot-1',
      advisory_rev: 5,
      status: 'expiring_soon',
      severity: 'urgent',
      reason_code: 'proxy.pathChangeUrgent',
      cutoff_date: '2027-01-05',
      days_remaining: 7,
      checked_at: '2026-12-29T11:00:00+08:00',
      affected_connections: [
        {
          profile_id: 'proxy-8080',
          profile_name: 'Local Proxy',
          host_masked: 'https://user:secret@127.0.0.1:8080/v1?api_key=sk-LEAKEDSECRET1234567890',
          bound_roles: ['worker'],
          check_status: 'legacy_path',
        },
      ],
      migration_step_codes: [
        'verify_guard_active',
        'switch_proxy_path_and_rotate',
        'recheck_probe_clear',
      ],
    });
    expect(urgent).not.toBeNull();
    expect(urgent?.affected_connections[0].host_masked).toBe('127.0.0.1:8080/v1');
    expect(urgent?.affected_connections[0].host_masked).not.toContain('sk-LEAKEDSECRET');
    expect(shouldShowSettingsProxyBadge(urgent)).toBe(true);
    expect(shouldShowSettingsProxyBadge({ status: 'expiring_soon', severity: 'advisory' })).toBe(
      false
    );
    expect(shouldShowSettingsProxyBadge({ status: 'expired', severity: 'expired' })).toBe(true);

    const d1 = acceptMonotonicReadonlySnapshot(null, null, {
      serverBootId: urgent!.server_boot_id,
      rev: urgent!.advisory_rev,
      payload: urgent,
    });
    const dStale = acceptMonotonicReadonlySnapshot(d1.watermark, d1.payload, {
      serverBootId: 'boot-1',
      rev: 4,
      payload: normalizeProxyPathAdvisorySnapshot({ status: 'ok', severity: 'none', advisory_rev: 4 }),
    });
    expect(dStale.accepted).toBe(false);
  });

  it('RecordGuardBlockProjection never regex-guesses prose and forces anti-echo locks for secret_leak_guard', () => {
    // Plain English error prose without structured guard_block MUST return null
    expect(
      projectGuardBlock({
        body: 'ERROR: blocked by PreToolUse secret leak guard',
        status: 'denied',
      })
    ).toBeNull();
    expect(hasGuardBlockProjection({ body: 'Permission denied by hook' })).toBe(false);

    // Even if backend payload mistakenly sets can_expand_raw=true / hide_call_args=false,
    // secret_leak_guard unconditionally locks both on the client side.
    const secretGuard = projectGuardBlock({
      guard_block: {
        category: 'secret_leak_guard',
        action_summary_code: 'print_env_secret',
        guidance_code: 'avoid_secret_dump',
        target_kind: 'env',
        rule_code: 'builtin-bash-secret-env-dump-deny',
        can_expand_raw: true,
        hide_call_args: false,
      },
    });
    expect(secretGuard).toEqual({
      category: 'secret_leak_guard',
      action_summary_code: 'print_env_secret',
      guidance_code: 'avoid_secret_dump',
      target_kind: 'env',
      rule_code: 'builtin-bash-secret-env-dump-deny',
      can_expand_raw: false,
      hide_call_args: true,
    });
    expect(shouldHideGuardRaw(secretGuard)).toBe(true);
    expect(shouldHideGuardCallArgs(secretGuard)).toBe(true);
  });

  it('cross-stream merge guard: projectSessionWithRealtimeOverlay & employee work_summary honor suspect_stalled unless explicit optimistic intent overrides', () => {
    const stalled = {
      session_id: 's-stalled-overlay',
      status: 'running',
      running: true,
      lifecycle_state: 'running',
      need_decision: false,
      last_active_at: 5_000,
      liveness_tier: 'suspect_stalled' as const,
    };

    // Realtime runtime slice alone does NOT override suspect_stalled liveness_tier
    const runtimeOnly = projectSessionWithRealtimeOverlay(
      stalled,
      {
        runtime: { running: true, needDecision: false, status: 'running', realtimeUpdatedAtMs: 8_000 },
      },
      10_000
    );
    expect(runtimeOnly.liveness_tier).toBe('suspect_stalled');
    expect(isSessionRunningProjection(runtimeOnly)).toBe(false);

    // Explicit local in-flight intent temporarily upgrades suspect_stalled to active_running
    const withOptimistic = projectSessionWithRealtimeOverlay(
      stalled,
      {
        optimistic: [mkIntent({ sessionId: 's-stalled-overlay', createdAt: 9_000 })],
      },
      10_000
    );
    expect(withOptimistic.liveness_tier).toBe('active_running');
    expect(isSessionRunningProjection(withOptimistic)).toBe(true);

    // Employee work_summary with overlaysBySessionId drops non-overridden suspect_stalled tasks
    // while preserving realtime overlay clearing on healthy pending-decision tasks
    const summary = projectEmployeeWorkSummaryWithOptimistic(
      {
        activity_state: 'awaiting_decision',
        active_task_count: 2,
        pending_decision_count: 1,
        total_session_count: 4,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 2, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [
          {
            session_id: 's-stalled-overlay',
            title: 'Stalled task',
            status: 'running',
            lifecycle_state: 'running',
            need_decision: false,
            work_source: 'human',
            work_source_label: '',
            running_worker_count: 0,
            running_collab_count: 0,
            last_active_at: 5_000,
            liveness_tier: 'suspect_stalled',
          },
          {
            session_id: 's-healthy-dec',
            title: 'Healthy pending task',
            status: 'done',
            lifecycle_state: 'awaiting_input',
            need_decision: true,
            work_source: 'human',
            work_source_label: '',
            running_worker_count: 0,
            running_collab_count: 0,
            last_active_at: 5_000,
          },
        ],
      },
      {},
      {
        overlaysBySessionId: {
          's-healthy-dec': {
            runtime: {
              running: true,
              needDecision: false,
              status: 'running',
              realtimeUpdatedAtMs: 8_000,
            },
          },
        },
        nowMs: 10_000,
      }
    );
    expect(summary.active_tasks.map((t) => t.session_id)).toEqual(['s-healthy-dec']);
    expect(summary.active_tasks[0].status).toBe('running');
    expect(summary.active_tasks[0].need_decision).toBe(false);
    expect(summary.pending_decision_count).toBe(0);
    expect(summary.active_task_count).toBe(1);
    expect(summary.activity_state).toBe('running');
  });
});
