import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import { useDataStore } from '@/stores/dataStore';
import type { ProfileTestErrorCode } from '@/api/client';

const getEndpointPresets = vi.fn();
const getCliAgentsStatus = vi.fn();
const testProfile = vi.fn();
const createProfile = vi.fn();
const getProfiles = vi.fn();
const bindRole = vi.fn();
const setHookReviewEnabled = vi.fn();
const markInitComplete = vi.fn();

vi.mock('@/api/client', () => ({
  getEndpointPresets: () => getEndpointPresets(),
  getCliAgentsStatus: () => getCliAgentsStatus(),
  testProfile: (payload: unknown) => testProfile(payload),
  createProfile: (payload: unknown) => createProfile(payload),
  getProfiles: () => getProfiles(),
  bindRole: (role: string, id: string) => bindRole(role, id),
  setHookReviewEnabled: (enabled: boolean) => setHookReviewEnabled(enabled),
  markInitComplete: () => markInitComplete(),
}));

import { InitWizardPage } from '../InitWizardPage';
import { UnconfiguredModelBanner } from '../UnconfiguredModelBanner';
import { cleanPastedApiKey, getApiKeyFormatWarning, buildUniqueProfileName } from '../setupHelpers';

import type { Language, UserConfig } from '@/types/pywebview';

let mockUpdateConfig: ReturnType<typeof vi.fn<(config: Partial<UserConfig>) => Promise<void>>>;
let mockSetLanguage: ReturnType<typeof vi.fn<(language: Language) => void>>;

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(async () => {
  vi.clearAllMocks();
  await i18n.changeLanguage('zh');
  mockUpdateConfig = vi.fn<(config: Partial<UserConfig>) => Promise<void>>().mockResolvedValue(undefined);
  mockSetLanguage = vi.fn<(language: Language) => void>();
  useDataStore.setState({
    config: {
      theme: 'dark',
      language: 'zh',
      agent_language: '',
      max_history_items: 100,
      shortcuts: { send: 'Ctrl+Enter', clear: 'Ctrl+L', settings: 'Ctrl+,' },
    },
    updateConfig: mockUpdateConfig,
    setLanguage: mockSetLanguage,
  });
  getEndpointPresets.mockResolvedValue({
    presets: [
      {
        id: 'deepseek',
        display_name: 'DeepSeek (deepseek-chat)',
        base_url: 'https://api.deepseek.com/anthropic',
        default_model: 'deepseek-chat',
        sonnet_model: 'deepseek-chat',
        haiku_model: 'deepseek-chat',
        responses_url: 'https://api.deepseek.com',
        responses_models: ['deepseek-v4-flash'],
      },
      {
        id: 'aliyun',
        display_name: 'Aliyun Bailian (qwen3-max)',
        base_url: 'https://dashscope.aliyuncs.com/apps/anthropic',
        default_model: 'qwen3-max',
        sonnet_model: 'qwen3-max',
        haiku_model: 'qwen3-max',
        responses_url: null,
        responses_models: [],
      },
      {
        id: 'zhipu',
        display_name: 'Zhipu BigModel (glm-4.5)',
        base_url: 'https://open.bigmodel.cn/api/anthropic',
        default_model: 'glm-4.5',
        sonnet_model: 'glm-4.5',
        haiku_model: 'glm-4.5-air',
        responses_url: null,
        responses_models: [],
      },
      {
        id: 'openrouter',
        display_name: 'OpenRouter (anthropic/claude-sonnet-4)',
        base_url: 'https://openrouter.ai/api',
        default_model: 'anthropic/claude-sonnet-4',
        sonnet_model: 'anthropic/claude-sonnet-4',
        haiku_model: 'anthropic/claude-3.5-haiku',
        responses_url: null,
        responses_models: [],
      },
    ],
  });
  getCliAgentsStatus.mockResolvedValue({ agents: [] });
  getProfiles.mockResolvedValue({
    profiles: [],
    active_profile_id: null,
    active_targets: [],
    worker_profile_id: null,
  });
  markInitComplete.mockResolvedValue({ status: 'ok', init_completed: true });
});

