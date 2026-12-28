import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { GhCliStatus } from '@/types/api';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, vars?: Record<string, unknown>) =>
      vars ? `${key}(${Object.values(vars).join(',')})` : key,
  }),
}));

const checkGhCli = vi.fn();
const getDataRepoAutoInit = vi.fn();
const triggerDataRepoAutoInit = vi.fn();

vi.mock('@/api', () => ({
  checkGhCli: (...args: unknown[]) => checkGhCli(...args),
  getDataRepoAutoInit: () => getDataRepoAutoInit(),
  triggerDataRepoAutoInit: (...args: unknown[]) => triggerDataRepoAutoInit(...args),
  getApiMode: () => 'http',
}));

import GitHubSetupModal from '../GitHubSetupModal';

const NOT_INSTALLED: GhCliStatus = { installed: false, authenticated: false };
const NOT_LOGGED_IN: GhCliStatus = { installed: true, authenticated: false, version: '2.65.0' };
const READY: GhCliStatus = {
  installed: true,
  authenticated: true,
  verified: true,
  username: 'octocat',
  version: '2.65.0',
};

function renderModal(ghStatus: GhCliStatus) {
  const onStatusChange = vi.fn();
  const result = render(
    <GitHubSetupModal
      isOpen
      onClose={vi.fn()}
      ghStatus={ghStatus}
      onStatusChange={onStatusChange}
    />
  );
  return { ...result, onStatusChange };
}

