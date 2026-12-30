/**
 * osV2MenuCrewL2.test.tsx — PM-RELEASE-20261228-OS2-MENU-CREW-L2-1 专项全链路单元测试。
 *
 * 覆盖放行单三大核心模块：
 * 1. 模块一：全站三档图标认知精简（顶栏纯图标去字、Dock 纯中文无混写、更多工具浮层去组标题、
 *    L1 单行 6 档互斥闭环与三层秩序清零 Idle/工程自语/你安排的、四大空间叠顶栏收敛）；
 * 2. 模块二：双形态班底视野轨（1680px 统一断点宽/微轨自适应 + 本地记忆、口径 100% 一致、
 *    100% 实底工位快览卡、L2 路由保真 `#/employees/<id>`、最近访问员工栈 1 步无损回切、
 *    `decisionInboxVersion` 500ms 防抖刷新提速）；
 * 3. 模块三：新版 73:27 主从 L2 单员工看板（就地展开待拍板卡片 + 多待拍板手风琴并发 +
 *    今日已交付未读青点点进 L3 自动消点 + 右侧低对比历史轻清单按日期分组 + 后端预留钩子优先消费）。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import i18n from '@/i18n';
import { usePageStore } from '@/stores/pageStore';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useUiVersionStore } from '@/stores/uiVersionStore';
import { SESSION_VIEWED_AT_STORAGE_KEY } from '@/utils/sessionViewedAt';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { EmployeeModalQueueItem } from '@/utils/employeeModalQueue';
import OsV2Shell from '../OsV2Shell';
import OsV2TopBar from '../OsV2TopBar';
import OsV2Dock from '../OsV2Dock';
import OsV2MoreToolsPopover from '../OsV2MoreToolsPopover';
import OsV2EmployeeMultiTaskCanvas from '../OsV2EmployeeMultiTaskCanvas';
import {
  buildCrewSightlineProjection,
  computeL1BucketCounts,
  getEmployeeTodayDeliveredTasks,
  localStartOfDayMs,
  partitionL2MasterDetail,
} from '../osV2Logic';
import { DEFAULT_OS_V2_NAV_STATE } from '../OsV2SwitchMap';

const mockSubmitDecisionCard = vi.fn();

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
  queue: [] as EmployeeModalQueueItem[],
  activeItem: null as EmployeeModalQueueItem | null,
  decided: false,
  decisionSummary: '',
  decidedAt: '',
  notice: '',
  remainingMs: 0,
  durationSec: 120,
  transitionPhase: 'idle' as const,
  openHead: vi.fn(),
  closeModal: vi.fn(),
  markDecided: vi.fn(),
  clearBySessionId: vi.fn(),
  setTimerPaused: vi.fn(),
};

vi.mock('@/commands/sessionCommands', () => ({
  submitDecisionCard: (...args: unknown[]) => mockSubmitDecisionCard(...args),
  checkStalledIntents: vi.fn(),
}));

vi.mock('@/hooks/useEmployees', () => ({
  useEmployeeList: () => mockEmployeesState,
  syncEmployeeLedger: vi.fn().mockResolvedValue({}),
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
    launches: [],
    begin: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock('@/hooks/useClaudeUsage', () => ({ useClaudeUsage: () => null }));
vi.mock('@/hooks/useTmuxSessions', () => ({
  useTmuxSessionCount: () => ({ total: 5, totalMemoryMb: 120 }),
}));
vi.mock('@/hooks/useEnvironment', () => ({
  countAttention: () => 2,
  useEnvironment: () => ({ data: null, loading: false, reload: vi.fn() }),
  useEnvironmentUpgrade: () => ({ busy: false, run: vi.fn() }),
}));
vi.mock('@/hooks/useAutoRefresh', () => ({ useAutoRefresh: () => {} }));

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
    host: { canAnswer: true, blockedReason: null, answerOf: () => null, answer: vi.fn() },
    answer: null,
    onSendStart: vi.fn(),
    onSendFailed: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSessionObserver', () => ({
  useSessionObserver: () => ({ state: null, loading: false, error: null }),
}));

vi.mock('@/api', async () => {
  const actual = await vi.importActual<typeof import('@/api')>('@/api');
  return {
    ...actual,
    getSessionFiles: vi.fn().mockResolvedValue([]),
    revealSessionPath: vi.fn().mockResolvedValue(undefined),
  };
});

vi.mock('@/components/sessionWorkbench/RecordStream', () => ({
  default: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="mock-record-stream" data-session-id={sessionId} />
  ),
}));
vi.mock('@/components/sessionWorkbench/Composer', () => ({
  default: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="mock-composer" data-session-id={sessionId} />
  ),
}));
vi.mock('@/components/github/GitHubGuardBanner', () => ({ default: () => null }));
vi.mock('@/components/init', () => ({ UnconfiguredModelBanner: () => null }));
vi.mock('@/components/layout/AutoUpdateBanner', () => ({ default: () => null }));
vi.mock('@/components/layout/AutoUpdateRestartModal', () => ({ default: () => null }));
vi.mock('@/components/sessionWorkbench/SessionSearchPalette', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeDetailDialog', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeAvatarModal', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeInteractiveModal', () => ({
  default: () => null,
  humanizeModalSubmitError: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

function mkEmp(overrides: Partial<EmployeePost> & { member_post_id: string }): EmployeePost {
  return {
    title: overrides.member_post_id,
    agent_kernel: 'agy',
    description: '岗位说明',
    work_scope: '核心业务职责',
    cwd: '/Users/frago/repos/frago',
    knowledge_domains: [],
    recipes: [],
    data_slots: [],
    schedule_ids: [],
    active_session_ids: [],
    allowed_commands: [],
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-28T00:00:00Z',
    ...overrides,
  };
}

function mkSess(overrides: Partial<WorkbenchSession> & { session_id: string }): WorkbenchSession {
  const now = Date.now();
  return {
    title: overrides.session_id,
    family: 'agy',
    directory: '/Users/frago/repos/frago',
    created_at: now - 30_000,
    last_active_at: now - 10_000,
    last_reply_at: now - 10_000,
    agent_paths: [],
    status: 'done',
    lifecycle_state: 'completed',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    need_decision: false,
    ...overrides,
  };
}

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  localStorage.clear();
  window.history.replaceState(null, '', '/#/employees');
  Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1920 });
  useUiVersionStore.setState({ uiVersion: 'v2', v2BgPreset: 'aurora' });
  usePageStore.setState({
    currentPage: 'employees',
    currentEmployeeId: null,
    workbenchSessionId: null,
    promotedTodayIds: [],
  });
  useSessionLedgerStore.setState({ sessionsById: {}, decisionInboxVersion: 0 });
  mockEmployeesState.employees = [];
  mockEmployeesState.reload.mockReset();
  mockWorkbenchSessionsState.sessions = [];
  mockWorkbenchSessionsState.reload.mockReset();
  mockModalQueueState.queue = [];
  mockModalQueueState.activeItem = null;
  mockModalQueueState.clearBySessionId.mockReset();
  mockSubmitDecisionCard.mockReset().mockResolvedValue({ outcome: 'settled' });
});

afterEach(() => {
  vi.useRealTimers();
});

describe('模块一：全站三档图标认知精简、文案去噪与 L1 6 档三层秩序', () => {
  it('顶栏右上工具簇按三档标尺纯图标化（··· / ◫ 1.0 / ☀ / ⚙），Dock 消灭中英混写，更多工具浮层删组标题', () => {
    const emp = mkEmp({ member_post_id: 'frago-dev', title: 'frago Developer' });
    render(
      <>
        <OsV2TopBar
          nav={{ ...DEFAULT_OS_V2_NAV_STATE, space: 'employee', employeeLevel: 'l3', employeeId: 'frago-dev', sessionId: 'sid-1' }}
          activeEmployee={emp}
          activeEmployeeDot="amber"
          previousEmployee={mkEmp({ member_post_id: 'frago-pm', title: 'frago产品负责人' })}
          showTopReturnChip
          runningTaskCount={2}
          pendingDecisionCount={1}
          theme="dark"
          hasMoreToolsAlert
          onToggleTheme={vi.fn()}
          onSwitchToV1={vi.fn()}
          onOpenSettings={vi.fn()}
          onOpenSearch={vi.fn()}
          onOpenDecisionQueue={vi.fn()}
          onBackToL1={vi.fn()}
          onBackToL2={vi.fn()}
          onReturnToPreviousEmployee={vi.fn()}
          moreToolsOpen={false}
          onToggleMoreTools={vi.fn()}
        />
        <OsV2Dock
          activeSpace="employee"
          pendingDecisionCount={2}
          runningTaskCount={3}
          totalEmployeeCount={53}
          isEmployeeSubView
          onSelectSpace={vi.fn()}
        />
        <OsV2MoreToolsPopover
          open
          anchorRect={null}
          onClose={vi.fn()}
          onOpenDesktop={vi.fn()}
          onOpenVibeTeaming={vi.fn()}
          onOpenEnvironment={vi.fn()}
          onOpenTmux={vi.fn()}
          envAttentionCount={8}
          envUpgrading={false}
          tmuxTotal={12}
          tmuxMemoryMb={200}
          claudeUsage={null}
        />
      </>
    );

    // 顶栏第一档纯图标按钮零文本、含语义 title/aria-label
    const moreBtn = screen.getByTestId('v2-more-tools-btn');
    expect(moreBtn.textContent?.trim()).toBe('');
    expect(moreBtn.getAttribute('aria-label')).toBe('更多工具');
    expect(screen.getByTestId('v2-more-alert-dot')).toBeTruthy();

    const settingsBtn = screen.getByTestId('v2-settings-btn');
    expect(settingsBtn.textContent?.trim()).toBe('');
    expect(settingsBtn.getAttribute('aria-label')).toBe('设置');

    // 第二档短锚词：1.0（不含「切换」）
    expect(screen.getByTestId('switch-to-v1-btn').textContent?.trim()).toBe('1.0');

    // L3 顶栏左：纯图标 ← + 员工看板徽标 + 紧凑态回程胶囊，不重复会话标题
    expect(screen.getByTestId('v2-l3-crumb-l1').textContent?.trim()).toBe('');
    expect(screen.getByTestId('v2-l3-crumb-l2').textContent).toContain('frago Developer');
    expect(screen.getByTestId('v2-l3-crumb-l2').textContent).toContain('看板');
    expect(screen.getByTestId('v2-top-return-btn').textContent).toContain('返回 frago产品负责人');

    // Dock 纯中文四项（无 Employee / Todo 和 Schedule 混写）
    const dock = screen.getByTestId('v2-dock');
    expect(dock.textContent).not.toContain('Employee');
    expect(dock.textContent).not.toContain('Todo');
    expect(dock.textContent).toContain('员工');
    expect(dock.textContent).toContain('配方');
    expect(dock.textContent).toContain('文件');
    expect(dock.textContent).toContain('待办');

    // 更多工具浮层移除 2 道多余组标题
    const pop = screen.getByTestId('v2-more-tools-popover');
    expect(pop.textContent).not.toContain('扩展空间');
    expect(pop.textContent).not.toContain('系统工具');
    expect(pop.textContent).toContain('虚拟桌面');
    expect(pop.textContent).toContain('远程协助');
    expect(pop.textContent).toContain('环境');
  });

  it('L1 单行 6 档互斥闭环（待拍板+运转中+今日干过活+更早+未用 === 全部），三层秩序清零 Idle 与工程自语，支持展开其余今日交付', () => {
    const todayTs = localStartOfDayMs() + 9 * 60 * 60 * 1000;
    const yesterdayTs = localStartOfDayMs() - 3 * 60 * 60 * 1000;

    const eDec = mkEmp({
      member_post_id: 'emp-dec',
      title: '决策员',
      work_summary: {
        activity_state: 'awaiting_decision',
        active_task_count: 1,
        pending_decision_count: 1,
        total_session_count: 10,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 1, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [
          {
            session_id: 's-dec',
            title: '等待拍板事项',
            status: 'done',
            lifecycle_state: 'awaiting_input',
            need_decision: true,
            work_source: 'human',
            work_source_label: '你安排的',
            running_worker_count: 0,
            running_collab_count: 0,
            last_active_at: todayTs,
          },
        ],
      },
    });
    const todayEmps = [1, 2, 3, 4, 5].map((i) =>
      mkEmp({
        member_post_id: `emp-today-${i}`,
        title: `今日交付员 ${i}`,
        session_counts: { active: 0, total: 5 },
      })
    );
    const eEarlier = mkEmp({
      member_post_id: 'emp-earlier',
      title: '历史待命员',
      session_counts: { active: 0, total: 8 },
    });
    const eZero = mkEmp({
      member_post_id: 'emp-zero',
      title: '未开张员',
      session_counts: { active: 0, total: 0 },
    });

    const allEmps = [eDec, ...todayEmps, eEarlier, eZero];
    const allSessions: WorkbenchSession[] = [
      mkSess({ session_id: 's-dec', employee_id: 'emp-dec', need_decision: true, last_reply_at: todayTs }),
      ...todayEmps.map((e, idx) =>
        mkSess({
          session_id: `s-today-${idx + 1}`,
          employee_id: e.member_post_id,
          title: `今日任务 ${idx + 1}`,
          last_reply_at: todayTs + idx * 60_000,
          last_active_at: todayTs + idx * 60_000,
        })
      ),
      mkSess({
        session_id: 's-old',
        employee_id: 'emp-earlier',
        title: '昨天任务',
        last_reply_at: yesterdayTs,
        last_active_at: yesterdayTs,
      }),
    ];

    const byEmp = new Map<string, WorkbenchSession[]>();
    for (const s of allSessions) {
      const id = s.employee_id!;
      byEmp.set(id, [...(byEmp.get(id) ?? []), s]);
    }
    const counts = computeL1BucketCounts(allEmps, byEmp, new Set(['emp-dec']));
    expect(counts.decision + counts.running + counts.today + counts.earlier + counts.zero).toBe(
      counts.all
    );
    expect(counts).toMatchObject({ all: 8, decision: 1, running: 0, today: 5, earlier: 1, zero: 1 });

    mockEmployeesState.employees = allEmps;
    mockWorkbenchSessionsState.sessions = allSessions;
    render(<OsV2Shell />);

    // 清零工程自语、待命卡 Idle 噪音与默认基线「你安排的」
    const l1 = screen.getByTestId('v2-l1-employee-space');
    expect(l1.textContent).not.toContain('静默名片态');
    expect(l1.textContent).not.toContain('no stale badges');
    expect(l1.textContent).not.toContain('你安排的');
    expect(screen.queryByTestId('v2-emp-badge-emp-earlier')).toBeNull();
    expect(screen.queryByTestId('v2-emp-badge-emp-zero')).toBeNull();

    // 今日已交付默认精选 4 位 + 展开其余 1 位按钮
    const todayGrid = screen.getByTestId('v2-l1-today-grid');
    expect(todayGrid.querySelectorAll('[data-testid^="v2-emp-card-"]')).toHaveLength(4);
    const expandBtn = screen.getByTestId('v2-l1-today-expand-btn');
    expect(expandBtn.textContent).toContain('展开今日其余 1 位');
    fireEvent.click(expandBtn);
    expect(todayGrid.querySelectorAll('[data-testid^="v2-emp-card-"]')).toHaveLength(5);
  });
});

describe('模块二：双形态班底视野轨、1680px 统一断点、L2 路由保真、1 步回切与 ~1s 刷新提速', () => {
  it('班底视野轨口径 100% 一致（抬头总数 === 待拍板 + 运转中 + 今日交付），并支持 1440/1920 双形态切换、L2 路由保真与 1 步回切', () => {
    const todayTs = localStartOfDayMs() + 10 * 60 * 60 * 1000;
    const empA = mkEmp({
      member_post_id: 'emp-a',
      title: '员工 A',
      session_counts: { active: 1, total: 12 },
    });
    const empB = mkEmp({
      member_post_id: 'emp-b',
      title: '员工 B',
      session_counts: { active: 1, total: 9 },
    });
    const empC = mkEmp({
      member_post_id: 'emp-c',
      title: '员工 C',
      session_counts: { active: 0, total: 4 },
    });
    const sessions = [
      mkSess({ session_id: 'sa-1', employee_id: 'emp-a', title: 'A 的待拍板', need_decision: true }),
      mkSess({ session_id: 'sb-1', employee_id: 'emp-b', title: 'B 的运转任务', status: 'running', lifecycle_state: 'running' }),
      mkSess({ session_id: 'sc-1', employee_id: 'emp-c', title: 'C 今日已交付', last_reply_at: todayTs, last_active_at: todayTs }),
    ];

    const byEmp = new Map<string, WorkbenchSession[]>([
      ['emp-a', [sessions[0]]],
      ['emp-b', [sessions[1]]],
      ['emp-c', [sessions[2]]],
    ]);
    const proj = buildCrewSightlineProjection([empA, empB, empC], byEmp, new Set(['emp-a']));
    expect(proj.totalSignalCount).toBe(
      proj.awaiting.length + proj.running.length + proj.todayDelivered.length
    );
    expect(proj.totalSignalCount).toBe(3);

    // 1920px 宽屏进入员工 A 的 L2：228px 完整名单轨，路由写入 #/employees/emp-a
    mockEmployeesState.employees = [empA, empB, empC];
    mockWorkbenchSessionsState.sessions = sessions;
    render(<OsV2Shell />);

    fireEvent.click(screen.getByTestId('v2-emp-card-emp-a'));
    expect(window.location.hash).toBe('#/employees/emp-a');
    expect(screen.getByTestId('v2-crew-rail').getAttribute('data-rail-mode')).toBe('wide');
    expect(screen.getByTestId('v2-crew-signal-count').textContent).toBe('3');
    // 宽轨态顶栏不重复显回程胶囊
    expect(screen.queryByTestId('v2-top-return-btn')).toBeNull();

    // 点击班底轨切至员工 B：路由切至 #/employees/emp-b，轨顶自动钉住「↩ 刚刚看过 · 员工 A」
    fireEvent.click(screen.getByTestId('v2-crew-row-emp-b'));
    expect(window.location.hash).toBe('#/employees/emp-b');
    const railReturn = screen.getByTestId('v2-crew-rail-return');
    expect(railReturn.textContent).toContain('员工 A');

    // 手动收起为 64px 头像微轨：顶栏自动补显「↩ 返回 员工 A」
    fireEvent.click(screen.getByTestId('v2-crew-toggle-btn'));
    expect(screen.getByTestId('v2-crew-rail').getAttribute('data-rail-mode')).toBe('compact');
    expect(screen.getByTestId('v2-top-return-btn').textContent).toContain('返回 员工 A');

    // 一键回切员工 A：路由 1 步回到 #/employees/emp-a
    fireEvent.click(screen.getByTestId('v2-top-return-btn'));
    expect(window.location.hash).toBe('#/employees/emp-a');
  });

  it('1440px 视口下 L2 与 L3 统一自动收敛为 64px 微轨，订阅 decisionInboxVersion 500ms 防抖刷新员工与工作台', () => {
    vi.useFakeTimers();
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
    const empA = mkEmp({ member_post_id: 'emp-a', title: '员工 A', session_counts: { active: 1, total: 2 } });
    mockEmployeesState.employees = [empA];
    mockWorkbenchSessionsState.sessions = [
      mkSess({ session_id: 'sa-run', employee_id: 'emp-a', status: 'running', lifecycle_state: 'running' }),
    ];

    render(<OsV2Shell />);
    fireEvent.click(screen.getByTestId('v2-emp-card-emp-a'));
    expect(screen.getByTestId('v2-crew-rail').getAttribute('data-rail-mode')).toBe('compact');

    // WS 推送推进 decisionInboxVersion -> 500ms 防抖自动刷新
    mockEmployeesState.reload.mockClear();
    mockWorkbenchSessionsState.reload.mockClear();
    act(() => {
      useSessionLedgerStore.setState({ decisionInboxVersion: 1 });
    });
    expect(mockEmployeesState.reload).not.toHaveBeenCalled();
    act(() => {
      vi.advanceTimersByTime(520);
    });
    expect(mockEmployeesState.reload).toHaveBeenCalledTimes(1);
    expect(mockWorkbenchSessionsState.reload).toHaveBeenCalledTimes(1);
  });
});

describe('模块三：新版主从 L2 单员工看板、手风琴并发待拍板、未读青点与后端权威预留钩子', () => {
  it('L2 主舞台直接展开首条待拍板、第 2 条渲染手风琴队列条可点击切换，并支持就地确认提交；右历史轻清单按日期分组且联动 24h 切换', async () => {
    // 固定在当天 14:00，确保「昨天 20:00」在任意运行时刻都同时落在「昨天」与「近 24h」窗口内
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(localStartOfDayMs() + 14 * 60 * 60 * 1000);
    const todayTs = localStartOfDayMs() + 11 * 60 * 60 * 1000;
    const yesterdayTs = localStartOfDayMs() - 4 * 60 * 60 * 1000;
    const oldTs = localStartOfDayMs() - 6 * 24 * 60 * 60 * 1000;

    const emp = mkEmp({ member_post_id: 'frago-dev', title: 'frago Developer' });
    const dec1 = mkSess({
      session_id: 'sid-dec-1',
      employee_id: 'frago-dev',
      title: '隐藏 UI 元素设置',
      need_decision: true,
      last_active_at: todayTs + 120_000,
    });
    const dec2 = mkSess({
      session_id: 'sid-dec-2',
      employee_id: 'frago-dev',
      title: '批量放行口径确认',
      need_decision: true,
      last_active_at: todayTs + 60_000,
    });
    const todayDone = mkSess({
      session_id: 'sid-today-1',
      employee_id: 'frago-dev',
      title: '重启服务并推送双仓',
      digest_done: '已同步提交并完成健康核验',
      last_reply_at: todayTs,
      last_active_at: todayTs,
    });
    const yestDone = mkSess({
      session_id: 'sid-yest-1',
      employee_id: 'frago-dev',
      title: '推送架构演进分支',
      last_reply_at: yesterdayTs,
      last_active_at: yesterdayTs,
    });
    const oldDone = mkSess({
      session_id: 'sid-old-1',
      employee_id: 'frago-dev',
      title: '五天前的历史任务',
      last_reply_at: oldTs,
      last_active_at: oldTs,
    });

    const modalItems: EmployeeModalQueueItem[] = [
      {
        id: 'q1',
        employeeId: 'frago-dev',
        sessionId: 'sid-dec-1',
        sessionTitle: '隐藏 UI 元素设置',
        sourceType: 'employee',
        triggerKind: 'stop_card',
        isLastStopCard: true,
        title: '隐藏 UI 元素设置',
        description: '已完成前后端边界核对。',
        recordId: 'rec-dec-1',
        decisionBlock: {
          type: 'single-choice',
          question: '确认好友入口隐藏后的默认策略？',
          why: '已完成前后端边界核对。',
          options: [
            { key: 'A', label: '默认隐藏并保留本地数据', effect: '零破坏迁移', reversible: true, recommended: true },
            { key: 'B', label: '在外观设置中提供开关', effect: '需要时可手动复显', reversible: true, recommended: false },
          ],
          multi: false,
          draft: null,
          suggestions: [],
          fromTeammate: false,
          request: null,
          changes: null,
        },
        enqueuedAt: todayTs,
        requeuedCount: 0,
      },
      {
        id: 'q2',
        employeeId: 'frago-dev',
        sessionId: 'sid-dec-2',
        sessionTitle: '批量放行口径确认',
        sourceType: 'employee',
        triggerKind: 'stop_card',
        isLastStopCard: true,
        title: '批量放行口径确认',
        description: '',
        recordId: 'rec-dec-2',
        decisionBlock: {
          type: 'single-choice',
          question: '是否合并本批变更？',
          why: null,
          options: [
            { key: 'A', label: '合并', effect: '继续推进', reversible: true, recommended: true },
          ],
          multi: false,
          draft: null,
          suggestions: [],
          fromTeammate: false,
          request: null,
          changes: null,
        },
        enqueuedAt: todayTs,
        requeuedCount: 0,
      },
    ];

    const onDecisionSubmitted = vi.fn();
    render(
      <OsV2EmployeeMultiTaskCanvas
        employee={emp}
        workbenchSessions={[dec1, dec2, todayDone, yestDone, oldDone]}
        modalQueueItems={modalItems}
        onSelectSession={vi.fn()}
        onDecisionSubmitted={onDecisionSubmitted}
      />
    );

    // 1. 待拍板首条直接展开，第 2 条为紧凑队列行；无 Running 0 占位
    expect(screen.getByTestId('v2-l2-decision-card-sid-dec-1')).toBeTruthy();
    expect(screen.getByTestId('v2-l2-decision-pos').textContent).toContain('第 1 / 2 项展开');
    expect(screen.getByTestId('v2-l2-decision-queue-row-sid-dec-2')).toBeTruthy();
    expect(screen.queryByTestId('v2-l2-running-section')).toBeNull();

    // 2. 点击第 2 条队列行，手风琴原地切换展开
    fireEvent.click(screen.getByTestId('v2-l2-decision-queue-row-sid-dec-2'));
    expect(screen.getByTestId('v2-l2-decision-card-sid-dec-2')).toBeTruthy();
    expect(screen.getByTestId('v2-l2-decision-queue-row-sid-dec-1')).toBeTruthy();

    // 3. 切回第 1 条，改选 B 后就地点击确认 -> 走统一 L2 submitDecisionCard 通道
    fireEvent.click(screen.getByTestId('v2-l2-decision-queue-row-sid-dec-1'));
    fireEvent.click(screen.getByTestId('v2-l2-dopt-B'));
    await act(async () => {
      fireEvent.click(screen.getByTestId('v2-l2-dsubmit-sid-dec-1'));
    });
    expect(mockSubmitDecisionCard).toHaveBeenCalledWith(
      expect.objectContaining({
        sessionId: 'sid-dec-1',
        recordId: 'rec-dec-1',
        source: 'card',
      })
    );
    expect(onDecisionSubmitted).toHaveBeenCalledWith('sid-dec-1');

    // 4. 今日已交付纸片含未读青点与交付摘要；右历史轻清单含昨天/更早分组并随 24h 过滤
    const todayRow = screen.getByTestId('v2-l2-today-task-sid-today-1');
    expect(todayRow.getAttribute('data-unread')).toBe('true');
    expect(todayRow.textContent).toContain('已同步提交并完成健康核验');
    expect(screen.getByTestId('v2-l2-hist-grp-yesterday')).toBeTruthy();
    expect(screen.getByTestId('v2-l2-hist-grp-earlier')).toBeTruthy();

    fireEvent.click(screen.getByTestId('v2-l2-win-24h'));
    expect(screen.queryByTestId('v2-l2-hist-grp-earlier')).toBeNull();
    expect(screen.getByTestId('v2-l2-hist-grp-yesterday')).toBeTruthy();
  });

  it('未读青点点进 L3 自动推进本地阅读水位线消点，且预留的后端权威 today_completed_tasks 钩子优先于本地轻投影', () => {
    const todayTs = localStartOfDayMs() + 10 * 60 * 60 * 1000;
    const empWithAuthToday = mkEmp({
      member_post_id: 'emp-auth',
      title: '权威交付员',
      work_summary: {
        activity_state: 'recent_active',
        active_task_count: 0,
        pending_decision_count: 0,
        total_session_count: 6,
        running_worker_count: 0,
        running_collab_count: 0,
        active_source_counts: { human: 0, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
        active_tasks: [],
        today_date: '2026-12-28',
        today_delivered_count: 1,
        today_completed_tasks: [
          {
            session_id: 'sid-auth-today',
            title: '后端自然日权威交付',
            digest_done: '来自后端权威字段',
            last_reply_at: todayTs,
          },
        ],
      },
    });

    const authDelivered = getEmployeeTodayDeliveredTasks(empWithAuthToday, [], {});
    expect(authDelivered).toHaveLength(1);
    expect(authDelivered[0].session_id).toBe('sid-auth-today');
    expect(authDelivered[0].unread).toBe(true);

    // 点进 L3 自动推进 BrowserLedgerStore 本地阅读水位线并消点
    const empLocal = mkEmp({ member_post_id: 'emp-local', title: '本地交付员' });
    const sessToday = mkSess({
      session_id: 'sid-local-today',
      employee_id: 'emp-local',
      title: '待读今日成果',
      last_reply_at: todayTs,
      last_active_at: todayTs,
    });
    mockEmployeesState.employees = [empLocal];
    mockWorkbenchSessionsState.sessions = [sessToday];

    render(<OsV2Shell />);
    fireEvent.click(screen.getByTestId('v2-emp-card-emp-local'));
    expect(screen.getByTestId('v2-l2-today-task-sid-local-today').getAttribute('data-unread')).toBe('true');

    // 点击该今日已交付任务进入 L3 -> 推进水位线，返回 L2 后青点消退
    fireEvent.click(screen.getByTestId('v2-l2-today-task-sid-local-today'));
    expect(localStorage.getItem(SESSION_VIEWED_AT_STORAGE_KEY)).toContain('sid-local-today');
    fireEvent.click(screen.getByTestId('v2-l3-crumb-l2'));
    expect(screen.getByTestId('v2-l2-today-task-sid-local-today').getAttribute('data-unread')).toBe('false');

    // partitionL2MasterDetail 确认未读优先排序
    const olderUnread = mkSess({
      session_id: 'sid-older-unread',
      last_reply_at: todayTs - 3_600_000,
      last_active_at: todayTs - 3_600_000,
    });
    const newerRead = mkSess({
      session_id: 'sid-newer-read',
      last_reply_at: todayTs,
      last_active_at: todayTs,
    });
    const part = partitionL2MasterDetail([newerRead, olderUnread], {
      viewedAtBySessionId: { 'sid-newer-read': todayTs + 1000 },
      nowMs: todayTs + 2000,
    });
    expect(part.todayDelivered.map((x) => x.session_id)).toEqual([
      'sid-older-unread',
      'sid-newer-read',
    ]);
  });
});
