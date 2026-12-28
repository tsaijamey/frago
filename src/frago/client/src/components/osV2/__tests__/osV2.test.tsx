/**
 * osV2.test.tsx — Frago OS 2.0 核心逻辑、版本持久化、双向切换与组件渲染单元测试。
 *
 * 覆盖 PM-RELEASE-20261220-FRAGO-OS-V2 全部验证门禁：
 * 1. uiVersionStore URL (?ui=v2|v1 含 Hash 查询串) 与 localStorage 持久化及别名规范化；
 * 2. OsV2SwitchMap 1.0 ↔ 2.0 双向切换上下文无损映射；
 * 3. C-1 L1 严格互斥归桶计数（四组之和恒等于总数）；
 * 4. P1-3 L2 空列自适应收敛（3 列 / 2 列 / 单列展开 3 列网格 / 空态）与 C-4 快切收敛；
 * 5. Sidebar 56px/184px 切换钮、AppearanceSettings v1 隐藏 v2 背景预设、Settings 7 大分区完整挂载、Dock 4 项顺位。
 */

import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import {
  DEFAULT_UI_VERSION,
  UI_VERSION_STORAGE_KEY,
  V2_BG_PRESET_STORAGE_KEY,
  normalizeV2BgPreset,
  parseUiOverridesFromLocation,
  readRawLocationUiParams,
  useUiVersionStore,
} from '@/stores/uiVersionStore';
import { useDataStore } from '@/stores/dataStore';
import { usePageStore } from '@/stores/pageStore';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import {
  DEFAULT_OS_V2_NAV_STATE,
  mapV1PageToV2State,
  mapV2StateToV1Target,
} from '../OsV2SwitchMap';
import {
  classifyEmployeeBucket,
  computeL1BucketCounts,
  computeOsV2PulseSummary,
  computeQuickSwitcherEmployees,
  partitionL2Columns,
  partitionSessionsByOwnership,
  sortEmployeesForL1,
} from '../osV2Logic';
import OsV2Dock from '../OsV2Dock';
import OsV2MoreToolsPopover from '../OsV2MoreToolsPopover';
import OsV2EmployeeSpace from '../OsV2EmployeeSpace';
import OsV2EmployeeMultiTaskCanvas from '../OsV2EmployeeMultiTaskCanvas';
import OsV2TaskFocusCanvas from '../OsV2TaskFocusCanvas';
import OsV2Shell from '../OsV2Shell';
import OsV2SettingsSpace from '../OsV2SettingsSpace';
import AppearanceSettings from '@/components/settings/AppearanceSettings';
import Sidebar from '@/components/layout/Sidebar';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';

const mockGetSessionFiles = vi.fn();
const mockRevealSessionPath = vi.fn();
const mockEmployeesState = {
  employees: [] as EmployeePost[],
  loading: false,
  error: null as string | null,
  reload: vi.fn(),
};
const mockWorkbenchSessionsState = {
  sessions: [] as WorkbenchSession[],
  loading: false,
  error: null as string | null,
  reload: vi.fn(),
};
const mockModalQueueState = {
  queue: [] as Array<{
    id: string;
    employeeId: string;
    sessionId: string;
    sourceType: 'main' | 'worker';
    triggerKind: 'stop_card';
  }>,
  activeItem: null as {
    id: string;
    employeeId: string;
    sessionId: string;
    sourceType: 'main' | 'worker';
    triggerKind: 'stop_card';
  } | null,
  decided: false,
  decisionSummary: '',
  decidedAt: '',
  notice: '',
  remainingMs: 0,
  durationSec: 15,
  transitionPhase: 'idle' as const,
  openHead: vi.fn(),
  closeModal: vi.fn(),
  markDecided: vi.fn(),
  clearBySessionId: vi.fn(),
  setTimerPaused: vi.fn(),
};

vi.mock('@/api', async () => {
  const actual = await vi.importActual<typeof import('@/api')>('@/api');
  return {
    ...actual,
    getSessionFiles: (...args: unknown[]) => mockGetSessionFiles(...args),
    revealSessionPath: (...args: unknown[]) => mockRevealSessionPath(...args),
  };
});

// SettingsPage 挂载时会静默拉取徽标接口，在单测中轻量拦截防止网络报错
vi.mock('@/api/client', async () => {
  const actual = await vi.importActual<typeof import('@/api/client')>('@/api/client');
  return {
    ...actual,
    getProfiles: vi.fn().mockResolvedValue({ profiles: [] }),
    getModelRankings: vi.fn().mockResolvedValue({ items: [], unavailable_items: [], summary: {} }),
    getTaskIngestion: vi.fn().mockResolvedValue({ enabled: false, channels: [], available_recipes: [] }),
    getHookReviewStatus: vi.fn().mockResolvedValue({ enabled: true, lightagent: { status: 'enabled' } }),
    getInitStatus: vi.fn().mockResolvedValue({
      init_completed: true,
      current_frago_version: '0.9.99-test',
    }),
  };
});

vi.mock('@/hooks/useEmployees', () => ({
  useEmployeeList: () => mockEmployeesState,
}));

vi.mock('@/hooks/useWorkbenchSessions', async () => {
  const actual = await vi.importActual<typeof import('@/hooks/useWorkbenchSessions')>(
    '@/hooks/useWorkbenchSessions'
  );
  return {
    ...actual,
    useWorkbenchSessions: () => mockWorkbenchSessionsState,
  };
});

vi.mock('@/hooks/useEmployeeSessions', () => ({
  useEmployeeSessions: () => ({
    sessions: [],
    total: 0,
    loading: false,
    loadingMore: false,
    hasMore: false,
    error: null,
    loadMore: vi.fn(),
    reload: vi.fn(),
  }),
}));

vi.mock('@/hooks/useEmployeeModalQueue', () => ({
  useEmployeeModalQueue: () => mockModalQueueState,
}));

vi.mock('@/hooks/useDecisionInbox', () => ({
  useDecisionInbox: () => ({
    items: [],
    counts: { pending: 0, schedule: 0, session: 0, snoozed: 0 },
    loading: false,
    error: null,
    refresh: vi.fn().mockResolvedValue(undefined),
  }),
}));

