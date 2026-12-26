/**
 * ModelEfficiencySettings & SettingsPage (#/settings/models) comprehensive boundary tests.
 *
 * Covers all frozen-contract boundary paths:
 * 1) 首屏加载态 (loading skeleton, no zero-config flash)
 * 2) 零配置空态 (never_probed + 0 subscriptions + 0 profiles)
 * 3) 全部未订阅态 (all external harnesses unsubscribed, 0 ready models)
 * 4) 正常全景 + 4 大区块交互 (receipt expand, 4-dim row expand, filter/sort, Zone D -> Zone B sync)
 * 5) 单行超时局部重试 (single-row timeout retry does not disrupt other healthy rows)
 * 6) 慢 HTTP 回包被单调水标拦截不覆盖新 WS 推送 (+ server_boot_id reset)
 * 7) 手动刷新防重入 + 刷新失败 SWR 保留旧快照
 * 8) 未订阅 / 缺密钥 / 退役 workbuddy / ASR 非对话通道硬隔离
 * 9) API Key 双层脱敏兜底 (DOM & endpoint host never leak plaintext secrets)
 * 10) SettingsPage 左侧独立一级 Tab「模型与效能比」与深链直达 (#/settings/models & #/settings?tab=models)
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '../../../i18n';
import i18n from '../../../i18n';
import type {
  ConnectionsResponse,
  HarnessSubscriptionsResponse,
  ModelRankingsResponse,
  ModelRankingStatusResponse,
} from '@/types/api';
import type { WebSocketMessage } from '@/api/websocket';
import { MessageType } from '@/api/websocket';
import ModelEfficiencySettings from '../ModelEfficiencySettings';
import SettingsPage from '../SettingsPage';
import { useHashRoute } from '@/hooks/useHashRoute';
import {
  extractFourDimensions,
  resolveProfileProtocols,
} from '../modelEfficiencyHelpers';

const mocks = vi.hoisted(() => ({
  getHarnessSubscriptions: vi.fn(),
  refreshHarnessSubscriptions: vi.fn(),
  getModelRankings: vi.fn(),
  refreshModelRankings: vi.fn(),
  getModelRankingStatus: vi.fn(),
  clearModelRankingQuotaSignals: vi.fn(),
  getConnections: vi.fn(),
  getProfiles: vi.fn(),
  getTaskIngestion: vi.fn(),
  getHookReviewStatus: vi.fn(),
  getInitStatus: vi.fn(),
  wsHandlers: new Map<string, Set<(msg: WebSocketMessage) => void>>(),
}));

vi.mock('@/api/client', async () => {
  const actual = await vi.importActual<typeof import('@/api/client')>('@/api/client');
  return {
    ...actual,
    getHarnessSubscriptions: mocks.getHarnessSubscriptions,
    refreshHarnessSubscriptions: mocks.refreshHarnessSubscriptions,
    getModelRankings: mocks.getModelRankings,
    refreshModelRankings: mocks.refreshModelRankings,
    getModelRankingStatus: mocks.getModelRankingStatus,
    clearModelRankingQuotaSignals: mocks.clearModelRankingQuotaSignals,
    getConnections: mocks.getConnections,
    getProfiles: mocks.getProfiles,
    getTaskIngestion: mocks.getTaskIngestion,
    getHookReviewStatus: mocks.getHookReviewStatus,
    getInitStatus: mocks.getInitStatus,
  };
});

vi.mock('@/api/websocket', async () => {
  const actual = await vi.importActual<typeof import('@/api/websocket')>('@/api/websocket');
  return {
    ...actual,
    getWebSocketClient: () => ({
      on: (type: string, handler: (msg: WebSocketMessage) => void) => {
        if (!mocks.wsHandlers.has(type)) mocks.wsHandlers.set(type, new Set());
        mocks.wsHandlers.get(type)!.add(handler);
        return () => {
          mocks.wsHandlers.get(type)?.delete(handler);
        };
      },
    }),
  };
});

function emitWs(type: string, data: Record<string, unknown> = {}) {
  const msg: WebSocketMessage = {
    type: type as WebSocketMessage['type'],
    timestamp: new Date().toISOString(),
    data,
  };
  mocks.wsHandlers.get(type)?.forEach((h) => h(msg));
}

function mkHealthySubscriptions(over: Partial<HarnessSubscriptionsResponse> = {}): HarnessSubscriptionsResponse {
  return {
    server_boot_id: 'boot-1',
    probe_rev: 3,
    probing: false,
    snapshot_at: '2026-12-19T06:02:00+08:00',
    never_probed: false,
    harnesses: [
      {
        agent_type: 'claude',
        display_name: 'Claude Code',
        installed: true,
        supports_native_login: true,
        protocol: 'anthropic',
        protocol_label: 'Anthropic',
        subscription_capability: 'native',
        subscription_status: 'subscribed',
        has_official_subscription: true,
        binding_mode: 'official_subscription',
        bound_profile_id: 'official',
        bound_profile_name: 'Official subscription',
        bound_model: 'claude-sonnet-4.6',
        probe_command: 'claude auth status --json',
        probe_exit_code: 0,
        probe_latency_ms: 210,
        probed_at: '2026-12-19T06:01:55+08:00',
        account_summary: 'loggedIn: true · plan: max',
        official_models_count: 3,
        quota_groups: [],
        diagnostic_note: null,
      },
      {
        agent_type: 'agy',
        display_name: 'Antigravity CLI',
        installed: true,
        supports_native_login: true,
        protocol: 'gemini',
        protocol_label: 'Gemini',
        subscription_capability: 'native',
        subscription_status: 'subscribed',
        has_official_subscription: true,
        binding_mode: 'official_subscription',
        bound_profile_id: 'official',
        bound_model: 'gemini-4-carbon-medium',
        probe_command: 'agy usage --json',
        probe_exit_code: 0,
        probe_latency_ms: 8900,
        probed_at: '2026-12-19T06:01:58+08:00',
        account_summary: 'authenticated · workspace',
        official_models_count: 22,
        quota_groups: [
          { group_name: 'Gemini Models', weekly_remaining_pct: 28, short_window_remaining_pct: 95 },
        ],
        diagnostic_note: null,
      },
      {
        agent_type: 'codex',
        display_name: 'Codex CLI',
        installed: true,
        supports_native_login: true,
        protocol: 'responses',
        protocol_label: 'Responses',
        subscription_capability: 'adapted',
        subscription_status: 'api_key_only',
        has_official_subscription: false,
        binding_mode: 'profile_api',
        bound_profile_id: 'p-or',
        bound_profile_name: 'OpenRouter DeepSeek 4.1',
        bound_model: 'deepseek/deepseek-v4.1-flash-1214',
        probe_command: 'codex login status',
        probe_exit_code: 0,
        probe_latency_ms: 145,
        probed_at: '2026-12-19T06:01:52+08:00',
        account_summary: '仅 API Key 鉴权',
        official_models_count: 0,
        quota_groups: [],
        diagnostic_note: null,
      },
      {
        agent_type: 'opencode',
        display_name: 'opencode',
        installed: true,
        supports_native_login: true,
        protocol: 'anthropic',
        protocol_label: 'Anthropic',
        subscription_capability: 'adapted',
        subscription_status: 'unsubscribed',
        has_official_subscription: false,
        binding_mode: 'profile_api',
        bound_profile_id: 'p-or',
        bound_profile_name: 'OpenRouter DeepSeek 4.1',
        bound_model: 'deepseek/deepseek-v4.1-flash-1214',
        probe_command: 'opencode auth list',
        probe_exit_code: 1,
        probe_latency_ms: 980,
        probed_at: '2026-12-19T06:01:53+08:00',
        account_summary: '未检测到原生订阅凭据',
        official_models_count: 0,
        quota_groups: [],
        diagnostic_note: null,
      },
      {
        agent_type: 'coreagent',
        display_name: 'CoreAgent',
        installed: true,
        supports_native_login: false,
        subscription_capability: 'unsupported',
        subscription_status: 'probe_unsupported',
        has_official_subscription: false,
        binding_mode: 'profile_api',
        bound_profile_id: 'p-or',
        bound_profile_name: 'OpenRouter DeepSeek 4.1',
        bound_model: 'deepseek/deepseek-v4.1-flash-1214',
        quota_groups: [],
        official_models_count: 0,
        diagnostic_note: null,
      },
    ],
    ...over,
  };
}

function mkHealthyRankings(over: Partial<ModelRankingsResponse> = {}): ModelRankingsResponse {
  return {
    server_boot_id: 'boot-1',
    ranking_rev: 3,
    schema_version: '1.0',
    snapshot_date: '2026-12-19',
    generated_at: '2026-12-19T06:02:00+08:00',
    status: 'completed',
    stale: false,
    refreshing: false,
    next_scheduled_at: '2026-12-20T05:30:00+08:00',
    schedule_id: 'sys-daily-model-ranking',
    summary: {
      total_candidates: 4,
      verified_count: 3,
      degraded_count: 0,
      unreachable_count: 1,
      subscribed_harnesses: ['claude', 'agy'],
      profile_count: 2,
    },
    recommendations: {
      best_efficiency: 'profile:p-or:deepseek-v4.1-flash',
      fastest_lookup: 'profile:p-or:deepseek-v4.1-flash',
      strongest_reasoning: 'official:claude:claude-sonnet-4.6',
      long_context: 'official:agy:gemini-4-carbon-medium',
    },
    items: [
      {
        candidate_key: 'profile:p-or:deepseek-v4.1-flash',
        rank: 1,
        display_name: 'OpenRouter DeepSeek 4.1',
        model_id: 'deepseek/deepseek-v4.1-flash-1214',
        source_kind: 'profile_api',
        source_label: 'OpenRouter',
        profile_id: 'p-or',
        profile_name: 'OpenRouter DeepSeek 4.1',
        api_key_masked: 'sk-o****9048',
        compatible_harnesses: ['coreagent', 'claude'],
        primary_harness: 'coreagent',
        health_status: 'verified',
        supports_vision: false,
        capability_score: 87.2,
        speed_score: 96.0,
        ttft_ms: 420,
        tps: 148,
        efficiency_score: 95.8,
        cost_tier: 'low_cost_api',
        recommended_tiers: ['T1', 'T2'],
        capability_breakdown: {
          coding_reasoning: 88,
          tool_use: 89,
          long_context: 85,
          latency_stability: 94,
        },
        probed_at: '2026-12-19T06:02:00+08:00',
      },
      {
        candidate_key: 'official:claude:claude-sonnet-4.6',
        rank: 2,
        display_name: 'Claude Sonnet 4.6',
        model_id: 'claude-sonnet-4.6',
        source_kind: 'official_subscription',
        source_label: 'Claude 官方订阅',
        profile_id: 'official',
        primary_harness: 'claude',
        compatible_harnesses: ['claude'],
        health_status: 'verified',
        supports_vision: true,
        capability_score: 93.4,
        speed_score: 88.0,
        ttft_ms: 680,
        tps: 96,
        efficiency_score: 94.6,
        cost_tier: 'subscription',
        recommended_tiers: ['T3', 'T2'],
        capability_breakdown: {
          coding_reasoning: 95,
          tool_use: 94,
          long_context: 91,
          latency_stability: 90,
        },
        probed_at: '2026-12-19T06:02:00+08:00',
      },
      {
        candidate_key: 'official:agy:gemini-4-carbon-medium',
        rank: 3,
        display_name: 'Gemini Carbon',
        model_id: 'gemini-4-carbon-medium',
        source_kind: 'official_subscription',
        source_label: 'Antigravity 官方订阅',
        profile_id: 'official',
        primary_harness: 'agy',
        compatible_harnesses: ['agy'],
        health_status: 'verified',
        supports_vision: true,
        capability_score: 91.0,
        speed_score: 90.0,
        ttft_ms: 740,
        tps: 88,
        efficiency_score: 92.4,
        cost_tier: 'subscription',
        context_window: 512_000,
        recommended_tiers: ['T4'],
        capability_breakdown: {
          coding_reasoning: 90,
          tool_use: 89,
          long_context: 96,
          latency_stability: 91,
        },
        probed_at: '2026-12-19T06:02:00+08:00',
      },
    ],
    unavailable_items: [
      {
        candidate_key: 'official:opencode:zen-pro',
        display_name: 'OpenCode Zen Pro',
        model_id: 'opencode-zen-pro',
        source_kind: 'official_subscription',
        source_label: 'opencode',
        primary_harness: 'opencode',
        unavailable_reason_code: 'unsubscribed',
      },
    ],
    ...over,
  };
}

function mkConnections(over: Partial<ConnectionsResponse> = {}): ConnectionsResponse {
  return {
    connections: [
      {
        id: 'official',
        name: 'Official',
        kind: 'official',
        endpoint_type: 'official',
        api_key_masked: '',
        is_active: false,
        created_at: '2026-01-01',
        updated_at: '2026-01-01',
      },
      {
        id: 'p-or',
        name: 'OpenRouter DeepSeek 4.1',
        kind: 'endpoint',
        endpoint_type: 'openrouter',
        api_key_masked: 'sk-o****9048',
        url: 'https://openrouter.ai/api',
        channels: [
          { protocol: 'anthropic', models: ['deepseek/deepseek-v4.1-flash-1214'] },
          { protocol: 'responses', models: ['deepseek/deepseek-v4.1-flash-1214'] },
        ],
        is_active: true,
        created_at: '2026-01-01',
        updated_at: '2026-01-01',
      },
      {
        id: 'p-wb',
        name: 'WorkBuddy Legacy',
        kind: 'workbuddy',
        endpoint_type: 'workbuddy',
        api_key_masked: '',
        url: 'local-workbuddy',
        is_active: false,
        created_at: '2026-01-01',
        updated_at: '2026-01-01',
      },
    ],
    bindings: [
      { role: 'lightagent', profile_id: 'p-or', connection: null, targets: [] },
    ],
    vendor_cores: [],
    harnesses: [
      {
        agent_type: 'claude',
        display_name: 'Claude Code',
        protocol: 'anthropic',
        protocol_label: 'Anthropic',
        config_path: '~/.claude/settings.json',
        installed: true,
        main_profile_id: 'official',
        worker_profile_id: 'p-or',
        supports_native_login: true,
      },
    ],
    ...over,
  };
}

beforeEach(async () => {
  vi.clearAllMocks();
  mocks.wsHandlers.clear();
  await i18n.changeLanguage('zh');
  mocks.getHarnessSubscriptions.mockResolvedValue(mkHealthySubscriptions());
  mocks.getModelRankings.mockResolvedValue(mkHealthyRankings());
  mocks.getConnections.mockResolvedValue(mkConnections());
  mocks.getProfiles.mockResolvedValue({ profiles: [], active_profile_id: null, active_targets: [] });
  mocks.getTaskIngestion.mockResolvedValue({ enabled: false, channels: [] });
  mocks.getHookReviewStatus.mockResolvedValue({
    enabled: true,
    env_off: false,
    static_rules: { available: true, count: 10 },
    lightagent: { status: 'active', profile_name: 'OpenRouter', model: 'ds', detail: null },
  });
  mocks.getInitStatus.mockResolvedValue({ current_frago_version: '1.5.160' });
});

afterEach(() => {
  cleanup();
  window.history.replaceState(null, '', '/');
});

describe('ModelEfficiencySettings · 全边界态与交互契约单测', () => {
  it('边界 1：首屏加载态显示骨架占位，绝不闪现零配置空态', async () => {
    let resolveSubs!: (v: HarnessSubscriptionsResponse) => void;
    let resolveRanks!: (v: ModelRankingsResponse) => void;
    let resolveConns!: (v: ConnectionsResponse) => void;

    mocks.getHarnessSubscriptions.mockReturnValue(new Promise((r) => { resolveSubs = r; }));
    mocks.getModelRankings.mockReturnValue(new Promise((r) => { resolveRanks = r; }));
    mocks.getConnections.mockReturnValue(new Promise((r) => { resolveConns = r; }));

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    expect(screen.getByTestId('mrank-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('mrank-empty-zero-config')).not.toBeInTheDocument();

    await act(async () => {
      resolveSubs(mkHealthySubscriptions());
      resolveRanks(mkHealthyRankings());
      resolveConns(mkConnections());
    });

    await waitFor(() => {
      expect(screen.getByTestId('model-efficiency-settings')).toBeInTheDocument();
    });
  });

  it('边界 2：零配置空态（无订阅、无 Profile、无快照）展示温和引导与双 CTA', async () => {
    mocks.getHarnessSubscriptions.mockResolvedValue({
      server_boot_id: 'boot-1',
      probe_rev: 0,
      snapshot_at: null,
      never_probed: true,
      harnesses: [],
    });
    mocks.getModelRankings.mockResolvedValue(
      mkHealthyRankings({
        ranking_rev: 0,
        snapshot_date: null,
        generated_at: null,
        status: 'never',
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
      }),
    );
    mocks.getConnections.mockResolvedValue(mkConnections({ connections: [], harnesses: [], bindings: [] }));

    const onJump = vi.fn();
    render(<ModelEfficiencySettings onOpenGeneralSubTab={onJump} />);

    const emptyBox = await screen.findByTestId('mrank-empty-zero-config');
    expect(emptyBox).toBeInTheDocument();
    expect(screen.getByTestId('mrank-meta-active-count')).toHaveTextContent('0');

    fireEvent.click(within(emptyBox).getByText('前往配置 AI 服务商'));
    expect(onJump).toHaveBeenCalledWith('profiles');
  });

  it('边界 3：全部未订阅态（4 家外部 CLI 均未订阅且无可用 API 模型）展示清晰空态与底部折叠对照区', async () => {
    const allUnsub = mkHealthySubscriptions();
    allUnsub.harnesses = allUnsub.harnesses.map((h) =>
      h.agent_type === 'coreagent'
        ? h
        : {
            ...h,
            subscription_status: 'unsubscribed',
            has_official_subscription: false,
            binding_mode: 'unbound',
          },
    );
    mocks.getHarnessSubscriptions.mockResolvedValue(allUnsub);
    mocks.getModelRankings.mockResolvedValue(
      mkHealthyRankings({
        summary: {
          total_candidates: 2,
          verified_count: 0,
          degraded_count: 0,
          unreachable_count: 2,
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
        unavailable_items: [
          {
            candidate_key: 'official:claude:sonnet',
            display_name: 'Claude Sonnet',
            model_id: 'claude-sonnet-4.6',
            source_kind: 'official_subscription',
            source_label: 'claude',
            primary_harness: 'claude',
            unavailable_reason_code: 'unsubscribed',
          },
        ],
      }),
    );
    // Keep 1 endpoint profile without key so isZeroConfig is false? Wait: endpoint without key counts as 0 profiles,
    // let's include an endpoint profile with key that hasn't ranked yet so we specifically trigger allUnsubscribed empty table!
    mocks.getConnections.mockResolvedValue(
      mkConnections({
        connections: [
          {
            id: 'p-idle',
            name: 'Idle Provider',
            kind: 'endpoint',
            endpoint_type: 'custom',
            api_key_masked: 'sk-i****1111',
            is_active: false,
            created_at: '2026-01-01',
            updated_at: '2026-01-01',
          },
        ],
      }),
    );

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    expect(await screen.findByTestId('mrank-empty-all-unsubscribed')).toBeInTheDocument();
    expect(screen.getByTestId('mrank-meta-sub-count')).toHaveTextContent('0 / 4');
    expect(screen.queryByTestId('mrank-ranking-table')).not.toBeInTheDocument();
    expect(screen.getByTestId('mrank-unavailable-section')).toBeInTheDocument();
  });

  it('边界 4：正常全景渲染 4 大区块、命令回执展开、4 维行展开、筛选排序与 Zone D 联动', async () => {
    const onJump = vi.fn();
    render(<ModelEfficiencySettings onOpenGeneralSubTab={onJump} />);

    expect(await screen.findByTestId('mrank-zone-harnesses')).toBeInTheDocument();
    expect(screen.getByTestId('mrank-zone-ranking')).toBeInTheDocument();
    expect(screen.getByTestId('mrank-zone-profiles')).toBeInTheDocument();
    expect(screen.getByTestId('mrank-zone-dispatch')).toBeInTheDocument();
    expect(screen.getByTestId('mrank-footbar')).toBeInTheDocument();

    // 展开 Harness 终端回执
    fireEvent.click(screen.getByTestId('harness-card-claude'));
    expect(screen.getByTestId('harness-receipt-claude')).toBeInTheDocument();

    // 筛选仅看官方订阅（2 条）
    fireEvent.click(screen.getByTestId('mrank-filter-official'));
    const table = screen.getByTestId('mrank-ranking-table');
    expect(within(table).getAllByRole('row').length).toBe(1 + 2); // thead + 2 rows

    // 切回全部并按能力分排序（Claude Sonnet 93 分排第一）
    fireEvent.click(screen.getByTestId('mrank-filter-all'));
    fireEvent.click(screen.getByTestId('mrank-sort-capability'));
    const dataRows = within(table).getAllByRole('row').slice(1);
    expect(dataRows[0]).toHaveAttribute('data-testid', 'mrank-row-official:claude:claude-sonnet-4.6');

    // 点击 Zone D 选型卡，上方排名榜自动高亮并展开 4 维明细
    fireEvent.click(screen.getByTestId('mrank-dispatch-card-best_efficiency'));
    const expanded = screen.getByTestId('mrank-expand-profile:p-or:deepseek-v4.1-flash');
    expect(expanded).toBeInTheDocument();
    expect(within(expanded).getByText('88 / 100')).toBeInTheDocument();
    expect(within(expanded).getByText('94 / 100')).toBeInTheDocument();

    // 单跳回常规设置
    fireEvent.click(screen.getByTestId('mrank-jump-harnesses'));
    expect(onJump).toHaveBeenCalledWith('harnesses');
    fireEvent.click(screen.getByTestId('mrank-jump-profiles'));
    expect(onJump).toHaveBeenCalledWith('profiles');
  });

  it('边界 5：单行超时局部重试不拖垮其余健康行与 API 排名', async () => {
    const partialSubs = mkHealthySubscriptions();
    partialSubs.harnesses = partialSubs.harnesses.map((h) =>
      h.agent_type === 'agy'
        ? {
            ...h,
            subscription_status: 'probe_timeout',
            has_official_subscription: false,
            binding_mode: 'official_unverified_or_missing',
            diagnostic_note: 'agy usage timed out after 20s',
          }
        : h,
    );
    mocks.getHarnessSubscriptions.mockResolvedValue(partialSubs);
    mocks.refreshHarnessSubscriptions.mockResolvedValue({
      server_boot_id: 'boot-1',
      probe_rev: 4,
      probing: false,
      snapshot_at: '2026-12-19T06:05:00+08:00',
      never_probed: false,
      // 后端只回传单行重探结果
      harnesses: [
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: true,
          supports_native_login: true,
          protocol: 'gemini',
          protocol_label: 'Gemini',
          subscription_capability: 'native',
          subscription_status: 'subscribed',
          has_official_subscription: true,
          binding_mode: 'official_subscription',
          bound_profile_id: 'official',
          bound_model: 'gemini-4-carbon-medium',
          probe_command: 'agy usage --json',
          probe_exit_code: 0,
          probe_latency_ms: 8200,
        },
      ],
    });

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    // 初始展示降级横幅，agy 显示超时重试按钮，claude 保持已订阅
    expect(await screen.findByTestId('mrank-degraded-banner')).toBeInTheDocument();
    expect(screen.getByTestId('harness-status-claude')).toHaveTextContent('已订阅');
    expect(screen.getByTestId('harness-status-agy')).toHaveTextContent('探测超时');

    const retryBtn = screen.getByTestId('harness-retry-agy');
    fireEvent.click(retryBtn);

    await waitFor(() => {
      expect(mocks.refreshHarnessSubscriptions).toHaveBeenCalledWith({
        harnesses: ['agy'],
        wait: true,
      });
    });

    // 重试成功后 agy 恢复已订阅，同时 claude 等其余行完好保留
    await waitFor(() => {
      expect(screen.getByTestId('harness-status-agy')).toHaveTextContent('已订阅');
    });
    expect(screen.getByTestId('harness-status-claude')).toHaveTextContent('已订阅');
    expect(screen.getByTestId('harness-card-codex')).toBeInTheDocument();
  });

  it('边界 6：慢 HTTP 回包（rev=2）被单调水标拦截，绝不覆盖更新的 WS 推送（rev=5）', async () => {
    let resolveSlowInitialRank!: (v: ModelRankingsResponse) => void;
    let callCount = 0;

    mocks.getModelRankings.mockImplementation(() => {
      callCount += 1;
      if (callCount === 1) {
        // 首屏慢回包：稍后才带着旧水标 rev=2 到达
        return new Promise<ModelRankingsResponse>((resolve) => {
          resolveSlowInitialRank = resolve;
        });
      }
      // WS 触发的新回包：带着新水标 rev=5 抢先到达
      return Promise.resolve(
        mkHealthyRankings({
          server_boot_id: 'boot-1',
          ranking_rev: 5,
          items: [
            {
              candidate_key: 'official:claude:new-rev-5-model',
              rank: 1,
              display_name: 'Claude Rev5',
              model_id: 'claude-opus-5-5-high',
              source_kind: 'official_subscription',
              source_label: 'Claude',
              primary_harness: 'claude',
              compatible_harnesses: ['claude'],
              health_status: 'verified',
              capability_score: 98,
              speed_score: 82,
              ttft_ms: 900,
              tps: 75,
              efficiency_score: 96.5,
              recommended_tiers: ['T3'],
            },
          ],
        }),
      );
    });

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    // 先触发 WS 广播（rev=5 落盘）
    await act(async () => {
      emitWs(MessageType.DATA_MODEL_RANKING_UPDATED, { status: 'completed' });
    });

    // 再让首屏慢 HTTP 回包带着旧水标 rev=2 返回
    await act(async () => {
      resolveSlowInitialRank(
        mkHealthyRankings({
          server_boot_id: 'boot-1',
          ranking_rev: 2,
          items: [
            {
              candidate_key: 'profile:p-or:stale-rev-2-model',
              rank: 1,
              display_name: 'Stale Rev2 Model',
              model_id: 'stale-rev-2-model',
              source_kind: 'profile_api',
              profile_id: 'p-or',
              health_status: 'verified',
              capability_score: 70,
              speed_score: 70,
              ttft_ms: 1200,
              tps: 40,
              efficiency_score: 70.0,
            },
          ],
        }),
      );
    });

    await waitFor(() => {
      expect(screen.getByTestId('mrank-row-official:claude:new-rev-5-model')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('mrank-row-profile:p-or:stale-rev-2-model')).not.toBeInTheDocument();
  });

  it('边界 7：手动刷新防重入锁 + 刷新失败保留上一次有效快照（SWR）且不露底层状态码', async () => {
    let rejectRefresh!: (err: Error) => void;
    mocks.refreshModelRankings.mockImplementation(
      () => new Promise((_res, rej) => { rejectRefresh = rej; }),
    );

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    const refreshBtn = await screen.findByTestId('mrank-refresh-btn');
    expect(screen.getByTestId('mrank-row-profile:p-or:deepseek-v4.1-flash')).toBeInTheDocument();

    // 快速连续点击两次，防重入锁保证只发一次请求
    fireEvent.click(refreshBtn);
    fireEvent.click(refreshBtn);
    expect(mocks.refreshModelRankings).toHaveBeenCalledTimes(1);
    expect(refreshBtn).toBeDisabled();

    // 刷新失败
    await act(async () => {
      rejectRefresh(new Error('HTTP 503 Service Unavailable'));
    });

    const errBanner = await screen.findByTestId('mrank-refresh-error-banner');
    expect(errBanner).toBeInTheDocument();
    // 绝不透出 HTTP 状态码
    expect(errBanner.textContent).not.toContain('503');
    // SWR 保留：既有排名行仍然完好在屏幕上
    expect(screen.getByTestId('mrank-row-profile:p-or:deepseek-v4.1-flash')).toBeInTheDocument();
    expect(refreshBtn).not.toBeDisabled();
  });

  it('边界 8：未订阅官方模型 / 缺密钥 / 退役 workbuddy / ASR 非对话通道硬隔离出可用主榜', async () => {
    mocks.getModelRankings.mockResolvedValue(
      mkHealthyRankings({
        items: [
          ...mkHealthyRankings().items,
          // 模拟后端意外混入的四类应硬隔离条目
          {
            candidate_key: 'official:codex:gpt-5.3-codex',
            rank: 4,
            display_name: 'Codex Unsubscribed',
            model_id: 'gpt-5.3-codex',
            source_kind: 'official_subscription',
            primary_harness: 'codex', // codex is api_key_only, NOT subscribed!
            health_status: 'verified',
            capability_score: 92,
            speed_score: 91,
            ttft_ms: 740,
            tps: 91,
            efficiency_score: 93.5,
          },
          {
            candidate_key: 'profile:wb:legacy',
            rank: 5,
            display_name: 'WorkBuddy Legacy',
            model_id: 'workbuddy-ds',
            source_kind: 'profile_api',
            profile_kind: 'workbuddy',
            health_status: 'verified',
            capability_score: 85,
            speed_score: 80,
            ttft_ms: 800,
            tps: 60,
            efficiency_score: 82.0,
          },
          {
            candidate_key: 'profile:asr:whisper',
            rank: 6,
            display_name: 'Desktop Whisper',
            model_id: 'whisper-large-v3',
            source_kind: 'profile_api',
            category: 'asr_excluded',
            health_status: 'verified',
            capability_score: 80,
            speed_score: 90,
            ttft_ms: 300,
            tps: 100,
            efficiency_score: 85.0,
          },
          {
            candidate_key: 'profile:nokey:broken',
            rank: 7,
            display_name: 'NoKey Provider',
            model_id: 'broken-model',
            source_kind: 'profile_api',
            health_status: 'unreachable',
            error_code: 'no_key',
            capability_score: 80,
            speed_score: 80,
            ttft_ms: null,
            tps: null,
            efficiency_score: 0,
          },
        ],
      }),
    );

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    const table = await screen.findByTestId('mrank-ranking-table');
    // 4 类违规条目绝不能出现在主榜
    expect(within(table).queryByText('gpt-5.3-codex')).not.toBeInTheDocument();
    expect(within(table).queryByText('workbuddy-ds')).not.toBeInTheDocument();
    expect(within(table).queryByText('whisper-large-v3')).not.toBeInTheDocument();
    expect(within(table).queryByText('broken-model')).not.toBeInTheDocument();

    // 默认折叠，展开后全部出现在「未订阅或暂不可用」对照区
    expect(screen.queryByTestId('mrank-unavailable-list')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('toggle-unavailable-models'));
    const unavailList = screen.getByTestId('mrank-unavailable-list');
    expect(within(unavailList).getByText('gpt-5.3-codex')).toBeInTheDocument();
    expect(within(unavailList).getByText('workbuddy-ds')).toBeInTheDocument();
    expect(within(unavailList).getByText('whisper-large-v3')).toBeInTheDocument();
    expect(within(unavailList).getByText('broken-model')).toBeInTheDocument();
  });

  it('边界 9：API Key 双层脱敏兜底——即使接口意外透出明文密钥与 query token，DOM 零明文泄露', async () => {
    const rawSecretA = 'sk-ant-api03-LEAKEDRANKINGSECRET123456';
    const rawSecretB = 'sk-proj-LEAKEDPROFILESECRET654321';
    const rawQueryToken = 'SECRETQUERYTOKEN9999';

    const rankings = mkHealthyRankings();
    rankings.items[0].api_key_masked = rawSecretA;
    mocks.getModelRankings.mockResolvedValue(rankings);

    const conns = mkConnections();
    conns.connections[1].api_key_masked = rawSecretB;
    conns.connections[1].url = `https://openrouter.ai/api?api_key=${rawQueryToken}`;
    mocks.getConnections.mockResolvedValue(conns);

    const { container } = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    await screen.findByTestId('mrank-ranking-table');

    expect(container.textContent).not.toContain('LEAKEDRANKINGSECRET');
    expect(container.textContent).not.toContain('LEAKEDPROFILESECRET');
    expect(container.textContent).not.toContain(rawQueryToken);
    expect(screen.getByTestId('mrank-row-key-profile:p-or:deepseek-v4.1-flash')).toHaveTextContent(
      'sk-a****3456',
    );
    expect(screen.getByTestId('mrank-profile-key-p-or')).toHaveTextContent('sk-p****4321');
  });

  it('边界 10：SettingsPage 独立一级项「模型与效能比」支持 #/settings/models 深链与活跃模型计数角标', async () => {
    window.history.replaceState(null, '', '/#/settings/models');

    render(<SettingsPage />);

    const navBtn = await screen.findByTestId('settings-nav-models');
    expect(navBtn).toHaveAttribute('aria-current', 'true');

    // 确认紧邻「常规 (general)」下方
    const navButtons = screen.getAllByRole('button').filter((b) =>
      b.getAttribute('data-testid')?.startsWith('settings-nav-'),
    );
    const navIds = navButtons.map((b) => b.getAttribute('data-testid'));
    expect(navIds.indexOf('settings-nav-models')).toBe(navIds.indexOf('settings-nav-general') + 1);

    // 活跃参评模型计数角标为 3
    await waitFor(() => {
      expect(navBtn).toHaveTextContent('3');
    });
    expect(await screen.findByTestId('model-efficiency-settings')).toBeInTheDocument();

    // 从页内单跳按钮切回「常规」
    fireEvent.click(screen.getByTestId('mrank-jump-harnesses'));
    expect(screen.getByTestId('settings-nav-general')).toHaveAttribute('aria-current', 'true');
  });

  it('QA-P1-01：与 useHashRoute 联调时，#/settings/models 与 #/settings?tab=models 均精准落入模型页且地址栏不被洗回 #/settings', async () => {
    function HarnessedSettings() {
      useHashRoute();
      return <SettingsPage />;
    }

    // 场景 A：#/settings/models
    window.history.replaceState(null, '', '/#/settings/models');
    const { unmount } = render(<HarnessedSettings />);
    expect(await screen.findByTestId('settings-nav-models')).toHaveAttribute('aria-current', 'true');
    expect(await screen.findByTestId('model-efficiency-settings')).toBeInTheDocument();
    expect(window.location.hash).toBe('#/settings/models');
    unmount();

    // 场景 B：#/settings?tab=models
    window.history.replaceState(null, '', '/#/settings?tab=models');
    render(<HarnessedSettings />);
    expect(await screen.findByTestId('settings-nav-models')).toHaveAttribute('aria-current', 'true');
    expect(await screen.findByTestId('model-efficiency-settings')).toBeInTheDocument();
    expect(window.location.hash).toBe('#/settings?tab=models');
  });

  it('QA-P1-02：主榜与 Profile 表格具备卡片流纵向排布结构，防止 768px 重叠与 390px 长模型名被挤没', async () => {
    const longRankings = mkHealthyRankings();
    longRankings.items[0].model_id = 'anthropic/claude-sonnet-4-6-extended-preview';
    mocks.getModelRankings.mockResolvedValue(longRankings);

    const { container } = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    await screen.findByTestId('mrank-ranking-table');

    const modelCell = container.querySelector('td.mrank-td-model');
    expect(modelCell).not.toBeNull();
    expect(modelCell?.querySelector('.mrank-mname-row .mrank-mname')?.textContent).toBe(
      'anthropic/claude-sonnet-4-6-extended-preview',
    );
    expect(modelCell?.querySelector('.mrank-msub .mrank-src-pill')).not.toBeNull();
    expect(container.querySelector('.mrank-spd-stack')).not.toBeNull();
    expect(container.querySelector('td.mrank-td-profile')).not.toBeNull();
  });

  it('QA-P1-03：底座卡片默认折叠态仅展示纯业务白话不露英文命令；零配置态无捏造 status 命令且隐藏超 24 小时警示条', async () => {
    // 1) 正常已探测态：默认折叠不露命令行与 exit code，展开后才可见原始回执
    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    const claudeCard = await screen.findByTestId('harness-card-claude');
    expect(claudeCard.textContent).not.toContain('claude auth status');
    expect(claudeCard.textContent).not.toContain('exit 0');
    expect(screen.getByTestId('harness-summary-claude')).toHaveTextContent('已查得有效官方订阅');

    fireEvent.click(claudeCard);
    const receipt = screen.getByTestId('harness-receipt-claude');
    expect(receipt.textContent).toContain('$ claude auth status --json (exit 0)');

    cleanup();

    // 2) 零配置未探测态：无捏造 $ <cli> status，且不展示「超过 24 小时」或降级警示条
    mocks.getHarnessSubscriptions.mockResolvedValue({
      server_boot_id: 'boot-1',
      probe_rev: 0,
      snapshot_at: null,
      never_probed: true,
      harnesses: [
        {
          agent_type: 'claude',
          display_name: 'Claude Code',
          installed: true,
          subscription_status: 'unsubscribed',
          has_official_subscription: false,
          binding_mode: 'official_unverified_or_missing',
          bound_profile_id: 'official',
          bound_profile_name: 'Official subscription',
          probe_command: null,
          probe_exit_code: null,
          probed_at: null,
        },
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: false,
          subscription_status: 'not_installed',
          has_official_subscription: false,
          binding_mode: 'official_unverified_or_missing',
          bound_profile_id: 'official',
          bound_profile_name: 'Official subscription',
          probe_command: null,
          probe_exit_code: null,
          probed_at: null,
        },
        {
          agent_type: 'coreagent',
          display_name: 'CoreAgent',
          installed: true,
          subscription_capability: 'unsupported',
          subscription_status: 'probe_unsupported',
          has_official_subscription: false,
          binding_mode: 'unbound',
          bound_profile_id: 'official',
          bound_profile_name: 'Official subscription',
        },
      ],
    });
    mocks.getModelRankings.mockResolvedValue(
      mkHealthyRankings({
        ranking_rev: 0,
        snapshot_date: null,
        generated_at: null,
        status: 'never_probed',
        stale: true,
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
      }),
    );
    mocks.getConnections.mockResolvedValue(mkConnections({ connections: [], harnesses: [], bindings: [] }));

    const { container } = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    await screen.findByTestId('mrank-empty-zero-config');

    expect(screen.queryByTestId('mrank-stale-banner')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mrank-degraded-banner')).not.toBeInTheDocument();
    expect(container.textContent).not.toContain('claude status');
    expect(container.textContent).not.toContain('agy status');

    // 即使手动展开未探测底座回执，也不得捏造命令
    fireEvent.click(screen.getByTestId('harness-card-claude'));
    const unprobedReceipt = screen.getByTestId('harness-receipt-claude');
    expect(unprobedReceipt.textContent).not.toContain('claude status');
    expect(unprobedReceipt.textContent).toContain('尚未执行本机探测');
  });

  it('QA-P2-01：对齐后端 capability_breakdown 真源 4 维键名（coding/reasoning/tool_use/long_context），消除空白 -', async () => {
    const rankings = mkHealthyRankings();
    rankings.items[0].capability_breakdown = {
      coding: 82,
      reasoning: 80,
      tool_use: 83,
      long_context: 78,
    };
    mocks.getModelRankings.mockResolvedValue(rankings);

    expect(extractFourDimensions(rankings.items[0])).toEqual([
      { key: 'coding', score: 82 },
      { key: 'reasoning', score: 80 },
      { key: 'tool_use', score: 83 },
      { key: 'long_context', score: 78 },
    ]);

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    const row = await screen.findByTestId('mrank-row-profile:p-or:deepseek-v4.1-flash');
    fireEvent.click(row);

    const expanded = screen.getByTestId('mrank-expand-profile:p-or:deepseek-v4.1-flash');
    expect(within(expanded).getByText('82 / 100')).toBeInTheDocument();
    expect(within(expanded).getByText('80 / 100')).toBeInTheDocument();
    expect(within(expanded).getByText('83 / 100')).toBeInTheDocument();
    expect(within(expanded).getByText('78 / 100')).toBeInTheDocument();
    expect(within(expanded).queryByText('—')).not.toBeInTheDocument();
  });

  it('QA-P2-02：ASR openai 端点协议列显示 OpenAI 而非 Anthropic；CoreAgent 未绑 API Profile 时显示「未绑定 API Profile」', async () => {
    const subs = mkHealthySubscriptions();
    subs.harnesses = subs.harnesses.map((h) =>
      h.agent_type === 'coreagent'
        ? {
            ...h,
            binding_mode: 'official_unverified_or_missing',
            bound_profile_id: 'official',
            bound_profile_name: 'Official subscription',
            bound_model: null,
          }
        : h,
    );
    mocks.getHarnessSubscriptions.mockResolvedValue(subs);

    const conns = mkConnections();
    const asrProfile = {
      id: 'p-asr',
      name: '语音转写 ASR',
      kind: 'endpoint' as const,
      endpoint_type: 'openai',
      api_key_masked: 'sk-a****4444',
      url: 'https://api.openai.com/v1',
      // 模拟后端 profile_channels() 为所有 endpoint 补入默认 anthropic 通道
      channels: [{ protocol: 'anthropic', url: 'https://api.openai.com/v1', models: ['whisper-1'] }],
      is_active: false,
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
    };
    conns.connections.push(asrProfile);
    conns.bindings.push({ role: 'asr', profile_id: 'p-asr', connection: asrProfile, targets: [] });
    mocks.getConnections.mockResolvedValue(conns);

    expect(resolveProfileProtocols(asrProfile)).toEqual(['OpenAI']);

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    const asrRow = await screen.findByTestId('mrank-profile-row-p-asr');
    expect(within(asrRow).getByText('OpenAI')).toBeInTheDocument();
    expect(within(asrRow).queryByText('Anthropic')).not.toBeInTheDocument();

    const coreRow = screen.getByTestId('harness-builtin-coreagent');
    expect(within(coreRow).getByTestId('harness-coreagent-binding')).toHaveTextContent(
      '未绑定 API Profile',
    );
    expect(coreRow.textContent).not.toContain('Official subscription');
  });

  it('PM-RELEASE-20261221：旧后端缺省 routing_mode 静默隐藏状态灯，且生产页严禁渲染「三态预览」分段器', async () => {
    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    expect(await screen.findByTestId('mrank-zone-harnesses')).toBeInTheDocument();
    expect(screen.queryByTestId('mrank-routing-lamp')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mrank-lamp-preview-seg')).not.toBeInTheDocument();
  });

  it('PM-RELEASE-20261221：三态路由状态灯（订阅充裕 / 混合分流 + 冷却展开单条与全量清除 / 兜底态）与 Zone A 5h 短窗联动', async () => {
    const declaudeSubs: HarnessSubscriptionsResponse = {
      server_boot_id: 'boot-20261221',
      probe_rev: 5,
      probing: false,
      snapshot_at: '2026-12-21T19:40:00+08:00',
      never_probed: false,
      harnesses: [
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: true,
          protocol_label: 'Gemini',
          subscription_capability: 'native',
          subscription_status: 'subscribed',
          has_official_subscription: true,
          binding_mode: 'official_subscription',
          bound_model: 'gemini-4-neon-xhigh',
          official_models_count: 3,
          quota_status: 'tight',
          effective_remaining_pct: 12,
          active_signal_count: 1,
          quota_groups: [
            {
              group_name: 'Gemini Models',
              weekly_remaining_pct: 38,
              short_window_remaining_pct: 12,
            },
          ],
        },
        {
          agent_type: 'codex',
          display_name: 'Codex CLI',
          installed: true,
          protocol_label: 'Responses',
          subscription_capability: 'native',
          subscription_status: 'api_key_only',
          has_official_subscription: false,
          binding_mode: 'profile_api',
        },
        {
          agent_type: 'opencode',
          display_name: 'opencode',
          installed: true,
          protocol_label: 'Anthropic',
          subscription_capability: 'native',
          subscription_status: 'unsubscribed',
          has_official_subscription: false,
          binding_mode: 'unbound',
        },
        {
          agent_type: 'coreagent',
          display_name: 'CoreAgent',
          installed: true,
          subscription_capability: 'unsupported',
          subscription_status: 'probe_unsupported',
          has_official_subscription: false,
          binding_mode: 'profile_api',
          bound_profile_id: 'p-or',
          bound_profile_name: 'OpenRouter',
        },
      ],
    };

    const hybridRankings: ModelRankingsResponse = {
      server_boot_id: 'boot-20261221',
      ranking_rev: 12,
      probe_rev: 5,
      snapshot_date: '2026-12-21',
      generated_at: '2026-12-21T19:40:00+08:00',
      status: 'completed',
      stale: false,
      refreshing: false,
      main_harness: 'agy',
      disabled_harnesses: ['claude'],
      routing_mode: 'hybrid_overflow',
      routing_reason_code: 'routing.runtimeCooldownActive',
      routing_reason: '主底座 5h 短窗偏低且捕获运行期 429 冷却',
      harness_quotas: [
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: true,
          subscription_status: 'subscribed',
          quota_status: 'tight',
          effective_remaining_pct: 12,
          weekly_remaining_pct: 38,
          short_window_remaining_pct: 12,
          reset_at: '2026-12-21T22:00:00+08:00',
          quota_source: 'official_usage',
          active_signal_count: 1,
        },
      ],
      quota_signals: [
        {
          signal_id: 'agy:gemini:rate_limited',
          harness: 'agy',
          display_name: 'Antigravity CLI',
          model_group: 'gemini',
          kind: 'rate_limited',
          source: 'driver_pane',
          observed_at: '2026-12-21T19:35:00+08:00',
          cooldown_until: '2026-12-21T20:05:00+08:00',
          remaining_seconds: 1200,
          hit_count: 2,
          summary: '运行期捕获 429 速率限制',
        },
      ],
      summary: {
        total_candidates: 2,
        verified_count: 2,
        degraded_count: 0,
        unreachable_count: 0,
        subscribed_harnesses: ['agy'],
        profile_count: 1,
        active_count: 2,
      },
      recommendations: {
        best_efficiency: 'profile:p-or:deepseek-v4.1-flash',
        fastest_lookup: 'profile:p-or:deepseek-v4.1-flash',
        strongest_reasoning: 'official:agy:gemini-4-neon-xhigh',
        long_context: 'official:agy:gemini-4-neon-xhigh',
        concrete_execution: 'profile:p-or:deepseek-v4.1-flash',
        hybrid_overflow_api: 'profile:p-or:deepseek-v4.1-flash',
      },
      items: [
        {
          candidate_key: 'official:agy:gemini-4-neon-xhigh',
          rank: 1,
          display_name: 'Gemini 4 Neon',
          model_id: 'gemini-4-neon-xhigh',
          source_kind: 'official_subscription',
          source_label: 'agy',
          primary_harness: 'agy',
          health_status: 'verified',
          supports_vision: true,
          capability_score: 96,
          speed_score: 88,
          ttft_ms: 480,
          tps: 84,
          efficiency_score: 92,
        },
        {
          candidate_key: 'profile:p-or:deepseek-v4.1-flash',
          rank: 2,
          display_name: 'DeepSeek v4.1 Flash',
          model_id: 'deepseek-v4.1-flash',
          source_kind: 'profile_api',
          source_label: 'OpenRouter',
          profile_id: 'p-or',
          profile_name: 'OpenRouter',
          primary_harness: 'coreagent',
          health_status: 'verified',
          supports_vision: false,
          capability_score: 88,
          speed_score: 95,
          ttft_ms: 310,
          tps: 120,
          efficiency_score: 91,
        },
      ],
      unavailable_items: [],
    };

    mocks.getHarnessSubscriptions.mockResolvedValue(declaudeSubs);
    mocks.getModelRankings.mockResolvedValue(hybridRankings);

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    const lamp = await screen.findByTestId('mrank-routing-lamp');
    expect(lamp).toHaveAttribute('data-routing-mode', 'hybrid_overflow');
    // 严禁渲染原型评审用三态预览分段器
    expect(screen.queryByTestId('mrank-lamp-preview-seg')).not.toBeInTheDocument();
    // De-Claude 洁净计数（1 / 3，不含 claude）
    expect(screen.getByTestId('mrank-meta-sub-count')).toHaveTextContent('1 / 3');
    expect(screen.queryByTestId('harness-card-claude')).not.toBeInTheDocument();
    expect(screen.getByTestId('harness-main-badge-agy')).toBeInTheDocument();
    // Zone A 同步展示周余量与 5h 短窗余量，且短窗 12% < 15% 触发 .is-low 告警态
    const agyQuotaChip = screen.getByTestId('harness-quota-agy-Gemini Models');
    expect(agyQuotaChip).toHaveTextContent('周余 38% · 5h 12%');
    expect(agyQuotaChip.className).toContain('is-low');

    // 展开冷却明细并点击单条清除（失败路径先验证原样保留）
    fireEvent.click(screen.getByTestId('mrank-cool-toggle-btn'));
    expect(screen.getByTestId('mrank-cool-detail')).toBeInTheDocument();
    expect(screen.getByTestId('mrank-cool-item-agy:gemini:rate_limited')).toBeInTheDocument();

    mocks.clearModelRankingQuotaSignals.mockRejectedValueOnce(new Error('network down'));
    fireEvent.click(screen.getByTestId('mrank-cool-clear-one-agy:gemini:rate_limited'));
    expect(await screen.findByTestId('mrank-cool-error-notice')).toBeInTheDocument();
    // 失败时原样保留冷却列表（绝不假清除）
    expect(screen.getByTestId('mrank-cool-item-agy:gemini:rate_limited')).toBeInTheDocument();

    // 服务端确认清除成功：仍因短窗 12% 维持 hybrid_overflow，展示克制回执并移除冷却条
    const clearedRankings: ModelRankingsResponse = {
      ...hybridRankings,
      ranking_rev: 13,
      routing_reason_code: 'routing.primaryQuotaTight',
      quota_signals: [],
    };
    mocks.clearModelRankingQuotaSignals.mockResolvedValueOnce({
      ok: true,
      cleared_count: 1,
      server_boot_id: 'boot-20261221',
      ranking_rev: 13,
      probe_rev: 5,
      main_harness: 'agy',
      disabled_harnesses: ['claude'],
      routing_mode: 'hybrid_overflow',
      routing_reason_code: 'routing.primaryQuotaTight',
      routing_reason: '底层 5h 短窗余量仍低于警戒线',
      harness_quotas: hybridRankings.harness_quotas,
      quota_signals: [],
    });
    mocks.getModelRankings.mockResolvedValue(clearedRankings);

    fireEvent.click(screen.getByTestId('mrank-cool-clear-all-btn'));
    await waitFor(() => {
      expect(mocks.clearModelRankingQuotaSignals).toHaveBeenLastCalledWith({});
      expect(screen.getByTestId('mrank-cool-cleared-notice')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('mrank-cool-bar')).not.toBeInTheDocument();
    expect(screen.getByTestId('mrank-cool-cleared-notice')).toHaveTextContent('底层余量百分比仍低于警戒线');

    // WebSocket 增量推送驱动路由灯无刷新切换至 api_fallback
    const fallbackRankings: ModelRankingsResponse = {
      ...clearedRankings,
      ranking_rev: 14,
      routing_mode: 'api_fallback',
      routing_reason_code: 'routing.allSubscriptionsExhausted',
      harness_quotas: [
        {
          ...hybridRankings.harness_quotas![0],
          quota_status: 'exhausted',
          effective_remaining_pct: 3,
          weekly_remaining_pct: 3,
          short_window_remaining_pct: 0,
        },
      ],
    };
    mocks.getModelRankings.mockResolvedValue(fallbackRankings);

    act(() => {
      for (const h of mocks.wsHandlers.get(MessageType.DATA_MODEL_RANKING_UPDATED) ?? []) {
        h({
          type: MessageType.DATA_MODEL_RANKING_UPDATED,
          timestamp: '2026-12-21T20:00:00Z',
          data: {
            server_boot_id: 'boot-20261221',
            ranking_rev: 14,
            routing_mode: 'api_fallback',
            routing_reason_code: 'routing.allSubscriptionsExhausted',
            active_signal_count: 0,
            event_reason: 'quota_signal_recorded',
          },
        });
      }
    });

    await waitFor(() => {
      expect(screen.getByTestId('mrank-routing-lamp')).toHaveAttribute(
        'data-routing-mode',
        'api_fallback',
      );
    });
  });

  it('AGY 周额度规则：仅渲染 Gemini Models 周周期余量且隐去 5 小时短窗，保留非 agy 底座通用双窗口径', async () => {
    const agySubs: HarnessSubscriptionsResponse = {
      server_boot_id: 'boot-agy-weekly',
      probe_rev: 8,
      probing: false,
      snapshot_at: '2026-12-25T10:00:00+08:00',
      never_probed: false,
      harnesses: [
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: true,
          protocol_label: 'Gemini',
          subscription_capability: 'native',
          subscription_status: 'subscribed',
          has_official_subscription: true,
          binding_mode: 'official_subscription',
          bound_model: 'gemini-4-hydrogen-xhigh',
          official_models_count: 3,
          quota_status: 'abundant',
          effective_remaining_pct: 99,
          active_signal_count: 0,
          quota_groups: [
            {
              group_name: 'Gemini Models',
              weekly_remaining_pct: 99,
              short_window_remaining_pct: 12,
            },
          ],
        },
        {
          agent_type: 'codex',
          display_name: 'Codex CLI',
          installed: true,
          protocol_label: 'Responses',
          subscription_capability: 'native',
          subscription_status: 'subscribed',
          has_official_subscription: true,
          binding_mode: 'official_subscription',
          bound_model: 'gpt-5.3-codex',
          official_models_count: 2,
          quota_status: 'abundant',
          effective_remaining_pct: 40,
          quota_groups: [],
        },
      ],
    };

    const makeAgyRankings = (
      mode: 'subscription_first' | 'hybrid_overflow' | 'api_fallback',
      weeklyPct: number,
      resetAt: string | null,
    ): ModelRankingsResponse => ({
      server_boot_id: 'boot-agy-weekly',
      ranking_rev: 20,
      probe_rev: 8,
      snapshot_date: '2026-12-25',
      generated_at: '2026-12-25T10:00:00+08:00',
      status: 'completed',
      stale: false,
      refreshing: false,
      main_harness: 'agy',
      disabled_harnesses: ['claude'],
      routing_mode: mode,
      routing_reason_code:
        mode === 'subscription_first'
          ? 'routing.subscriptionAbundant'
          : mode === 'hybrid_overflow'
            ? 'routing.primaryQuotaTight'
            : 'routing.allSubscriptionsExhausted',
      harness_quotas: [
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          installed: true,
          subscription_status: 'subscribed',
          quota_status:
            mode === 'subscription_first'
              ? 'abundant'
              : mode === 'hybrid_overflow'
                ? 'tight'
                : 'exhausted',
          effective_remaining_pct: weeklyPct,
          weekly_remaining_pct: weeklyPct,
          // 模拟旧版后端仍携带 5h 短窗低余量字段，前端不得展示且不得重算覆盖 effective_remaining_pct
          short_window_remaining_pct: 12,
          reset_at: resetAt,
          quota_source: 'official_usage',
          active_signal_count: 0,
        },
      ],
      quota_signals: [],
      summary: {
        total_candidates: 2,
        verified_count: 2,
        degraded_count: 0,
        unreachable_count: 0,
        subscribed_harnesses: ['agy'],
        profile_count: 1,
        active_count: 2,
      },
      recommendations: {
        best_efficiency: 'profile:p-or:deepseek-v4.1-flash',
        fastest_lookup: 'profile:p-or:deepseek-v4.1-flash',
        strongest_reasoning: 'official:agy:gemini-4-hydrogen-xhigh',
        long_context: 'official:agy:gemini-4-hydrogen-xhigh',
        concrete_execution: 'profile:p-or:deepseek-v4.1-flash',
        hybrid_overflow_api: 'profile:p-or:deepseek-v4.1-flash',
      },
      items: [
        {
          candidate_key: 'official:agy:gemini-4-hydrogen-xhigh',
          rank: 1,
          display_name: 'Gemini Hydrogen',
          model_id: 'gemini-4-hydrogen-xhigh',
          source_kind: 'official_subscription',
          source_label: 'agy',
          primary_harness: 'agy',
          health_status: 'verified',
          supports_vision: true,
          capability_score: 96,
          speed_score: 88,
          ttft_ms: 480,
          tps: 84,
          efficiency_score: 92,
        },
        {
          candidate_key: 'profile:p-or:deepseek-v4.1-flash',
          rank: 2,
          display_name: 'DeepSeek v4.1 Flash',
          model_id: 'deepseek-v4.1-flash',
          source_kind: 'profile_api',
          source_label: 'OpenRouter',
          profile_id: 'p-or',
          profile_name: 'OpenRouter',
          primary_harness: 'coreagent',
          health_status: 'verified',
          supports_vision: false,
          capability_score: 88,
          speed_score: 95,
          ttft_ms: 310,
          tps: 120,
          efficiency_score: 91,
        },
      ],
      unavailable_items: [],
    });

    mocks.getHarnessSubscriptions.mockResolvedValue(agySubs);
    mocks.getModelRankings.mockResolvedValue(
      makeAgyRankings('subscription_first', 99, null),
    );

    const { unmount } = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    const weeklyRow = await screen.findByTestId('mrank-lamp-weekly-row');
    expect(weeklyRow).toHaveTextContent('Gemini 周额度');
    expect(weeklyRow).toHaveTextContent('99%');
    expect(screen.getByTestId('mrank-lamp-quota-box')).toHaveTextContent('有效 99%');
    expect(screen.queryByTestId('mrank-lamp-short-row')).not.toBeInTheDocument();

    const ruleAbundant = screen.getByTestId('mrank-lamp-quota-rule');
    expect(ruleAbundant).toHaveTextContent('仅按 Gemini Models 周周期余量判定');
    expect(ruleAbundant).toHaveTextContent('不在多个模型组或 5 小时短窗里取最小值');
    expect(ruleAbundant.textContent).not.toContain('取周余量与 5 小时短窗较小值');
    unmount();

    // 混合分流（无重置时间 & 含重置时间）
    mocks.getModelRankings.mockResolvedValue(
      makeAgyRankings('hybrid_overflow', 16, null),
    );
    const hybridNoReset = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    expect(await screen.findByTestId('mrank-lamp-quota-rule')).toHaveTextContent(
      '低于 20% 或捕获运行期限流时开启混合分流',
    );
    expect(screen.queryByTestId('mrank-lamp-short-row')).not.toBeInTheDocument();
    hybridNoReset.unmount();

    mocks.getModelRankings.mockResolvedValue(
      makeAgyRankings('hybrid_overflow', 16, '2026-12-26T08:00:00+08:00'),
    );
    const hybridWithReset = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    expect(await screen.findByTestId('mrank-lamp-quota-rule')).toHaveTextContent(
      '不在多个模型组或 5 小时短窗里取最小值',
    );
    expect(screen.getByTestId('mrank-lamp-quota-rule')).toHaveTextContent('重置');
    expect(screen.queryByTestId('mrank-lamp-short-row')).not.toBeInTheDocument();
    hybridWithReset.unmount();

    // 兜底态（无重置时间 & 含重置时间 + 英文双语核验）
    mocks.getModelRankings.mockResolvedValue(
      makeAgyRankings('api_fallback', 3, null),
    );
    const fallbackNoReset = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    expect(await screen.findByTestId('mrank-lamp-quota-rule')).toHaveTextContent(
      '无可用官方订阅或余量触及 5% 以下耗尽线时自动切至健康外部接口兜底',
    );
    expect(screen.queryByTestId('mrank-lamp-short-row')).not.toBeInTheDocument();
    fallbackNoReset.unmount();

    await act(async () => {
      await i18n.changeLanguage('en');
    });
    mocks.getModelRankings.mockResolvedValue(
      makeAgyRankings('api_fallback', 3, '2026-12-26T08:00:00+08:00'),
    );
    const fallbackEn = render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);
    const weeklyRowEn = await screen.findByTestId('mrank-lamp-weekly-row');
    expect(weeklyRowEn).toHaveTextContent('Gemini weekly');
    expect(weeklyRowEn).toHaveTextContent('3%');
    expect(screen.queryByTestId('mrank-lamp-short-row')).not.toBeInTheDocument();
    expect(screen.getByTestId('mrank-lamp-quota-rule')).toHaveTextContent(
      'judged solely by Gemini Models weekly quota',
    );
    expect(screen.getByTestId('mrank-lamp-quota-rule')).toHaveTextContent(
      'expected recovery at',
    );
    fallbackEn.unmount();

    // 非 agy 主底座保留原有通用双窗与规则文案
    await act(async () => {
      await i18n.changeLanguage('zh');
    });
    const codexRankings = makeAgyRankings('subscription_first', 72, null);
    codexRankings.main_harness = 'codex';
    codexRankings.harness_quotas = [
      {
        agent_type: 'codex',
        display_name: 'Codex CLI',
        installed: true,
        subscription_status: 'subscribed',
        quota_status: 'abundant',
        effective_remaining_pct: 40,
        weekly_remaining_pct: 72,
        short_window_remaining_pct: 40,
        reset_at: null,
        quota_source: 'official_usage',
        active_signal_count: 0,
      },
    ];
    mocks.getModelRankings.mockResolvedValue(codexRankings);
    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    const codexWeekly = await screen.findByTestId('mrank-lamp-weekly-row');
    expect(codexWeekly).toHaveTextContent('周周期余量');
    expect(codexWeekly.textContent).not.toContain('Gemini Models');
    const codexShort = screen.getByTestId('mrank-lamp-short-row');
    expect(codexShort).toHaveTextContent('5 小时短窗');
    expect(codexShort).toHaveTextContent('40%');
    expect(screen.getByTestId('mrank-lamp-quota-rule')).toHaveTextContent(
      '取周余量与 5 小时短窗较小值',
    );
  });

  it('恢复态（disabled_harnesses: []）：Zone A 还原 2×2 栅格并完整展现全部 4 家外部底座（含 claude）', async () => {
    // 核验 settings.css .mrank-hgrid 已还原为 2×2 对称栅格，而非 De-Claude 3 列布局
    const fsMod = (await import(/* @vite-ignore */ ['node', 'fs'].join(':'))) as {
      readFileSync: (path: string, encoding: string) => string;
    };
    const pathMod = (await import(/* @vite-ignore */ ['node', 'path'].join(':'))) as {
      resolve: (...segments: string[]) => string;
    };
    const proc = (globalThis as unknown as { process: { cwd: () => string } }).process;
    const settingsCssSource = fsMod.readFileSync(
      pathMod.resolve(proc.cwd(), 'src/styles/pages/settings.css'),
      'utf8',
    );
    expect(settingsCssSource).toMatch(
      /\.mrank-hgrid\s*\{[^}]*grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)/s,
    );

    mocks.getHarnessSubscriptions.mockResolvedValue(mkHealthySubscriptions());
    mocks.getModelRankings.mockResolvedValue(
      mkHealthyRankings({
        disabled_harnesses: [],
        main_harness: 'agy',
        routing_mode: 'subscription_first',
        routing_reason_code: 'routing.subscriptionAbundant',
        harness_quotas: [
          {
            agent_type: 'claude',
            display_name: 'Claude Code',
            installed: true,
            subscription_status: 'subscribed',
            quota_status: 'abundant',
            effective_remaining_pct: 90,
          },
          {
            agent_type: 'agy',
            display_name: 'Antigravity CLI',
            installed: true,
            subscription_status: 'subscribed',
            quota_status: 'abundant',
            effective_remaining_pct: 82,
          },
        ],
      }),
    );

    render(<ModelEfficiencySettings onOpenGeneralSubTab={vi.fn()} />);

    expect(await screen.findByTestId('harness-card-claude')).toBeInTheDocument();
    expect(screen.getByTestId('harness-card-agy')).toBeInTheDocument();
    expect(screen.getByTestId('harness-card-codex')).toBeInTheDocument();
    expect(screen.getByTestId('harness-card-opencode')).toBeInTheDocument();
    expect(screen.getByTestId('mrank-meta-sub-count')).toHaveTextContent('2 / 4');
  });
});

// Ensure unused type import stays clean
export type _StatusCheck = ModelRankingStatusResponse;
