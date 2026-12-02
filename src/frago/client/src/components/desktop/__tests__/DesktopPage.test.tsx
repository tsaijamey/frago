import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import DesktopPage from '../DesktopPage';
import i18n from '@/i18n';
import { usePageStore } from '@/stores/pageStore';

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
    getDesktopNarrationMode: (...args: unknown[]) => mockGetDesktopNarrationMode(...args),
    setDesktopNarrationMode: (...args: unknown[]) => mockSetDesktopNarrationMode(...args),
  };
});

const SAMPLE_AGENTS = [
  {
    agent_type: 'opencode',
    display_name: 'OpenCode',
    installed: true,
    path: '/usr/local/bin/opencode',
    family: 'opencode',
    selectable: true,
    reason: null,
    id_origin: 'claimed' as const,
  },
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
  {
    agent_type: 'agy',
    display_name: 'Antigravity CLI',
    installed: false,
    path: null,
    family: 'agy',
    selectable: false,
    reason: 'agent.notInstalled',
    id_origin: 'claimed' as const,
  },
];

beforeAll(async () => {
  await i18n.changeLanguage('en');
});

/** 设置页里那两个默认槽位的实况。各用例按需要覆盖。 */
const MAIN_DEFAULT = {
  role: 'main' as const,
  agent_kernel: 'claude',
  follows_main: false,
  resolution_source: 'main_default',
  availability: 'ready',
  blocked: false,
  block_reason: null,
};

