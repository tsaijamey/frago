/**
 * osV2LaunchAndAbort.test.tsx — PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1 专项单元测试。
 *
 * 完整覆盖放行单全部能力与边界：
 * 1. L2 启动占位卡多槽位并行（进行中 3 步条 + 活体保活提示 + 启动失败原位「放弃/编辑重发」草稿回填）；
 * 2. 跨页三态高对比提醒条（准备中 / 已就绪不强跳主动进入 / 启动失败 + 并发徽标；目标 L2 不重复叠放）；
 * 3. L2 异常与中断显性分流（tool_aborted 优先于完成态、右侧「已完成」零混入、随 24h/全部过滤、超 5 条默认折叠展开其余）；
 * 4. L1 员工总览不新增第 4 类异常红标；
 * 5. L3 中断未完成（状态 A 双钮 + abortedToolCallId/abortLocateSeq 透传 + 恢复预填）与执行失败（状态 B 单钮）+ 右侧速切红点；
 * 6. L3 预热空窗五处同频统一态（顶栏准备中 + 首句兜底标题零 UUID/零已完成 + 流内预热卡 + 输入区同步）。
 */

import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import i18n from '@/i18n';
import { usePageStore } from '@/stores/pageStore';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useUiVersionStore } from '@/stores/uiVersionStore';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import { TODAY_WINDOW_MS, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { useWorkbenchRecords } from '@/hooks/useWorkbenchRecords';
type TestRecord = ReturnType<typeof useWorkbenchRecords>['records'][number];
import OsV2EmployeeMultiTaskCanvas from '../OsV2EmployeeMultiTaskCanvas';
import OsV2EmployeeSpace from '../OsV2EmployeeSpace';
import OsV2TaskFocusCanvas from '../OsV2TaskFocusCanvas';
import OsV2Shell from '../OsV2Shell';
import { L2_ABNORMAL_COLLAPSE_LIMIT, partitionL2Columns } from '../osV2Logic';

const mockRecordStreamProps = vi.fn();
const mockComposerProps = vi.fn();
const mockModalProps = vi.fn();

const mockLaunchState = {
  launch: null as SessionLaunch | null,
  launches: [] as SessionLaunch[],
  begin: vi.fn(),
  dismiss: vi.fn(),
  enqueueFollowUp: vi.fn(),
  removeFollowUp: vi.fn(),
  moveFollowUp: vi.fn(),
  replaceFollowUps: vi.fn(),
  retry: vi.fn().mockResolvedValue(null),
};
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
const mockRecordsState = {
  records: [] as TestRecord[],
  recordsSessionId: null as string | null,
  loading: false,
  loadingOlder: false,
  hasOlder: false,
  error: null as string | null,
  loadOlder: vi.fn(),
  reload: vi.fn().mockResolvedValue(undefined),
  awaitingAgent: false,
  outbound: [],
  trails: [],
  deliveredAt: null,
};

vi.mock('@/api', async () => {
  const actual = await vi.importActual<typeof import('@/api')>('@/api');
  return {
    ...actual,
    getSessionFiles: vi.fn().mockResolvedValue([]),
    revealSessionPath: vi.fn().mockResolvedValue(undefined),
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
  useEmployeeModalQueue: () => ({
    queue: [],
    activeItem: null,
    decided: false,
    decisionSummary: '',
    decidedAt: '',
    notice: '',
    remainingMs: 0,
    durationSec: 15,
    transitionPhase: 'idle',
    openHead: vi.fn(),
    closeModal: vi.fn(),
    markDecided: vi.fn(),
    clearBySessionId: vi.fn(),
    setTimerPaused: vi.fn(),
  }),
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
  useSessionLaunch: () => mockLaunchState,
}));

vi.mock('@/hooks/useClaudeUsage', () => ({ useClaudeUsage: () => null }));
vi.mock('@/hooks/useTmuxSessions', () => ({
  useTmuxSessionCount: () => ({ total: 0, totalMemoryMb: 0 }),
}));
vi.mock('@/hooks/useEnvironment', () => ({
  countAttention: () => 0,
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
      ...mockRecordsState,
      recordsSessionId: mockRecordsState.recordsSessionId ?? sid,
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
    host: { sessionId: '', answer: null, submitCard: vi.fn() },
    answer: null,
    onSendStart: vi.fn(),
    onSendFailed: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSessionObserver', () => ({
  useSessionObserver: () => ({ state: null, loading: false, error: null }),
}));

vi.mock('@/components/sessionWorkbench/RecordStream', () => ({
  default: (props: Record<string, unknown>) => {
    mockRecordStreamProps(props);
    return (
      <div
        data-testid="mock-record-stream"
        data-aborted-tool-id={String(props.abortedToolCallId ?? '')}
        data-abort-locate-seq={String(props.abortLocateSeq ?? 0)}
      />
    );
  },
}));

vi.mock('@/components/sessionWorkbench/Composer', () => ({
  default: (props: Record<string, unknown>) => {
    mockComposerProps(props);
    return (
      <div
        data-testid="mock-composer"
        data-running={String(props.running)}
        data-launch-pending={String(props.launchPending)}
      >
        <textarea data-testid="composer-input" readOnly />
      </div>
    );
  },
}));

vi.mock('@/components/sessionWorkbench/NewSessionModal', () => ({
  default: (props: { isOpen: boolean; initialDraft?: { text?: string } | null; onClose: () => void }) => {
    mockModalProps(props);
    return props.isOpen ? (
      <div data-testid="new-session-inline" data-draft-text={props.initialDraft?.text ?? ''} />
    ) : null;
  },
}));

vi.mock('@/components/github/GitHubGuardBanner', () => ({ default: () => null }));
vi.mock('@/components/init', () => ({ UnconfiguredModelBanner: () => null }));
vi.mock('@/components/layout/AutoUpdateBanner', () => ({ default: () => null }));
vi.mock('@/components/layout/AutoUpdateRestartModal', () => ({ default: () => null }));
vi.mock('@/components/sessionWorkbench/SessionSearchPalette', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeDetailDialog', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeAvatarModal', () => ({ default: () => null }));
vi.mock('@/components/employees/EmployeeInteractiveModal', () => ({ default: () => null }));

function mkEmployee(overrides: Partial<EmployeePost> & { member_post_id: string }): EmployeePost {
  return {
    title: overrides.member_post_id,
    agent_kernel: 'agy',
    description: '后端研发',
    work_scope: '负责后端与本体',
    cwd: '/Users/frago/repos/frago',
    knowledge_domains: [],
    recipes: [],
    data_slots: [],
    schedule_ids: [],
    active_session_ids: [],
    allowed_commands: [],
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-21T00:00:00Z',
    ...overrides,
  };
}

function mkSession(overrides: Partial<WorkbenchSession> & { session_id: string }): WorkbenchSession {
  const now = Date.now();
  return {
    title: overrides.session_id,
    family: 'agy',
    status: 'done',
    lifecycle_state: 'completed',
    need_decision: false,
    created_at: now - 60_000,
    last_active_at: now - 30_000,
    last_reply_at: now - 30_000,
    directory: '/Users/frago/repos/frago',
    agent_paths: [],
    digest_done: null,
    digest_stuck: null,
    ...overrides,
  } as WorkbenchSession;
}

function mkLaunch(overrides: Partial<SessionLaunch> = {}): SessionLaunch {
  const now = Date.now();
  return {
    handle: 'webui-slot-1',
    agent: 'agy',
    agentName: 'Antigravity CLI',
    cwd: '/Users/frago/repos/frago',
    text: '查看 frago.ai 官网首页对应的配方上介绍的安装方式',
    sessionId: null,
    employeeId: 'frago-developer',
    employeeTitle: 'frago Developer',
    phase: 'claiming',
    stage: 'submitting',
    lastNonFailedStage: 'submitting',
    stageLabel: '正在发送首条消息',
    stageStartedAt: now - 4_000,
    elapsedMs: 8_000,
    stageElapsedMs: 4_000,
    claimBudgetS: 40,
    claimElapsedMs: null,
    livenessGuardActive: false,
    error: null,
    errorCode: null,
    finished: false,
    resolvedAt: null,
    at: now - 8_000,
    ...overrides,
  };
}

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  useUiVersionStore.setState({ uiVersion: 'v2', v2BgPreset: 'aurora' });
  usePageStore.setState({ currentPage: 'employees', workbenchSessionId: null, promotedTodayIds: [] });
  useSessionLedgerStore.setState({ sessionsById: {} });
  mockLaunchState.launch = null;
  mockLaunchState.launches = [];
  mockLaunchState.begin.mockReset();
  mockLaunchState.dismiss.mockReset();
  mockEmployeesState.employees = [];
  mockWorkbenchSessionsState.sessions = [];
  mockRecordsState.records = [];
  mockRecordsState.recordsSessionId = null;
  mockRecordStreamProps.mockReset();
  mockComposerProps.mockReset();
  mockModalProps.mockReset();
});

