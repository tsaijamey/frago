/**
 * 左栏两层清单的用例：主干是主会话，frago 派出去的 worker 折在派活的那一场下面。
 *
 * 盯五件事：worker 默认不占主干、点开才露出来且看得出是从属的、派活那一行报得出条数、
 * 认不出谁派的那些收进单独一区且默认折着、搜索时整棵树摊开。
 *
 * 谁是 worker、谁派的活由服务端判完（每张卡带着 `origin` 与 `parent_session_id`），
 * 这里只核一件事：左栏有没有照着这两个字段把位置摆对。
 */

import { describe, expect, it, vi, beforeAll, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { sessionOriginOf } from '../SessionItem';

import { TestRail, fakeForYou } from './railTestKit';
import type { WorkbenchSession, WorkbenchSessionsState } from '@/hooks/useWorkbenchSessions';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const BOSS = '7f55e46e-0cc5-4e80-8f4f-1debd649d7b0';
const WORKER_A = '00a02979-7eb4-5c70-94ae-867c8281e3f6';
const WORKER_B = '0f3df003-0bae-5de0-b532-2086923afa6e';
const LONER = '0589e94b-e2f1-522c-bd8d-4aea2cb7a373';

const pins = vi.hoisted(() => ({
  pinned: [] as string[],
  collapsed: false,
  toggle: vi.fn(async () => {}),
  setCollapsed: vi.fn(),
}));

vi.mock('@/hooks/useSessionPins', () => ({
  useSessionPins: () => ({
    pinned: pins.pinned,
    isPinned: (id: string) => pins.pinned.includes(id),
    toggle: pins.toggle,
    collapsed: pins.collapsed,
    setCollapsed: pins.setCollapsed,
  }),
}));

/**
 * 窗口化列表在这里换成整列直出。
 *
 * jsdom 量不出视口高度，Virtuoso 只渲染挂载那一刻的那几行，展开之后新长出来的行
 * 一个都不会出现——用例会因此红，而页面上是好的。这一份用例问的是"行摆得对不对"，
 * 窗口化本身由 Virtuoso 自己负责。
 */
vi.mock('react-virtuoso', () => ({
  Virtuoso: ({
    data,
    itemContent,
  }: {
    data: unknown[];
    itemContent: (index: number, row: unknown) => React.ReactNode;
  }) => <div>{(data ?? []).map((row, i) => <div key={i}>{itemContent(i, row)}</div>)}</div>,
}));

const NOOP = () => {};

function session(
  over: Partial<WorkbenchSession> & Pick<WorkbenchSession, 'session_id'>
): WorkbenchSession {
  return {
    family: 'claude-code',
    title: `会话 ${over.session_id}`,
    directory: '/Users/frago/Repos/frago',
    created_at: 1_753_700_000_000,
    last_active_at: 1_753_800_000_000,
    last_reply_at: null,
    agent_paths: [],
    status: 'done',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    ...over,
  };
}

function railState(
  rows: WorkbenchSession[],
  over: Partial<WorkbenchSessionsState> = {}
): WorkbenchSessionsState {
  return {
    sessions: rows,
    visible: rows,
    todaySessions: rows,
    loading: false,
    error: null,
    filter: 'all',
    setFilter: NOOP,
    counts: { all: rows.length, 'for-you': 0 },
    reload: async () => {},
    ...over,
  };
}

function shownTitles(): string[] {
  return screen.getAllByTestId('session-item').map((el) => el.textContent ?? '');
}

beforeEach(() => {
  pins.pinned = [];
  pins.collapsed = false;
});

/** 一场主会话，底下派了两个 worker。 */
const FAMILY = [
  session({ session_id: BOSS }),
  session({ session_id: WORKER_A, origin: 'worker', parent_session_id: BOSS }),
  session({ session_id: WORKER_B, origin: 'worker', parent_session_id: BOSS }),
];

describe('SessionRail 极简平铺流与 worker 隐藏 (#2)', () => {
  it('派出去的 worker 默认隐藏，主干只摆主会话且不画叠纸/展开钮/内核图标', () => {
    render(<TestRail state={railState(FAMILY)} selectedId={null} onSelect={NOOP} />);
    expect(screen.getAllByTestId('session-item')).toHaveLength(1);
    expect(shownTitles()[0]).toContain(BOSS);
    expect(screen.getByTestId('session-item').getAttribute('data-stacked')).toBeNull();
    expect(screen.queryByTestId('toggle-workers')).toBeNull();
    expect(screen.queryByTestId('session-family-icon')).toBeNull();
  });

  it('路由直达选中某个 worker 时，该 worker 直接浮出在平铺清单里并高亮选中', () => {
    render(<TestRail state={railState(FAMILY)} selectedId={WORKER_A} onSelect={NOOP} />);
    const items = screen.getAllByTestId('session-item');
    expect(items).toHaveLength(2);
    const workerItem = items.find((el) => el.textContent?.includes(WORKER_A))!;
    expect(workerItem.getAttribute('aria-current')).toBe('true');
    expect(workerItem.getAttribute('data-origin')).toBe('worker');
  });

  it('路由直达选中超过 24 小时未在 visible 中的旧会话时，全部档自动把该会话补进左栏', () => {
    const oldSid = 'ac80fa5f-03dc-407a-b464-7c29ef5f456e';
    const allRows = [
      session({ session_id: BOSS }),
      session({ session_id: oldSid, title: '旧会话直达验证' }),
    ];
    const state = railState(allRows, {
      visible: [allRows[0]],
      todaySessions: [allRows[0]],
    });
    render(<TestRail state={state} selectedId={oldSid} onSelect={NOOP} />);
    const items = screen.getAllByTestId('session-item');
    expect(items.some((el) => (el.textContent ?? '').includes('旧会话直达验证'))).toBe(true);
  });
});

describe('SessionRail 分支轻缩进紧跟原会话 (#2)', () => {
  const BRANCH = '9a1d2c3e-4b5f-4a6b-8c7d-0e1f2a3b4c5d';
  const rows = [
    session({ session_id: BOSS, title: '主线：全局字号' }),
    session({ session_id: WORKER_A, origin: 'worker', parent_session_id: BOSS }),
    session({
      session_id: BRANCH,
      title: '全局字号倍率处理',
      parent_session_id: BOSS,
      relation: { kind: 'branch', closed: false },
    }),
  ];

  it('分支卡紧跟在父卡下方并带 .is-branch（data-branch="true"），不再套暗托盘或渲染 branch-of', () => {
    const { container } = render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    const items = screen.getAllByTestId('session-item');
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toContain('主线：全局字号');
    expect(items[0].getAttribute('data-branch')).toBeNull();
    expect(items[1].textContent).toContain('全局字号倍率处理');
    expect(items[1].getAttribute('data-branch')).toBe('true');
    expect(items[1].className).toContain('is-branch');
    expect(container.querySelectorAll('[data-branch-pos]')).toHaveLength(0);
    expect(screen.queryByTestId('branch-of')).toBeNull();
    expect(screen.queryByTestId('toggle-workers')).toBeNull();
  });

  it('分支停下等你（无未答卡）：挂灰点 For you 标记，仍以 .is-branch 紧跟在原会话下方', () => {
    render(
      <TestRail
        state={railState(rows)}
        selectedId={null}
        onSelect={NOOP}
        forYou={fakeForYou({
          [BRANCH]: { waitingSince: 1_753_800_000_000, words: '保留还是去掉？', unseen: true },
        })}
      />
    );
    expect(screen.queryByTestId('for-you-header')).toBeNull();
    const branch = screen
      .getAllByTestId('session-item')
      .find((el) => el.textContent?.includes('全局字号倍率处理'))!;
    expect(branch.getAttribute('data-for-you')).toBe('true');
    expect(branch.getAttribute('data-branch')).toBe('true');
    expect(branch.className).toContain('is-branch');
  });

  it('原会话被筛掉时分支摆回独立主干行（不再带 .is-branch）', () => {
    const rest = rows.filter((s) => s.session_id !== BOSS);
    const state = railState(rows, { visible: rest, todaySessions: rest });
    render(<TestRail state={state} selectedId={null} onSelect={NOOP} />);
    expect(shownTitles().some((t) => t.includes('全局字号倍率处理'))).toBe(true);
    const branch = screen
      .getAllByTestId('session-item')
      .find((el) => el.textContent?.includes('全局字号倍率处理'))!;
    expect(branch.getAttribute('data-branch')).toBeNull();
    expect(branch.className).not.toContain('is-branch');
  });
});

describe('SessionRail 孤儿后台 worker 默认隐藏与选中直出 (#2)', () => {
  const rows = [
    session({ session_id: BOSS }),
    session({ session_id: LONER, origin: 'worker', parent_session_id: null }),
  ];

  it('无主后台 worker 默认不渲染在列表里，也不渲染旧 workers-header', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.queryByTestId('workers-header')).toBeNull();
    expect(shownTitles()).toHaveLength(1);
  });

  it('选中的孤儿 worker 自动出现在清单中', () => {
    render(<TestRail state={railState(rows)} selectedId={LONER} onSelect={NOOP} />);
    expect(shownTitles()).toHaveLength(2);
    expect(shownTitles().some((t) => t.includes(LONER))).toBe(true);
  });

  it('派活主会话被筛掉时，非选中 worker 默认保持隐藏不抢占主列表，选中时可直达', () => {
    const rest = FAMILY.filter((s) => s.session_id !== BOSS);
    const state = railState(FAMILY, {
      visible: rest,
      todaySessions: rest,
    });
    const { rerender } = render(<TestRail state={state} selectedId={null} onSelect={NOOP} />);
    expect(screen.queryAllByTestId('session-item')).toHaveLength(0);
    rerender(<TestRail state={state} selectedId={WORKER_A} onSelect={NOOP} />);
    expect(screen.getAllByTestId('session-item')).toHaveLength(1);
    expect(shownTitles()[0]).toContain(WORKER_A);
  });

  it('置顶的 flat-worker 充当挂载宿主：其名下历史子孙停驻在置顶节点下，不再穿透追出窗祖父', () => {
    const GRANDPA = 'grandpa-offscreen';
    const PINNED_WORKER = 'pinned-hr-worker';
    const CHILD_WORKER = 'child-under-pinned';
    const GRANDCHILD_WORKER = 'grandchild-under-pinned';
    const all = [
      session({ session_id: GRANDPA, title: '五天前的祖父会话' }),
      session({
        session_id: PINNED_WORKER,
        title: '置顶的 HR Worker',
        origin: 'worker',
        parent_session_id: GRANDPA,
        host_session_id: GRANDPA,
      }),
      session({
        session_id: CHILD_WORKER,
        title: 'HR 派出的开发 Worker',
        origin: 'worker',
        parent_session_id: PINNED_WORKER,
        host_session_id: GRANDPA,
      }),
      session({
        session_id: GRANDCHILD_WORKER,
        title: '开发再派出的二级 Worker',
        origin: 'worker',
        parent_session_id: CHILD_WORKER,
        host_session_id: GRANDPA,
      }),
    ];
    // GRANDPA 已滑出 24h 窗不在 visible 中；PINNED_WORKER 已置顶。
    pins.pinned = [PINNED_WORKER];
    const state = railState(all, { visible: [] });
    render(
      <TestRail
        state={state}
        selectedId={null}
        onSelect={NOOP}
      />
    );
    expect(screen.queryByTestId('workers-header')).toBeNull();
    expect(screen.queryByTestId('toggle-workers')).toBeNull();
    const items = screen.getAllByTestId('session-item');
    expect(items.some((el) => el.textContent?.includes('置顶的 HR Worker'))).toBe(true);
    expect(items.some((el) => el.textContent?.includes('HR 派出的开发 Worker'))).toBe(false);
    pins.pinned = [];
  });
});

