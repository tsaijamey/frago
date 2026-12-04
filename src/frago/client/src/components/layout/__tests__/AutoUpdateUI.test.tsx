import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import AutoUpdateRailCard from '../AutoUpdateRailCard';
import AutoUpdateBanner from '../AutoUpdateBanner';
import AutoUpdateRestartModal from '../AutoUpdateRestartModal';
import { useDataStore } from '@/stores/dataStore';

vi.mock('react-i18next', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-i18next')>();
  return {
    ...actual,
    useTranslation: () => ({
      t: (key: string, params?: Record<string, unknown>) =>
        params ? `${key}:${JSON.stringify(params)}` : key,
    }),
  };
});

const mockGetRestartImpact = vi.fn();
const mockRestartServer = vi.fn();

vi.mock('@/api/client', () => ({
  getRestartImpact: (...args: unknown[]) => mockGetRestartImpact(...args),
  restartServer: (...args: unknown[]) => mockRestartServer(...args),
}));

describe('AutoUpdate UI components', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, '', '/');
    useDataStore.setState({
      updateStatus: null,
      updateBannerDismissed: false,
      updateModalOpen: false,
      expectedRestartVersion: null,
      versionInfo: {
        current_version: '1.5.123',
        latest_version: '1.5.125',
        update_available: true,
        checked_at: null,
        error: null,
      },
    });
  });

  it('hides rail card and banner for +local builds and silent errors', () => {
    useDataStore.setState({
      updateStatus: {
        status: 'downloading',
        progress: 40,
        message: '',
        error: null,
        eligibility_reason: 'local_build',
      },
    });
    const { container: c1 } = render(<AutoUpdateRailCard expanded />);
    expect(c1.firstChild).toBeNull();

    useDataStore.setState({
      updateStatus: {
        status: 'error',
        progress: 0,
        message: 'failed',
        error: 'timeout',
        silent_failure: true,
      },
    });
    const { container: c2 } = render(<AutoUpdateRailCard expanded />);
    expect(c2.firstChild).toBeNull();
  });

  it('renders downloading progress bar in sidebar rail without banner', () => {
    useDataStore.setState({
      updateStatus: {
        status: 'downloading',
        progress: 48,
        message: '',
        error: null,
        current_version: '1.5.123',
        target_version: '1.5.125',
      },
    });
    render(
      <>
        <AutoUpdateRailCard expanded />
        <AutoUpdateBanner />
      </>
    );
    expect(screen.getByTestId('au-rail-downloading')).toBeTruthy();
    expect(screen.getByText('48%')).toBeTruthy();
    expect(screen.queryByTestId('au-top-banner')).toBeNull();
  });

  it('dismissing top banner keeps sidebar ready card intact', () => {
    useDataStore.setState({
      updateStatus: {
        status: 'ready_to_restart',
        progress: 100,
        message: '',
        error: null,
        current_version: '1.5.123',
        target_version: '1.5.125',
        installed_version: '1.5.125',
      },
    });
    render(
      <>
        <AutoUpdateRailCard expanded />
        <AutoUpdateBanner />
      </>
    );
    expect(screen.getByTestId('au-top-banner')).toBeTruthy();
    expect(screen.getByTestId('au-rail-ready')).toBeTruthy();

    fireEvent.click(screen.getByTestId('au-banner-later'));
    expect(screen.queryByTestId('au-top-banner')).toBeNull();
    expect(screen.getByTestId('au-rail-ready')).toBeTruthy();
  });

  it('renders safe restart modal and does not close on backdrop click', async () => {
    mockGetRestartImpact.mockResolvedValue({
      can_restart: true,
      has_blocking_tasks: false,
      blocking_count: 0,
      running_recipes: [],
      active_schedules: [],
      active_upgrades: [],
      running_daemons: [],
      tmux_sessions_count: 3,
    });
    useDataStore.setState({
      updateModalOpen: true,
      updateStatus: {
        status: 'ready_to_restart',
        progress: 100,
        message: '',
        error: null,
        current_version: '1.5.123',
        installed_version: '1.5.125',
      },
    });

    render(<AutoUpdateRestartModal />);
    await waitFor(() => {
      expect(screen.getByTestId('au-restart-modal').getAttribute('data-modal-kind')).toBe('safe');
    });

    // Clicking backdrop must NOT close the modal
    fireEvent.click(screen.getByTestId('au-restart-modal'));
    expect(screen.getByTestId('au-restart-modal')).toBeTruthy();
    expect(screen.getByTestId('au-modal-confirm-restart')).toBeTruthy();
  });

  it('renders busy restart modal with blocking tasks and primary later button', async () => {
    mockGetRestartImpact.mockResolvedValue({
      can_restart: true,
      has_blocking_tasks: true,
      blocking_count: 2,
      running_recipes: [{ id: 'r1', name: 'a_stock_dma_signal_engine', elapsed_seconds: 102 }],
      active_schedules: [{ id: 's1', name: '每日盘后复盘汇总' }],
      active_upgrades: [],
      running_daemons: [{ name: '飞书机器人消息流', recipe: 'feishu' }],
      tmux_sessions_count: 3,
    });
    useDataStore.setState({
      updateModalOpen: true,
      updateStatus: {
        status: 'ready_to_restart',
        progress: 100,
        message: '',
        error: null,
        current_version: '1.5.123',
        installed_version: '1.5.125',
      },
    });

    render(<AutoUpdateRestartModal />);
    await waitFor(() => {
      expect(screen.getByTestId('au-restart-modal').getAttribute('data-modal-kind')).toBe('busy');
    });
    expect(screen.getByText('a_stock_dma_signal_engine')).toBeTruthy();
    expect(screen.getByTestId('au-modal-later-primary')).toBeTruthy();
    expect(screen.getByTestId('au-modal-force-restart')).toBeTruthy();
  });
});
