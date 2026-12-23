import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { EnvironmentState, EnvironmentUpgradeState } from '@/hooks/useEnvironment';

vi.mock('react-i18next', () => ({
  initReactI18next: {
    type: '3rdParty',
    init: () => {},
  },
  useTranslation: () => ({
    t: (key: string, vars?: Record<string, unknown>) =>
      vars ? `${key}(${Object.values(vars).join(',')})` : key,
  }),
}));

vi.mock('@/api', () => ({
  checkGhCli: vi.fn(),
  getDataRepoAutoInit: vi.fn(),
  triggerDataRepoAutoInit: vi.fn(),
  getApiMode: () => 'http',
}));

import EnvironmentModal from '../EnvironmentModal';

describe('EnvironmentModal', () => {
  const reload = vi.fn().mockResolvedValue(undefined);
  const upgrade = vi.fn().mockResolvedValue(undefined);

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('gh 未安装时不计入自动安装队列，并展示教程入口打开 GitHubSetupModal', () => {
    const environment: EnvironmentState = {
      data: {
        os: 'macos',
        checked_at: 1700000000,
        frago_source: 'local',
        items: [
          {
            id: 'gh',
            name: 'GitHub CLI (gh)',
            group: 'optional',
            required: false,
            installed: false,
            current: null,
            latest: '2.65.0',
            outdated: false,
          },
          {
            id: 'uv',
            name: 'uv',
            group: 'required',
            required: true,
            installed: true,
            current: '0.4.0',
            latest: '0.5.0',
            outdated: true,
          },
        ],
      },
      loading: false,
      error: null,
      reload,
    };
    const job: EnvironmentUpgradeState = {
      status: null,
      busy: false,
      upgrade,
    };

    render(<EnvironmentModal environment={environment} upgrade={job} onClose={vi.fn()} />);

    // 只有 uv 计入升级总数（n=1），gh 不会进入自动安装队列
    expect(screen.getByText('envCheck.upgradeAll(1)')).toBeTruthy();
    expect(screen.queryByText('envCheck.installOne')).toBeNull();

    const tutorialBtn = screen.getByText('envCheck.viewGhTutorial');
    fireEvent.click(tutorialBtn);
    expect(screen.getByText('githubGuard.tutorialStep1Title')).toBeTruthy();
    expect(upgrade).not.toHaveBeenCalled();
  });
});
