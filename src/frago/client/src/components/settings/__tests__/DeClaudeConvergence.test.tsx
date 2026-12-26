/**
 * De-Claude 全前端活跃入口收敛与历史会话只读兼容专项单测（PM-RELEASE-20261221-MODEL-ROUTING-DECLAUDE）。
 *
 * 覆盖：
 * 1) GeneralSettings：去 Claude 后 4 行连接表、Danger Zone 自动选中可用外部底座（非 claude）、存量主底座优雅回退提示条；
 * 2) EmployeeDetailDialog：新建员工不再默认落 claude；存量 pinned 为已停用 claude 时只读回显并阻断再次保存，切回跟随默认后可保存；
 * 3) useClaudeUsage：禁用态（disabled: true 或 disabled_harnesses 含 claude）静默跳过网络请求返回 null；
 * 4) Composer：历史 claude-code 会话 readOnly 态复用既有中性 composer-notice 温和拦截禁续发与禁输入。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import Composer from '@/components/sessionWorkbench/Composer';
import { useClaudeUsage } from '@/hooks/useClaudeUsage';
import {
  isAgentClientsReady,
  resetAgentClientsCache,
  useAgentClients,
  warmupAgentClients,
} from '@/hooks/useAgentClients';

const apiMocks = vi.hoisted(() => ({
  getClaudeUsage: vi.fn(),
  getMainConfig: vi.fn(),
  getProfiles: vi.fn(),
  getConnections: vi.fn(),
  getHookReviewStatus: vi.fn(),
  getDecisionModelSettings: vi.fn(),
  getAgentDefaults: vi.fn(),
  openConfigInVSCode: vi.fn(),
  saveEmployee: vi.fn(),
  fetchEmployee: vi.fn(),
}));

vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return {
    ...actual,
    getClaudeUsage: apiMocks.getClaudeUsage,
    getMainConfig: apiMocks.getMainConfig,
    getProfiles: apiMocks.getProfiles,
    getConnections: apiMocks.getConnections,
    getHookReviewStatus: apiMocks.getHookReviewStatus,
    getDecisionModelSettings: apiMocks.getDecisionModelSettings,
    getAgentDefaults: apiMocks.getAgentDefaults,
    openConfigInVSCode: apiMocks.openConfigInVSCode,
  };
});

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return {
    ...actual,
    getClaudeUsage: apiMocks.getClaudeUsage,
    getMainConfig: apiMocks.getMainConfig,
    getProfiles: apiMocks.getProfiles,
    getConnections: apiMocks.getConnections,
    getHookReviewStatus: apiMocks.getHookReviewStatus,
    getDecisionModelSettings: apiMocks.getDecisionModelSettings,
    getAgentDefaults: apiMocks.getAgentDefaults,
    openConfigInVSCode: apiMocks.openConfigInVSCode,
  };
});

const wsMock = vi.hoisted(() => ({
  useWebSocket: vi.fn((_options?: { enabled?: boolean; messageTypes?: unknown; onMessage?: unknown }) => ({
    isConnected: false,
    lastMessage: null,
    connect: vi.fn(),
    disconnect: vi.fn(),
    send: vi.fn(),
  })),
}));

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: wsMock.useWebSocket,
}));

vi.mock('@/hooks/useEmployees', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useEmployees')>();
  return {
    ...actual,
    saveEmployee: apiMocks.saveEmployee,
    fetchEmployee: apiMocks.fetchEmployee,
  };
});

import GeneralSettings from '../GeneralSettings';
import EmployeeDetailDialog from '@/components/employees/EmployeeDetailDialog';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  vi.clearAllMocks();
  resetAgentClientsCache();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  resetAgentClientsCache();
});

describe('De-Claude 全前端收敛与历史只读兼容', () => {
  it('useClaudeUsage 在禁用态静默跳过 /system/claude-usage 网络请求并返回 null', async () => {
    apiMocks.getClaudeUsage.mockResolvedValue({
      available: true,
      session: { percent: 95, resets_at: '22:00' },
      week_all: null,
      week_model: null,
      checked_at: '2026-12-21T19:00:00Z',
      error: null,
    });

    // 显式 disabled: true 直接跳过请求
    const { result: directDisabled } = renderHook(() => useClaudeUsage({ disabled: true }));
    expect(directDisabled.current).toBeNull();
    expect(apiMocks.getClaudeUsage).not.toHaveBeenCalled();

    // 通过服务端 /api/workbench/agents 返回 disabled_harnesses: ['claude'] 自动跳过
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => ({
          agents: [
            {
              agent_type: 'agy',
              display_name: 'Antigravity CLI',
              installed: true,
              path: '/usr/local/bin/agy',
              family: 'agy',
              selectable: true,
              reason: null,
              id_origin: 'claimed',
            },
          ],
          default: 'agy',
          disabled_harnesses: ['claude'],
        }),
      })),
    );
    await warmupAgentClients({ refresh: true });

    const { result: cacheDisabled } = renderHook(() => useClaudeUsage());
    expect(cacheDisabled.current).toBeNull();
    expect(apiMocks.getClaudeUsage).not.toHaveBeenCalled();
  });

  it('全新无 localStorage 缓存冷启动首帧（agent-clients pending 期间）零 /api/system/claude-usage 请求且不订阅 WS，就绪后按 disabled_harnesses 放行或拦截', async () => {
    localStorage.clear();
    resetAgentClientsCache();

    const sampleUsage = {
      available: true,
      session: { percent: 42, resets_at: '22:00' },
      week_all: null,
      week_model: null,
      checked_at: '2026-12-22T03:00:00Z',
      error: null,
    };
    apiMocks.getClaudeUsage.mockResolvedValue(sampleUsage);

    // 场景 1：冷启动首帧 agent-clients 请求悬而未决，随后返回 disabled_harnesses: ['claude']
    let resolveDisabledFetch!: (res: unknown) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise((resolve) => {
            resolveDisabledFetch = resolve;
          }),
      ),
    );

    expect(isAgentClientsReady()).toBe(false);
    const clientsHook = renderHook(() => useAgentClients(true));
    const usageHook = renderHook(() => useClaudeUsage({ disabled: false }));

    // pending 期间：未就绪、0 次 HTTP 请求、WS 订阅保持关闭
    expect(clientsHook.result.current.ready).toBe(false);
    expect(usageHook.result.current).toBeNull();
    expect(apiMocks.getClaudeUsage).not.toHaveBeenCalled();
    expect(wsMock.useWebSocket).toHaveBeenCalled();
    expect(
      wsMock.useWebSocket.mock.calls.every((call) => call[0]?.enabled === false),
    ).toBe(true);

    // agent-clients 返回 claude 已禁用：就绪态翻 true，仍保持 0 次 HTTP 请求与 WS 关闭
    await act(async () => {
      resolveDisabledFetch({
        ok: true,
        json: async () => ({
          agents: [
            {
              agent_type: 'agy',
              display_name: 'Antigravity CLI',
              installed: true,
              path: '/usr/local/bin/agy',
              family: 'agy',
              selectable: true,
              reason: null,
              id_origin: 'claimed',
            },
          ],
          default: 'agy',
          disabled_harnesses: ['claude'],
        }),
      });
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(clientsHook.result.current.ready).toBe(true);
    });
    expect(isAgentClientsReady()).toBe(true);
    expect(usageHook.result.current).toBeNull();
    expect(apiMocks.getClaudeUsage).not.toHaveBeenCalled();
    expect(
      wsMock.useWebSocket.mock.calls.every((call) => call[0]?.enabled === false),
    ).toBe(true);

    clientsHook.unmount();
    usageHook.unmount();

    // 场景 2：冷启动首帧 pending 期间同样 0 请求；待返回 claude 未禁用时才发起 1 次请求并启用 WS 订阅
    vi.clearAllMocks();
    apiMocks.getClaudeUsage.mockResolvedValue(sampleUsage);
    localStorage.clear();
    resetAgentClientsCache();

    let resolveEnabledFetch!: (res: unknown) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise((resolve) => {
            resolveEnabledFetch = resolve;
          }),
      ),
    );

    const enabledUsageHook = renderHook(() => useClaudeUsage({ disabled: false }));
    const warmPromise = warmupAgentClients();

    expect(isAgentClientsReady()).toBe(false);
    expect(apiMocks.getClaudeUsage).not.toHaveBeenCalled();
    expect(
      wsMock.useWebSocket.mock.calls.every((call) => call[0]?.enabled === false),
    ).toBe(true);

    await act(async () => {
      resolveEnabledFetch({
        ok: true,
        json: async () => ({
          agents: [
            {
              agent_type: 'claude',
              display_name: 'Claude Code',
              installed: true,
              path: '/usr/local/bin/claude',
              family: 'claude-code',
              selectable: true,
              reason: null,
              id_origin: 'caller',
            },
          ],
          default: 'claude',
          disabled_harnesses: [],
        }),
      });
      await warmPromise;
    });

    await waitFor(() => {
      expect(apiMocks.getClaudeUsage).toHaveBeenCalledTimes(1);
      expect(enabledUsageHook.result.current).toEqual(sampleUsage);
    });
    const lastWsCall = wsMock.useWebSocket.mock.calls[wsMock.useWebSocket.mock.calls.length - 1];
    expect(lastWsCall?.[0]?.enabled).toBe(true);
  });

  it('GeneralSettings 洁净 4 行连接表、Danger Zone 自动选中可用外部底座，且展示存量默认回退提示条', async () => {
    apiMocks.getMainConfig.mockResolvedValue({
      agent_core: 'agy',
      language: 'zh',
      api_config: null,
    });
    apiMocks.getProfiles.mockResolvedValue({
      profiles: [],
      active_profile_id: null,
      worker_profile_id: null,
      active_targets: [],
    });
    apiMocks.getConnections.mockResolvedValue({
      connections: [],
      bindings: [],
      harnesses: [
        {
          agent_type: 'coreagent',
          display_name: 'CoreAgent',
          protocol: 'anthropic',
          protocol_label: '内置内核 · Anthropic',
          config_path: '~/.frago/profiles.json',
          installed: true,
          main_profile_id: 'official',
          worker_profile_id: 'follow',
          supports_native_login: false,
        },
        {
          agent_type: 'agy',
          display_name: 'Antigravity CLI',
          protocol: 'gemini',
          protocol_label: 'Gemini',
          config_path: '~/.gemini/antigravity-cli/settings.json',
          installed: true,
          main_profile_id: 'official',
          worker_profile_id: 'follow',
          supports_native_login: true,
        },
        {
          agent_type: 'codex',
          display_name: 'Codex CLI',
          protocol: 'responses',
          protocol_label: 'OpenAI Responses',
          config_path: '~/.codex/config.toml',
          installed: true,
          main_profile_id: 'official',
          worker_profile_id: 'follow',
          supports_native_login: true,
        },
        {
          agent_type: 'opencode',
          display_name: 'opencode',
          protocol: 'anthropic',
          protocol_label: 'Anthropic',
          config_path: '~/.config/opencode/opencode.json',
          installed: true,
          main_profile_id: 'official',
          worker_profile_id: 'follow',
          supports_native_login: true,
        },
      ],
    });
    apiMocks.getHookReviewStatus.mockResolvedValue({ enabled: true });
    apiMocks.getDecisionModelSettings.mockResolvedValue(null);
    apiMocks.getAgentDefaults.mockResolvedValue({
      main: {
        role: 'main',
        agent_kernel: 'agy',
        follows_main: false,
        effective_kernel: 'agy',
        availability: 'ready',
        blocked: false,
        block_reason: null,
        fallback_from: 'claude',
      },
      worker: {
        role: 'worker',
        agent_kernel: null,
        follows_main: true,
        effective_kernel: 'agy',
        availability: 'ready',
        blocked: false,
        block_reason: null,
      },
      availability: { agy: 'ready', codex: 'ready', opencode: 'ready', coreagent: 'ready' },
      follow_main_value: 'follow',
    });
    apiMocks.openConfigInVSCode.mockResolvedValue({ status: 'ok' });

    render(<GeneralSettings />);

    // 展示存量 claude 自动回退至 agy 的提示条
    const fallbackBanner = await screen.findByTestId('agent-default-fallback-main');
    expect(fallbackBanner).toHaveTextContent('claude');
    expect(fallbackBanner).toHaveTextContent('agy');

    // Danger Zone 不再默认选 claude，而是自动落到首个外部可用底座 agy
    fireEvent.click(screen.getByTestId('open-in-vscode-btn'));
    await waitFor(() => {
      expect(apiMocks.openConfigInVSCode).toHaveBeenCalledWith('agy');
    });
  });

  it('EmployeeDetailDialog 编辑存量固定为已停用 claude 的岗位时只读回显并阻断再次保存，切回跟随默认后可保存', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => ({
          agents: [
            {
              agent_type: 'agy',
              display_name: 'Antigravity CLI',
              installed: true,
              path: '/usr/local/bin/agy',
              family: 'agy',
              selectable: true,
              reason: null,
              id_origin: 'claimed',
            },
            {
              agent_type: 'codex',
              display_name: 'Codex CLI',
              installed: true,
              path: '/usr/local/bin/codex',
              family: 'codex',
              selectable: true,
              reason: null,
              id_origin: 'claimed',
            },
          ],
          default: 'agy',
          main_default: {
            role: 'main',
            agent_kernel: 'agy',
            follows_main: false,
            resolution_source: 'main_default',
            availability: 'ready',
            blocked: false,
            block_reason: null,
          },
          availability: { agy: 'ready', codex: 'ready', claude: 'disabled' },
          disabled_harnesses: ['claude'],
        }),
      })),
    );
    apiMocks.fetchEmployee.mockRejectedValue(new Error('offline detail'));
    apiMocks.saveEmployee.mockResolvedValue({
      member_post_id: 'legacy-post',
      title: '老岗位',
      agent_kernel: 'agy',
      kernel_mode: 'follow_main',
    });

    render(
      <EmployeeDetailDialog
        post={{
          member_post_id: 'legacy-post',
          title: '老岗位',
          agent_kernel: 'claude',
          kernel_mode: 'pinned',
          description: '',
          work_scope: '',
          cwd: '/tmp',
          knowledge_domains: [],
          recipes: [],
          data_slots: [],
          schedule_ids: [],
          active_session_ids: [],
          allowed_commands: [],
          created_at: '',
          updated_at: '',
          last_used_at: null,
        }}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    // 提示已临时停用并禁保存
    expect(await screen.findByTestId('emp-kernel-pinned-disabled')).toBeInTheDocument();
    const saveBtn = screen.getByTestId('employee-save');
    expect(saveBtn).toBeDisabled();

    // 切回「跟随默认主 Agent」后解除阻塞可保存
    fireEvent.click(screen.getByTestId('emp-kernel-mode-follow'));
    expect(saveBtn).not.toBeDisabled();
  });

  it('Composer 历史 claude-code 只读态复用既有中性 composer-notice 温和拦截禁续发', () => {
    render(
      <Composer
        sessionId="hist-claude-1"
        family="claude-code"
        readOnly
        onSent={vi.fn()}
      />,
    );

    const notice = screen.getByTestId('composer-notice');
    expect(notice).toHaveAttribute('data-tone', 'plain');
    expect(notice).toHaveAttribute('data-readonly', 'true');
    expect(notice).toHaveTextContent('该工具当前已临时停用');

    const input = screen.getByTestId('composer-input');
    expect(input).toBeDisabled();
  });

  it('恢复态（disabled_harnesses: []）：GeneralSettings 恢复 Claude Code 行与 Main/Worker anthropic 协议过滤，且 Danger Zone 可选 claude', async () => {
    apiMocks.getMainConfig.mockResolvedValue({
      agent_core: 'agy',
      language: 'zh',
      api_config: null,
    });
    apiMocks.getProfiles.mockResolvedValue({
      profiles: [
        {
          id: 'p-anth',
          name: 'Anthropic Ready',
          kind: 'endpoint',
          endpoint_type: 'custom',
          url: 'https://api.example.com/anthropic',
          channels: [{ protocol: 'anthropic', url: 'https://api.example.com/anthropic', models: ['claude-sonnet-4.6'] }],
          api_key_masked: 'sk-a****1234',
          is_active: false,
          created_at: '2026-01-01',
          updated_at: '2026-01-01',
        },
        {
          id: 'p-resp-only',
          name: 'Responses Only',
          kind: 'endpoint',
          endpoint_type: 'custom',
          url: 'https://api.example.com/responses',
          channels: [{ protocol: 'responses', url: 'https://api.example.com/responses', models: ['gpt-5.3-codex'] }],
          api_key_masked: 'sk-r****5678',
          is_active: false,
          created_at: '2026-01-01',
          updated_at: '2026-01-01',
        },
      ],
      active_profile_id: null,
      worker_profile_id: null,
      active_targets: [],
    });
    // 模拟旧后端未返回 harnesses 列表时，使用 DEFAULT_HARNESSES 兜底（含 claude）
    apiMocks.getConnections.mockResolvedValue({
      connections: [],
      bindings: [],
      harnesses: [],
    });
    apiMocks.getHookReviewStatus.mockResolvedValue({ enabled: true });
    apiMocks.getDecisionModelSettings.mockResolvedValue(null);
    apiMocks.getAgentDefaults.mockResolvedValue({
      main: {
        role: 'main',
        agent_kernel: 'agy',
        follows_main: false,
        effective_kernel: 'agy',
        availability: 'ready',
        blocked: false,
        block_reason: null,
      },
      worker: {
        role: 'worker',
        agent_kernel: null,
        follows_main: true,
        effective_kernel: 'agy',
        availability: 'ready',
        blocked: false,
        block_reason: null,
      },
      availability: { agy: 'ready', codex: 'ready', opencode: 'ready', claude: 'ready', coreagent: 'ready' },
      follow_main_value: 'follow',
    });

    render(<GeneralSettings />);

    // DEFAULT_HARNESSES 补回 claude 后，Main 与 Worker 下拉框均出现且对缺少 anthropic 通道的端点置灰禁用
    const claudeDailySelect = (await screen.findByLabelText('Claude Code 日常会话配置')) as HTMLSelectElement;
    const claudeWorkerSelect = screen.getByLabelText('Claude Code 派活 Worker 配置') as HTMLSelectElement;

    const dailyRespOpt = Array.from(claudeDailySelect.options).find((o) => o.value === 'p-resp-only');
    const dailyAnthOpt = Array.from(claudeDailySelect.options).find((o) => o.value === 'p-anth');
    expect(dailyRespOpt?.disabled).toBe(true);
    expect(dailyRespOpt?.textContent).toContain('缺 Anthropic 通道');
    expect(dailyAnthOpt?.disabled).toBe(false);

    const workerRespOpt = Array.from(claudeWorkerSelect.options).find((o) => o.value === 'p-resp-only');
    const workerAnthOpt = Array.from(claudeWorkerSelect.options).find((o) => o.value === 'p-anth');
    expect(workerRespOpt?.disabled).toBe(true);
    expect(workerRespOpt?.textContent).toContain('缺 Anthropic 通道');
    expect(workerAnthOpt?.disabled).toBe(false);

    // Danger Zone 包含 claude 选项
    const dangerZone = screen.getByTestId('zone-danger');
    const dangerSelect = dangerZone.querySelector('select') as HTMLSelectElement;
    expect(Array.from(dangerSelect.options).some((o) => o.value === 'claude')).toBe(true);
  });

  it('恢复态（disabled_harnesses: []）：EmployeeDetailDialog 允许固定 claude 岗位并正常保存', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => ({
          agents: [
            {
              agent_type: 'agy',
              display_name: 'Antigravity CLI',
              installed: true,
              path: '/usr/local/bin/agy',
              family: 'agy',
              selectable: true,
              reason: null,
              id_origin: 'claimed',
            },
            {
              agent_type: 'claude',
              display_name: 'Claude Code',
              installed: true,
              path: '/usr/local/bin/claude',
              family: 'claude-code',
              selectable: true,
              reason: null,
              id_origin: 'caller',
            },
          ],
          default: 'agy',
          main_default: {
            role: 'main',
            agent_kernel: 'agy',
            follows_main: false,
            resolution_source: 'main_default',
            availability: 'ready',
            blocked: false,
            block_reason: null,
          },
          availability: { agy: 'ready', claude: 'ready' },
          disabled_harnesses: [],
        }),
      })),
    );
    apiMocks.fetchEmployee.mockRejectedValue(new Error('offline detail'));

    render(
      <EmployeeDetailDialog
        post={{
          member_post_id: 'claude-post',
          title: 'Claude 专岗',
          agent_kernel: 'claude',
          kernel_mode: 'pinned',
          description: '',
          work_scope: '',
          cwd: '/tmp',
          knowledge_domains: [],
          recipes: [],
          data_slots: [],
          schedule_ids: [],
          active_session_ids: [],
          allowed_commands: [],
          created_at: '',
          updated_at: '',
          last_used_at: null,
        }}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('employee-save')).not.toBeDisabled();
    });
    expect(screen.queryByTestId('emp-kernel-pinned-disabled')).not.toBeInTheDocument();
  });
});
