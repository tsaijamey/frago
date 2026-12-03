import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import en from '@/i18n/locales/en.json';
import zh from '@/i18n/locales/zh.json';

vi.mock('@/stores/appStore', () => ({
  useAppStore: (selector: (s: { showToast: () => void }) => unknown) =>
    selector({ showToast: () => {} }),
}));

const getMainConfig = vi.fn();
const getProfiles = vi.fn();
const getConnections = vi.fn();
const getAgentDefaults = vi.fn();
const setAgentDefault = vi.fn();
const bindHarness = vi.fn();
const getHarnessModels = vi.fn();
const bindRole = vi.fn();
const deleteProfile = vi.fn();
const getHookReviewStatus = vi.fn();
const setHookReviewEnabled = vi.fn();
const getDecisionModelSettings = vi.fn();
const updateDecisionModelSettings = vi.fn();
const resetDecisionModelSettings = vi.fn();
const openConfigInVSCode = vi.fn();

vi.mock('@/api', () => ({
  getMainConfig: () => getMainConfig(),
  getProfiles: () => getProfiles(),
  getConnections: () => getConnections(),
  getAgentDefaults: () => getAgentDefaults(),
  setAgentDefault: (role: 'main' | 'worker', kernel: string) => setAgentDefault(role, kernel),
  bindHarness: (
    agentType: string,
    role: 'main' | 'worker',
    profileId: string,
    options?: unknown,
  ) =>
    options !== undefined
      ? bindHarness(agentType, role, profileId, options)
      : bindHarness(agentType, role, profileId),
  getHarnessModels: (agentType: string, refresh?: boolean) =>
    getHarnessModels(agentType, refresh),
  bindRole: (role: string, profileId: string) => bindRole(role, profileId),
  deleteProfile: (id: string) => deleteProfile(id),
  getHookReviewStatus: () => getHookReviewStatus(),
  setHookReviewEnabled: (enabled: boolean) => setHookReviewEnabled(enabled),
  getDecisionModelSettings: () => getDecisionModelSettings(),
  updateDecisionModelSettings: (payload: unknown) => updateDecisionModelSettings(payload),
  resetDecisionModelSettings: () => resetDecisionModelSettings(),
  openConfigInVSCode: (agentType?: string) => openConfigInVSCode(agentType),
  getEndpointPresets: vi.fn().mockResolvedValue({ presets: [] }),
  getActivationTargets: vi.fn().mockResolvedValue({ targets: [], default_targets: ['claude'] }),
  createProfile: vi.fn().mockResolvedValue({ status: 'ok' }),
  updateProfile: vi.fn().mockResolvedValue({ status: 'ok' }),
  activateProfile: vi.fn().mockResolvedValue({ status: 'ok' }),
  deactivateProfile: vi.fn().mockResolvedValue({ status: 'ok' }),
  saveCurrentAsProfile: vi.fn().mockResolvedValue({ status: 'ok' }),
}));

import GeneralSettings from '../GeneralSettings';

const SAMPLE_PROFILES = [
  {
    id: 'deepseek',
    name: 'DeepSeek',
    kind: 'endpoint',
    endpoint_type: 'deepseek',
    api_key_masked: 'sk-c****3998',
    url: 'https://api.deepseek.com/anthropic',
    default_model: 'deepseek-chat',
    sonnet_model: 'deepseek-chat',
    haiku_model: 'deepseek-flash',
    context_window: 1000000,
    channels: [
      { protocol: 'anthropic', url: 'https://api.deepseek.com/anthropic', models: ['deepseek-chat'], source: 'profile' },
      { protocol: 'responses', url: 'https://api.deepseek.com', models: ['deepseek-v4-flash'], source: 'preset' },
    ],
    is_active: true,
    created_at: '2026-09-01T00:00:00',
    updated_at: '2026-09-01T00:00:00',
  },
  {
    id: 'openrouter',
    name: 'OpenRouter',
    kind: 'endpoint',
    endpoint_type: 'custom',
    api_key_masked: 'sk-o****9048',
    url: 'https://openrouter.ai/api',
    default_model: 'anthropic/claude-sonnet-4.5',
    sonnet_model: 'anthropic/claude-sonnet-4.5',
    haiku_model: 'deepseek/deepseek-v4.1-flash',
    context_window: 200000,
    channels: [
      { protocol: 'anthropic', url: 'https://openrouter.ai/api', models: ['anthropic/claude-sonnet-4.5'], source: 'profile' },
    ],
    is_active: false,
    created_at: '2026-09-01T00:00:00',
    updated_at: '2026-09-01T00:00:00',
  },
];