describe('方案 A：主列表藏分身 + 父卡运行态计数 + 按 Employee 筛选平铺精简与 4 类全覆盖', () => {
  const EMP_PARENT = 'emp-lenovo-parent-001';
  const CLONE_RUN_1 = 'clone-apexp-5143-001';
  const CLONE_RUN_2 = 'clone-apexp-4633-002';
  const CLONE_DONE = 'clone-apexp-5128-003';
  const CROSS_EMP = 'cross-ask-lenovo-004';
  const SCHEDULE_RUN = 'schedule-lenovo-005';
  const BRANCH_CHILD = 'branch-lenovo-006';
  const WORKER_CHILD = 'worker-anonymous-007';

  const makeFamily = (): WorkbenchSession[] => [
    session({
      session_id: EMP_PARENT,
      title: 'Lenovo 日常跟进',
      employee_id: 'lenovo',
      employee_title: 'Lenovo 专员',
      origin: 'human',
      status: 'idle',
      created_at: 1_753_700_000_000,
      last_active_at: 1_753_800_100_000,
      last_reply_at: 1_753_800_100_000,
    }),
    session({
      session_id: CLONE_RUN_1,
      title: 'APEXP-5143 核验原始标题',
      clone_label: 'APEXP-5143 · 账号指标核验',
      employee_id: 'lenovo',
      employee_title: 'Lenovo 专员',
      origin: 'human',
      status: 'running',
      in_tmux: true,
      parent_session_id: EMP_PARENT,
      relation: { kind: 'clone', closed: false },
      clone_depth: 1,
      created_at: 1_753_700_200_000,
      last_active_at: 1_753_800_500_000,
      last_reply_at: 1_753_800_500_000,
    }),
    session({
      session_id: CLONE_RUN_2,
      title: 'APEXP-4633 排查原始标题',
      clone_label: 'APEXP-4633 · 343vs34排查',
      employee_id: 'lenovo',
      employee_title: 'Lenovo 专员',
      origin: 'human',
      status: 'running',
      in_tmux: true,
      parent_session_id: EMP_PARENT,
      relation: { kind: 'clone', closed: false },
      clone_depth: 1,
      created_at: 1_753_700_300_000,
      last_active_at: 1_753_800_400_000,
      last_reply_at: 1_753_800_400_000,
    }),
    session({
      session_id: CLONE_DONE,
      title: 'APEXP-5128 排查原始标题',
      clone_label: 'APEXP-5128 · 回归报错排查',
      employee_id: 'lenovo',
      employee_title: 'Lenovo 专员',
      origin: 'human',
      status: 'done',
      parent_session_id: EMP_PARENT,
      relation: { kind: 'clone', closed: false },
      clone_depth: 1,
      created_at: 1_753_700_100_000,
      last_active_at: 1_753_800_200_000,
      last_reply_at: 1_753_800_200_000,
    }),
    session({
      session_id: CROSS_EMP,
      title: '大助理协查 Lenovo 账号状态',
      employee_id: 'lenovo',
      employee_title: 'Lenovo 专员',
      caller_employee_id: 'personal-assistant',
      caller_employee_title: '大助理',
      origin: 'worker',
      status: 'running',
      in_tmux: true,
      parent_session_id: 'pa-root-001',
      relation: { kind: 'dispatch', closed: false },
      created_at: 1_753_700_400_000,
      last_active_at: 1_753_800_600_000,
      last_reply_at: 1_753_800_600_000,
    }),
    session({
      session_id: SCHEDULE_RUN,
      title: '每日三源巡检定时任务',
      employee_id: 'lenovo',
      employee_title: 'Lenovo 专员',
      origin: 'schedule' as WorkbenchSession['origin'],
      status: 'done',
      created_at: 1_753_700_050_000,
      last_active_at: 1_753_800_300_000,
      last_reply_at: 1_753_800_300_000,
    }),
    session({
      session_id: BRANCH_CHILD,
      title: '手动分叉探索',
      employee_id: 'lenovo',
      employee_title: 'Lenovo 专员',
      origin: 'human',
      status: 'idle',
      parent_session_id: EMP_PARENT,
      relation: { kind: 'branch', closed: false },
      created_at: 1_753_700_020_000,
      last_active_at: 1_753_800_050_000,
      last_reply_at: 1_753_800_050_000,
    }),
    session({
      session_id: WORKER_CHILD,
      title: '后台裸 Worker 杂活',
      origin: 'worker',
      status: 'done',
      parent_session_id: EMP_PARENT,
      relation: { kind: 'dispatch', closed: false },
    }),
  ];

  it('sessionOriginOf 将 clone 排在 worker 之前，绝不因 parent_session_id 误判为 worker', () => {
    const [, cloneRun, , , , , branchChild, workerChild] = makeFamily();
    expect(sessionOriginOf(cloneRun)).toBe('clone');
    expect(sessionOriginOf(branchChild)).toBe('employee');
    expect(sessionOriginOf(workerChild)).toBe('worker');
  });

  it('主视图彻底隐藏所有同岗分身，仅在父卡次行附极轻纯文字「2 分身在跑」，完成后自动消失', () => {
    const rows = makeFamily();
    const { rerender } = render(
      <TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />
    );

    const items = screen.getAllByTestId('session-item');
    // 主视图只留父卡 + 手动分支 = 2 项（同岗分身、跨岗调用、非出错定时任务、裸 worker 全部隐藏）
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toContain('Lenovo 日常跟进');
    expect(items[1].textContent).toContain('手动分叉探索');
    expect(items[1].className).toContain('is-branch');

    // 父卡次行显示极轻纯文字「2 分身在跑」，无蓝底胶囊与 depth 1
    const cloneCountEl = screen.getByTestId('running-clone-count');
    expect(cloneCountEl.textContent).toBe('2 分身在跑');
    expect(screen.queryByTestId('clone-badge')).toBeNull();
    expect(screen.queryByTestId('clone-depth-meta')).toBeNull();

    // 所有分身完成后，「N 分身在跑」自动消失
    const doneRows = rows.map((r) =>
      r.session_id === CLONE_RUN_1 || r.session_id === CLONE_RUN_2
        ? { ...r, status: 'done' as const }
        : r
    );
    rerender(<TestRail state={railState(doneRows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.queryByTestId('running-clone-count')).toBeNull();
  });

  it('主视图下显式选中某条分身时才保留显示，且无绿框/无蓝底胶囊/无 depth 1', () => {
    const rows = makeFamily();
    const { container } = render(
      <TestRail state={railState(rows)} selectedId={CLONE_RUN_1} onSelect={NOOP} />
    );
    const items = screen.getAllByTestId('session-item');
    const cloneItem = items.find((el) => el.textContent?.includes('APEXP-5143 · 账号指标核验'));
    expect(cloneItem).toBeTruthy();
    expect(cloneItem!.getAttribute('aria-current')).toBe('true');
    expect(cloneItem!.className).not.toContain('is-clone-child');
    expect(screen.queryByTestId('clone-badge')).toBeNull();
    expect(screen.queryByTestId('clone-depth-meta')).toBeNull();
    // 分身不套绿色流光外框
    expect(container.querySelectorAll('[data-live-edge="border"]')).toHaveLength(0);
  });

  it('按 Employee 筛选后平铺完整呈现 4 类会话（主会话/分身/跨岗调用/定时任务），无绿框、无 depth 1、无蓝底胶囊且排除裸 Worker', () => {
    const otherEmp = session({
      session_id: 'other-emp-001',
      title: '其他岗位主会话',
      employee_id: 'stock',
      employee_title: 'Stock 专员',
      origin: 'human',
    });
    const rows = [...makeFamily(), otherEmp];
    const { container } = render(
      <TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />
    );

    fireEvent.click(screen.getAllByTestId('emp-dot-lenovo')[0]);
    const filtered = screen.getAllByTestId('session-item');

    // Lenovo 名下 7 条（主会话 + 3 分身 + 1 跨岗调用 + 1 定时任务 + 1 手动分支），不含 stock 也不含无岗位裸 worker
    expect(filtered).toHaveLength(7);
    expect(filtered.some((el) => el.textContent?.includes('其他岗位主会话'))).toBe(false);
    expect(filtered.some((el) => el.textContent?.includes('后台裸 Worker 杂活'))).toBe(false);

    // 按最近活跃时间倒序平铺（第一条为 600 的跨岗调用，第二条为 500 的分身 1）
    expect(filtered[0].textContent).toContain('大助理协查 Lenovo 账号状态');
    expect(filtered[0].textContent).toContain('来自 大助理');
    expect(filtered[1].textContent).toContain('APEXP-5143 · 账号指标核验');
    expect(filtered[1].textContent).toContain('分身');

    // 定时任务显示「定时」来源文字
    const scheduleItem = filtered.find((el) => el.textContent?.includes('每日三源巡检定时任务'))!;
    expect(scheduleItem).toBeTruthy();
    expect(scheduleItem.textContent).toContain('定时');

    // 主会话不加多余来源词，且筛选视图内不重复渲染员工名、不显示父卡运行分身计数
    const parentItem = filtered.find((el) => el.textContent?.includes('Lenovo 日常跟进'))!;
    expect(parentItem).toBeTruthy();
    expect(parentItem.querySelector('[data-testid="session-source-tag"]')).toBeNull();
    expect(parentItem.querySelector('[data-testid="emp-name-lenovo"]')).toBeNull();
    expect(screen.queryByTestId('running-clone-count')).toBeNull();

    // 视觉减法四铁律：无嵌套缩进、无绿框、无 depth 1、无蓝底胶囊
    expect(filtered.every((el) => !el.className.includes('is-clone-child'))).toBe(true);
    expect(filtered.every((el) => !el.className.includes('is-branch'))).toBe(true);
    expect(container.querySelectorAll('[data-live-edge="border"]')).toHaveLength(0);
    expect(screen.queryByTestId('clone-badge')).toBeNull();
    expect(screen.queryByTestId('clone-depth-meta')).toBeNull();
  });
});