beforeEach(() => {
  mockGetDesktopNarrationMode.mockReset();
  mockGetDesktopNarrationMode.mockResolvedValue({ narration_mode: 'broadcast' });
  mockSetDesktopNarrationMode.mockReset();
  mockSetDesktopNarrationMode.mockImplementation((mode: string) =>
    Promise.resolve({ narration_mode: mode }),
  );
  mockUseAgentClients.mockReturnValue({
    agents: SAMPLE_AGENTS,
    fallbackDefault: 'claude',
    // 设置页里配好的默认主 Agent。桌面顶栏的选中项与次序都从它来——
    // 从前这里有一张前端写死的 DESKTOP_AGENT_PRIORITY，它会把设置里的选择直接抢掉。
    mainDefault: { ...MAIN_DEFAULT, agent_kernel: 'coreagent', blocked: true, block_reason: 'agent.noConnection' },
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

describe('DesktopPage (P1-5)', () => {
  it('renders unified .ph header controls, priority-ordered Agent selector, and bidirectional toolbar postMessage sync', async () => {
    usePageStore.setState({
      currentPage: 'desktop',
      desktopSessionId: '12345678-abcd-ef01-2345-6789abcdef01',
    });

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

    const header = container.querySelector('header.ui-page-header.ph');
    expect(header).toBeTruthy();
    expect(screen.getByTestId('desktop-status-pill')).toBeTruthy();

    // 次序来自设置页的「默认主 Agent」（coreagent），其余按「能用的在前、同名按字母」排。
    // coreagent 这一档此刻不可用，但它是配好的默认值，所以照样回显、不置灰；
    // 其余的 agy 没装，置灰。
    const agentSelect = screen.getByTestId('desktop-agent-select') as HTMLSelectElement;
    const optionValues = Array.from(agentSelect.options).map((o) => o.value);
    expect(optionValues).toEqual(['coreagent', 'claude', 'codex', 'opencode', 'agy']);
    expect(agentSelect.options[0].disabled).toBe(false);
    expect(agentSelect.options[4].disabled).toBe(true);
    // 配好的默认那家失效了：回显它 + 一句轻提示 + 前往设置，而不是悄悄换一家顶上。
    expect(screen.getByTestId('desktop-agent-stale')).toBeTruthy();
    expect(screen.getByTestId('desktop-agent-goto-settings')).toBeTruthy();
    expect(screen.queryByTestId('desktop-agent-temp')).toBeNull();
    await waitFor(() => expect(agentSelect.value).toBe('coreagent'));

    fireEvent.change(agentSelect, { target: { value: 'codex' } });
    expect(agentSelect.value).toBe('codex');
    expect(posted).toContainEqual({ type: 'frago:desktop-agent', agent: 'codex' });
    // 临时切走：说的是「下次回到谁」+「切回」；默认那家可不可用已经不是这一栏的事了，
    // 所以失效提示与「前往设置」同时收起，免得同一条问题说两遍。
    expect(screen.getByTestId('desktop-agent-temp')).toBeTruthy();
    expect(screen.queryByTestId('desktop-agent-stale')).toBeNull();
    expect(screen.queryByTestId('desktop-agent-goto-settings')).toBeNull();
    fireEvent.click(screen.getByTestId('desktop-agent-revert'));
    expect(agentSelect.value).toBe('coreagent');
    // 切回默认后，失效提示回来（那家还是不可用）。
    expect(screen.getByTestId('desktop-agent-stale')).toBeTruthy();

    const resSelect = screen.getByLabelText('Resolution') as HTMLSelectElement;
    expect(resSelect.value).toBe('1920×1080');
    fireEvent.change(resSelect, { target: { value: '1440×900' } });
    expect(resSelect.value).toBe('1440×900');

    const fpsSelect = screen.getByLabelText('FPS') as HTMLSelectElement;
    expect(fpsSelect.value).toBe('30 fps');
    fireEvent.change(fpsSelect, { target: { value: '60 fps' } });
    expect(fpsSelect.value).toBe('60 fps');

    const narrationGroup = screen.getByTestId('desktop-narration-mode');
    expect(narrationGroup.getAttribute('role')).toBe('radiogroup');
    const broadcastPill = narrationGroup.querySelector('[data-mode="broadcast"]') as HTMLButtonElement;
    const mutePill = narrationGroup.querySelector('[data-mode="mute_audio"]') as HTMLButtonElement;
    const silentPill = narrationGroup.querySelector('[data-mode="silent"]') as HTMLButtonElement;
    const costMeter = screen.getByTestId('desktop-cost-meter');

    expect(broadcastPill.getAttribute('aria-checked')).toBe('true');
    expect(costMeter.getAttribute('data-mode')).toBe('broadcast');

    // Switch to mute_audio -> warns that speaker is muted while LLM captioning cost continues
    fireEvent.click(mutePill);
    expect(mutePill.getAttribute('aria-checked')).toBe('true');
    expect(costMeter.getAttribute('data-mode')).toBe('mute_audio');
    expect(costMeter.textContent).toContain('仍消耗旁白生成额度');
    await waitFor(() => expect(mockSetDesktopNarrationMode).toHaveBeenCalledWith('mute_audio'));
    expect(posted).toContainEqual(
      expect.objectContaining({
        type: 'frago:desktop-config',
        narrationMode: 'mute_audio',
        narrator: false,
      }),
    );

    // Open settings drawer, verify cards + 3-way capability matrix, switch to silent & restore
    const drawerToggle = screen.getByTestId('desktop-drawer-toggle');
    expect(drawerToggle.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(drawerToggle);
    expect(drawerToggle.getAttribute('aria-expanded')).toBe('true');
    const drawer = screen.getByTestId('desktop-settings-drawer');
    expect(drawer.textContent).toContain('大模型旁白');
    expect(drawer.textContent).toContain('语音合成 TTS');
    expect(drawer.textContent).toContain('画面字幕条');

    const drawerSilentCard = screen.getByTestId('drawer-mode-silent');
    fireEvent.click(drawerSilentCard);
    expect(silentPill.getAttribute('aria-checked')).toBe('true');
    expect(costMeter.getAttribute('data-mode')).toBe('silent');
    expect(costMeter.textContent).toContain('零消耗 · 旁白已暂停');
    expect(drawer.textContent).toContain('零 Token 消耗');
    await waitFor(() => expect(mockSetDesktopNarrationMode).toHaveBeenCalledWith('silent'));
    expect(posted).toContainEqual(
      expect.objectContaining({
        type: 'frago:desktop-config',
        narrationMode: 'silent',
        narrator: false,
      }),
    );

    const drawerRestoreBtn = screen.getByTestId('drawer-restore-broadcast') as HTMLButtonElement;
    expect(drawerRestoreBtn.disabled).toBe(false);
    fireEvent.click(drawerRestoreBtn);
    expect(broadcastPill.getAttribute('aria-checked')).toBe('true');
    await waitFor(() => expect(mockSetDesktopNarrationMode).toHaveBeenCalledWith('broadcast'));

    const observeBtn = screen.getByRole('button', { name: 'Observe' });
    const takeoverBtn = screen.getByRole('button', { name: 'Takeover' });
    expect(observeBtn.getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(takeoverBtn);
    expect(takeoverBtn.getAttribute('aria-pressed')).toBe('true');

    const unlockBtn = screen.getByTestId('desktop-audio-unlock');
    expect(unlockBtn.textContent).toContain('Unlock');
    fireEvent.click(unlockBtn);
    expect(unlockBtn.textContent).toContain('Audio Ready');
    expect(posted).toContainEqual({ type: 'frago:desktop-unlock-audio', unlocked: true });

    const toolbar = screen.getByTestId('desktop-compact-toolbar');
    expect(toolbar.className).toContain('dt-toolbar');
    const appSelect = screen.getByLabelText('Virtual App') as HTMLSelectElement;
    fireEvent.change(appSelect, { target: { value: 'browser' } });
    expect(appSelect.value).toBe('browser');
    expect(screen.getByRole('button', { name: 'Browser' }).getAttribute('aria-pressed')).toBe('true');
    expect(posted).toContainEqual({ type: 'frago:desktop-app', app: 'browser' });

    fireEvent.load(iframe);
    expect(screen.getByTestId('desktop-status-pill').textContent).toContain('Connected');

    // Reverse sync from stage iframe via frago:desktop-state (narrationMode + legacy narrator fallback)
    act(() => {
      window.dispatchEvent(
        new MessageEvent('message', {
          data: {
            type: 'frago:desktop-state',
            mode: 'observe',
            narrationMode: 'silent',
            narrator: false,
            soundUnlocked: true,
            app: 'term',
          },
        }),
      );
    });
    expect(observeBtn.getAttribute('aria-pressed')).toBe('true');
    expect(silentPill.getAttribute('aria-checked')).toBe('true');
    expect(costMeter.getAttribute('data-mode')).toBe('silent');
    expect(unlockBtn.textContent).toContain('Audio Ready');
    expect(appSelect.value).toBe('term');
    expect(screen.getByRole('button', { name: 'Terminal' }).getAttribute('aria-pressed')).toBe('true');

    act(() => {
      window.dispatchEvent(
        new MessageEvent('message', {
          data: {
            type: 'frago:desktop-state',
            narrator: true,
          },
        }),
      );
    });
    expect(broadcastPill.getAttribute('aria-checked')).toBe('true');
    expect(costMeter.getAttribute('data-mode')).toBe('broadcast');
  });

  it('defaults to the configured default main Agent when it is selectable', async () => {
    mockUseAgentClients.mockReturnValue({
      agents: SAMPLE_AGENTS.map((a) =>
        a.agent_type === 'coreagent' ? { ...a, selectable: true, reason: null } : a,
      ),
      fallbackDefault: 'claude',
      mainDefault: { ...MAIN_DEFAULT, agent_kernel: 'coreagent' },
      workerDefault: null,
      availability: {},
      loading: false,
      error: null,
    });
    render(<DesktopPage />);
    const agentSelect = screen.getByTestId('desktop-agent-select') as HTMLSelectElement;
    await waitFor(() => expect(agentSelect.value).toBe('coreagent'));
    // 默认那家好好的：不亮失效提示。
    expect(screen.queryByTestId('desktop-agent-stale')).toBeNull();
  });

  it('does not inject random ?session= on normal load and syncs header sessionId via postMessage without reloading iframe', () => {
    const { container } = render(<DesktopPage />);
    const iframe = container.querySelector('iframe.dt-frame') as HTMLIFrameElement;
    expect(iframe).toBeTruthy();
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
    expect(container.querySelector('.ui-page-header-meta')?.textContent).toContain('core_f99');
  });

  it('passes ?session= to iframe only when desktopExplicitSessionId is set via switchPage', () => {
    usePageStore.getState().switchPage('desktop', 'core_recipe_explicit_123');
    const { container } = render(<DesktopPage />);
    const iframe = container.querySelector('iframe.dt-frame') as HTMLIFrameElement;
    expect(iframe.getAttribute('src')).toContain('session=core_recipe_explicit_123');
  });

  it('hydrates silent narration mode from server SSOT on mount without bouncing back to broadcast', async () => {
    mockGetDesktopNarrationMode.mockResolvedValueOnce({ narration_mode: 'silent' });
    const { container } = render(<DesktopPage />);
    const iframe = container.querySelector('iframe.dt-frame') as HTMLIFrameElement;
    const posted: Record<string, unknown>[] = [];
    Object.defineProperty(iframe, 'contentWindow', {
      configurable: true,
      value: {
        postMessage: (msg: Record<string, unknown>) => posted.push(msg),
      },
    });

    const narrationGroup = screen.getByTestId('desktop-narration-mode');
    const silentPill = narrationGroup.querySelector('[data-mode="silent"]') as HTMLButtonElement;
    await waitFor(() => expect(silentPill.getAttribute('aria-checked')).toBe('true'));
    expect(screen.getByTestId('desktop-cost-meter').getAttribute('data-mode')).toBe('silent');
    expect(mockSetDesktopNarrationMode).not.toHaveBeenCalled();
    expect(posted).toContainEqual(
      expect.objectContaining({
        type: 'frago:desktop-config',
        narrationMode: 'silent',
        narrator: false,
      }),
    );
  });

  it('prevents stale mount getDesktopNarrationMode response from overwriting user selection', async () => {
    let resolveMount!: (value: { narration_mode: 'silent' }) => void;
    mockGetDesktopNarrationMode.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveMount = resolve;
      }),
    );
    render(<DesktopPage />);

    const narrationGroup = screen.getByTestId('desktop-narration-mode');
    const mutePill = narrationGroup.querySelector('[data-mode="mute_audio"]') as HTMLButtonElement;
    fireEvent.click(mutePill);
    expect(mutePill.getAttribute('aria-checked')).toBe('true');

    await act(async () => {
      resolveMount({ narration_mode: 'silent' });
    });

    expect(mutePill.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByTestId('desktop-cost-meter').getAttribute('data-mode')).toBe('mute_audio');
  });
});