const SAMPLE_HARNESSES = [
  {
    agent_type: 'coreagent',
    display_name: 'CoreAgent',
    protocol: 'anthropic',
    protocol_label: '内置内核 · Anthropic',
    config_path: '~/.frago/profiles.json',
    installed: true,
    main_profile_id: 'deepseek',
    worker_profile_id: 'follow',
  },
  {
    agent_type: 'claude',
    display_name: 'Claude Code',
    protocol: 'anthropic',
    protocol_label: 'Anthropic',
    config_path: '~/.claude/settings.json',
    installed: true,
    main_profile_id: 'deepseek',
    worker_profile_id: 'follow',
  },
  {
    agent_type: 'codex',
    display_name: 'Codex CLI',
    protocol: 'responses',
    protocol_label: 'OpenAI Responses',
    config_path: '~/.codex/config.toml',
    installed: true,
    main_profile_id: 'official',
    worker_profile_id: 'deepseek',
  },
  {
    agent_type: 'opencode',
    display_name: 'opencode',
    protocol: 'anthropic',
    protocol_label: 'Anthropic',
    config_path: '~/.config/opencode/opencode.json',
    installed: true,
    main_profile_id: 'openrouter',
    worker_profile_id: 'follow',
  },
  {
    agent_type: 'agy',
    display_name: 'Antigravity CLI',
    protocol: 'gemini',
    protocol_label: 'Gemini / 厂商 CLI',
    config_path: '~/.gemini/antigravity-cli/settings.json',
    installed: true,
    main_profile_id: 'official',
    worker_profile_id: 'follow',
  },
];

/**
 * 两个默认内核槽位的实况。**所有内核一律标成可用**：这条判据在本机读的是真实安装，
 * 不钉住的话用例的答案会随跑用例这台机器上装了什么而变。
 */
const DEFAULT_AGENT_DEFAULTS = {
  main: {
    role: 'main',
    agent_kernel: 'coreagent',
    follows_main: false,
    effective_kernel: 'coreagent',
    availability: 'ready',
    blocked: false,
    block_reason: null,
  },
  worker: {
    role: 'worker',
    agent_kernel: null,
    follows_main: true,
    effective_kernel: 'coreagent',
    availability: 'ready',
    blocked: false,
    block_reason: null,
  },
  availability: {
    claude: 'ready',
    codex: 'ready',
    opencode: 'ready',
    agy: 'ready',
    coreagent: 'ready',
  },
  follow_main_value: 'follow_main',
};

