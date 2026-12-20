import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import DesktopPage from '../DesktopPage';
import i18n from '@/i18n';
import { usePageStore } from '@/stores/pageStore';
import { emitDesktopSettingsUpdated } from '@/api/client';

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({ isConnected: true }),
}));

const mockUseAgentClients = vi.fn();

vi.mock('@/hooks/useAgentClients', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useAgentClients')>();
  return {
    ...actual,
    useAgentClients: (...args: unknown[]) => mockUseAgentClients(...args),
  };
});

const mockGetDesktopSettings = vi.fn();
const mockGetDesktopNarrationMode = vi.fn();
const mockSetDesktopNarrationMode = vi.fn();

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return {
    ...actual,
    getActiveDesktopSession: vi.fn().mockResolvedValue({
      session_id: null,
      employee: 'desktop-operator',
      restored: false,
    }),
    getDesktopSettings: (...args: unknown[]) => mockGetDesktopSettings(...args),
    getDesktopNarrationMode: (...args: unknown[]) => mockGetDesktopNarrationMode(...args),
    setDesktopNarrationMode: (...args: unknown[]) => mockSetDesktopNarrationMode(...args),
  };
});

const SAMPLE_AGENTS = [
  {
    agent_type: 'claude',
    display_name: 'Claude Code',
    installed: true,
    path: '/usr/local/bin/claude',
    family: 'claude-code',
    selectable: true,
    reason: null,
    id_origin: 'caller' as const,
  },
  {
    agent_type: 'coreagent',
    display_name: 'CoreAgent',
    installed: true,
    path: '/Users/frago/.frago/bin/frago-core',
    family: 'coreagent',
    selectable: false,
    reason: 'agent.noConnection',
    id_origin: 'caller' as const,
  },
  {
    agent_type: 'codex',
    display_name: 'Codex CLI',
    installed: true,
    path: '/usr/local/bin/codex',
    family: 'codex',
    selectable: true,
    reason: null,
    id_origin: 'claimed' as const,
  },
];

const MAIN_DEFAULT = {
  role: 'main' as const,
  agent_kernel: 'claude',
  follows_main: false,
  resolution_source: 'main_default',
  availability: 'ready',
  blocked: false,
  block_reason: null,
};

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  mockGetDesktopSettings.mockReset();
  mockGetDesktopSettings.mockResolvedValue({
    narration_mode: 'broadcast',
    continuous_listening: false,
    resolution: '1920×1080',
    fps: 30,
    operator_agent: null,
  });
  mockGetDesktopNarrationMode.mockReset();
  mockGetDesktopNarrationMode.mockResolvedValue({ narration_mode: 'broadcast' });
  mockSetDesktopNarrationMode.mockReset();
  mockSetDesktopNarrationMode.mockImplementation((mode: string) =>
    Promise.resolve({ narration_mode: mode }),
  );
  mockUseAgentClients.mockReturnValue({
    agents: SAMPLE_AGENTS,
    fallbackDefault: 'claude',
    mainDefault: MAIN_DEFAULT,
    workerDefault: null,
    availability: {},
    loading: false,
    error: null,
  });
  usePageStore.setState({
    currentPage: 'desktop',
    desktopSessionId: null,
    desktopExplicitSessionId: null,
  });
});