vi.mock('@/hooks/useSessionLaunch', () => ({
  useSessionLaunch: () => ({
    launch: null,
    begin: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock('@/hooks/useClaudeUsage', () => ({
  useClaudeUsage: () => null,
}));

vi.mock('@/hooks/useTmuxSessions', () => ({
  useTmuxSessionCount: () => ({ total: 0, totalMemoryMb: 0 }),
}));

vi.mock('@/hooks/useEnvironment', () => ({
  countAttention: () => 0,
  useEnvironment: () => ({ data: null, loading: false, reload: vi.fn() }),
  useEnvironmentUpgrade: () => ({ busy: false, run: vi.fn() }),
}));

vi.mock('@/hooks/useAutoRefresh', () => ({
  useAutoRefresh: () => {},
}));

vi.mock('@/hooks/useWorkbenchRecords', async () => {
  const actual = await vi.importActual<typeof import('@/hooks/useWorkbenchRecords')>(
    '@/hooks/useWorkbenchRecords'
  );
  return {
    ...actual,
    useWorkbenchRecords: (sid: string | null) => ({
      records: [],
      recordsSessionId: sid,
      loading: false,
      loadingOlder: false,
      hasOlder: false,
      error: null,
      loadOlder: vi.fn(),
      reload: vi.fn().mockResolvedValue(undefined),
      awaitingAgent: false,
      outbound: [],
      trails: [],
      deliveredAt: null,
    }),
  };
});

vi.mock('@/hooks/useSessionQueue', () => ({
  useSessionQueue: () => ({
    items: [],
    blockedByCard: false,
    queueSuspended: false,
    blockReason: null,
    resuming: false,
    enqueue: vi.fn(),
    remove: vi.fn(),
    move: vi.fn(),
    resume: vi.fn(),
    reload: vi.fn().mockResolvedValue(undefined),
  }),
}));

vi.mock('@/hooks/useDecisionCards', () => ({
  useDecisionCards: () => ({
    host: {
      sessionId: '',
      answer: null,
      submitCard: vi.fn(),
    },
    answer: null,
    onSendStart: vi.fn(),
    onSendFailed: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSessionObserver', () => ({
  useSessionObserver: () => ({
    state: null,
    loading: false,
    error: null,
  }),
}));

vi.mock('@/components/sessionWorkbench/RecordStream', () => ({
  default: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="mock-record-stream" data-session-id={sessionId} />
  ),
}));

vi.mock('@/components/sessionWorkbench/Composer', () => ({
  default: ({ sessionId, running }: { sessionId: string; running: boolean }) => (
    <div data-testid="mock-composer" data-session-id={sessionId} data-running={String(running)} />
  ),
}));

vi.mock('@/components/sessionWorkbench/NewSessionModal', () => ({
  default: ({ isOpen, onClose }: { isOpen: boolean; onClose: () => void }) =>
    isOpen ? (
      <div data-testid="new-session-inline">
        <button type="button" data-testid="mock-new-session-close" onClick={onClose}>
          close
        </button>
      </div>
    ) : null,
}));

vi.mock('@/components/github/GitHubGuardBanner', () => ({ default: () => null }));
vi.mock('@/components/init', () => ({ UnconfiguredModelBanner: () => null }));
vi.mock('@/components/layout/AutoUpdateBanner', () => ({ default: () => null }));
vi.mock('@/components/layout/AutoUpdateRestartModal', () => ({ default: () => null }));
vi.mock('@/components/sessionWorkbench/SessionSearchPalette', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeDetailDialog', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeAvatarModal', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeInteractiveModal', () => ({
  default: ({
    activeItem,
    onClose,
    onDecided,
  }: {
    activeItem: { id: string; sessionId: string } | null;
    onClose: (dismissToCapsule?: boolean) => void;
    onDecided?: (summary: string, expectedItemId?: string) => void;
  }) =>
    activeItem ? (
      <div
        data-testid="mock-employee-interactive-modal"
        data-active-session-id={activeItem.sessionId}
      >
        <button
          type="button"
          data-testid="mock-employee-interactive-modal-decide"
          onClick={() => onDecided?.('A · 已确认', activeItem.id)}
        >
          decide
        </button>
        <button
          type="button"
          data-testid="mock-employee-interactive-modal-close"
          onClick={() => onClose(true)}
        >
          close
        </button>
      </div>
    ) : null,
}));

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  localStorage.clear();
  window.history.replaceState(null, '', '/#/employees');
  useUiVersionStore.setState({ uiVersion: DEFAULT_UI_VERSION, v2BgPreset: 'aurora' });
  usePageStore.setState({
    currentPage: 'employees',
    currentEmployeeId: null,
    workbenchSessionId: null,
    promotedTodayIds: [],
  });
  useSessionLedgerStore.setState({ sessionsById: {} });
  document.documentElement.setAttribute('data-ui-version', DEFAULT_UI_VERSION);
  document.documentElement.setAttribute('data-v2-bg', 'aurora');
  mockGetSessionFiles.mockReset().mockResolvedValue([]);
  mockRevealSessionPath.mockReset().mockResolvedValue(undefined);
  mockEmployeesState.employees = [];
  mockEmployeesState.reload.mockReset();
  mockWorkbenchSessionsState.sessions = [];
  mockWorkbenchSessionsState.reload.mockReset();
  mockModalQueueState.queue = [];
  mockModalQueueState.activeItem = null;
  mockModalQueueState.decided = false;
  mockModalQueueState.openHead.mockReset();
  mockModalQueueState.closeModal.mockReset();
  mockModalQueueState.markDecided.mockReset();
  mockModalQueueState.clearBySessionId.mockReset();
  mockModalQueueState.setTimerPaused.mockReset();
});

function makeEmployee(overrides: Partial<EmployeePost> & { member_post_id: string }): EmployeePost {
  return {
    title: overrides.member_post_id,
    agent_kernel: 'claude',
    description: '岗位职责说明',
    work_scope: '负责前端研发',
    cwd: '/tmp',
    knowledge_domains: [],
    recipes: [],
    data_slots: [],
    schedule_ids: [],
    active_session_ids: [],
    allowed_commands: [],
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-19T00:00:00Z',
    ...overrides,
  };
}

function makeSession(overrides: Partial<WorkbenchSession> & { session_id: string }): WorkbenchSession {
  return {
    title: overrides.session_id,
    family: 'claude',
    status: 'idle',
    lifecycle_state: 'idle',
    need_decision: false,
    updated_at: Date.now(),
    ...overrides,
  } as WorkbenchSession;
}

describe('uiVersionStore: URL & localStorage persistence', () => {
  it('parses ?ui=v2 from location.search and hash query string', () => {
    expect(parseUiOverridesFromLocation('?ui=v2&bg=twilight-prism', '#/employees')).toEqual({
      ui: 'v2',
      bg: 'prism',
      persist: true,
    });

    expect(parseUiOverridesFromLocation('', '#/settings?tab=models&ui=v1&persist=0')).toEqual({
      ui: 'v1',
      bg: null,
      persist: false,
    });
  });

  it('normalizes prototype alias presets to canonical preset keys', () => {
    expect(normalizeV2BgPreset('aurora-slate')).toBe('aurora');
    expect(normalizeV2BgPreset('twilight-prism')).toBe('prism');
    expect(normalizeV2BgPreset('forest-nebula')).toBe('nebula');
    expect(normalizeV2BgPreset('serene-pure')).toBe('minimal');
    expect(normalizeV2BgPreset('invalid-preset')).toBeNull();
  });

  it('persists uiVersion and v2BgPreset to localStorage and documentElement', () => {
    useUiVersionStore.getState().setUiVersion('v2');
    expect(localStorage.getItem(UI_VERSION_STORAGE_KEY)).toBe('v2');
    expect(document.documentElement.getAttribute('data-ui-version')).toBe('v2');

    useUiVersionStore.getState().setV2BgPreset('nebula');
    expect(localStorage.getItem(V2_BG_PRESET_STORAGE_KEY)).toBe('nebula');
    expect(document.documentElement.getAttribute('data-v2-bg')).toBe('nebula');

    useUiVersionStore.getState().setUiVersion('v1', { persist: false });
    expect(useUiVersionStore.getState().uiVersion).toBe('v1');
    expect(localStorage.getItem(UI_VERSION_STORAGE_KEY)).toBe('v2');
  });
});

describe('OsV2SwitchMap: 1.0 <-> 2.0 bidirectional context mapping', () => {
  it('maps v1 pages to corresponding v2 spaces and L3 sessions', () => {
    expect(
      mapV1PageToV2State({ currentPage: 'session_workbench', workbenchSessionId: 'sid-123' })
    ).toMatchObject({
      space: 'employee',
      employeeLevel: 'l3',
      sessionId: 'sid-123',
    });

    expect(
      mapV1PageToV2State({ currentPage: 'employees', workbenchSessionId: null })
    ).toMatchObject({ space: 'employee', employeeLevel: 'l1' });

    expect(
      mapV1PageToV2State({ currentPage: 'data_repo', workbenchSessionId: null })
    ).toMatchObject({ space: 'files_data', filesTab: 'data_repo' });

    expect(
      mapV1PageToV2State({ currentPage: 'schedules', workbenchSessionId: null })
    ).toMatchObject({ space: 'todo_schedule', todoScheduleTab: 'schedules' });

    expect(
      mapV1PageToV2State({ currentPage: 'settings', workbenchSessionId: null })
    ).toMatchObject({ space: 'settings' });

    expect(
      mapV1PageToV2State({ currentPage: 'desktop', workbenchSessionId: null })
    ).toMatchObject({ space: 'desktop' });
  });

  it('maps v2 states back to exact v1 pages and sub-ids', () => {
    const emptySnap = {
      currentRecipeName: null,
      currentRecipeAppId: null,
      currentTodoId: null,
      currentScheduleId: null,
    };

    expect(
      mapV2StateToV1Target(
        {
          ...DEFAULT_OS_V2_NAV_STATE,
          space: 'employee',
          employeeLevel: 'l3',
          sessionId: 'sid-999',
        },
        emptySnap
      )
    ).toEqual({ page: 'session_workbench', id: 'sid-999' });

    expect(
      mapV2StateToV1Target(
        { ...DEFAULT_OS_V2_NAV_STATE, space: 'employee', employeeLevel: 'l2' },
        emptySnap
      )
    ).toEqual({ page: 'employees' });

    expect(
      mapV2StateToV1Target(
        { ...DEFAULT_OS_V2_NAV_STATE, space: 'recipes' },
        { ...emptySnap, currentRecipeName: 'stock_dual_pool_plan' }
      )
    ).toEqual({ page: 'recipe_detail', id: 'stock_dual_pool_plan' });

    expect(
      mapV2StateToV1Target(
        { ...DEFAULT_OS_V2_NAV_STATE, space: 'settings' },
        emptySnap
      )
    ).toEqual({ page: 'settings', preserveSettingsHash: true });
  });
});

describe('osV2Logic: C-1 mutually exclusive L1 buckets, P1-3 L2 adaptive columns, C-4 quick switcher', () => {
  it('C-1: classifies every employee into exactly one bucket whose sum equals total', () => {
    const eDecisionAndRunning = makeEmployee({
      member_post_id: 'pm',
      title: 'PM',
      session_counts: { active: 2, total: 5 },
    });
    const eRunningOnly = makeEmployee({
      member_post_id: 'dev',
      title: 'Dev',
      session_counts: { active: 1, total: 3 },
    });
    const eRecentOnly = makeEmployee({
      member_post_id: 'qa',
      title: 'QA',
      session_counts: { active: 0, total: 4 },
    });
    const eZero = makeEmployee({
      member_post_id: 'newbie',
      title: 'Newbie',
      session_counts: { active: 0, total: 0 },
    });

    const employees = [eZero, eRecentOnly, eRunningOnly, eDecisionAndRunning];
    const sessionsByEmployee = new Map<string, WorkbenchSession[]>([
      ['pm', [makeSession({ session_id: 's1', need_decision: true, status: 'idle' })]],
      ['dev', [makeSession({ session_id: 's2', status: 'running' })]],
      ['qa', [makeSession({ session_id: 's3', status: 'idle' })]],
    ]);
    const pendingSet = new Set<string>(['pm']);

    expect(classifyEmployeeBucket(eDecisionAndRunning, sessionsByEmployee.get('pm')!, pendingSet)).toBe(
      'decision'
    );

    const counts = computeL1BucketCounts(employees, sessionsByEmployee, pendingSet);
    expect(counts).toEqual({
      all: 4,
      decision: 1,
      running: 1,
      today: 0,
      earlier: 1,
      recent: 1,
      zero: 1,
    });
    expect(counts.decision + counts.running + counts.today + counts.earlier + counts.zero).toBe(
      counts.all
    );

    const sorted = sortEmployeesForL1(employees, sessionsByEmployee, pendingSet);
    expect(sorted.map((e) => e.member_post_id)).toEqual(['pm', 'dev', 'qa', 'newbie']);
  });

  it('P1-3: collapses empty L2 columns into cols-3 / cols-2 / grid-expanded / empty', () => {
    const sDec = makeSession({ session_id: 'd1', need_decision: true, status: 'idle' });
    const sRun = makeSession({ session_id: 'r1', status: 'running' });
    const sDone = makeSession({ session_id: 'c1', status: 'idle' });

    const p3 = partitionL2Columns([sDec, sRun, sDone]);
    expect(p3.layoutMode).toBe('cols-3');
    expect(p3.emptyColumns).toEqual([]);

    const p2 = partitionL2Columns([sRun, sDone]);
    expect(p2.layoutMode).toBe('cols-2');
    expect(p2.emptyColumns).toEqual(['decision']);

    const p1 = partitionL2Columns([sDone]);
    expect(p1.layoutMode).toBe('grid-expanded');
    expect(p1.emptyColumns).toEqual(['decision', 'running']);

    const p0 = partitionL2Columns([]);
    expect(p0.layoutMode).toBe('empty');
  });

  it('C-4: keeps active employee in quick switcher and trims to 3 on narrow viewports', () => {
    const list = ['e1', 'e2', 'e3', 'e4', 'e5'].map((id) => makeEmployee({ member_post_id: id }));
    const narrow = computeQuickSwitcherEmployees(list, 'e5', 3);
    expect(narrow.map((e) => e.member_post_id)).toEqual(['e5', 'e1', 'e2']);

    const wide = computeQuickSwitcherEmployees(list, 'e4', 4);
    expect(wide.map((e) => e.member_post_id)).toEqual(['e4', 'e1', 'e2', 'e3']);
  });
});

describe('UI Components: Dock, Sidebar switch, Appearance v1/v2 guard, Settings 7 tabs', () => {
  it('renders strict 4-item Dock order', () => {
    const onSelect = vi.fn();
    render(
      <OsV2Dock
        activeSpace="employee"
        pendingDecisionCount={2}
        runningTaskCount={3}
        onSelectSpace={onSelect}
      />
    );
    const dock = screen.getByTestId('v2-dock');
    const buttons = dock.querySelectorAll('button');
    expect(buttons.length).toBe(4);
    expect(buttons[0].getAttribute('data-testid')).toBe('v2-dock-employee');
    expect(buttons[1].getAttribute('data-testid')).toBe('v2-dock-recipes');
    expect(buttons[2].getAttribute('data-testid')).toBe('v2-dock-files');
    expect(buttons[3].getAttribute('data-testid')).toBe('v2-dock-todo-schedule');
    expect(screen.getByTestId('v2-dock-decision-badge').textContent).toBe('2');
  });

  it('Sidebar renders switch-to-v2-btn with Try 2.0 / Beta copy across locales and collapsed state, and switches uiVersion to v2 on click', async () => {
    const prevLang = i18n.language;
    try {
      // 展开态英文
      localStorage.setItem('sidebar-expanded', '1');
      await act(async () => {
        await i18n.changeLanguage('en');
      });
      const { unmount } = render(<Sidebar />);
      const btnEn = screen.getByTestId('switch-to-v2-btn');
      expect(btnEn.querySelector('.rail-v2-switch-label')?.textContent).toBe('Try 2.0');
      expect(btnEn.querySelector('.rail-v2-switch-pill')?.textContent).toBe('Beta');
      expect(btnEn.getAttribute('title')).toBe('Try Frago OS 2.0 (Beta) — switch back to 1.0 anytime');
      expect(btnEn.getAttribute('aria-label')).toBe('Try Frago OS 2.0 (Beta) — switch back to 1.0 anytime');

      // 展开态中文
      await act(async () => {
        await i18n.changeLanguage('zh');
      });
      expect(btnEn.querySelector('.rail-v2-switch-label')?.textContent).toBe('试用 2.0');
      expect(btnEn.querySelector('.rail-v2-switch-pill')?.textContent).toBe('Beta');
      expect(btnEn.getAttribute('title')).toBe('试用 Frago OS 2.0（Beta）— 可随时一键切回经典 1.0');
      expect(btnEn.getAttribute('aria-label')).toBe('试用 Frago OS 2.0（Beta）— 可随时一键切回经典 1.0');
      unmount();

      // 折叠态 β 角标与点击切换
      localStorage.setItem('sidebar-expanded', '0');
      render(<Sidebar />);
      const btnCollapsed = screen.getByTestId('switch-to-v2-btn');
      expect(btnCollapsed.querySelector('.rail-v2-switch-badge')?.textContent).toBe('β');
      expect(btnCollapsed.querySelector('.rail-v2-switch-pill')).toBeNull();
      fireEvent.click(btnCollapsed);
      expect(useUiVersionStore.getState().uiVersion).toBe('v2');
    } finally {
      await act(async () => {
        await i18n.changeLanguage(prevLang);
      });
    }
  });

  it('AppearanceSettings hides v2-bg-preset-section in v1 and reveals 4 presets in v2', () => {
    useDataStore.setState({
      config: {
        theme: 'dark',
        language: 'zh',
        agent_language: '',
      } as ReturnType<typeof useDataStore.getState>['config'],
    });

    useUiVersionStore.setState({ uiVersion: 'v1', v2BgPreset: 'aurora' });
    const { rerender } = render(<AppearanceSettings />);
    expect(screen.queryByTestId('v2-bg-preset-section')).toBeNull();

    useUiVersionStore.setState({ uiVersion: 'v2', v2BgPreset: 'aurora' });
    rerender(<AppearanceSettings />);
    expect(screen.getByTestId('v2-bg-preset-section')).toBeTruthy();
    fireEvent.click(screen.getByTestId('v2-bg-preset-prism'));
    expect(useUiVersionStore.getState().v2BgPreset).toBe('prism');
  });

  it('OsV2SettingsSpace mounts full SettingsPage with all 7 tabs and setup flow button', () => {
    const onWizard = vi.fn();
    render(<OsV2SettingsSpace onOpenInitWizard={onWizard} />);
    const tabIds = ['capability', 'general', 'models', 'desktop', 'channels', 'appearance', 'about'];
    for (const id of tabIds) {
      expect(screen.getByTestId(`settings-nav-${id}`)).toBeTruthy();
    }
    const setupBtn = screen.getByTestId('settings-open-setup-flow');
    fireEvent.click(setupBtn);
    expect(onWizard).toHaveBeenCalledTimes(1);
  });

  it('OsV2EmployeeSpace displays mutually exclusive filter counts and enters L2 on card click', () => {
    const e1 = makeEmployee({ member_post_id: 'emp-a', title: 'Alpha', session_counts: { active: 1, total: 2 } });
    const e2 = makeEmployee({ member_post_id: 'emp-b', title: 'Beta', session_counts: { active: 0, total: 0 } });
    const onSelectEmployee = vi.fn();

    render(
      <OsV2EmployeeSpace
        sortedEmployees={[e1, e2]}
        sessionsByEmployee={new Map()}
        pendingDecisionEmployeeIds={new Set()}
        independentCount={4}
        loading={false}
        error={null}
        onSelectEmployee={onSelectEmployee}
        onOpenIndependent={vi.fn()}
        onCreateEmployee={vi.fn()}
        onEditEmployee={vi.fn()}
        onChangeAvatar={vi.fn()}
        onReload={vi.fn()}
      />
    );

    expect(screen.getByTestId('v2-l1-count-all').textContent).toBe('2');
    expect(screen.getByTestId('v2-l1-count-running').textContent).toBe('1');
    expect(screen.getByTestId('v2-l1-count-zero').textContent).toBe('1');

    fireEvent.click(screen.getByTestId('v2-emp-card-emp-a'));
    expect(onSelectEmployee).toHaveBeenCalledWith('emp-a');
  });
});

describe('Blue-Team #3 High-Risk Regressions (P0-1, P0-2, P0-3, P1-2)', () => {
  it('P0-1: external jump (⌘K / tmux / history) to L3 after L1 -> L2 is never swallowed', async () => {
    const emp = makeEmployee({
      member_post_id: 'emp-alpha',
      title: 'Alpha Developer',
      session_counts: { active: 1, total: 1 },
    });
    const extSession = makeSession({
      session_id: 'sid-cmdk-target',
      title: '外部 ⌘K 跳转会话',
      employee_id: 'emp-alpha',
      status: 'running',
    });
    mockEmployeesState.employees = [emp];
    mockWorkbenchSessionsState.sessions = [extSession];
    usePageStore.setState({ currentPage: 'employees', workbenchSessionId: null });

    render(<OsV2Shell />);

    // 1. 从 L1 点击进入 L2（与当前 store 同为 employees，旧布尔 ref 会永久卡死在 true）
    fireEvent.click(screen.getByTestId('v2-emp-card-emp-alpha'));
    expect(screen.getByTestId('v2-l2-employee-canvas')).toBeTruthy();

    // 2. 模拟 ⌘K / tmux / Todo / Schedule 外部触发 switchPage 跳转 L3 会话
    act(() => {
      usePageStore.getState().switchPage('session_workbench', 'sid-cmdk-target');
    });

    await waitFor(() => {
      const l3 = screen.getByTestId('v2-l3-focus-canvas');
      expect(l3.getAttribute('data-session-id')).toBe('sid-cmdk-target');
    });
  });

  it('P0-2: switching to v1 under ?ui=v2 cleans URL param and subsequent route change never snaps back', () => {
    window.history.replaceState(null, '', '/?ui=v2#/employees');
    useUiVersionStore.getState().syncFromLocation();
    expect(useUiVersionStore.getState().uiVersion).toBe('v2');

    // 模拟 App.tsx 的按变更消费监听逻辑
    let lastRaw = readRawLocationUiParams();
    const onUrlChange = () => {
      const nextRaw = readRawLocationUiParams();
      const uiChanged = nextRaw.ui !== lastRaw.ui;
      const bgChanged = nextRaw.bg !== lastRaw.bg;
      lastRaw = nextRaw;
      if (!uiChanged && !bgChanged) return;
      useUiVersionStore.getState().syncFromLocation({ applyUi: uiChanged, applyBg: bgChanged });
    };
    window.addEventListener('hashchange', onUrlChange);
    window.addEventListener('popstate', onUrlChange);

    try {
      // 用户点击「切换 1.0」
      useUiVersionStore.getState().setUiVersion('v1');
      expect(useUiVersionStore.getState().uiVersion).toBe('v1');
      expect(localStorage.getItem(UI_VERSION_STORAGE_KEY)).toBe('v1');
      // 地址栏中的 ?ui=v2 已被 replaceState 清理
      expect(window.location.search).toBe('');

      // 切换任意页面路由并派发 hashchange / popstate，绝不被弹回 v2
      usePageStore.getState().switchPage('recipes');
      window.dispatchEvent(new HashChangeEvent('hashchange'));
      window.dispatchEvent(new PopStateEvent('popstate'));
      expect(useUiVersionStore.getState().uiVersion).toBe('v1');
      expect(localStorage.getItem(UI_VERSION_STORAGE_KEY)).toBe('v1');

      // 即使静态残留 ?ui=v2 未被清理，同一参数值下的 hashchange 也不重复消费
      window.history.replaceState(null, '', '/?ui=v2#/recipes');
      lastRaw = readRawLocationUiParams();
      usePageStore.getState().switchPage('todos');
      window.dispatchEvent(new HashChangeEvent('hashchange'));
      expect(useUiVersionStore.getState().uiVersion).toBe('v1');
    } finally {
      window.removeEventListener('hashchange', onUrlChange);
      window.removeEventListener('popstate', onUrlChange);
    }
  });

  it('P0-3: clicking "+ 新建任务" in L2 renders NewSessionModal inside a document.body Portal dialog with Esc close', () => {
    const emp = makeEmployee({
      member_post_id: 'emp-beta',
      title: 'Beta Designer',
      session_counts: { active: 0, total: 1 },
    });

    const { container } = render(
      <OsV2EmployeeMultiTaskCanvas
        employee={emp}
        workbenchSessions={[makeSession({ session_id: 's-b1', employee_id: 'emp-beta' })]}
        onSelectSession={vi.fn()}
      />
    );

    expect(screen.queryByTestId('v2-new-task-portal')).toBeNull();
    fireEvent.click(screen.getByTestId('v2-l2-new-task-btn'));

    const portal = screen.getByTestId('v2-new-task-portal');
    expect(portal.parentElement).toBe(document.body);
    expect(container.contains(portal)).toBe(false);
    expect(portal.getAttribute('role')).toBe('dialog');
    expect(portal.getAttribute('aria-modal')).toBe('true');
    expect(portal.className).toContain('fixed');
    expect(portal.className).toContain('inset-0');
    expect(portal.className).toContain('z-[1100]');
    expect(screen.getByTestId('new-session-inline')).toBeTruthy();

    // 按 Esc 关闭弹窗
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByTestId('v2-new-task-portal')).toBeNull();
  });

  it('P1-2: L3 getSessionFiles failure requests exactly once and never enters an infinite retry loop', async () => {
    mockGetSessionFiles.mockRejectedValue(new Error('HTTP 404: session files not ready'));

    render(
      <OsV2TaskFocusCanvas
        sessionId="sid-err-once"
        session={makeSession({ session_id: 'sid-err-once', title: '空文件会话' })}
        siblingSessions={[]}
        isIndependent={false}
        onSelectSibling={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText('HTTP 404: session files not ready')).toBeTruthy();
    });

    // 等待额外宏任务周期，确认绝无二次自动重试死循环
    await act(async () => {
      await new Promise((r) => setTimeout(r, 80));
    });
    expect(mockGetSessionFiles).toHaveBeenCalledTimes(1);
    expect(mockGetSessionFiles).toHaveBeenCalledWith('sid-err-once');
  });

  it('Stage 4 UX Polish #1: never auto-opens EmployeeInteractiveModal on v2 mount or L1/L2 switch; opens only when clicking top pulse decision button', () => {
    const emp = makeEmployee({
      member_post_id: 'emp-decision',
      title: '产品架构与体验负责人',
      session_counts: { active: 1, total: 2 },
    });
    const pendingSession = makeSession({
      session_id: 'sid-need-decision',
      title: 'Frago OS 2.0 放行拍板',
      employee_id: 'emp-decision',
      status: 'idle',
      need_decision: true,
    });
    const queueItem = {
      id: 'item-1',
      employeeId: 'emp-decision',
      sessionId: 'sid-need-decision',
      sourceType: 'main' as const,
      triggerKind: 'stop_card' as const,
    };

    mockEmployeesState.employees = [emp];
    mockWorkbenchSessionsState.sessions = [pendingSession];
    mockModalQueueState.queue = [queueItem];
    // 模拟 useEmployeeModalQueue 后台扫描到待拍板项后自动设置了 activeItem
    mockModalQueueState.activeItem = queueItem;
    mockModalQueueState.openHead.mockImplementation(() => {
      mockModalQueueState.activeItem = queueItem;
    });
    mockModalQueueState.closeModal.mockImplementation(() => {
      mockModalQueueState.activeItem = null;
    });

    usePageStore.setState({ currentPage: 'employees', workbenchSessionId: null });

    const { rerender } = render(<OsV2Shell />);

    // 1. 首次切入 2.0（L1）：绝不自动弹出 EmployeeInteractiveModal 遮挡画布，且已静默收起队列激活态
    expect(screen.queryByTestId('mock-employee-interactive-modal')).toBeNull();
    expect(mockModalQueueState.closeModal).toHaveBeenCalledWith(true);

    // 2. 切入 L2 再返回 L1：依然绝不自动弹出
    fireEvent.click(screen.getByTestId('v2-emp-card-emp-decision'));
    expect(screen.getByTestId('v2-l2-employee-canvas')).toBeTruthy();
    expect(screen.queryByTestId('mock-employee-interactive-modal')).toBeNull();

    fireEvent.click(screen.getByTestId('v2-l2-back-btn'));
    expect(screen.queryByTestId('mock-employee-interactive-modal')).toBeNull();

    // 3. 显式点击顶栏「待拍板」脉搏按钮后才弹出 EmployeeInteractiveModal
    fireEvent.click(screen.getByTestId('v2-pulse-decision-btn'));
    expect(mockModalQueueState.openHead).toHaveBeenCalledTimes(1);
    rerender(<OsV2Shell />);

    const modal = screen.getByTestId('mock-employee-interactive-modal');
    expect(modal.getAttribute('data-active-session-id')).toBe('sid-need-decision');

    // 4. 关闭浮窗后干净收回
    fireEvent.click(screen.getByTestId('mock-employee-interactive-modal-close'));
    rerender(<OsV2Shell />);
    expect(screen.queryByTestId('mock-employee-interactive-modal')).toBeNull();
  });
});

