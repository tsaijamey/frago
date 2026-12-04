import '@testing-library/jest-dom/vitest';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import EmployeesPage from '../EmployeesPage';
import EmployeeInteractiveModal from '../EmployeeInteractiveModal';
import { usePageStore } from '@/stores/pageStore';
import { useDataStore } from '@/stores/dataStore';
import type { EmployeeDetail, EmployeePost } from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { EmployeeModalQueueItem } from '@/utils/employeeModalQueue';

const STOCK_POST: EmployeePost = {
  member_post_id: 'stock',
  title: 'Stock 投研专员',
  agent_kernel: 'claude',
  kernel_mode: 'follow_main',
  description: 'A股与ETF量化投研、每日复盘与仓位跟踪',
  work_scope: '股票与ETF全场景投研',
  cwd: '~/.frago/data/stock',
  knowledge_domains: ['etf-research'],
  recipes: ['cn_stock_data_feed'],
  data_slots: ['~/.frago/data/stock'],
  schedule_ids: [],
  active_session_ids: ['ses-stock-1'],
  allowed_commands: [],
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-02T00:00:00Z',
  session_counts: { active: 1, total: 2 },
};

const PM_POST: EmployeePost = {
  member_post_id: 'frago-pm',
  title: 'frago 产品负责人',
  agent_kernel: 'codex',
  kernel_mode: 'pinned',
  description: '常驻数字班底与主理人驾驶舱产品规划',
  work_scope: '产品规划、原型审定与放行单签发',
  cwd: '~/.frago/data/frago',
  knowledge_domains: ['frago-dev'],
  recipes: ['feishu_console'],
  data_slots: ['~/.frago/data/frago'],
  schedule_ids: [],
  active_session_ids: [],
  allowed_commands: [],
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-02T00:00:00Z',
  session_counts: { active: 0, total: 1 },
};

const NOW = Date.now();

const MOCK_SESSIONS: WorkbenchSession[] = [
  {
    session_id: 'ses-stock-1',
    family: 'claude-code',
    title: 'ETF 溢价率盘中实时监控',
    directory: '~/.frago/data/stock',
    created_at: NOW - 3600_000,
    last_active_at: NOW - 30_000,
    last_reply_at: NOW - 30_000,
    agent_paths: [],
    status: 'running',
    lifecycle_state: 'running',
    digest_done: '正在监控 517400 溢价',
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    employee_id: 'stock',
    need_decision: false,
  },
  {
    session_id: 'ses-pm-1',
    family: 'codex',
    title: '员工界面四阶段重构放行审定',
    directory: '~/.frago/data/frago',
    created_at: NOW - 7200_000,
    last_active_at: NOW - 1800_000,
    last_reply_at: NOW - 1800_000,
    agent_paths: [],
    status: 'done',
    lifecycle_state: 'completed',
    digest_done: '已签发放行单',
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    employee_id: 'frago-pm',
    need_decision: false,
  },
];

function makeDetail(post: EmployeePost): EmployeeDetail {
  return {
    employee: post,
    managed_data: {
      member_post_id: post.member_post_id,
      data_slots: [
        {
          slot_path: post.data_slots[0] || '~/.frago/data/stock',
          resolved_path: '/Users/frago/.frago/data/stock',
          exists: true,
          total_count: 3,
          entries: [{ name: '20261202-etf', summary: 'ETF 溢价跟踪', file_count: 2 }],
        },
      ],
      knowledge_domains: post.knowledge_domains,
      recipes: post.recipes,
    },
    ledger: null,
    available_resources: {
      data_slots: [{ path: '~/.frago/data/stock', name: 'stock' }],
      knowledge_domains: [{ name: 'etf-research', purpose: 'ETF 投研' }],
      recipes: [{ name: 'cn_stock_data_feed', display_title: 'A股行情', description: '行情源' }],
    },
    business_context_block: 'mock context',
  };
}

function mockJsonResponse(data: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => data,
  } as Response;
}