describe('PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1 · 核心交付验证', () => {
  it('L2 启动占位卡支持多槽位并存、活体保活提示，以及失败原位放弃与编辑重发', () => {
    const emp = mkEmployee({ member_post_id: 'frago-developer', title: 'frago Developer' });
    const activeSlot = mkLaunch({
      handle: 'webui-live',
      stage: 'claiming',
      stageLabel: '正在认领会话编号',
      livenessGuardActive: true,
    });
    const failedSlot = mkLaunch({
      handle: 'webui-fail',
      phase: 'failed',
      stage: 'failed',
      lastNonFailedStage: 'claiming',
      error: '等待内核认领会话超时，终端已安全释放',
      errorCode: 'claim_timeout',
      text: '排查冷启动认领锁竞争',
      draft: {
        text: '排查冷启动认领锁竞争',
        images: [],
        documents: [],
        cwd: '/Users/frago/repos/frago',
      },
    });
    const onDismiss = vi.fn();
    const onEditRetry = vi.fn();

    render(
      <OsV2EmployeeMultiTaskCanvas
        employee={emp}
        workbenchSessions={[mkSession({ session_id: 'done-1', title: '已完结任务' })]}
        launchSlots={[activeSlot, failedSlot]}
        onSelectSession={vi.fn()}
        onDismissLaunch={onDismiss}
        onEditRetryLaunch={onEditRetry}
      />
    );

    const liveCard = screen.getByTestId('v2-l2-launch-card-webui-live');
    expect(within(liveCard).getByTestId('v2-launch-liveness-guard').textContent).toContain(
      '会话已开始生成'
    );
    expect(within(liveCard).getByTestId('v2-launch-step-3').getAttribute('data-step-state')).toBe(
      'active'
    );

    const failCard = screen.getByTestId('v2-l2-launch-card-webui-fail');
    expect(within(failCard).getByTestId('v2-launch-step-3').getAttribute('data-step-state')).toBe(
      'failed'
    );
    expect(within(failCard).getByTestId('v2-launch-card-error').textContent).toContain(
      '等待内核认领会话超时'
    );

    fireEvent.click(screen.getByTestId('v2-launch-discard-webui-fail'));
    expect(onDismiss).toHaveBeenCalledWith('webui-fail');

    fireEvent.click(screen.getByTestId('v2-launch-retry-webui-fail'));
    expect(onEditRetry).toHaveBeenCalledWith(failedSlot);
  });

  it('L2 异常与中断显性分流：tool_aborted 优先于完成态、右侧已完成零混入、随 24h 过滤且超 5 条默认折叠', () => {
    const now = Date.now();
    const abortedButMarkedDone = mkSession({
      session_id: 'ab-0',
      title: '官网配方核查（被误标 done 但 tool_aborted=true）',
      status: 'done',
      lifecycle_state: 'completed',
      tool_aborted: true,
      last_active_at: now - 5 * 60_000,
    });
    const fiveRecentErrors = Array.from({ length: 5 }, (_, idx) =>
      mkSession({
        session_id: `err-${idx + 1}`,
        title: `近期失败任务 #${idx + 1}`,
        status: 'error',
        lifecycle_state: 'error',
        last_active_at: now - (idx + 2) * 60_000,
      })
    );
    const oldError = mkSession({
      session_id: 'err-old',
      title: '48h 前历史失败任务',
      status: 'error',
      lifecycle_state: 'error',
      created_at: now - TODAY_WINDOW_MS * 2 - 60_000,
      last_active_at: now - TODAY_WINDOW_MS * 2,
      last_reply_at: now - TODAY_WINDOW_MS * 2,
    });
    const cleanDone = mkSession({
      session_id: 'clean-done',
      title: '真正已完成的任务',
      status: 'done',
      lifecycle_state: 'completed',
      last_active_at: now - 10 * 60_000,
    });

    const allSessions = [abortedButMarkedDone, ...fiveRecentErrors, oldError, cleanDone];
    const part = partitionL2Columns(allSessions);
    expect(part.abnormal).toHaveLength(7);
    expect(part.completed.map((s) => s.session_id)).toEqual(['clean-done']);

    render(
      <OsV2EmployeeMultiTaskCanvas
        employee={mkEmployee({ member_post_id: 'frago-developer', title: 'frago Developer' })}
        workbenchSessions={allSessions}
        onSelectSession={vi.fn()}
      />
    );

    const abnormalSection = screen.getByTestId('v2-l2-aborted-section');
    expect(screen.getByTestId('v2-l2-abnormal-count').textContent).toBe('7');
    // 默认仅展示 5 条，其余 2 条折叠
    expect(abnormalSection.querySelectorAll('[data-testid^="v2-l2-aborted-task-"]')).toHaveLength(
      L2_ABNORMAL_COLLAPSE_LIMIT
    );
    expect(screen.getByTestId('v2-l2-abnormal-toggle').textContent).toContain('2');

    // 今日已交付与右历史清单仅含真正完成的任务，零混入异常
    const todaySection = screen.getByTestId('v2-l2-today-section');
    expect(within(todaySection).queryByText(/官网配方核查/)).toBeNull();
    expect(within(todaySection).getByText('真正已完成的任务')).toBeTruthy();
    const historyRail = screen.getByTestId('v2-l2-history-rail');
    expect(within(historyRail).queryByText(/官网配方核查/)).toBeNull();
    expect(within(historyRail).queryByText(/48h 前历史失败任务/)).toBeNull();

    // 点击展开其余异常
    fireEvent.click(screen.getByTestId('v2-l2-abnormal-toggle'));
    expect(abnormalSection.querySelectorAll('[data-testid^="v2-l2-aborted-task-"]')).toHaveLength(7);

    // 切至「最近 24h」过滤掉 48h 前的历史失败任务（7 -> 6），且重新折叠回 5 条
    fireEvent.click(screen.getByTestId('v2-l2-win-24h'));
    expect(screen.getByTestId('v2-l2-abnormal-count').textContent).toBe('6');
    expect(abnormalSection.querySelectorAll('[data-testid^="v2-l2-aborted-task-"]')).toHaveLength(5);
  });

  it('L1 员工总览保持既有三档健康状态，不新增第 4 类异常红标', () => {
    const emp = mkEmployee({
      member_post_id: 'frago-developer',
      title: 'frago Developer',
      session_counts: { active: 0, total: 2 },
    });
    const abortedSession = mkSession({
      session_id: 'ab-l1',
      employee_id: 'frago-developer',
      tool_aborted: true,
      status: 'error',
    });

    render(
      <OsV2EmployeeSpace
        sortedEmployees={[emp]}
        sessionsByEmployee={new Map([['frago-developer', [abortedSession]]])}
        pendingDecisionEmployeeIds={new Set()}
        independentCount={0}
        loading={false}
        error={null}
        onSelectEmployee={vi.fn()}
        onOpenIndependent={vi.fn()}
        onCreateEmployee={vi.fn()}
        onEditEmployee={vi.fn()}
        onChangeAvatar={vi.fn()}
        onReload={vi.fn()}
      />
    );

    const card = screen.getByTestId('v2-emp-card-frago-developer');
    expect(card.querySelector('.v2-badge.danger')).toBeNull();
    expect(card.querySelector('.v2-dot.danger')).toBeNull();
  });

  it('跨页提醒条三态高对比渲染且就绪不强跳：切回目标 L2 时不重复叠放顶部提醒条', () => {
    const emp = mkEmployee({ member_post_id: 'frago-developer', title: 'frago Developer' });
    const readySlot = mkLaunch({
      handle: 'webui-ready',
      stage: 'ready',
      phase: 'warming',
      sessionId: 'sid-ready-001',
      stageLabel: '会话已就绪',
      elapsedMs: 11_000,
    });
    const launchingSlot = mkLaunch({
      handle: 'webui-running',
      stage: 'submitting',
      phase: 'claiming',
      sessionId: null,
    });
    mockEmployeesState.employees = [emp];
    mockLaunchState.launches = [readySlot, launchingSlot];
    mockLaunchState.launch = readySlot;
    usePageStore.setState({ currentPage: 'employees', workbenchSessionId: null });

    render(<OsV2Shell />);

    // 停留在 L1 总览（跨页态）：顶栏下方展示跨页就绪提醒条，不自动跳进 L3
    const strip = screen.getByTestId('v2-cross-launch-strip');
    expect(strip.getAttribute('data-launch-state')).toBe('ready');
    expect(screen.getByTestId('v2-cross-launch-stage').textContent).toContain('不抢跳');
    expect(screen.getByTestId('v2-cross-launch-more').textContent).toContain('+1');
    expect(screen.queryByTestId('v2-l3-focus-canvas')).toBeNull();

    // 主动点击「进入会话 ›」才跳进 L3 详情页
    fireEvent.click(screen.getByTestId('v2-cross-launch-enter-btn'));
    expect(screen.getByTestId('v2-l3-focus-canvas').getAttribute('data-session-id')).toBe(
      'sid-ready-001'
    );

    // 切回目标员工 L2 看板：占位卡接手，顶部跨页条不再重复叠放
    fireEvent.click(screen.getByTestId('v2-l3-crumb-l2'));
    expect(screen.getByTestId('v2-l2-employee-canvas')).toBeTruthy();
    expect(screen.queryByTestId('v2-cross-launch-strip')).toBeNull();
    expect(screen.getByTestId('v2-l2-launch-card-webui-ready')).toBeTruthy();
  });

  it('L3 状态 A「中断未完成」与状态 B「执行失败」暗红告警横幅、定位/恢复联动及右侧速切红点', () => {
    const abortedSession = mkSession({
      session_id: 'sid-aborted',
      title: 'Frago AI Homepage Installation Guide',
      status: 'done',
      lifecycle_state: 'completed',
      tool_aborted: true,
    });
    const errorSession = mkSession({
      session_id: 'sid-error',
      title: '上游流断开排查',
      status: 'error',
      lifecycle_state: 'error',
      digest_stuck: 'API error: stream reading error: unexpected EOF',
    });

    mockRecordsState.recordsSessionId = 'sid-aborted';
    mockRecordsState.records = [
      {
        id: 'rec-tc-1',
        seq: 2,
        ts: Date.now() - 10_000,
        kind: 'tool.call',
        agent_path: [],
        payload: { call_id: 'call-99', tool_name: 'Bash' },
      } as unknown as TestRecord,
    ];

    const { rerender } = render(
      <OsV2TaskFocusCanvas
        sessionId="sid-aborted"
        session={abortedSession}
        siblingSessions={[abortedSession, errorSession]}
        isIndependent={false}
        onSelectSibling={vi.fn()}
      />
    );

    expect(screen.getByTestId('v2-l3-abort-badge')).toBeTruthy();
    const bannerA = screen.getByTestId('v2-l3-abort-banner');
    expect(bannerA.getAttribute('data-abort-variant')).toBe('aborted');
    expect(screen.getByTestId('v2-l3-locate-abort-btn')).toBeTruthy();
    expect(screen.getByTestId('v2-l3-resume-btn')).toBeTruthy();
    expect(screen.getByTestId('mock-record-stream').getAttribute('data-aborted-tool-id')).toBe(
      'rec-tc-1'
    );

    // 点击「定位中断点」递增 abortLocateSeq
    fireEvent.click(screen.getByTestId('v2-l3-locate-abort-btn'));
    expect(screen.getByTestId('mock-record-stream').getAttribute('data-abort-locate-seq')).toBe(
      '1'
    );

    // 点击「从中断处恢复」预填断点续跑指令并亮起绿色确认条
    fireEvent.click(screen.getByTestId('v2-l3-resume-btn'));
    expect(screen.getByTestId('v2-l3-resume-prefill-notice')).toBeTruthy();
    expect(useSessionLedgerStore.getState().sessionsById['sid-aborted']?.pendingDraftPrefill?.text).toContain(
      'Bash'
    );

    // 右侧速切列表：两条异常会话均挂红点
    expect(screen.getByTestId('v2-l3-sibling-sid-aborted').getAttribute('data-sibling-status')).toBe(
      'danger'
    );
    expect(screen.getByTestId('v2-l3-sibling-sid-error').getAttribute('data-sibling-status')).toBe(
      'danger'
    );

    // 切为状态 B（普通执行失败）：只渲染「重试恢复」，不冗余渲染「定位中断点」
    mockRecordsState.recordsSessionId = 'sid-error';
    mockRecordsState.records = [];
    rerender(
      <OsV2TaskFocusCanvas
        sessionId="sid-error"
        session={errorSession}
        siblingSessions={[abortedSession, errorSession]}
        isIndependent={false}
        onSelectSibling={vi.fn()}
      />
    );

    expect(screen.getByTestId('v2-l3-error-badge')).toBeTruthy();
    expect(screen.getByTestId('v2-l3-abort-banner').getAttribute('data-abort-variant')).toBe(
      'error'
    );
    expect(screen.queryByTestId('v2-l3-locate-abort-btn')).toBeNull();
    expect(screen.getByTestId('v2-l3-retry-btn')).toBeTruthy();
  });

  it('L3 启动空窗与常规运转态一致：顶栏克制显示运转中 + 首句兜底标题（零已完成、零裸 UUID、零预热步骤卡）+ 统一 RecordStream 承接', () => {
    const rawUuid = 'ddd893d6-4c73-4ded-94bb-55ea53fb274e';
    const warmingLaunch = mkLaunch({
      handle: 'webui-warm',
      sessionId: rawUuid,
      phase: 'warming',
      stage: 'ready',
      text: '核查官网首页配方的最新安装命令',
    });
    mockRecordsState.recordsSessionId = rawUuid;
    mockRecordsState.records = [];

    render(
      <OsV2TaskFocusCanvas
        sessionId={rawUuid}
        session={null}
        siblingSessions={[]}
        isIndependent={false}
        pendingLaunch={warmingLaunch}
        onSelectSibling={vi.fn()}
      />
    );

    // 顶栏显示克制的「运转中」，不暴露「准备中」工程词与跳秒计时器
    expect(screen.getByTestId('v2-l3-running-badge')).toBeTruthy();
    expect(screen.queryByTestId('v2-l3-warming-badge')).toBeNull();
    expect(screen.queryByTestId('v2-l3-completed-badge')).toBeNull();
    const titleEl = screen.getByTestId('v2-l3-session-title');
    expect(titleEl.textContent).toContain('核查官网首页配方的最新安装命令');
    expect(titleEl.textContent).not.toContain(rawUuid);

    // 统一走 RecordStream 承接，物理移除旧预热步骤卡
    expect(screen.queryByTestId('v2-l3-warm-card')).toBeNull();
    expect(screen.getByTestId('mock-record-stream')).toBeTruthy();
    expect(mockRecordStreamProps).toHaveBeenCalledWith(
      expect.objectContaining({ pendingLaunch: warmingLaunch })
    );
    const composer = screen.getByTestId('mock-composer');
    expect(composer.getAttribute('data-launch-pending')).toBe('true');
    expect(composer.getAttribute('data-running')).toBe('true');
  });
});