describe('PM-RELEASE-20261220-OS2-EMP-CARDS-A1 · 方案 A「动态工位条」验收回归', () => {
  it('假绿标彻底清零：滞留 active_session_ids 不再制造运转中假象，以 work_summary.activity_state 为唯一真源', () => {
    const staleEmp = makeEmployee({
      member_post_id: 'paper-writer',
      title: '学术主笔与图表叙事专员',
      active_session_ids: ['stale-finished-1', 'stale-finished-2'],
      session_counts: { active: 0, total: 12 },
      work_summary: {
        activity_state: 'recent_active',
        active_task_count: 0,
        pending_decision_count: 0,
        total_session_count: 12,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 0, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [],
      },
    });

    expect(classifyEmployeeBucket(staleEmp, [], new Set())).toBe('earlier');

    // 即便旧契约缺省 work_summary，也不再拿 active_session_ids.length > 0 当 running
    const legacyStaleEmp = makeEmployee({
      member_post_id: 'legacy-stale',
      title: '历史滞留员工',
      active_session_ids: ['stale-only'],
      session_counts: { active: 0, total: 3 },
    });
    expect(classifyEmployeeBucket(legacyStaleEmp, [], new Set())).toBe('earlier');
  });

  it('全来源归属修复：保留显式 employee_id 的跨岗派单与定时巡检，同时折叠无岗位临时后台子 Worker', () => {
    const knownIds = new Set(['paper-pi', 'paper-blue-team', 'frago-pm']);
    const dispatchSession = makeSession({
      session_id: 'sid-dispatch-blue',
      origin: 'worker',
      employee_id: 'paper-blue-team',
      work_source: 'dispatch',
      work_source_label: '来自 Paper PI',
      caller_employee_id: 'paper-pi',
      caller_employee_title: 'Paper PI',
      status: 'running',
    });
    const scheduleSession = makeSession({
      session_id: 'sid-schedule-pi',
      origin: 'human',
      employee_id: 'paper-pi',
      work_source: 'schedule',
      work_source_label: '定时巡检',
      schedule_id: 'sch_03a9a743',
      schedule_name: '每 30 分钟论文进度巡检追踪',
      status: 'running',
    });
    const ephemeralWorker = makeSession({
      session_id: 'sid-ephemeral-worker',
      origin: 'worker',
      employee_id: null,
      attributed_employee_id: 'frago-pm',
      parent_session_id: 'sid-pm-main',
      status: 'running',
    });
    const independentHuman = makeSession({
      session_id: 'sid-indep-1',
      origin: 'human',
      employee_id: null,
      status: 'idle',
    });

    const { sessionsByEmployee, independentSessions } = partitionSessionsByOwnership(
      [dispatchSession, scheduleSession, ephemeralWorker, independentHuman],
      knownIds
    );

    expect(sessionsByEmployee.get('paper-blue-team')?.map((s) => s.session_id)).toEqual([
      'sid-dispatch-blue',
    ]);
    expect(sessionsByEmployee.get('paper-pi')?.map((s) => s.session_id)).toEqual([
      'sid-schedule-pi',
    ]);
    // 无岗位后台子 Worker 既不进员工顶层列表，也不进独立会话
    expect(sessionsByEmployee.get('frago-pm')).toBeUndefined();
    expect(independentSessions.map((s) => s.session_id)).toEqual(['sid-indep-1']);
  });

  it('方案 A 完整闭环：真运转置顶分区、动态工位条（2 条 +N 项收口）、全来源微标与筛选联动、三处数字 100% 对齐与两级点击直达', async () => {
    const now = Date.now();
    const paperPi = makeEmployee({
      member_post_id: 'paper-pi',
      title: '学术首席协调官（Paper PI）',
      active_session_ids: ['sid-pi-main', 'sid-pi-sched'],
      session_counts: { active: 2, total: 13 },
      work_summary: {
        activity_state: 'running',
        active_task_count: 2,
        pending_decision_count: 0,
        total_session_count: 13,
        running_worker_count: 0,
        running_collab_count: 2,
        active_source_counts: { human: 0, dispatch: 1, channel: 0, schedule: 1, clone: 0 },
        active_tasks: [
          {
            session_id: 'sid-pi-main',
            title: '三期双支柱论文立项与审门 1 推进',
            status: 'running',
            lifecycle_state: 'running',
            need_decision: false,
            work_source: 'dispatch',
            work_source_label: '来自 大助理',
            origin: 'worker',
            caller_employee_id: 'personal-assistant',
            caller_employee_title: '大助理',
            running_worker_count: 0,
            running_collab_count: 2,
            last_active_at: now - 10_000,
          },
          {
            session_id: 'sid-pi-sched',
            title: '每 30 分钟论文进度巡检追踪',
            status: 'running',
            lifecycle_state: 'running',
            need_decision: false,
            work_source: 'schedule',
            work_source_label: '定时巡检',
            origin: 'schedule',
            schedule_id: 'sch_03a9a743',
            schedule_name: '每 30 分钟论文进度巡检追踪',
            running_worker_count: 0,
            running_collab_count: 0,
            last_active_at: now - 20_000,
          },
        ],
      },
    });

    const bigAssistant = makeEmployee({
      member_post_id: 'personal-assistant',
      title: '大助理',
      active_session_ids: ['sid-pa-1', 'sid-pa-2', 'sid-pa-3'],
      session_counts: { active: 3, total: 102 },
      work_summary: {
        activity_state: 'running',
        active_task_count: 3,
        pending_decision_count: 0,
        total_session_count: 102,
        running_worker_count: 1,
        running_collab_count: 3,
        active_source_counts: { human: 2, dispatch: 0, channel: 1, schedule: 0, clone: 0 },
        active_tasks: [
          {
            session_id: 'sid-pa-1',
            title: 'Frago 价值论文推进与蓝队',
            status: 'running',
            lifecycle_state: 'running',
            need_decision: false,
            work_source: 'channel',
            work_source_label: '飞书群',
            channel_label: '飞书群',
            running_worker_count: 0,
            running_collab_count: 3,
            last_active_at: now - 5_000,
          },
          {
            session_id: 'sid-pa-2',
            title: 'WebUI 2.0 员工卡片视觉确认',
            status: 'running',
            lifecycle_state: 'running',
            need_decision: false,
            work_source: 'human',
            work_source_label: '你安排的',
            running_worker_count: 1,
            running_collab_count: 0,
            last_active_at: now - 15_000,
          },
          {
            session_id: 'sid-pa-3',
            title: '晚间待办收口整理',
            status: 'running',
            lifecycle_state: 'running',
            need_decision: false,
            work_source: 'human',
            work_source_label: '你安排的',
            running_worker_count: 0,
            running_collab_count: 0,
            last_active_at: now - 25_000,
          },
        ],
      },
    });

    const standbyWriter = makeEmployee({
      member_post_id: 'paper-writer',
      title: '学术主笔与图表叙事专员',
      active_session_ids: ['stale-old'],
      session_counts: { active: 0, total: 2 },
      work_summary: {
        activity_state: 'recent_active',
        active_task_count: 0,
        pending_decision_count: 0,
        total_session_count: 2,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 0, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [],
      },
    });

    const zeroEmp = makeEmployee({
      member_post_id: 'fresh-emp',
      title: '新入职专员',
      session_counts: { active: 0, total: 0 },
      work_summary: {
        activity_state: 'idle',
        active_task_count: 0,
        pending_decision_count: 0,
        total_session_count: 0,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 0, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [],
      },
    });

    const allEmps = [paperPi, bigAssistant, standbyWriter, zeroEmp];
    const pulse = computeOsV2PulseSummary(allEmps, new Map(), new Set());
    expect(pulse.activeEmployees).toBe(2);
    expect(pulse.activeTasks).toBe(5);
    expect(pulse.counts).toEqual({
      all: 4,
      decision: 0,
      running: 2,
      today: 0,
      earlier: 1,
      recent: 1,
      zero: 1,
    });

    mockEmployeesState.employees = allEmps;
    mockWorkbenchSessionsState.sessions = [
      makeSession({
        session_id: 'sid-pi-main',
        title: '三期双支柱论文立项与审门 1 推进',
        origin: 'worker',
        employee_id: 'paper-pi',
        status: 'running',
        work_source: 'dispatch',
        work_source_label: '来自 大助理',
      }),
    ];
    usePageStore.setState({
      currentPage: 'employees',
      currentEmployeeId: null,
      workbenchSessionId: null,
    });

    render(<OsV2Shell />);

    // 1. 顶栏脉搏、6 档状态筛栏、分区抬头、卡片徽标与 Dock 五处数字 100% 对齐
    expect(screen.getByTestId('v2-pulse-running-employees').textContent).toBe('2 位');
    expect(screen.getByTestId('v2-pulse-running').textContent).toBe('5 项');
    expect(screen.getByTestId('v2-dock-running-badge').textContent).toBe('2');
    expect(screen.getByTestId('v2-l1-count-all').textContent).toBe('4');
    expect(screen.getByTestId('v2-l1-count-decision').textContent).toBe('0');
    expect(screen.getByTestId('v2-l1-count-running').textContent).toBe('2');
    expect(screen.getByTestId('v2-l1-count-today').textContent).toBe('0');
    expect(screen.getByTestId('v2-l1-count-earlier').textContent).toBe('1');
    expect(screen.getByTestId('v2-l1-count-zero').textContent).toBe('1');

    // 2. 真运转置顶分区 vs 下方待命静默分区（静默名片区零 Idle 噪音）
    const activeSection = screen.getByTestId('v2-l1-active-section');
    const standbySection = screen.getByTestId('v2-l1-standby-section');
    expect(activeSection.querySelector('[data-testid="v2-emp-card-paper-pi"]')).toBeTruthy();
    expect(activeSection.querySelector('[data-testid="v2-emp-card-personal-assistant"]')).toBeTruthy();
    expect(standbySection.querySelector('[data-testid="v2-emp-card-paper-writer"]')).toBeTruthy();
    expect(standbySection.querySelector('[data-testid="v2-emp-card-fresh-emp"]')).toBeTruthy();

    // 3. 动态工位条：大助理 3 条在办最多显 2 条 +「+1 项」收口；默认基线「你安排的」静默去噪，非默认来源清晰可见
    expect(screen.getByTestId('v2-emp-task-sid-pi-main').textContent).toContain('来自 大助理');
    expect(screen.getByTestId('v2-emp-task-sid-pi-main').textContent).toContain('+2 协同');
    expect(screen.getByTestId('v2-emp-task-sid-pi-sched').textContent).toContain('定时巡检');
    expect(screen.getByTestId('v2-emp-task-sid-pa-1').textContent).toContain('飞书群');
    expect(screen.getByTestId('v2-emp-task-sid-pa-2').textContent).not.toContain('你安排的');
    expect(screen.getByTestId('v2-emp-task-sid-pa-2').textContent).toContain('+1 后台');
    expect(screen.queryByTestId('v2-emp-task-sid-pa-3')).toBeNull();
    expect(screen.getByTestId('v2-emp-task-more-personal-assistant').textContent).toContain('+1 项');
    expect(activeSection.textContent).not.toMatch(/origin=worker|local_ops/i);

    // 4. 轻量来源筛选胶囊与状态计数联动
    fireEvent.click(screen.getByTestId('v2-l1-source-dispatch'));
    expect(screen.getByTestId('v2-l1-count-all').textContent).toBe('1');
    expect(screen.getByTestId('v2-l1-count-running').textContent).toBe('1');
    expect(screen.queryByTestId('v2-emp-card-paper-pi')).toBeTruthy();
    expect(screen.queryByTestId('v2-emp-card-personal-assistant')).toBeNull();

    fireEvent.click(screen.getByTestId('v2-l1-source-all'));
    expect(screen.getByTestId('v2-l1-count-all').textContent).toBe('4');

    // 5. 两级点击直达：点击具体任务行直达 L3 会话（绝不误入 L2）
    fireEvent.click(screen.getByTestId('v2-emp-task-sid-pi-main'));
    await waitFor(() => {
      const l3 = screen.getByTestId('v2-l3-focus-canvas');
      expect(l3.getAttribute('data-session-id')).toBe('sid-pi-main');
    });

    // 返回 L1 后点击卡片本体进入 L2 多任务画布
    fireEvent.click(screen.getByTestId('v2-l3-crumb-l1'));
    fireEvent.click(screen.getByTestId('v2-emp-card-paper-pi'));
    expect(screen.getByTestId('v2-l2-employee-canvas')).toBeTruthy();
  });
});

