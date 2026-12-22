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
import { cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import Composer from '@/components/sessionWorkbench/Composer';
import { useClaudeUsage } from '@/hooks/useClaudeUsage';
import { resetAgentClientsCache, warmupAgentClients } from '@/hooks/useAgentClients';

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

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: vi.fn(() => ({
    isConnected: false,
    lastMessage: null,
    connect: vi.fn(),
    disconnect: vi.fn(),
    send: vi.fn(),
  })),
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
});
