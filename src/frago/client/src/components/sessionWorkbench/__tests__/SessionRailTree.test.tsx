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
import { render, screen } from '@testing-library/react';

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