describe('PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1 · 待拍板真源统一与列表/看板轻本体乐观态投影', () => {
  it('P0：awaiting_input+need_decision=false 不误进待拍板，带活跃跨岗协作/子任务归入运行中列', () => {
    const collabSession = makeSession({
      session_id: 'bbea7c59',
      title: '● 新建任务弹窗刷新修复',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: false,
      waiting_reason: 'end_turn',
      has_running_worker: true,
      running_collab_count: 1,
    });
    const normalIdleTurn = makeSession({
      session_id: '7fd982a9',
      title: '● 1221·每日待办盘点与简报',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: false,
      waiting_reason: 'end_turn',
      has_running_worker: false,
      running_collab_count: 0,
    });
    const trueDecision = makeSession({
      session_id: 'true-dec',
      title: '真正待拍板任务',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: true,
      waiting_reason: 'pending_decision_card',
      has_running_worker: false,
      running_collab_count: 0,
    });

    const part = partitionL2Columns([collabSession, normalIdleTurn, trueDecision]);
    expect(part.decision.map((s) => s.session_id)).toEqual(['true-dec']);
    expect(part.running.map((s) => s.session_id)).toEqual(['bbea7c59']);
    expect(part.completed.map((s) => s.session_id)).toEqual(['7fd982a9']);
  });

  it('P1：点选卡片作答后 L1 看板、顶栏/Dock、L2 看板即时撤出待拍板并转运转中，随新快照收敛并在失败时无条件回退', () => {
    const snapTs = Date.now() - 60_000;
    const pmEmp = makeEmployee({
      member_post_id: 'frago-pm',
      title: 'frago产品负责人',
      session_counts: { active: 1, total: 5 },
      work_summary: {
        activity_state: 'awaiting_decision',
        active_task_count: 1,
        pending_decision_count: 1,
        total_session_count: 5,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 1, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [
          {
            session_id: 'sid-pm-card',
            title: '新建任务弹窗刷新修复',
            status: 'done',
            lifecycle_state: 'awaiting_input',
            need_decision: true,
            work_source: 'human',
            work_source_label: '你安排的',
            running_worker_count: 0,
            running_collab_count: 0,
            last_active_at: snapTs,
          },
        ],
      },
    });
    const pmSession = makeSession({
      session_id: 'sid-pm-card',
      title: '新建任务弹窗刷新修复',
      employee_id: 'frago-pm',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: true,
      last_active_at: snapTs,
      last_reply_at: snapTs,
    });

    mockEmployeesState.employees = [pmEmp];
    mockWorkbenchSessionsState.sessions = [pmSession];
    usePageStore.setState({ currentPage: 'employees', workbenchSessionId: null });

    const { rerender } = render(<OsV2Shell />);

    // 1. 初始态：L1 卡片、筛栏计数、Dock 徽标均显示 1 项待拍板
    expect(screen.getByTestId('v2-l1-count-decision').textContent).toBe('1');
    expect(screen.getByTestId('v2-l1-count-running').textContent).toBe('0');
    expect(screen.getByTestId('v2-emp-card-frago-pm').getAttribute('data-bucket')).toBe('decision');
    expect(screen.getByTestId('v2-dock-decision-badge').textContent).toBe('1');

    // 2. 点选卡片作答写入轻本体（in_flight -> settled 保护窗内，提交时间晚于快照 last_active_at）
    const submitTs = Date.now();
    act(() => {
      useSessionLedgerStore.getState().addOptimisticIntent({
        clientIntentId: 'dec-pm-1',
        sessionId: 'sid-pm-card',
        kind: 'decision_answer',
        text: '【answer】A · 协同根治',
        lifecycleState: 'in_flight',
        createdAt: submitTs,
        updatedAt: submitTs,
      });
    });

    expect(screen.getByTestId('v2-l1-count-decision').textContent).toBe('0');
    expect(screen.getByTestId('v2-l1-count-running').textContent).toBe('1');
    expect(screen.getByTestId('v2-emp-card-frago-pm').getAttribute('data-bucket')).toBe('running');
    expect(screen.queryByTestId('v2-dock-decision-badge')).toBeNull();

    // HTTP 200 返回 settled 后，后端列表仍是旧快照（snapTs < submitTs），保护窗内维持运转中不回弹
    act(() => {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent('sid-pm-card', 'dec-pm-1', 'settled', {
          nowMs: submitTs + 200,
        });
    });
    expect(screen.getByTestId('v2-l1-count-decision').textContent).toBe('0');
    expect(screen.getByTestId('v2-emp-card-frago-pm').getAttribute('data-bucket')).toBe('running');

    // 进入新版主从 L2 看板：乐观运转态归入左主舞台「运转中」区，待拍板区彻底隐藏（零 Running 0 / Needs Decision 0 灰标）
    fireEvent.click(screen.getByTestId('v2-emp-card-frago-pm'));
    expect(screen.getByTestId('v2-l2-master-detail')).toBeTruthy();
    expect(screen.queryByTestId('v2-l2-decision-section')).toBeNull();
    expect(screen.getByTestId('v2-l2-running-section')).toBeTruthy();
    expect(screen.getByTestId('v2-l2-task-sid-pm-card')).toBeTruthy();

    // 3. 后端新快照到达（last_active_at >= submitTs，本轮已完成且无未答卡）-> 乐观态无条件撤回，L2 归入「今日已交付」纸片
    const freshTs = submitTs + 1_000;
    mockWorkbenchSessionsState.sessions = [
      {
        ...pmSession,
        status: 'done',
        lifecycle_state: 'awaiting_input',
        need_decision: false,
        waiting_reason: 'end_turn',
        last_active_at: freshTs,
        last_reply_at: freshTs,
      },
    ];
    rerender(<OsV2Shell />);
    expect(screen.queryByTestId('v2-l2-decision-section')).toBeNull();
    expect(screen.queryByTestId('v2-l2-running-section')).toBeNull();
    expect(screen.getByTestId('v2-l2-today-section')).toBeTruthy();
    expect(screen.getByTestId('v2-l2-today-task-sid-pm-card')).toBeTruthy();

    // 4. 提交失败场景：无条件撤回，恢复为左主舞台就地展开的待拍板真源
    useSessionLedgerStore.setState({ sessionsById: {} });
    mockWorkbenchSessionsState.sessions = [pmSession];
    rerender(<OsV2Shell />);
    const failSubmitTs = Date.now() + 2_000;
    act(() => {
      useSessionLedgerStore.getState().addOptimisticIntent({
        clientIntentId: 'dec-pm-fail',
        sessionId: 'sid-pm-card',
        kind: 'decision_answer',
        text: '【answer】A',
        lifecycleState: 'in_flight',
        createdAt: failSubmitTs,
        updatedAt: failSubmitTs,
      });
    });
    expect(screen.getByTestId('v2-l2-running-section')).toBeTruthy();
    expect(screen.queryByTestId('v2-l2-decision-section')).toBeNull();
    act(() => {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent('sid-pm-card', 'dec-pm-fail', 'failed', {
          errorCode: 'server_unavailable',
          nowMs: failSubmitTs + 100,
        });
    });
    expect(screen.getByTestId('v2-l2-decision-section')).toBeTruthy();
    expect(screen.getByTestId('v2-l2-decision-card-sid-pm-card')).toBeTruthy();
  });

  it('P1：交互大浮窗裁决回调（onDecided）同步触发 reloadEmployees() 与 workbenchState.reload()', () => {
    const emp = makeEmployee({
      member_post_id: 'emp-dec-reload',
      title: '裁决刷新验证员',
      session_counts: { active: 1, total: 1 },
    });
    const pendingSession = makeSession({
      session_id: 'sid-dec-reload',
      title: '等待浮窗拍板',
      employee_id: 'emp-dec-reload',
      status: 'idle',
      need_decision: true,
    });
    const queueItem = {
      id: 'item-reload-1',
      employeeId: 'emp-dec-reload',
      sessionId: 'sid-dec-reload',
      sourceType: 'main' as const,
      triggerKind: 'stop_card' as const,
    };

    mockEmployeesState.employees = [emp];
    mockWorkbenchSessionsState.sessions = [pendingSession];
    mockModalQueueState.queue = [queueItem];
    mockModalQueueState.activeItem = null;
    mockModalQueueState.openHead.mockImplementation(() => {
      mockModalQueueState.activeItem = queueItem;
    });
    usePageStore.setState({ currentPage: 'employees', workbenchSessionId: null });

    const { rerender } = render(<OsV2Shell />);
    fireEvent.click(screen.getByTestId('v2-pulse-decision-btn'));
    rerender(<OsV2Shell />);

    fireEvent.click(screen.getByTestId('mock-employee-interactive-modal-decide'));
    expect(mockModalQueueState.markDecided).toHaveBeenCalledWith('A · 已确认', 'item-reload-1');
    expect(mockWorkbenchSessionsState.reload).toHaveBeenCalledTimes(1);
    expect(mockEmployeesState.reload).toHaveBeenCalledTimes(1);
  });

  it('P1：L3 右侧同属任务条消费轻本体乐观态，点选作答后任务点即时由 amber 转为 green', () => {
    const snapTs = Date.now() - 30_000;
    const current = makeSession({
      session_id: 'sid-l3-cur',
      title: '当前详情任务',
      status: 'running',
      last_active_at: snapTs,
    });
    const waitingSib = makeSession({
      session_id: 'sid-l3-sib',
      title: '同属待拍板任务',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: true,
      last_active_at: snapTs,
      last_reply_at: snapTs,
    });

    render(
      <OsV2TaskFocusCanvas
        sessionId="sid-l3-cur"
        session={current}
        siblingSessions={[current, waitingSib]}
        isIndependent={false}
        onSelectSibling={vi.fn()}
      />
    );

    const siblingsCard = screen.getByTestId('v2-l3-siblings-card');
    expect(siblingsCard.querySelector('.v2-dot.amber')).toBeTruthy();

    const submitTs = Date.now();
    act(() => {
      useSessionLedgerStore.getState().addOptimisticIntent({
        clientIntentId: 'l3-sib-dec-1',
        sessionId: 'sid-l3-sib',
        kind: 'decision_answer',
        text: '【answer】A',
        lifecycleState: 'in_flight',
        createdAt: submitTs,
        updatedAt: submitTs,
      });
    });

    expect(siblingsCard.querySelector('.v2-dot.amber')).toBeNull();
    expect(siblingsCard.querySelectorAll('.v2-dot.green')).toHaveLength(2);
  });

  it('好友与远程协助：v1 ↔ v2 双向切壳无损保留通道 ID / 协助码且两空间严格独立', () => {
    const v2FromFriends = mapV1PageToV2State({
      currentPage: 'whisper',
      workbenchSessionId: null,
      currentWhisperChannelId: 'ch_whisper_99',
    });
    expect(v2FromFriends.space).toBe('whisper');
    expect(v2FromFriends.whisperChannelId).toBe('ch_whisper_99');

    const backToV1Friends = mapV2StateToV1Target(v2FromFriends, {
      currentRecipeName: null,
      currentRecipeAppId: null,
      currentTodoId: null,
      currentScheduleId: null,
      currentWhisperChannelId: 'ch_whisper_99',
    });
    expect(backToV1Friends).toEqual({ page: 'whisper', id: 'ch_whisper_99' });

    const backWithoutId = mapV2StateToV1Target(
      { ...DEFAULT_OS_V2_NAV_STATE, space: 'whisper', whisperChannelId: null },
      {
        currentRecipeName: null,
        currentRecipeAppId: null,
        currentTodoId: null,
        currentScheduleId: null,
      }
    );
    expect(backWithoutId).toEqual({ page: 'whisper' });

    const v2FromAssist = mapV1PageToV2State({
      currentPage: 'vibe_teaming',
      workbenchSessionId: null,
      currentAssistCode: 'W4K9R7T2P8',
    });
    expect(v2FromAssist.space).toBe('vibe_teaming');
    expect(v2FromAssist.assistCode).toBe('W4K9R7T2P8');

    const backToV1Assist = mapV2StateToV1Target(v2FromAssist, {
      currentRecipeName: null,
      currentRecipeAppId: null,
      currentTodoId: null,
      currentScheduleId: null,
      currentAssistCode: 'W4K9R7T2P8',
    });
    expect(backToV1Assist).toEqual({ page: 'vibe_teaming', id: 'W4K9R7T2P8' });
  });

  it('方案 A：OS 2.0 扩展空间「更多工具」浮层隐藏 v2-more-whisper（好友），保留虚拟桌面与远程协助', () => {
    const onClose = vi.fn();
    const onOpenDesktop = vi.fn();
    const onOpenVibeTeaming = vi.fn();

    render(
      <OsV2MoreToolsPopover
        open
        anchorRect={null}
        onClose={onClose}
        onOpenDesktop={onOpenDesktop}
        onOpenVibeTeaming={onOpenVibeTeaming}
        onOpenEnvironment={vi.fn()}
        onOpenTmux={vi.fn()}
        envAttentionCount={0}
        envUpgrading={false}
        tmuxTotal={0}
        tmuxMemoryMb={0}
        claudeUsage={null}
      />
    );

    const popover = screen.getByTestId('v2-more-tools-popover');
    expect(screen.getByTestId('v2-more-desktop')).toBeTruthy();
    expect(screen.getByTestId('v2-more-vibe-teaming')).toBeTruthy();
    expect(screen.queryByTestId('v2-more-whisper')).toBeNull();
    expect(popover.textContent).not.toContain('好友');
    expect(popover.textContent).not.toContain('Friends');
  });
});