describe('GeneralSettings · 顶部三段切换与多 Harness 独立绑定', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    window.localStorage.clear();
    await i18n.changeLanguage('zh');
    getMainConfig.mockResolvedValue({
      working_directory: '~/.frago',
      auth_method: 'custom',
      resources_installed: true,
      init_completed: true,
    });
    getProfiles.mockResolvedValue({
      profiles: SAMPLE_PROFILES,
      active_profile_id: 'deepseek',
      active_targets: ['claude', 'opencode'],
      worker_profile_id: null,
    });
    getConnections.mockResolvedValue({
      connections: SAMPLE_PROFILES,
      bindings: [
        { role: 'lightagent', profile_id: 'deepseek', connection: SAMPLE_PROFILES[0], targets: [] },
        { role: 'observer', profile_id: null, connection: null, targets: [] },
        { role: 'coreagent', profile_id: 'deepseek', connection: SAMPLE_PROFILES[0], targets: [] },
        { role: 'asr', profile_id: null, connection: SAMPLE_PROFILES[1], targets: [] },
      ],
      vendor_cores: [],
      harnesses: SAMPLE_HARNESSES,
    });
    getAgentDefaults.mockResolvedValue(DEFAULT_AGENT_DEFAULTS);
    getHarnessModels.mockResolvedValue({
      agent_type: 'agy',
      models: [
        { id: 'gemini-4-neon-medium', label: 'Gemini 4 Neon (Medium)' },
        { id: 'gemini-4-hydrogen-medium', label: 'Gemini 4 Hydrogen (Medium)' },
      ],
      source: 'live',
    });
    setAgentDefault.mockImplementation((role: 'main' | 'worker', kernel: string) =>
      Promise.resolve({
        ...DEFAULT_AGENT_DEFAULTS,
        [role]: {
          ...DEFAULT_AGENT_DEFAULTS[role],
          agent_kernel: kernel === 'follow_main' ? null : kernel,
          follows_main: kernel === 'follow_main',
          effective_kernel: kernel === 'follow_main' ? 'coreagent' : kernel,
        },
      })
    );
    getHookReviewStatus.mockResolvedValue({
      enabled: true,
      env_off: false,
      static_rules: { available: true, count: 12 },
      lightagent: { status: 'enabled', profile_name: 'DeepSeek', model: 'deepseek-flash', detail: null },
    });
    getDecisionModelSettings.mockResolvedValue({
      configured: true,
      enabled: true,
      wire: 'decisions',
      url: 'https://api.deepseek.com/v1/decisions',
      model: 'deepseek-chat',
      has_api_key: true,
      api_key_masked: 'sk-****',
      temperature: null,
    });
    bindHarness.mockResolvedValue({ status: 'ok' });
    bindRole.mockResolvedValue({ status: 'ok' });
    openConfigInVSCode.mockResolvedValue({ status: 'ok' });
  });

  it('默认内核卡片：两个槽位并列，用不了的项常态置灰并写明是哪一种', async () => {
    // 当前默认设成一家可用的（claude），这样「用不了的两家」都是「一直就不能选」，
    // 而不是「回显的失效默认」——两者的文案不同，这里要验的是常态置灰那一种。
    getAgentDefaults.mockResolvedValue({
      ...DEFAULT_AGENT_DEFAULTS,
      main: {
        ...DEFAULT_AGENT_DEFAULTS.main,
        agent_kernel: 'claude',
        effective_kernel: 'claude',
      },
      availability: {
        claude: 'ready',
        codex: 'ready',
        opencode: 'ready',
        agy: 'not_installed',
        coreagent: 'no_connection',
      },
    });
    render(<GeneralSettings />);

    await screen.findByTestId('zone-agent-defaults');
    const mainSelect = screen.getByTestId('agent-default-select-main') as HTMLSelectElement;

    const opt = (value: string) =>
      Array.from(mainSelect.querySelectorAll('option')).find((o) => o.value === value);

    // 用不了的两家置灰，且各标各的原因——把「没配连接」说成「没装」会把人指错方向。
    expect(opt('agy')?.disabled).toBe(true);
    expect(opt('agy')?.textContent).toContain('未安装');
    expect(opt('coreagent')?.disabled).toBe(true);
    expect(opt('coreagent')?.textContent).toContain('未配置连接');
    // 能用的那几家不置灰。
    expect(opt('claude')?.disabled).toBe(false);

    // worker 槽位首项是「跟随默认主 Agent」。
    const workerSelect = screen.getByTestId('agent-default-select-worker') as HTMLSelectElement;
    expect(workerSelect.options[0].value).toBe('follow_main');
  });

  it('默认内核卡片：配好的那家失效时回显它并亮琥珀警示条与修复入口', async () => {
    getAgentDefaults.mockResolvedValue({
      ...DEFAULT_AGENT_DEFAULTS,
      main: {
        ...DEFAULT_AGENT_DEFAULTS.main,
        agent_kernel: 'agy',
        effective_kernel: 'agy',
        availability: 'not_installed',
        blocked: true,
        block_reason: 'agent.defaultNotInstalled',
      },
      availability: { ...DEFAULT_AGENT_DEFAULTS.availability, agy: 'not_installed' },
    });
    render(<GeneralSettings />);

    await screen.findByTestId('zone-agent-defaults');
    const mainSelect = screen.getByTestId('agent-default-select-main') as HTMLSelectElement;

    // 回显失效值，且它**能选中**——不然浏览器根本摆不出这个值。
    expect(mainSelect.value).toBe('agy');
    const staleOption = Array.from(mainSelect.querySelectorAll('option')).find(
      (o) => o.value === 'agy',
    );
    expect(staleOption?.disabled).toBe(false);
    expect(staleOption?.textContent).toContain('已失效');

    // 琥珀警示条 + 修复入口。
    const banner = screen.getByTestId('agent-default-stale-main');
    expect(banner.textContent).toContain('上次设为默认的');
    expect(screen.getByTestId('agent-default-fix-main').textContent).toBe('检查安装环境');
  });

  it('默认内核卡片：缺连接的那一家给的是「前往 AI 服务商」而不是「检查安装环境」', async () => {
    getAgentDefaults.mockResolvedValue({
      ...DEFAULT_AGENT_DEFAULTS,
      main: {
        ...DEFAULT_AGENT_DEFAULTS.main,
        agent_kernel: 'coreagent',
        effective_kernel: 'coreagent',
        availability: 'no_connection',
        blocked: true,
        block_reason: 'agent.defaultNoConnection',
      },
      availability: { ...DEFAULT_AGENT_DEFAULTS.availability, coreagent: 'no_connection' },
    });
    render(<GeneralSettings />);

    await screen.findByTestId('agent-default-stale-main');

    expect(screen.getByTestId('agent-default-fix-main').textContent).toBe('前往 AI 服务商');
  });

  it('默认内核卡片：改选可用项后失效项退回置灰、警示条消失', async () => {
    getAgentDefaults.mockResolvedValue({
      ...DEFAULT_AGENT_DEFAULTS,
      main: {
        ...DEFAULT_AGENT_DEFAULTS.main,
        agent_kernel: 'agy',
        effective_kernel: 'agy',
        availability: 'not_installed',
        blocked: true,
        block_reason: 'agent.defaultNotInstalled',
      },
      availability: { ...DEFAULT_AGENT_DEFAULTS.availability, agy: 'not_installed' },
    });
    render(<GeneralSettings />);

    await screen.findByTestId('agent-default-stale-main');
    const mainSelect = screen.getByTestId('agent-default-select-main') as HTMLSelectElement;

    fireEvent.change(mainSelect, { target: { value: 'claude' } });

    await waitFor(() => expect(setAgentDefault).toHaveBeenCalledWith('main', 'claude'));
    // 桩按调用参数算出的新实况：claude 可用，警示条随之消失。
    await waitFor(() =>
      expect(screen.queryByTestId('agent-default-stale-main')).toBeNull(),
    );
    expect(mainSelect.value).toBe('claude');
  });

  it('默认展示 5 行 Harness 工具矩阵（含 CoreAgent）与 4 工具 Danger Zone，并可独立切换绑定', async () => {
    render(<GeneralSettings />);

    await screen.findByTestId('zone-harnesses');
    expect(screen.getByTestId('harness-row-coreagent')).toBeTruthy();
    expect(screen.getByTestId('harness-row-claude')).toBeTruthy();
    expect(screen.getByTestId('harness-row-codex')).toBeTruthy();
    expect(screen.getByTestId('harness-row-opencode')).toBeTruthy();
    expect(screen.getByTestId('harness-row-agy')).toBeTruthy();

    // Codex 日常会话下拉中，不带 Responses 通道的 OpenRouter 应被禁用
    const codexMainSelect = screen.getByLabelText('Codex CLI 日常会话配置') as HTMLSelectElement;
    const orOption = Array.from(codexMainSelect.querySelectorAll('option')).find(
      (o) => o.value === 'openrouter',
    );
    expect(orOption?.disabled).toBe(true);

    // 切换 Codex 日常会话到 deepseek
    fireEvent.change(codexMainSelect, { target: { value: 'deepseek' } });
    await waitFor(() => expect(bindHarness).toHaveBeenCalledWith('codex', 'main', 'deepseek'));

    // Danger Zone 不包含 coreagent，可选择 opencode 并用 VSCode 打开
    const dangerSelect = screen.getByLabelText('选择要打开的 Harness 原生配置文件') as HTMLSelectElement;
    const dangerValues = Array.from(dangerSelect.querySelectorAll('option')).map((o) => o.value);
    expect(dangerValues).toEqual(['claude', 'codex', 'opencode', 'agy']);
    fireEvent.change(dangerSelect, { target: { value: 'opencode' } });
    fireEvent.click(screen.getByTestId('open-in-vscode-btn'));
    await waitFor(() => expect(openConfigInVSCode).toHaveBeenCalledWith('opencode'));
  });

  it('切换到「旁路与轻量 AI」与「AI 服务商」子视图，展示 4 行旁路 AI（含桌面语音识别 asr）且正确汇总反向引用气泡与报错提示', async () => {
    render(<GeneralSettings />);
    await screen.findByTestId('zone-harnesses');

    // 切到「旁路与轻量 AI」
    fireEvent.click(screen.getByTestId('general-tab-sidecar'));
    expect(await screen.findByTestId('zone-sidecar-ai')).toBeTruthy();
    expect(screen.getByTestId('sidecar-lightagent')).toBeTruthy();
    expect(screen.getByTestId('sidecar-observer')).toBeTruthy();
    expect(screen.getByTestId('sidecar-asr')).toBeTruthy();
    expect(screen.queryByTestId('sidecar-coreagent')).toBeNull();
    expect(screen.getByTestId('sidecar-decision')).toBeTruthy();

    // 验证桌面语音识别（asr）行支持自动匹配展示、切换绑定与报错提示
    const asrSelect = screen.getByLabelText('桌面语音识别服务商') as HTMLSelectElement;
    expect(asrSelect.value).toBe('');
    expect(screen.getByText('OpenRouter · anthropic/claude-sonnet-4.5')).toBeTruthy();

    fireEvent.change(asrSelect, { target: { value: 'deepseek' } });
    await waitFor(() => expect(bindRole).toHaveBeenCalledWith('asr', 'deepseek'));

    const refreshedAsrSelect = (await screen.findByTestId('sidecar-asr-select')) as HTMLSelectElement;
    bindRole.mockResolvedValueOnce({ status: 'error', error: '厂商 CLI 无 API 密钥，无法绑定至 asr' });
    fireEvent.change(refreshedAsrSelect, { target: { value: 'openrouter' } });
    expect((await screen.findByTestId('general-bind-err')).textContent).toContain(
      '厂商 CLI 无 API 密钥，无法绑定至 asr',
    );

    // 展开决策模型内联配置
    fireEvent.click(screen.getByTestId('decision-model-toggle-btn'));
    expect(screen.getByTestId('decision-model-wire-select')).toBeTruthy();

    // 切到「AI 服务商」：首层最多 2 个芯片 + +2 展开按钮，自动回退带 (自动) 后缀
    fireEvent.click(screen.getByTestId('general-tab-profiles'));
    expect(await screen.findByTestId('zone-profiles')).toBeTruthy();
    expect(screen.getByTestId('profile-row-deepseek')).toBeTruthy();
    expect(screen.getByText('CoreAgent 日常')).toBeTruthy();
    expect(screen.getByText('Claude Code 日常')).toBeTruthy();
    expect(screen.queryByText('Codex CLI Worker')).toBeNull();
    const deepseekRefsToggle = screen.getByTestId('profile-refs-toggle-deepseek');
    expect(deepseekRefsToggle.textContent).toBe('+2');
    fireEvent.click(deepseekRefsToggle);
    expect(deepseekRefsToggle.textContent).toBe('−');
    expect(screen.getByText('Codex CLI Worker')).toBeTruthy();
    expect(screen.getByText('轻量 AI')).toBeTruthy();
    expect(screen.getByText('桌面语音识别 (自动)')).toBeTruthy();
    expect(screen.queryByText('内核代理')).toBeNull();
  });

  it('英文 locale 下三段子视图渲染全英文文案，无残留硬编码中文，且 en/zh 翻译键完全对称', async () => {
    await i18n.changeLanguage('en');
    const { container } = render(<GeneralSettings />);

    await screen.findByTestId('zone-harnesses');
    expect(screen.getByText('Harness Tools')).toBeTruthy();
    expect(screen.getByText('Sidecar & Light AI')).toBeTruthy();
    expect(screen.getByText('AI Providers')).toBeTruthy();
    expect(screen.getByText('Anthropic (Core)')).toBeTruthy();
    expect(screen.getByText('Gemini')).toBeTruthy();
    expect(container.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    // 切换到 Sidecar & Light AI 并展开决策模型配置
    fireEvent.click(screen.getByTestId('general-tab-sidecar'));
    await screen.findByTestId('zone-sidecar-ai');
    expect(screen.getByTestId('sidecar-asr')).toBeTruthy();
    fireEvent.click(screen.getByTestId('decision-model-toggle-btn'));
    expect(screen.getByTestId('decision-model-wire-select')).toBeTruthy();
    expect(container.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    // 切换到 AI Providers
    fireEvent.click(screen.getByTestId('general-tab-profiles'));
    await screen.findByTestId('zone-profiles');
    expect(screen.getByText('CoreAgent Daily')).toBeTruthy();
    expect(screen.getByText('Claude Code Daily')).toBeTruthy();
    fireEvent.click(screen.getByTestId('profile-refs-toggle-deepseek'));
    expect(screen.getByText('Codex CLI Worker')).toBeTruthy();
    expect(screen.getByText('Desktop ASR (auto)')).toBeTruthy();
    expect(container.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    // 校验 en.json 与 zh.json 中 settings.general 递归键路径完全对称
    const collectKeys = (obj: Record<string, unknown>, prefix = ''): string[] =>
      Object.keys(obj)
        .sort()
        .flatMap((k) => {
          const full = prefix ? `${prefix}.${k}` : k;
          const val = obj[k];
          return val && typeof val === 'object' && !Array.isArray(val)
            ? collectKeys(val as Record<string, unknown>, full)
            : [full];
        });

    expect(collectKeys(en.settings.general)).toEqual(collectKeys(zh.settings.general));
  });

  it('AI 服务商列表与下拉选项支持按名称 A→Z / Z→A 排序并持久化到 localStorage', async () => {
    const unsortedProfiles = [
      {
        ...SAMPLE_PROFILES[1],
        id: 'zeta',
        name: 'Zeta 10',
      },
      {
        ...SAMPLE_PROFILES[0],
        id: 'alpha',
        name: 'alpha 2',
      },
      {
        ...SAMPLE_PROFILES[1],
        id: 'groq',
        name: 'Groq Whisper',
        url: null,
        default_model: null,
        haiku_model: null,
        channels: [
          {
            protocol: 'responses',
            url: 'https://api.groq.com/openai/v1',
            models: ['whisper-large-v3-turbo'],
            source: 'profile' as const,
          },
        ],
      },
    ];
    getProfiles.mockResolvedValue({
      profiles: unsortedProfiles,
      active_profile_id: 'alpha',
      active_targets: ['claude'],
      worker_profile_id: null,
    });
    getConnections.mockResolvedValue({
      connections: unsortedProfiles,
      bindings: [],
      vendor_cores: [],
      harnesses: SAMPLE_HARNESSES,
    });

    const { unmount } = render(<GeneralSettings />);
    await screen.findByTestId('zone-harnesses');

    // Harness 下拉默认按名称 A→Z 排列
    const claudeSelect = screen.getByLabelText('Claude Code 日常会话配置') as HTMLSelectElement;
    const optionValues = Array.from(claudeSelect.querySelectorAll('option'))
      .map((o) => o.value)
      .filter((v) => v !== 'official');
    expect(optionValues).toEqual(['alpha', 'groq', 'zeta']);

    // 切到 AI 服务商表，默认 A→Z
    fireEvent.click(screen.getByTestId('general-tab-profiles'));
    const zone = await screen.findByTestId('zone-profiles');
    const getRowIds = () =>
      Array.from(zone.querySelectorAll('tbody tr[data-testid^="profile-row-"]')).map((tr) =>
        tr.getAttribute('data-testid')?.replace('profile-row-', ''),
      );
    expect(getRowIds()).toEqual(['alpha', 'groq', 'zeta']);

    // 无 default_model 的纯通道 profile 展示通道模型与端点 host
    expect(screen.getByText('whisper-large-v3-turbo')).toBeTruthy();
    expect(screen.getByText(/api\.groq\.com/)).toBeTruthy();

    // 切换到 Z→A 逆序
    fireEvent.click(screen.getByTestId('profile-sort-desc'));
    expect(getRowIds()).toEqual(['zeta', 'groq', 'alpha']);
    expect(window.localStorage.getItem('frago.settings.profiles.sortOrder')).toBe('desc');

    // 重新挂载仍保持用户持久化的 Z→A 偏好
    unmount();
    render(<GeneralSettings />);
    await screen.findByTestId('zone-harnesses');
    fireEvent.click(screen.getByTestId('general-tab-profiles'));
    const remountZone = await screen.findByTestId('zone-profiles');
    const remountRowIds = Array.from(
      remountZone.querySelectorAll('tbody tr[data-testid^="profile-row-"]'),
    ).map((tr) => tr.getAttribute('data-testid')?.replace('profile-row-', ''));
    expect(remountRowIds).toEqual(['zeta', 'groq', 'alpha']);

    // 点击表头排序按钮可切回 A→Z
    fireEvent.click(screen.getByTestId('profile-sort-toggle'));
    const toggledRowIds = Array.from(
      remountZone.querySelectorAll('tbody tr[data-testid^="profile-row-"]'),
    ).map((tr) => tr.getAttribute('data-testid')?.replace('profile-row-', ''));
    expect(toggledRowIds).toEqual(['alpha', 'groq', 'zeta']);
    expect(window.localStorage.getItem('frago.settings.profiles.sortOrder')).toBe('asc');
  });

  it('缺 Key / 未配置 / 已停用配置展示 .fix-btn 一步修复按钮', async () => {
    await i18n.changeLanguage('en');
    getDecisionModelSettings.mockResolvedValue({
      configured: false,
      enabled: false,
      wire: 'decisions',
      url: null,
      model: null,
      has_api_key: false,
      api_key_masked: null,
      temperature: null,
    });
    getHookReviewStatus.mockResolvedValue({
      enabled: true,
      effective: false,
      env_disabled: false,
      lightagent: { status: 'no_key', model: null, provider: null, reason: 'no key' },
    });
    getProfiles.mockResolvedValue({
      profiles: [
        {
          ...SAMPLE_PROFILES[0],
          id: 'nokey_ep',
          name: 'Empty Key Endpoint',
          api_key_masked: '',
        },
        {
          ...SAMPLE_PROFILES[1],
          id: 'wb_old',
          name: 'WorkBuddy Local',
          kind: 'workbuddy',
        },
      ],
      active_profile_id: null,
      active_targets: ['claude'],
      worker_profile_id: null,
    });

    render(<GeneralSettings />);
    await screen.findByTestId('zone-harnesses');

    fireEvent.click(screen.getByTestId('general-tab-sidecar'));
    expect(await screen.findByTestId('sidecar-lightagent-fix')).toBeTruthy();
    expect(screen.getByTestId('sidecar-decision-fix')).toBeTruthy();

    fireEvent.click(screen.getByTestId('general-tab-profiles'));
    expect(await screen.findByTestId('profile-fix-nokey_ep')).toBeTruthy();
    expect(screen.getByTestId('profile-fix-wb_old')).toBeTruthy();
  });

  it('Sidecar 动态角色数、Why 原理微卡展开、env_off 徽标、无重复标签与 Decision Model 完整表单闭环', async () => {
    await i18n.changeLanguage('en');
    getHookReviewStatus.mockResolvedValue({
      enabled: false,
      env_off: true,
      static_rules: { available: true, count: 12 },
      lightagent: { status: 'enabled', profile_name: 'DeepSeek', model: 'deepseek-flash', detail: null },
    });
    updateDecisionModelSettings.mockResolvedValue({
      configured: true,
      enabled: false,
      wire: 'decisions',
      url: 'https://api.deepseek.com/v1/decisions',
      model: 'deepseek-chat',
      has_api_key: true,
      api_key_masked: 'sk-****',
      temperature: 0.7,
    });

    render(<GeneralSettings />);
    await screen.findByTestId('zone-harnesses');

    // Tab 徽标动态读取 SIDECAR_ROLE_IDS.length (= 4)
    const sidecarTab = screen.getByTestId('general-tab-sidecar');
    expect(sidecarTab.textContent).toContain('4');

    fireEvent.click(sidecarTab);
    const zone = await screen.findByTestId('zone-sidecar-ai');

    // 无原始 <code> 标签且无重复 "Decision Model · Decision Model"
    expect(zone.querySelectorAll('code').length).toBe(0);
    expect(zone.textContent).not.toContain('Decision Model · Decision Model');

    // env_off 时展示警告徽标，且行内徽标不超过 1 个
    expect(screen.getByText('ENV OFF')).toBeTruthy();
    expect(screen.getByTestId('sidecar-lightagent').querySelectorAll('.s-kind, .s-pill').length).toBe(1);

    // 点击 Why 按钮展开/收起原理说明
    expect(screen.queryByTestId('sidecar-why-box-lightagent')).toBeNull();
    fireEvent.click(screen.getByTestId('sidecar-why-btn-lightagent'));
    expect(screen.getByTestId('sidecar-why-box-lightagent')).toBeTruthy();
    fireEvent.click(screen.getByTestId('sidecar-why-btn-lightagent'));
    expect(screen.queryByTestId('sidecar-why-box-lightagent')).toBeNull();

    // 行内快捷开关直接切换 Decision Model enabled 状态
    fireEvent.click(screen.getByTestId('decision-model-quick-toggle'));
    await waitFor(() =>
      expect(updateDecisionModelSettings).toHaveBeenCalledWith(
        expect.objectContaining({ enabled: false }),
      ),
    );

    // 展开表单提交 temperature 与 clear_api_key
    fireEvent.click(screen.getByTestId('decision-model-toggle-btn'));
    fireEvent.change(screen.getByTestId('decision-model-temperature-input'), {
      target: { value: '0.7' },
    });
    fireEvent.click(screen.getByTestId('decision-model-clear-key-btn'));
    fireEvent.click(screen.getByTestId('decision-model-save-btn'));
    await waitFor(() =>
      expect(updateDecisionModelSettings).toHaveBeenLastCalledWith(
        expect.objectContaining({ temperature: 0.7, clear_api_key: true }),
      ),
    );
  });

  it('仅 Worker 为自定义绑定时仍展示全部重置按钮，删除被引用的服务商时弹窗列出受影响绑定', async () => {
    await i18n.changeLanguage('en');
    getConnections.mockResolvedValue({
      connections: SAMPLE_PROFILES,
      bindings: [
        { role: 'lightagent', profile_id: 'deepseek', connection: SAMPLE_PROFILES[0], targets: [] },
        { role: 'observer', profile_id: null, connection: null, targets: [] },
        { role: 'asr', profile_id: null, connection: null, targets: [] },
      ],
      vendor_cores: [],
      harnesses: SAMPLE_HARNESSES.map((h) => ({
        ...h,
        main_profile_id: 'official',
        worker_profile_id: h.agent_type === 'codex' ? 'deepseek' : 'follow',
      })),
    });

    render(<GeneralSettings />);
    await screen.findByTestId('zone-harnesses');

    // 仅 codex worker_profile_id !== 'follow'，应展示重置按钮并调用 bindHarness('codex', 'worker', 'follow')
    const revertBtn = screen.getByTestId('revert-all-harnesses-btn');
    fireEvent.click(revertBtn);
    await waitFor(() => expect(bindHarness).toHaveBeenCalledWith('codex', 'worker', 'follow'));

    // 切到 AI Providers，验证行操作按钮具备明确的 aria-label，且点击删除被引用的 DeepSeek 时弹窗展示受影响绑定列表
    fireEvent.click(screen.getByTestId('general-tab-profiles'));
    await screen.findByTestId('zone-profiles');
    expect(screen.getByLabelText('Edit DeepSeek')).toBeTruthy();
    expect(screen.getByLabelText('Delete DeepSeek')).toBeTruthy();
    fireEvent.click(screen.getByTestId('delete-profile-deepseek'));
    const warn = await screen.findByTestId('delete-profile-affected-warn');
    expect(warn.textContent).toContain('Codex CLI Worker');
    expect(warn.textContent).toContain('Light AI');
  });

  it('原生登录态下展示紧凑模型选择器，支持选择、自定义、刷新与跟随日常继承透出', async () => {
    getConnections.mockResolvedValue({
      connections: SAMPLE_PROFILES,
      bindings: [
        { role: 'lightagent', profile_id: 'deepseek', connection: SAMPLE_PROFILES[0], targets: [] },
        { role: 'observer', profile_id: null, connection: null, targets: [] },
        { role: 'asr', profile_id: null, connection: null, targets: [] },
      ],
      vendor_cores: [],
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
          protocol_label: 'Gemini / 厂商 CLI',
          config_path: '~/.gemini/antigravity-cli/settings.json',
          installed: true,
          main_profile_id: 'official',
          worker_profile_id: 'follow',
          supports_native_login: true,
          main_native_model: 'gemini-4-neon-medium',
          worker_native_model: null,
          detected_native_model: 'Gemini 4 Neon (Medium)',
        },
        {
          agent_type: 'claude',
          display_name: 'Claude Code',
          protocol: 'anthropic',
          protocol_label: 'Anthropic',
          config_path: '~/.claude/settings.json',
          installed: true,
          main_profile_id: 'official',
          worker_profile_id: 'official',
          supports_native_login: true,
          main_native_model: null,
          worker_native_model: 'haiku',
          detected_native_model: 'sonnet',
        },
      ],
    });

    render(<GeneralSettings />);
    await screen.findByTestId('zone-harnesses');

    // coreagent 不支持原生登录，不渲染原生模型选择器
    expect(screen.queryByTestId('native-model-picker-coreagent-main')).toBeNull();
    expect(screen.queryByTestId('native-model-picker-coreagent-worker')).toBeNull();

    // agy 日常列出现原生模型选择器；Worker 为 follow 时不渲染输入框但透出继承结果
    const agyMainSelect = (await screen.findByTestId(
      'native-model-select-agy-main',
    )) as HTMLSelectElement;
    expect(agyMainSelect.value).toBe('gemini-4-neon-medium');
    expect(screen.queryByTestId('native-model-picker-agy-worker')).toBeNull();
    const agyRow = screen.getByTestId('harness-row-agy');
    expect(agyRow.textContent).toContain('跟随日常 · 原生登录 (gemini-4-neon-medium)');

    // claude 日常与 Worker 均为 official，两列均出现原生模型选择器
    expect(screen.getByTestId('native-model-picker-claude-main')).toBeTruthy();
    const claudeWorkerSelect = screen.getByTestId(
      'native-model-select-claude-worker',
    ) as HTMLSelectElement;
    expect(claudeWorkerSelect.value).toBe('haiku');

    // 切换 agy 日常模型触发 PUT 带 updateNativeModel: true
    fireEvent.change(agyMainSelect, { target: { value: 'gemini-4-hydrogen-medium' } });
    await waitFor(() =>
      expect(bindHarness).toHaveBeenCalledWith('agy', 'main', 'official', {
        nativeModel: 'gemini-4-hydrogen-medium',
        updateNativeModel: true,
      }),
    );

    // 点击刷新按钮触发 force_refresh=true
    fireEvent.click(screen.getByTestId('native-model-refresh-agy-main'));
    await waitFor(() => expect(getHarnessModels).toHaveBeenCalledWith('agy', true));
  });
});