describe('InitWizardPage (PM-RELEASE-20261207-TAURI-CLIENT-1-A · G1–G6)', () => {
  it('G1: 切换语言仅改前端内存态，绝不触发后端 gui_config.json 写盘请求', async () => {
    const onComplete = vi.fn();
    render(<InitWizardPage onComplete={onComplete} />);

    fireEvent.change(screen.getByTestId('setup-lang-select'), {
      target: { value: 'en' },
    });

    await waitFor(() => {
      expect(screen.getByText('Welcome to Frago · Quick Setup')).toBeTruthy();
    });
    expect(mockUpdateConfig).not.toHaveBeenCalled();
    expect(mockSetLanguage).not.toHaveBeenCalled();
  });

  it('G4: 裸机形态下最小字段收口——隐藏 Official 页签、连接档案名、独立回复语言下拉、Responses 字段与 3 个角色复选框', async () => {
    const onComplete = vi.fn();
    const { container } = render(<InitWizardPage onComplete={onComplete} />);

    await waitFor(() => {
      expect(screen.getByText('DeepSeek 官方 · 性价比高、国内直连稳定')).toBeTruthy();
    });

    // 裸机无 Official 页签、无独立 agent_language 下拉、无连接档案名、无角色复选框
    expect(screen.queryByTestId('setup-mode-official')).toBeNull();
    expect(screen.queryByTestId('setup-agent-lang-select')).toBeNull();
    expect(screen.queryByTestId('setup-profile-name')).toBeNull();
    expect(container.querySelectorAll('input[type="checkbox"]').length).toBe(0);

    // 切到自定义服务商时自动展开接口地址与模型名，但非 Codex 场景不出现 Responses 字段
    fireEvent.change(screen.getByTestId('setup-preset-select'), {
      target: { value: 'custom' },
    });
    expect(screen.getByTestId('setup-advanced-panel')).toBeTruthy();
    expect(screen.queryByTestId('setup-codex-responses-fields')).toBeNull();
    expect(screen.queryByTestId('setup-profile-name')).toBeNull();
    expect(container.querySelectorAll('input[type="checkbox"]').length).toBe(0);
  });

  it('G2: 测试连通通过后才落盘 profiles.json、gui_config.json 与 config.json，并自动全绑定角色', async () => {
    const onComplete = vi.fn();
    testProfile.mockResolvedValue({
      ok: true,
      error_code: null,
      message_zh: '连接测试成功，模型响应正常。',
      message_en: 'Connection verified successfully.',
      latency_ms: 120,
      resolved_url: 'https://api.deepseek.com/anthropic',
      resolved_model: 'deepseek-chat',
    });
    createProfile.mockResolvedValue({ status: 'ok', message: 'Profile created' });
    getProfiles
      .mockResolvedValueOnce({
        profiles: [],
        active_profile_id: null,
        active_targets: [],
        worker_profile_id: null,
      })
      .mockResolvedValueOnce({
        profiles: [{ id: 'prof-ds-1', name: 'deepseek' }],
        active_profile_id: null,
        active_targets: [],
        worker_profile_id: null,
      });
    bindRole.mockResolvedValue({ status: 'ok' });
    setHookReviewEnabled.mockResolvedValue({ enabled: true });

    render(<InitWizardPage onComplete={onComplete} />);

    fireEvent.change(screen.getByTestId('setup-api-key'), {
      target: { value: 'sk-valid-deepseek-key-123456' },
    });
    fireEvent.click(screen.getByTestId('setup-save-submit'));

    await waitFor(() => {
      expect(testProfile).toHaveBeenCalledWith(
        expect.objectContaining({
          endpoint_type: 'deepseek',
          api_key: 'sk-valid-deepseek-key-123456',
          default_model: 'deepseek-chat',
        })
      );
      expect(createProfile).toHaveBeenCalledWith(
        expect.objectContaining({
          name: 'deepseek',
          endpoint_type: 'deepseek',
          api_key: 'sk-valid-deepseek-key-123456',
          default_model: 'deepseek-chat',
        })
      );
      expect(bindRole).toHaveBeenCalledWith('lightagent', 'prof-ds-1');
      expect(bindRole).toHaveBeenCalledWith('observer', 'prof-ds-1');
      expect(bindRole).toHaveBeenCalledWith('coreagent', 'prof-ds-1');
      expect(bindRole).toHaveBeenCalledWith('worker', 'prof-ds-1');
      expect(setHookReviewEnabled).toHaveBeenCalledWith(true);
      expect(mockUpdateConfig).toHaveBeenCalledWith({ language: 'zh', agent_language: '' });
      expect(markInitComplete).toHaveBeenCalledTimes(1);
      expect(onComplete).toHaveBeenCalledTimes(1);
    });
  });

  it.each<[ProfileTestErrorCode, string, string]>([
    ['invalid_key_format', '这串内容看起来不是有效的 API 密钥', '重新粘贴'],
    ['invalid_api_key', '服务商拒绝了这把密钥', '核对密钥'],
    ['insufficient_balance', '账户余额不足', '充好了，重试'],
    ['invalid_url', '没有在这个地址找到 AI 接口', '恢复默认地址'],
    ['model_not_found', '找不到名为「deepseek-bad」的模型', '恢复推荐模型'],
    ['network_error', '暂时连不上服务商服务器', '再测一次'],
  ])(
    'G2 + G5: 连通测试失败 (%s) 时展示人话诊断与行动按钮，且绝不落盘任何配置',
    async (errorCode, expectedMsg, expectedAction) => {
      const onComplete = vi.fn();
      testProfile.mockResolvedValue({
        ok: false,
        error_code: errorCode,
        message_zh: expectedMsg,
        message_en: expectedMsg,
      });

      render(<InitWizardPage onComplete={onComplete} />);

      fireEvent.change(screen.getByTestId('setup-api-key'), {
        target: { value: 'sk-test-failure-1234567890' },
      });
      fireEvent.click(screen.getByTestId('setup-save-submit'));

      await waitFor(() => {
        const card = screen.getByTestId('setup-diagnostic-card');
        expect(card.getAttribute('data-error-code')).toBe(errorCode);
        expect(card.textContent).toContain(expectedMsg);
        expect(card.textContent).toContain(expectedAction);
      });

      expect(createProfile).not.toHaveBeenCalled();
      expect(mockUpdateConfig).not.toHaveBeenCalled();
      expect(markInitComplete).not.toHaveBeenCalled();
      expect(onComplete).not.toHaveBeenCalled();
    }
  );

  it('G5: 智能粘贴防呆清洗（去空白/引号/Bearer/从整段中文中提取 sk- 密钥）与获取密钥折叠抽屉', async () => {
    // 纯函数单测覆盖
    expect(cleanPastedApiKey('  "sk-abc123456789"  ').key).toBe('sk-abc123456789');
    expect(cleanPastedApiKey('Bearer sk-bearer123456789')).toEqual(
      expect.objectContaining({ key: 'sk-bearer123456789', strippedBearer: true })
    );
    expect(
      cleanPastedApiKey('您的密钥已创建：sk-extracted-99887766 请妥善保管')
    ).toEqual(
      expect.objectContaining({ key: 'sk-extracted-99887766', extractedFromText: true })
    );
    expect(getApiKeyFormatWarning('中文密钥')).toBe('non_ascii');
    expect(getApiKeyFormatWarning('sk-123')).toBe('too_short');
    expect(getApiKeyFormatWarning('sk-valid-1234567890')).toBeNull();
    expect(buildUniqueProfileName('deepseek', ['deepseek', 'deepseek-2'])).toBe('deepseek-3');

    // UI 集成验证：折叠抽屉 + 粘贴整段文字自动提取
    render(<InitWizardPage onComplete={vi.fn()} />);

    expect(screen.queryByTestId('setup-key-guide-drawer')).toBeNull();
    fireEvent.click(screen.getByTestId('setup-key-guide-toggle'));
    const drawer = screen.getByTestId('setup-key-guide-drawer');
    expect(drawer.textContent).toContain('DeepSeek');
    expect(screen.getByTestId('setup-key-guide-link').getAttribute('href')).toBe(
      'https://platform.deepseek.com'
    );

    // 切换到智谱清言，抽屉内容随之切换
    fireEvent.change(screen.getByTestId('setup-preset-select'), {
      target: { value: 'zhipu' },
    });
    expect(screen.getByTestId('setup-key-guide-link').getAttribute('href')).toBe(
      'https://open.bigmodel.cn'
    );

    // 误粘整段中文文本自动提取 sk- 密钥并给温和提示
    fireEvent.change(screen.getByTestId('setup-api-key'), {
      target: { value: '请复制您的 API 密钥：sk-or-v1-abcdef123456789 切勿泄露' },
    });
    expect((screen.getByTestId('setup-api-key') as HTMLInputElement).value).toBe(
      'sk-or-v1-abcdef123456789'
    );
    expect(screen.getByTestId('setup-paste-notice').textContent).toContain('已自动帮你提取其中的密钥');
  });

  it('G6: 裸机点击「暂不配置」需二次确认；进入驾驶舱后无模型时展示顶部提醒条并可直达配置', async () => {
    const onComplete = vi.fn();
    render(<InitWizardPage onComplete={onComplete} />);

    // 首次点击不直接跳过，先弹出二次确认
    fireEvent.click(screen.getByTestId('setup-skip-bottom'));
    expect(screen.getByTestId('setup-skip-confirm')).toBeTruthy();
    expect(markInitComplete).not.toHaveBeenCalled();

    // 点击确认跳过后才完成初始化
    fireEvent.click(screen.getByTestId('setup-skip-confirm-btn'));
    await waitFor(() => {
      expect(markInitComplete).toHaveBeenCalledTimes(1);
      expect(onComplete).toHaveBeenCalledTimes(1);
    });

    // 驾驶舱顶部提醒条测试
    const onOpenInitWizard = vi.fn();
    render(<UnconfiguredModelBanner onOpenInitWizard={onOpenInitWizard} />);
    await waitFor(() => {
      expect(screen.getByTestId('unconfigured-model-banner')).toBeTruthy();
    });
    fireEvent.click(screen.getByTestId('unconfigured-banner-cta'));
    expect(onOpenInitWizard).toHaveBeenCalledTimes(1);
  });
});
