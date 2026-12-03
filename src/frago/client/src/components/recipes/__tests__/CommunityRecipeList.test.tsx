import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { GhCliStatus } from '@/types/api';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, vars?: Record<string, unknown>) =>
      vars ? `${key}(${Object.values(vars).join(',')})` : key,
  }),
}));

const checkGhCli = vi.fn();
const loadCommunityRecipes = vi.fn();
const showToast = vi.fn();

vi.mock('@/api', () => ({
  checkGhCli: (...args: unknown[]) => checkGhCli(...args),
  getDataRepoAutoInit: vi.fn(),
  triggerDataRepoAutoInit: vi.fn(),
  installCommunityRecipe: vi.fn(),
  updateCommunityRecipe: vi.fn(),
  uninstallCommunityRecipe: vi.fn(),
  getApiMode: () => 'http',
}));

vi.mock('@/stores/appStore', () => ({
  useAppStore: () => ({
    communityRecipes: [],
    loadCommunityRecipes,
    showToast,
  }),
}));

import CommunityRecipeList from '../CommunityRecipeList';

const NOT_INSTALLED: GhCliStatus = { installed: false, authenticated: false };
const NOT_AUTH: GhCliStatus = { installed: true, authenticated: false, version: '2.65.0' };

describe('CommunityRecipeList', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('未安装 gh 时打开教程弹窗而非外链 cli.github.com', async () => {
    checkGhCli.mockResolvedValue(NOT_INSTALLED);
    render(<CommunityRecipeList search="" />);

    const btn = await screen.findByText('recipes.installGhCli');
    expect(btn.tagName).toBe('BUTTON');
    expect(document.querySelector('a[href="https://cli.github.com/"]')).toBeNull();

    fireEvent.click(btn);
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('未登录 gh 时打开教程弹窗而非弹宿主机终端登录', async () => {
    checkGhCli.mockResolvedValue(NOT_AUTH);
    render(<CommunityRecipeList search="" />);

    const btn = await screen.findByText('recipes.loginToGitHub');
    fireEvent.click(btn);
    expect(screen.getByRole('dialog')).toBeTruthy();

    fireEvent.click(screen.getByText('common.refresh'));
    await waitFor(() => expect(checkGhCli).toHaveBeenCalledWith(true));
  });
});
