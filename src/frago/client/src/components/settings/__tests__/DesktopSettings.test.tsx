import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import SettingsPage from '../SettingsPage';
import i18n from '@/i18n';

const mockGetDesktopSettings = vi.fn();
const mockUpdateDesktopSettings = vi.fn();
const mockGetDesktopVoiceCapabilities = vi.fn();

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return {
    ...actual,
    getInitStatus: vi.fn().mockResolvedValue({ current_frago_version: '1.5.153' }),
    getProfiles: vi.fn().mockResolvedValue({ profiles: [] }),
    getModelRankings: vi.fn().mockResolvedValue({
      snapshot_date: null,
      generated_at: null,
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
    getTaskIngestion: vi.fn().mockResolvedValue({ enabled: false, channels: [] }),
    getHookReviewStatus: vi.fn().mockResolvedValue({ lightagent: { status: 'ready' } }),
    getDesktopSettings: (...args: unknown[]) => mockGetDesktopSettings(...args),
    updateDesktopSettings: (...args: unknown[]) => mockUpdateDesktopSettings(...args),
    getDesktopVoiceCapabilities: (...args: unknown[]) => mockGetDesktopVoiceCapabilities(...args),
  };
});

vi.mock('@/hooks/useAgentClients', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useAgentClients')>();
  return {
    ...actual,
    useAgentClients: () => ({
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
      fallbackDefault: 'claude',
      mainDefault: {
        role: 'main',
        agent_kernel: 'claude',
        follows_main: false,
        resolution_source: 'main_default',
        availability: 'ready',
        blocked: false,
        block_reason: null,
      },
      workerDefault: null,
      availability: {},
      loading: false,
      error: null,
    }),
  };
});

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  window.location.hash = '#/settings?tab=desktop';
  mockGetDesktopSettings.mockReset();
  mockGetDesktopSettings.mockResolvedValue({
    narration_mode: 'broadcast',
    continuous_listening: false,
    resolution: '1920×1080',
    fps: 30,
    operator_agent: null,
  });
  mockUpdateDesktopSettings.mockReset();
  mockUpdateDesktopSettings.mockImplementation((patch: Record<string, unknown>) =>
    Promise.resolve({
      narration_mode: 'broadcast',
      continuous_listening: false,
      resolution: '1920×1080',
      fps: 30,
      operator_agent: null,
      ...patch,
    }),
  );
  mockGetDesktopVoiceCapabilities.mockReset();
  mockGetDesktopVoiceCapabilities.mockResolvedValue({
    active_tier: 'tier1_profile_asr_tts',
    stt_backend: 'whisper',
    tier1_profile_configured: true,
    local_stt: { available: false, backend: 'none' },
    browser_speech_fallback: true,
    tts_primary: 'edge',
    tts_local_fallback: { available: true, backend: 'say' },
    echo_window_sec: 8,
    barge_in_supported: true,
    streaming_captions_supported: true,
  });
});

describe('SettingsPage → Desktop tab (Plan A)', () => {
  it('places Desktop between General and Channels, opens directly via ?tab=desktop, and persists all 3 cards cleanly', async () => {
    const { container } = render(<SettingsPage />);

    // 导航顺序验证：常规 -> 模型与效能比 -> 桌面 -> 任务通道
    const navButtons = Array.from(container.querySelectorAll('.settings-nav-item')).map((el) =>
      el.getAttribute('data-testid'),
    );
    expect(navButtons).toEqual([
      'settings-nav-capability',
      'settings-nav-general',
      'settings-nav-models',
      'settings-nav-desktop',
      'settings-nav-channels',
      'settings-nav-appearance',
      'settings-nav-about',
    ]);

    // 通过 ?tab=desktop 直接激活桌面分区
    expect(screen.getByTestId('settings-nav-desktop').className).toContain('active');
    expect(screen.getByTestId('settings-desktop-audio')).toBeTruthy();
    expect(screen.getByTestId('settings-desktop-display')).toBeTruthy();
    expect(screen.getByTestId('settings-desktop-operator')).toBeTruthy();

    await waitFor(() =>
      expect(screen.getByTestId('settings-desktop-voice-status').textContent).toContain('已就绪'),
    );

    // 卡片 1：切换默认声音模式与持续聆听
    const muteBtn = screen
      .getByTestId('settings-desktop-narration')
      .querySelector('[data-mode="mute_audio"]') as HTMLButtonElement;
    fireEvent.click(muteBtn);
    await waitFor(() =>
      expect(mockUpdateDesktopSettings).toHaveBeenCalledWith({ narration_mode: 'mute_audio' }),
    );

    const contSwitch = screen.getByTestId('settings-desktop-continuous');
    fireEvent.click(contSwitch);
    await waitFor(() =>
      expect(mockUpdateDesktopSettings).toHaveBeenCalledWith({ continuous_listening: true }),
    );

    // 卡片 2：分辨率与帧率持久化
    const resSelect = screen.getByTestId('settings-desktop-res') as HTMLSelectElement;
    fireEvent.change(resSelect, { target: { value: '1440×900' } });
    await waitFor(() =>
      expect(mockUpdateDesktopSettings).toHaveBeenCalledWith({ resolution: '1440×900' }),
    );

    const fpsSelect = screen.getByTestId('settings-desktop-fps') as HTMLSelectElement;
    fireEvent.change(fpsSelect, { target: { value: '60' } });
    await waitFor(() => expect(mockUpdateDesktopSettings).toHaveBeenCalledWith({ fps: 60 }));

    // 卡片 3：指定默认操作员与切回跟随全局
    const opSelect = screen.getByTestId('settings-desktop-operator-select') as HTMLSelectElement;
    expect(opSelect.value).toBe('follow');
    fireEvent.change(opSelect, { target: { value: 'codex' } });
    await waitFor(() =>
      expect(mockUpdateDesktopSettings).toHaveBeenCalledWith({ operator_agent: 'codex' }),
    );

    // 零旧称呼与工程黑话校验
    const panelText = container.querySelector('.settings-panel')?.textContent || '';
    for (const forbidden of [
      '导演',
      'Director',
      '消耗设置',
      '消耗明细',
      'Token',
      'LLM',
      'TTS',
      '后台链路',
      'Tier',
      'ApiProfile',
    ]) {
      expect(panelText).not.toContain(forbidden);
    }
  });
});