describe('GitHubSetupModal 三系统安装与登录教程', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('只展示真实的两条理由，不展示跨机同步空承诺', () => {
    renderModal(NOT_INSTALLED);

    expect(screen.getByText('githubGuard.why1')).toBeTruthy();
    expect(screen.getByText('githubGuard.why3')).toBeTruthy();
    expect(screen.queryByText('githubGuard.why2')).toBeNull();
  });

  it('支持 macOS / Windows / Linux 三系统切换且各端命令与提示完整', () => {
    renderModal(NOT_INSTALLED);

    fireEvent.click(screen.getByTestId('os-tab-macos'));
    expect(screen.getByText('brew install gh')).toBeTruthy();

    fireEvent.click(screen.getByTestId('os-tab-windows'));
    expect(screen.getByText('winget install --id GitHub.cli')).toBeTruthy();
    expect(screen.getByText('githubGuard.windowsReopenTerminal')).toBeTruthy();

    fireEvent.click(screen.getByTestId('os-tab-linux'));
    expect(screen.getByText('sudo apt update && sudo apt install gh')).toBeTruthy();
    expect(screen.getByText('sudo dnf install gh')).toBeTruthy();
    expect(screen.getByText('sudo pacman -S github-cli')).toBeTruthy();
  });

  it('第二步展示终端登录命令、四步选择、SSH 无浏览器提示与验证命令', () => {
    renderModal(NOT_LOGGED_IN);

    expect(screen.getByText('gh auth login')).toBeTruthy();
    expect(screen.getByText('githubGuard.loginChoice1')).toBeTruthy();
    expect(screen.getByText('githubGuard.loginChoice2')).toBeTruthy();
    expect(screen.getByText('githubGuard.loginChoice3')).toBeTruthy();
    expect(screen.getByText('githubGuard.loginChoice4')).toBeTruthy();
    expect(screen.getByText('githubGuard.headlessTip')).toBeTruthy();
    expect(screen.getByText('gh auth status')).toBeTruthy();
    expect(screen.getByText('githubGuard.registerLink').closest('a')?.getAttribute('href')).toBe(
      'https://github.com/signup'
    );
  });

  it('点击我已登录立即检测会绕过缓存并触发自动初始化，就绪后展示远端地址', async () => {
    checkGhCli.mockResolvedValue(READY);
    triggerDataRepoAutoInit.mockResolvedValue({
      state: 'ready',
      message: 'ready',
      remote_url: 'https://github.com/octocat/frago-data',
    });

    const { onStatusChange } = renderModal(NOT_LOGGED_IN);
    fireEvent.click(screen.getByText('githubGuard.checkNowBtn'));

    await waitFor(() => expect(checkGhCli).toHaveBeenCalledWith(true));
    expect(triggerDataRepoAutoInit).toHaveBeenCalledWith(false);
    await waitFor(() =>
      expect(screen.getByText('githubGuard.autoInitReady(octocat)')).toBeTruthy()
    );
    expect(screen.getByText('https://github.com/octocat/frago-data')).toBeTruthy();
    expect(onStatusChange).toHaveBeenCalled();
  });

  it('窗口重新获得焦点时自动触发检测', async () => {
    checkGhCli.mockResolvedValue(NOT_LOGGED_IN);
    renderModal(NOT_LOGGED_IN);

    fireEvent(window, new Event('focus'));

    await waitFor(() => expect(checkGhCli).toHaveBeenCalledWith(true));
    expect(screen.getByText('githubGuard.stillNotAuthenticated')).toBeTruthy();
  });

  it('离线未核验时不报已退出，也不强行触发远端初始化', async () => {
    checkGhCli.mockResolvedValue({
      ...READY,
      verified: false,
      verify_error: 'offline',
    });

    renderModal(NOT_LOGGED_IN);
    fireEvent.click(screen.getByText('githubGuard.checkNowBtn'));

    await waitFor(() => expect(screen.getByText('offline')).toBeTruthy());
    expect(triggerDataRepoAutoInit).not.toHaveBeenCalled();
  });

  it('展示 public_repo 冲突、needs_scope 补权命令与 error 重试', async () => {
    checkGhCli.mockResolvedValue(READY);
    triggerDataRepoAutoInit.mockResolvedValueOnce({
      state: 'conflict',
      message: 'public repo',
      conflict_reason: 'public_repo',
      remote_url: 'https://github.com/octocat/frago-data',
    });

    renderModal(NOT_LOGGED_IN);
    fireEvent.click(screen.getByText('githubGuard.checkNowBtn'));

    await waitFor(() =>
      expect(screen.getByText('githubGuard.autoInitConflictPublicTitle')).toBeTruthy()
    );

    triggerDataRepoAutoInit.mockResolvedValueOnce({
      state: 'needs_scope',
      message: 'missing scope',
      recommended_command: 'gh auth refresh -s repo',
    });
    fireEvent.click(screen.getByText('githubGuard.checkNowBtn'));

    await waitFor(() =>
      expect(screen.getByText('githubGuard.autoInitNeedsScopeTitle')).toBeTruthy()
    );
    expect(screen.getByText('gh auth refresh -s repo')).toBeTruthy();

    triggerDataRepoAutoInit.mockResolvedValueOnce({
      state: 'error',
      message: 'failed',
      error: 'network timeout',
    });
    fireEvent.click(screen.getByText('githubGuard.checkNowBtn'));

    await waitFor(() =>
      expect(screen.getByText('githubGuard.autoInitErrorTitle')).toBeTruthy()
    );
    triggerDataRepoAutoInit.mockResolvedValueOnce({
      state: 'ready',
      message: 'ready',
      remote_url: 'https://github.com/octocat/frago-data',
    });
    fireEvent.click(screen.getByText('githubGuard.retryAutoInit'));
    await waitFor(() => expect(triggerDataRepoAutoInit).toHaveBeenLastCalledWith(true));
  });

  it('skipDataRepoAutoInit=true 时仅校验 gh 登录态并通知上游，不触发数据仓库自动初始化', async () => {
    checkGhCli.mockResolvedValue(READY);
    const onStatusChange = vi.fn();

    render(
      <GitHubSetupModal
        isOpen
        onClose={vi.fn()}
        ghStatus={NOT_LOGGED_IN}
        onStatusChange={onStatusChange}
        skipDataRepoAutoInit
      />
    );

    fireEvent.click(screen.getByText('githubGuard.checkNowBtn'));

    await waitFor(() => expect(checkGhCli).toHaveBeenCalledWith(true));
    await waitFor(() => expect(onStatusChange).toHaveBeenCalled());
    expect(triggerDataRepoAutoInit).not.toHaveBeenCalled();
    expect(screen.getByText('githubGuard.loginSuccess(octocat)')).toBeTruthy();
  });
});