describe('DesktopPage (Plan A · Minimal Single-Row Header)', () => {
  it('renders single-row header with only 4 controls, clean title, zero removed legacy widgets, and settings link', async () => {
    const { container } = render(<DesktopPage />);
    const iframe = container.querySelector('iframe.dt-frame') as HTMLIFrameElement;
    expect(iframe).toBeTruthy();

    const posted: Record<string, unknown>[] = [];
    Object.defineProperty(iframe, 'contentWindow', {
      configurable: true,
      value: {
        postMessage: (msg: Record<string, unknown>) => {
          posted.push(msg);
        },
      },
    });

    const header = screen.getByTestId('desktop-header');
    expect(header.textContent).not.toContain('/app/agent_os');

    // 右侧 4 处固定控件存在
    expect(screen.getByTestId('desktop-status-pill')).toBeTruthy();
    const narrationGroup = screen.getByTestId('desktop-narration-mode');
    expect(narrationGroup.getAttribute('role')).toBe('radiogroup');
    expect(narrationGroup.textContent).toContain('声音 + 字幕');
    expect(narrationGroup.textContent).toContain('只看字幕');
    expect(narrationGroup.textContent).toContain('安静模式');
    expect(screen.getByTestId('desktop-reload-btn')).toBeTruthy();
    const settingsLink = screen.getByTestId('desktop-settings-btn') as HTMLAnchorElement;
    expect(settingsLink.getAttribute('href')).toBe('#/settings?tab=desktop');

    // 彻底删除的旧元素全部为 null
    expect(screen.queryByTestId('desktop-compact-toolbar')).toBeNull();
    expect(screen.queryByTestId('desktop-settings-drawer')).toBeNull();
    expect(screen.queryByTestId('desktop-cost-meter')).toBeNull();
    expect(screen.queryByTestId('desktop-drawer-toggle')).toBeNull();
    expect(screen.queryByTestId('desktop-audio-unlock')).toBeNull();
    expect(screen.queryByTestId('desktop-voice-trigger')).toBeNull();
    expect(screen.queryByTestId('desktop-agent-select')).toBeNull();
    expect(screen.queryByTestId('desktop-agent-stale')).toBeNull();
    expect(screen.queryByTestId('desktop-voice-float')).toBeNull();

    // 切换声音三态：持久化 + postMessage 同步画布
    const mutePill = narrationGroup.querySelector('[data-mode="mute_audio"]') as HTMLButtonElement;
    const silentPill = narrationGroup.querySelector('[data-mode="silent"]') as HTMLButtonElement;
    fireEvent.click(mutePill);
    expect(mutePill.getAttribute('aria-checked')).toBe('true');
    await waitFor(() => expect(mockSetDesktopNarrationMode).toHaveBeenCalledWith('mute_audio'));
    expect(posted).toContainEqual(
      expect.objectContaining({
        type: 'frago:desktop-config',
        narrationMode: 'mute_audio',
        narrator: false,
      }),
    );

    fireEvent.load(iframe);
    expect(screen.getByTestId('desktop-status-pill').textContent).toContain('已连接');

    // 画布反向同步声音模式 + 实时字幕浮层与停止按钮
    act(() => {
      window.dispatchEvent(
        new MessageEvent('message', {
          data: {
            type: 'frago:desktop-state',
            narrationMode: 'silent',
            voiceListenMode: 'continuous',
            voiceTranscript: '帮我刷新右侧浏览器',
            voiceFinal: false,
          },
        }),
      );
    });
    expect(silentPill.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByTestId('desktop-voice-float')).toBeTruthy();
    expect(screen.getByTestId('desktop-voice-caption-bubble').textContent).toContain('帮我刷新右侧浏览器');
    const stopBtn = screen.getByTestId('desktop-voice-stop');
    fireEvent.click(stopBtn);
    expect(posted).toContainEqual({ type: 'frago:desktop-voice-cmd', action: 'emergency-stop' });
  });

  it('shows conditional alert linking to desktop settings only when operator is unavailable', async () => {
    mockUseAgentClients.mockReturnValue({
      agents: SAMPLE_AGENTS,
      fallbackDefault: 'claude',
      mainDefault: {
        ...MAIN_DEFAULT,
        agent_kernel: 'coreagent',
        blocked: true,
        block_reason: 'agent.noConnection',
      },
      workerDefault: null,
      availability: {},
      loading: false,
      error: null,
    });

    render(<DesktopPage />);
    expect(screen.getByTestId('desktop-agent-stale')).toBeTruthy();
    const gotoLink = screen.getByTestId('desktop-agent-goto-settings') as HTMLAnchorElement;
    expect(gotoLink.getAttribute('href')).toBe('#/settings?tab=desktop');
  });

  it('hydrates persisted desktop settings on mount and reacts live to Settings → Desktop updates', async () => {
    mockGetDesktopSettings.mockResolvedValueOnce({
      narration_mode: 'silent',
      continuous_listening: true,
      resolution: '1440×900',
      fps: 60,
      operator_agent: 'codex',
    });

    const { container } = render(<DesktopPage />);
    const iframe = container.querySelector('iframe.dt-frame') as HTMLIFrameElement;
    const posted: Record<string, unknown>[] = [];
    Object.defineProperty(iframe, 'contentWindow', {
      configurable: true,
      value: {
        postMessage: (msg: Record<string, unknown>) => posted.push(msg),
      },
    });

    const silentPill = screen
      .getByTestId('desktop-narration-mode')
      .querySelector('[data-mode="silent"]') as HTMLButtonElement;
    await waitFor(() => expect(silentPill.getAttribute('aria-checked')).toBe('true'));
    expect(posted).toContainEqual(
      expect.objectContaining({
        type: 'frago:desktop-config',
        narrationMode: 'silent',
        continuousListening: true,
        resolution: '1440×900',
        fps: '60 fps',
      }),
    );
    expect(posted).toContainEqual({ type: 'frago:desktop-agent', agent: 'codex' });

    // 在全局「设置 → 桌面」更新配置后，保活的桌面页实时同步到画布
    act(() => {
      emitDesktopSettingsUpdated({
        narration_mode: 'broadcast',
        continuous_listening: false,
        resolution: '1280×720',
        fps: 15,
        operator_agent: 'claude',
      });
    });

    const broadcastPill = screen
      .getByTestId('desktop-narration-mode')
      .querySelector('[data-mode="broadcast"]') as HTMLButtonElement;
    expect(broadcastPill.getAttribute('aria-checked')).toBe('true');
    expect(posted).toContainEqual(
      expect.objectContaining({
        type: 'frago:desktop-config',
        narrationMode: 'broadcast',
        continuousListening: false,
        resolution: '1280×720',
        fps: '15 fps',
      }),
    );
    expect(posted).toContainEqual({ type: 'frago:desktop-agent', agent: 'claude' });
  });

  it('does not inject random ?session= on normal load and keeps iframe src stable', () => {
    const { container } = render(<DesktopPage />);
    const iframe = container.querySelector('iframe.dt-frame') as HTMLIFrameElement;
    const initialSrc = iframe.getAttribute('src') || '';
    expect(initialSrc).not.toContain('session=');

    act(() => {
      window.dispatchEvent(
        new MessageEvent('message', {
          data: {
            type: 'frago:desktop-session',
            sessionId: 'core_f9983f7b163240a7b68b22d88f6e5004',
          },
        }),
      );
    });

    expect(usePageStore.getState().desktopSessionId).toBe('core_f9983f7b163240a7b68b22d88f6e5004');
    expect(usePageStore.getState().desktopExplicitSessionId).toBeNull();
    expect(iframe.getAttribute('src')).toBe(initialSrc);
  });

  it('passes ?session= to iframe only when desktopExplicitSessionId is set via switchPage', () => {
    usePageStore.getState().switchPage('desktop', 'core_recipe_explicit_123');
    const { container } = render(<DesktopPage />);
    const iframe = container.querySelector('iframe.dt-frame') as HTMLIFrameElement;
    expect(iframe.getAttribute('src')).toContain('session=core_recipe_explicit_123');
  });

  it('prevents stale mount response from overwriting user narration choice', async () => {
    let resolveMount!: (value: {
      narration_mode: 'silent';
      continuous_listening: boolean;
      resolution: '1920×1080';
      fps: 30;
      operator_agent: null;
    }) => void;
    mockGetDesktopSettings.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveMount = resolve;
      }),
    );
    render(<DesktopPage />);

    const mutePill = screen
      .getByTestId('desktop-narration-mode')
      .querySelector('[data-mode="mute_audio"]') as HTMLButtonElement;
    fireEvent.click(mutePill);
    expect(mutePill.getAttribute('aria-checked')).toBe('true');

    await act(async () => {
      resolveMount({
        narration_mode: 'silent',
        continuous_listening: false,
        resolution: '1920×1080',
        fps: 30,
        operator_agent: null,
      });
    });

    expect(mutePill.getAttribute('aria-checked')).toBe('true');
  });
});
