/**
 * 这条横幅的意义全在「关不掉」上。
 */

import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { GhCliStatus } from '@/types/api';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const checkGhCli = vi.fn();
const getApiMode = vi.fn();

vi.mock('@/api', () => ({
  checkGhCli: (...args: unknown[]) => checkGhCli(...args),
  getDataRepoAutoInit: vi.fn(),
  triggerDataRepoAutoInit: vi.fn(),
  getApiMode: () => getApiMode(),
}));

import GitHubGuardBanner from '../GitHubGuardBanner';

const NOT_INSTALLED: GhCliStatus = { installed: false, authenticated: false };
const NOT_LOGGED_IN: GhCliStatus = { installed: true, authenticated: false, version: '2.63.2' };
const READY: GhCliStatus = {
  installed: true,
  authenticated: true,
  version: '2.63.2',
  username: 'octocat',
};

describe('GitHubGuardBanner', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getApiMode.mockReturnValue('http');
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('没装 gh 时引导打开安装教程', async () => {
    checkGhCli.mockResolvedValue(NOT_INSTALLED);
    render(<GitHubGuardBanner />);

    await waitFor(() =>
      expect(screen.getByText('githubGuard.bannerNotInstalledTitle')).toBeTruthy()
    );
    expect(screen.getByText('githubGuard.openInstallGuide')).toBeTruthy();
  });

  it('装了没登录时引导打开登录教程', async () => {
    checkGhCli.mockResolvedValue(NOT_LOGGED_IN);
    render(<GitHubGuardBanner />);

    await waitFor(() =>
      expect(screen.getByText('githubGuard.bannerNotAuthTitle')).toBeTruthy()
    );
    expect(screen.getByText('githubGuard.loginNow')).toBeTruthy();
  });

  it('两样齐了就自己消失', async () => {
    checkGhCli.mockResolvedValue(READY);
    const { container } = render(<GitHubGuardBanner />);

    await waitFor(() => expect(checkGhCli).toHaveBeenCalled());
    expect(container.innerHTML).toBe('');
  });

  it('不提供关闭/忽略/下次别提醒的出口', async () => {
    checkGhCli.mockResolvedValue(NOT_INSTALLED);
    const { container } = render(<GitHubGuardBanner />);

    await waitFor(() =>
      expect(screen.getByText('githubGuard.bannerNotInstalledTitle')).toBeTruthy()
    );

    const labels = Array.from(container.querySelectorAll('button')).map(
      (button) => button.getAttribute('aria-label') || button.textContent || ''
    );
    expect(labels).toHaveLength(3);
    expect(labels).toEqual(
      expect.arrayContaining([
        'githubGuard.openInstallGuide',
        'githubGuard.learnMore',
        'githubGuard.recheck',
      ])
    );
  });

  it('点重新检测强制绕过缓存刷新状态', async () => {
    checkGhCli.mockResolvedValue(NOT_LOGGED_IN);
    render(<GitHubGuardBanner />);

    await waitFor(() =>
      expect(screen.getByLabelText('githubGuard.recheck')).toBeTruthy()
    );
    fireEvent.click(screen.getByLabelText('githubGuard.recheck'));
    await waitFor(() => expect(checkGhCli).toHaveBeenLastCalledWith(true));
  });

  it('桌面壳里不出现', async () => {
    getApiMode.mockReturnValue('pywebview');
    checkGhCli.mockResolvedValue(NOT_INSTALLED);
    const { container } = render(<GitHubGuardBanner />);

    expect(container.innerHTML).toBe('');
    expect(checkGhCli).not.toHaveBeenCalled();
  });

  it('查不通时不乱报警，保持上一次的判断', async () => {
    checkGhCli.mockRejectedValue(new Error('network down'));
    const errors = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { container } = render(<GitHubGuardBanner />);

    await waitFor(() => expect(checkGhCli).toHaveBeenCalled());
    expect(container.innerHTML).toBe('');
    errors.mockRestore();
  });
});