describe('EmployeesPage (PM-RELEASE-20261202-EMPLOYEE-GRID-MODAL-1)', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal('fetch', fetchMock);
    useDataStore.getState().setEmployees([]);
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/employees/stock/sessions')) {
        return mockJsonResponse({
          employee_id: 'stock',
          sessions: [MOCK_SESSIONS[0]],
          total: 1,
          active_count: 1,
          completed_count: 0,
          has_more: false,
        });
      }
      if (url.includes('/api/employees/frago-pm/sessions')) {
        return mockJsonResponse({
          employee_id: 'frago-pm',
          sessions: [MOCK_SESSIONS[1]],
          total: 1,
          active_count: 0,
          completed_count: 1,
          has_more: false,
        });
      }
      if (url.includes('/api/employees/stock')) {
        return mockJsonResponse(makeDetail(STOCK_POST));
      }
      if (url.includes('/api/employees/frago-pm')) {
        return mockJsonResponse(makeDetail(PM_POST));
      }
      if (url.includes('/api/employees')) {
        return mockJsonResponse({ employees: [STOCK_POST, PM_POST] });
      }
      if (url.includes('/api/workbench/sessions/') && url.includes('/records')) {
        return mockJsonResponse({ records: [], has_older: false });
      }
      if (url.includes('/api/workbench/sessions')) {
        return mockJsonResponse(MOCK_SESSIONS);
      }
      if (url.includes('/api/workbench/agents')) {
        return mockJsonResponse({
          agents: [
            { agent_type: 'claude', display_name: 'Claude Code', selectable: true, status: 'ready' },
            { agent_type: 'codex', display_name: 'Codex', selectable: true, status: 'ready' },
            { agent_type: 'agy', display_name: 'Antigravity', selectable: false, status: 'not_installed', reason: 'not_installed' },
          ],
          main_default: { agent_kernel: 'codex', blocked: false },
          fallback_default: 'claude',
        });
      }
      if (url.includes('/api/fs/browse')) {
        return mockJsonResponse({
          path: '/Users/frago/.frago/data/stock',
          parent: '/Users/frago/.frago/data',
          entries: [{ name: '20261202-etf', path: '/Users/frago/.frago/data/stock/20261202-etf' }],
        });
      }
      return mockJsonResponse({});
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('渲染 3×N~5×N 方形员工卡片网格并支持按员工名、会话标题、知识域实时搜索与状态筛选', async () => {
    render(<EmployeesPage />);

    await waitFor(() => {
      expect(screen.getByTestId('emp-card-grid')).toBeInTheDocument();
    });

    expect(screen.getByTestId('emp-card-stock')).toBeInTheDocument();
    expect(screen.getByTestId('emp-card-frago-pm')).toBeInTheDocument();
    // 卡片底部展示单行会话清单与活跃状态
    expect(await screen.findByTestId('emp-card-session-stock-0')).toHaveTextContent(
      'ETF 溢价率盘中实时监控'
    );

    // 按知识域搜索
    const searchInput = screen.getByTestId('emp-search-input');
    fireEvent.change(searchInput, { target: { value: 'etf-research' } });
    expect(screen.getByTestId('emp-card-stock')).toBeInTheDocument();
    expect(screen.queryByTestId('emp-card-frago-pm')).not.toBeInTheDocument();
    expect(screen.getByTestId('emp-card-hit-domain-stock')).toHaveTextContent('etf-research');

    // 清空搜索并切到「运行中」筛选
    fireEvent.click(screen.getByTestId('emp-search-clear'));
    expect(screen.getByTestId('emp-card-frago-pm')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('emp-filter-active'));
    expect(screen.getByTestId('emp-card-stock')).toBeInTheDocument();
    expect(screen.queryByTestId('emp-card-frago-pm')).not.toBeInTheDocument();
  });

  it('点击员工卡片主体或底部单行会话在员工页内原地放大，不跳转全局 Sessions，且支持一键返回网格', async () => {
    const switchPageSpy = vi.spyOn(usePageStore.getState(), 'switchPage');
    render(<EmployeesPage />);

    await waitFor(() => {
      expect(screen.getByTestId('emp-card-stock')).toBeInTheDocument();
    });

    // 点击底部单行会话 → 原地放大并直接定位该会话
    const sessionRow = await screen.findByTestId('emp-card-session-stock-0');
    fireEvent.click(sessionRow);

    await waitFor(() => {
      expect(screen.getByTestId('emp-focus-workspace')).toBeInTheDocument();
    });
    expect(switchPageSpy).not.toHaveBeenCalled();
    expect(screen.getByTestId('emp-focus-emp-title')).toHaveTextContent('Stock 投研专员');
    expect(screen.getByTestId('emp-focus-active-session-title')).toHaveTextContent('ETF 溢价率盘中实时监控');

    // 点击左上角「返回员工网格」秒回网格
    fireEvent.click(screen.getByTestId('emp-focus-back-btn'));
    await waitFor(() => {
      expect(screen.getByTestId('emp-card-grid')).toBeInTheDocument();
    });
  });

  it('打开极简收敛版新建 Employee 会话宽浮窗与两栏舒展版员工详情设置宽浮窗', async () => {
    render(<EmployeesPage />);

    await waitFor(() => {
      expect(screen.getByTestId('emp-card-stock')).toBeInTheDocument();
    });

    // 原地放大进入聚焦区后点击「新建会话」
    fireEvent.click(screen.getByTestId('emp-card-stock'));
    await waitFor(() => {
      expect(screen.getByTestId('emp-focus-new-session-btn')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId('emp-focus-new-session-btn'));

    await waitFor(() => {
      expect(screen.getByTestId('launch-employee-dialog')).toBeInTheDocument();
    });

    // 验证极简收敛：不再出现 Auto-injected Business Context 与 5 按钮平铺，底部只有紧凑参数条
    expect(screen.queryByTestId('employee-context-toggle')).not.toBeInTheDocument();
    expect(screen.getByTestId('launch-slim-params')).toBeInTheDocument();
    expect(screen.getByTestId('launch-kernel-trigger')).toBeInTheDocument();

    // 按需展开内核下拉与工作目录抽屉
    fireEvent.click(screen.getByTestId('launch-kernel-trigger'));
    expect(screen.getByTestId('launch-kernel-menu')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('employee-toggle-browse-dirs'));
    expect(screen.getByTestId('launch-cwd-drawer')).toBeInTheDocument();

    // 点击顶栏「详情设置」直达两栏员工详情设置宽浮窗
    fireEvent.click(screen.getByTestId('launch-detail-settings-btn'));
    await waitFor(() => {
      expect(screen.getByTestId('employee-detail-dialog')).toBeInTheDocument();
    });
    expect(screen.getByTestId('employee-detail-two-col')).toBeInTheDocument();
  });

  it('多员工交互大浮窗：自减 SVG 圆环、关联 Worker 标签、决策后停表移出队列但绝不自动关窗', async () => {
    const onSendDecision = vi.fn().mockResolvedValue(undefined);
    const onDecided = vi.fn();
    const onClose = vi.fn();

    const item: EmployeeModalQueueItem = {
      id: 'wrk-1::rec-9::stop_card',
      employeeId: 'stock',
      sessionId: 'wrk-1',
      sessionTitle: '517400 溢价核查',
      recordId: 'rec-9',
      sourceType: 'worker',
      workerTaskTitle: 'Worker · 溢价数据源校验',
      triggerKind: 'stop_card',
      isLastStopCard: true,
      title: '是否切换为实时行情源？',
      description: '当前备用源延迟 15 秒',
      decisionBlock: {
        type: 'single-choice',
        question: '是否切换为实时行情源？',
        why: '实时源可减少套利滑点',
        options: [
          { key: 'A', label: '立即切换', effect: '启用实时行情源', reversible: true, recommended: true },
          { key: 'B', label: '保持现状', effect: '继续使用备用源', reversible: true, recommended: false },
        ],
        multi: false,
        draft: null,
        suggestions: [],
        fromTeammate: false,
        request: null,
        changes: null,
      },
      requeuedCount: 0,
      enqueuedAt: NOW,
    };

    const { rerender } = render(
      <EmployeeInteractiveModal
        activeItem={item}
        employee={STOCK_POST}
        queueLength={3}
        decided={false}
        decisionSummary=""
        decidedAt=""
        notice=""
        remainingMs={72_000}
        durationSec={120}
        transitionPhase="idle"
        onSendDecision={onSendDecision}
        onDecided={onDecided}
        onClose={onClose}
      />
    );

    expect(screen.getByTestId('emp-queue-modal')).toBeInTheDocument();
    expect(screen.getByTestId('modal-worker-source-tag')).toHaveTextContent('关联执行任务 · Worker · 溢价数据源校验');
    expect(screen.getByTestId('modal-countdown-ring')).toBeInTheDocument();
    expect(screen.getByTestId('modal-countdown')).toHaveTextContent('倒计时结束自动重新排队');
    expect(screen.getByTestId('modal-queue-pos')).toHaveTextContent('第 1 / 3 位员工');

    // 点击确认拍板：发送真实答复并调用 onDecided，但绝不调用 onClose
    fireEvent.click(screen.getByTestId('emq-confirm-decision-btn'));
    await waitFor(() => {
      expect(onSendDecision).toHaveBeenCalledTimes(1);
      expect(onDecided).toHaveBeenCalledTimes(1);
    });
    expect(onClose).not.toHaveBeenCalled();

    // 切到已决策态：停表、显示已决策横幅、窗口保持开启，直到点击关闭按钮
    rerender(
      <EmployeeInteractiveModal
        activeItem={item}
        employee={STOCK_POST}
        queueLength={2}
        decided={true}
        decisionSummary="已选择 [A] 立即切换"
        decidedAt="17:55"
        notice=""
        remainingMs={72_000}
        durationSec={120}
        transitionPhase="idle"
        onSendDecision={onSendDecision}
        onDecided={onDecided}
        onClose={onClose}
      />
    );

    expect(screen.getByTestId('emq-decided-banner')).toBeInTheDocument();
    expect(screen.getByTestId('modal-countdown')).toHaveTextContent('已决策 · 已移出队列');
    fireEvent.click(screen.getByTestId('emq-close-after-decide-btn'));
    expect(onClose).toHaveBeenCalledWith(false);
  });

  it('点右上角 × 与遮罩层直接收起至胶囊（true），点「暂不拍板」才排回队尾切下一位（false），默认提交传 wait:false', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    fetchSpy.mockClear();
    fetchSpy.mockResolvedValueOnce(
      new Response(JSON.stringify({ status: 'queued' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    );
    const onDecided = vi.fn();
    const onClose = vi.fn();
    const onSubmittingChange = vi.fn();

    const item: EmployeeModalQueueItem = {
      id: 'emp-1::rec-1::stop_card',
      employeeId: 'stock',
      sessionId: 'emp-1',
      sessionTitle: '决策会话',
      recordId: 'rec-1',
      sourceType: 'employee',
      triggerKind: 'stop_card',
      isLastStopCard: true,
      title: '是否继续？',
      description: '',
      decisionBlock: {
        type: 'single-choice',
        question: '是否继续？',
        why: '',
        options: [
          { key: 'A', label: '继续', effect: '开始执行', reversible: true, recommended: true },
        ],
        multi: false,
        draft: null,
        suggestions: [],
        fromTeammate: false,
        request: null,
        changes: null,
      },
      requeuedCount: 0,
      enqueuedAt: NOW,
    };

    render(
      <EmployeeInteractiveModal
        activeItem={item}
        employee={STOCK_POST}
        queueLength={2}
        decided={false}
        decisionSummary=""
        decidedAt=""
        notice=""
        remainingMs={90_000}
        durationSec={120}
        transitionPhase="idle"
        onSubmittingChange={onSubmittingChange}
        onDecided={onDecided}
        onClose={onClose}
      />
    );

    fireEvent.click(screen.getByTestId('modal-close-btn'));
    expect(onClose).toHaveBeenLastCalledWith(true);

    fireEvent.click(screen.getByTestId('emq-modal-backdrop'));
    expect(onClose).toHaveBeenLastCalledWith(true);

    fireEvent.click(screen.getByTestId('emq-defer-btn'));
    expect(onClose).toHaveBeenLastCalledWith(false);

    fireEvent.click(screen.getByTestId('emq-confirm-decision-btn'));
    await waitFor(() => {
      expect(onDecided).toHaveBeenCalledWith('已选择 [A] 继续', item.id);
    });
    expect(onSubmittingChange).toHaveBeenCalledWith(true);
    expect(onSubmittingChange).toHaveBeenLastCalledWith(false);

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [, init] = fetchSpy.mock.calls[0];
    const parsedBody = JSON.parse(String(init?.body ?? '{}')) as { text?: string; wait?: boolean };
    expect(parsedBody.wait).toBe(false);
    expect(parsedBody.text).toContain('【answer】');
    fetchSpy.mockRestore();
  });

  it('已决策复核态可点击「所属会话」与「前往会话」跳转，提交在途态两个入口禁用防竞态', async () => {
    const onGoToSession = vi.fn();
    const onDecided = vi.fn();
    const onClose = vi.fn();
    let resolveSend!: () => void;
    const onSendDecision = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveSend = resolve;
        })
    );

    const item: EmployeeModalQueueItem = {
      id: 'emp-goto-1::rec-1::stop_card',
      employeeId: 'stock',
      sessionId: 'emp-goto-1',
      sessionTitle: 'APEXP-5109 澄清说明草稿复核',
      recordId: 'rec-1',
      sourceType: 'employee',
      triggerKind: 'stop_card',
      isLastStopCard: true,
      title: '请审核上方草稿',
      description: '',
      decisionBlock: {
        type: 'single-choice',
        question: '请审核上方草稿',
        why: '',
        options: [
          { key: 'A', label: '草稿 OK', effect: '挂起等沟通', reversible: true, recommended: true },
        ],
        multi: false,
        draft: null,
        suggestions: [],
        fromTeammate: false,
        request: null,
        changes: null,
      },
      requeuedCount: 0,
      enqueuedAt: NOW,
    };

    const { rerender } = render(
      <EmployeeInteractiveModal
        activeItem={item}
        employee={STOCK_POST}
        queueLength={2}
        decided={false}
        decisionSummary=""
        decidedAt=""
        notice=""
        remainingMs={90_000}
        durationSec={120}
        transitionPhase="idle"
        onSendDecision={onSendDecision}
        onGoToSession={onGoToSession}
        onDecided={onDecided}
        onClose={onClose}
      />
    );

    // 未决策态：两个入口均可点击跳转
    const sessionLink = screen.getByTestId('emq-session-link');
    const goToBtn = screen.getByTestId('emq-goto-session-btn');
    expect(sessionLink).toHaveTextContent('APEXP-5109 澄清说明草稿复核');
    expect(goToBtn).toBeEnabled();
    fireEvent.click(sessionLink);
    fireEvent.click(goToBtn);
    expect(onGoToSession).toHaveBeenCalledTimes(2);
    expect(onGoToSession).toHaveBeenLastCalledWith(item);

    // 提交请求在途：两个入口均被禁用，点击不触发跳转
    fireEvent.click(screen.getByTestId('emq-confirm-decision-btn'));
    expect(screen.getByTestId('emq-session-link')).toBeDisabled();
    expect(screen.getByTestId('emq-goto-session-btn')).toBeDisabled();
    fireEvent.click(screen.getByTestId('emq-session-link'));
    fireEvent.click(screen.getByTestId('emq-goto-session-btn'));
    expect(onGoToSession).toHaveBeenCalledTimes(2);

    resolveSend();
    await waitFor(() => {
      expect(onDecided).toHaveBeenCalledTimes(1);
    });

    // 已决策复核态：两个入口恢复可用并可点击跳转
    rerender(
      <EmployeeInteractiveModal
        activeItem={item}
        employee={STOCK_POST}
        queueLength={1}
        decided={true}
        decisionSummary="已选择 [A] 草稿 OK"
        decidedAt="17:15"
        notice=""
        remainingMs={75_000}
        durationSec={120}
        transitionPhase="idle"
        onSendDecision={onSendDecision}
        onGoToSession={onGoToSession}
        onDecided={onDecided}
        onClose={onClose}
      />
    );
    expect(screen.getByTestId('emq-session-link')).toBeEnabled();
    expect(screen.getByTestId('emq-goto-session-btn')).toBeEnabled();
    fireEvent.click(screen.getByTestId('emq-goto-session-btn'));
    expect(onGoToSession).toHaveBeenCalledTimes(3);
  });

  it('所属员工主任务（含超出 24h 时间窗）点击「前往会话」原地展开并保留原队位；worker 条目兜底跳全局工作台并触发当日豁免置顶', async () => {
    const oldTs = NOW - 48 * 3600_000;
    const oldStockSession: WorkbenchSession = {
      session_id: 'ses-stock-old-48h',
      family: 'claude-code',
      title: '48小时前历史复盘草稿',
      directory: '~/.frago/data/stock',
      created_at: oldTs - 3600_000,
      last_active_at: oldTs,
      last_reply_at: oldTs,
      agent_paths: [],
      status: 'done',
      lifecycle_state: 'completed',
      digest_done: '待核对草稿',
      digest_stuck: null,
      origin: 'human',
      parent_session_id: null,
      employee_id: 'stock',
      need_decision: true,
    };
    const pmPendingSession: WorkbenchSession = {
      ...MOCK_SESSIONS[1],
      need_decision: true,
    };
    const workerPendingSession: WorkbenchSession = {
      session_id: 'ses-worker-pending-1',
      family: 'claude-code',
      title: 'Worker 后台巡检任务',
      directory: '~/.frago/data/stock',
      created_at: NOW - 600_000,
      last_active_at: NOW - 60_000,
      last_reply_at: NOW - 60_000,
      agent_paths: [],
      status: 'done',
      lifecycle_state: 'completed',
      digest_done: '待确认',
      digest_stuck: null,
      origin: 'worker',
      parent_session_id: 'ses-stock-1',
      employee_id: null,
      need_decision: true,
    };

    const makeDecisionRecord = (id: string, q: string) => ({
      id,
      seq: 1,
      ts: NOW,
      kind: 'tool.result',
      agent_path: [],
      payload: {
        status: 'ok',
        body: JSON.stringify({
          frago_ui_component: 'decision-card',
          component_type: 'single-choice',
          data: {
            type: 'single-choice',
            question: q,
            why: '请先核对上下文草稿',
            options: [{ key: 'A', label: '确认', effect: '继续执行', recommended: true }],
          },
        }),
      },
    });

    // 第一幕：员工主任务（超出 24h 窗）原地展开 + 保留原队位 #1
    usePageStore.setState({
      currentPage: 'employees',
      workbenchSessionId: null,
      promotedTodayIds: [],
    });
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/employees/stock/sessions')) {
        return mockJsonResponse({
          employee_id: 'stock',
          sessions: [MOCK_SESSIONS[0], oldStockSession],
          total: 2,
          active_count: 1,
          completed_count: 1,
          has_more: false,
        });
      }
      if (url.includes('/api/employees/frago-pm/sessions')) {
        return mockJsonResponse({
          employee_id: 'frago-pm',
          sessions: [pmPendingSession],
          total: 1,
          active_count: 0,
          completed_count: 1,
          has_more: false,
        });
      }
      if (url.includes('/api/employees')) {
        return mockJsonResponse({ employees: [STOCK_POST, PM_POST], total: 2 });
      }
      if (url.includes('/api/workbench/sessions/ses-stock-old-48h/records')) {
        return mockJsonResponse({
          records: [makeDecisionRecord('rec-old-1', '请确认 48h 前草稿')],
        });
      }
      if (url.includes('/api/workbench/sessions/ses-pm-1/records')) {
        return mockJsonResponse({
          records: [makeDecisionRecord('rec-pm-1', '请确认 PM 议题')],
        });
      }
      if (url.includes('/api/workbench/sessions')) {
        return mockJsonResponse([oldStockSession, pmPendingSession, MOCK_SESSIONS[0]]);
      }
      return mockJsonResponse({ records: [] });
    });

    const firstRender = render(<EmployeesPage />);
    await waitFor(() => {
      expect(screen.getByTestId('emp-queue-modal')).toBeInTheDocument();
    });
    expect(screen.getByTestId('emq-session-link')).toHaveTextContent('48小时前历史复盘草稿');

    fireEvent.click(screen.getByTestId('emq-goto-session-btn'));

    // 浮窗收起，留在员工视图原地展开，并命中 48h 前旧会话，同时保留队列第 1 位
    await waitFor(() => {
      expect(screen.queryByTestId('emp-queue-modal')).not.toBeInTheDocument();
      expect(screen.getByTestId('emp-focus-workspace')).toBeInTheDocument();
      expect(screen.getByTestId('emp-focus-active-session-title')).toHaveTextContent(
        '48小时前历史复盘草稿'
      );
    });
    expect(usePageStore.getState().currentPage).toBe('employees');
    expect(screen.getByTestId('emp-focus-pending-btn')).toHaveTextContent('待拍板 · #1');
    firstRender.unmount();

    // 第二幕：worker 关联执行任务兜底跳全局任务工作台并触发当日豁免置顶
    usePageStore.setState({
      currentPage: 'employees',
      workbenchSessionId: null,
      promotedTodayIds: [],
    });
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/employees')) {
        return mockJsonResponse({ employees: [STOCK_POST], total: 1 });
      }
      if (url.includes('/api/workbench/sessions/ses-worker-pending-1/records')) {
        return mockJsonResponse({
          records: [makeDecisionRecord('rec-worker-1', '请确认后台任务')],
        });
      }
      if (url.includes('/api/workbench/sessions')) {
        return mockJsonResponse([MOCK_SESSIONS[0], workerPendingSession]);
      }
      return mockJsonResponse({ records: [] });
    });

    render(<EmployeesPage />);
    await waitFor(() => {
      expect(screen.getByTestId('emp-queue-modal')).toBeInTheDocument();
    });
    expect(screen.getByTestId('modal-worker-source-tag')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('emq-session-link'));

    await waitFor(() => {
      expect(screen.queryByTestId('emp-queue-modal')).not.toBeInTheDocument();
      expect(usePageStore.getState().currentPage).toBe('session_workbench');
      expect(usePageStore.getState().workbenchSessionId).toBe('ses-worker-pending-1');
    });
    expect(usePageStore.getState().promotedTodayIds).toContain('ses-worker-pending-1');
  });
});
