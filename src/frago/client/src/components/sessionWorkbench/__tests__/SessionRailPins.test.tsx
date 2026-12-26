/**
 * 左栏置顶区的用例。
 *
 * 盯五件事：一场都没置顶时什么都不多出来、置顶的那几场单独成区且不在下面重复出现、
 * 整片折得起来且折起来后还看得见有几场、次序照置顶的次序而不是活动时刻、数量不设上限。
 *
 * 名单怎么存、怎么发请求由 `useSessionPins` 那份用例把关，这里把它整个换成替身——左栏
 * 的责任只是"照名单把清单摆成两片"。
 */

import { describe, expect, it, vi, beforeAll, beforeEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

import { TestRail, fakeForYou } from './railTestKit';
import SessionItem from '../SessionItem';
import type { WorkbenchSession, WorkbenchSessionsState } from '@/hooks/useWorkbenchSessions';
import i18n from '@/i18n';

/**
 * 界面上的字全部走词表了，用例断言的是中文那一份，所以先把语言切到中文。
 *
 * 这一句顺带把另一件事也核了：`zh.json` 里的字必须与从前写死在组件里的逐字相同，
 * 差一个标点，下面这些断言就红。
 */
beforeAll(async () => {
  await i18n.changeLanguage('zh');
});


const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';
const OC_SID = 'ses_058288655ffeYMxYC1AZKCcv56';
const CX_SID = '01a01a98-82e9-7013-b24e-e5e91b03995a';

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

function titles(): string[] {
  return screen.getAllByTestId('session-item').map((el) => el.textContent ?? '');
}

beforeEach(() => {
  pins.pinned = [];
  pins.collapsed = false;
  pins.toggle.mockClear();
  pins.setCollapsed.mockClear();
});

describe('SessionRail 置顶区', () => {
  const rows = [session({ session_id: SID }), session({ session_id: OC_SID }), session({ session_id: CX_SID })];

  it('一场都没置顶时不长分区标题', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.queryByTestId('pinned-header')).toBeNull();
    expect(screen.queryByTestId('rest-header')).toBeNull();
    expect(screen.getAllByTestId('session-item')).toHaveLength(3);
  });

  it('标题行最右是「…」，悬停带字的置顶按钮已退场', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.getAllByTestId('session-menu-button')).toHaveLength(3);
    expect(screen.queryByTestId('toggle-pin')).toBeNull();
  });

  it('经「…」菜单置顶：把这场交给置顶名单', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    fireEvent.click(screen.getAllByTestId('session-menu-button')[0]);
    fireEvent.click(screen.getByTestId('session-menu-pin'));
    expect(pins.toggle).toHaveBeenCalledWith(SID);
  });

  it('开菜单、点置顶都不会顺手把这场会话选中', () => {
    const onSelect = vi.fn();
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={onSelect} />);
    fireEvent.click(screen.getAllByTestId('session-menu-button')[0]);
    fireEvent.click(screen.getByTestId('session-menu-pin'));
    expect(onSelect).not.toHaveBeenCalled();
  });

  it('平铺清单取消独立 Pinned 分组后，置顶卡在行尾画图钉标记（inPinnedGroup=true 时仍隐藏）', () => {
    pins.pinned = [OC_SID];
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    const pinnedCard = screen.getAllByTestId('session-item').find((el) => el.getAttribute('data-pinned'))!;
    expect(pinnedCard.querySelector('[data-testid=session-pinned]')).toBeTruthy();

    render(
      <SessionItem
        session={session({ session_id: 'solo' })}
        selected={false}
        copied={false}
        pinned
        inPinnedGroup
        onSelect={NOOP}
        onCopy={NOOP}
      />
    );
    const solo = screen.getAllByTestId('session-item').find((el) => el.textContent?.includes('会话 solo'))!;
    expect(solo.querySelector('[data-testid=session-pinned]')).toBeNull();
  });

  it('置顶的那几场平铺排在最前，不渲染旧版 pinned-header', () => {
    pins.pinned = [OC_SID];
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.queryByTestId('pinned-header')).toBeNull();
    expect(titles()[0]).toContain(OC_SID);
  });

  it('置顶的那场不在下面再出现一次', () => {
    pins.pinned = [OC_SID];
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(titles().filter((t) => t.includes(OC_SID))).toHaveLength(1);
    expect(screen.queryByTestId('rest-header')).toBeNull();
  });

  it('置顶区的次序照置顶的次序，不按活动时刻重排', () => {
    // 名单里 codex 那场在前，可它的活动时刻比另一场旧——置顶区要听名单的。
    pins.pinned = [CX_SID, OC_SID];
    const withTimes = [
      session({ session_id: SID }),
      session({ session_id: OC_SID, last_active_at: 1_753_900_000_000 }),
      session({ session_id: CX_SID, last_active_at: 1_753_100_000_000 }),
    ];
    render(<TestRail state={railState(withTimes)} selectedId={null} onSelect={NOOP} />);
    const shown = titles();
    expect(shown[0]).toContain(CX_SID);
    expect(shown[1]).toContain(OC_SID);
  });

  it('平铺模式下置顶会话始终可见，不设折叠组与 current-below 横幅', () => {
    pins.pinned = [OC_SID];
    pins.collapsed = true;
    render(<TestRail state={railState(rows)} selectedId={OC_SID} onSelect={NOOP} />);
    expect(titles().some((t) => t.includes(OC_SID))).toBe(true);
    expect(screen.queryByTestId('pinned-header')).toBeNull();
    expect(screen.queryByTestId('current-below')).toBeNull();
  });

  it('置顶数量不设上限（全量摆出或受外层列表承接，不被截断）', () => {
    const many = Array.from({ length: 120 }, (_, i) => session({ session_id: `ses_${i}` }));
    pins.pinned = many.map((s) => s.session_id);
    render(<TestRail state={railState(many)} selectedId={null} onSelect={NOOP} />);
    expect(screen.getAllByTestId('session-item')).toHaveLength(120);
  });

  it('置顶区不受 visible 过滤缩减，命中筛选条件的置顶项仍留在最前', () => {
    pins.pinned = [OC_SID];
    const state = railState(rows, {
      visible: [rows[0]],
      todaySessions: [rows[0]],
      filter: 'for-you',
    });
    render(
      <TestRail
        state={state}
        selectedId={null}
        onSelect={NOOP}
        forYou={fakeForYou({
          [OC_SID]: { waitingSince: 1_753_800_000_000, words: '需要确认', unseen: false },
        })}
      />
    );
    expect(titles().some((t) => t.includes(OC_SID))).toBe(true);
  });

  it('置顶不跟今天走：今天没动过的置顶会话照样摆出来', () => {
    pins.pinned = [OC_SID];
    const todayRows = rows.filter((s) => s.session_id !== OC_SID);
    const state = railState(rows, {
      visible: todayRows,
      todaySessions: todayRows,
    });
    render(<TestRail state={state} selectedId={null} onSelect={NOOP} />);
    expect(titles().filter((t) => t.includes(OC_SID))).toHaveLength(1);
    expect(titles()[0]).toContain(OC_SID);
  });

  it('原会话被置顶（即便自身最后回复在昨天、不在 visible 中）时，其分支仍紧跟在原会话下方以 .is-branch 轻缩进展示', () => {
    const pinnedParent = session({
      session_id: '7f928ea5-5b31-4f73-8e3a-9a13beec2e61',
      title: 'Data Agent - Use Case',
      last_reply_at: 1_753_700_000_000,
    });
    const branchChild = session({
      session_id: '7e717b27-e367-4907-9a7a-721f37210ae8',
      title: 'Clarification与Semantic同步',
      parent_session_id: pinnedParent.session_id,
      relation: { kind: 'branch', closed: false },
      last_reply_at: 1_753_860_000_000,
    });
    const otherToday = session({
      session_id: SID,
      title: '独立今日会话',
      last_reply_at: 1_753_870_000_000,
    });
    pins.pinned = [pinnedParent.session_id];
    const allRows = [branchChild, otherToday, pinnedParent];
    const todayRows = [branchChild, otherToday];
    const state = railState(allRows, {
      visible: todayRows,
      todaySessions: todayRows,
    });
    render(<TestRail state={state} selectedId={branchChild.session_id} onSelect={NOOP} />);

    const shown = titles();
    expect(shown[0]).toContain('Data Agent - Use Case');
    expect(shown[1]).toContain('Clarification与Semantic同步');
    expect(shown[2]).toContain('独立今日会话');

    expect(screen.queryByTestId('rest-header')).toBeNull();
    const items = screen.getAllByTestId('session-item');
    expect(items[0].getAttribute('data-branch')).toBeNull();
    expect(items[1].getAttribute('data-branch')).toBe('true');
    expect(items[1].className).toContain('is-branch');
  });

  it('Hand to new session 产生的交接会话按最新序号向上排列（#3 → #2 → #1），不渲染旧版 branchPos / branch-of', () => {
    const s1 = session({
      session_id: '11111111-1111-4111-8111-111111111111',
      title: '重构会话工作台 #1',
      created_at: 1_753_700_000_000,
      last_reply_at: 1_753_710_000_000,
    });
    const s2 = session({
      session_id: '22222222-2222-4222-8222-222222222222',
      title: '重构会话工作台 #2',
      parent_session_id: s1.session_id,
      relation: { kind: 'handoff', closed: false },
      created_at: 1_753_800_000_000,
      last_reply_at: 1_753_810_000_000,
    });
    const s3 = session({
      session_id: '33333333-3333-4333-8333-333333333333',
      title: '重构会话工作台 #3',
      parent_session_id: s2.session_id,
      relation: { kind: 'handoff', closed: false },
      created_at: 1_753_900_000_000,
      last_reply_at: 1_753_910_000_000,
    });
    const other = session({
      session_id: SID,
      title: '另一场普通会话',
      created_at: 1_753_850_000_000,
      last_reply_at: 1_753_850_000_000,
    });
    const allRows = [s3, other, s2, s1];
    const { container } = render(
      <TestRail state={railState(allRows)} selectedId={s3.session_id} onSelect={NOOP} />
    );

    const shown = titles();
    expect(shown[0]).toContain('重构会话工作台 #3');
    expect(shown[1]).toContain('重构会话工作台 #2');
    expect(shown[2]).toContain('重构会话工作台 #1');
    expect(shown[3]).toContain('另一场普通会话');

    // 事项 B 正向排布核验：最新接棒 #3 顶格加粗为主卡，已交棒 #2 / #1 作为下方轻缩进前代行（消灭倒挂缩进）
    const items = screen.getAllByTestId('session-item');
    expect(items[0].getAttribute('data-handoff-prev')).toBeNull();
    expect(items[0].getAttribute('data-branch')).toBeNull();
    expect(items[1].getAttribute('data-handoff-prev')).toBe('true');
    expect(items[1].textContent).toContain('已交棒');
    expect(items[2].getAttribute('data-handoff-prev')).toBe('true');
    expect(items[2].textContent).toContain('已交棒');

    expect(container.querySelectorAll('[data-branch-pos]')).toHaveLength(0);
    expect(screen.queryByTestId('branch-of')).toBeNull();
  });

  it('名单里有编号、清单里没那场时就是不显示，也不报错', () => {
    pins.pinned = ['ses_已经被滚删的那场'];
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.queryByTestId('pinned-header')).toBeNull();
    expect(screen.getAllByTestId('session-item')).toHaveLength(3);
  });

  it('菜单里的置顶项带字：没置顶的写「置顶」，置顶了写「取消置顶」，悬停说明点了会怎样', () => {
    pins.pinned = [OC_SID];
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    const menus = screen.getAllByTestId('session-menu-button');
    // 置顶那一场排在最前
    fireEvent.click(menus[0]);
    const unpin = screen.getByTestId('session-menu-pin');
    expect(unpin.textContent).toBe('取消置顶');
    expect(unpin.getAttribute('title')).toBe('取消置顶——放回原来的位置');
    expect(unpin.className).not.toContain('accent-primary');
    fireEvent.mouseDown(document.body);
    fireEvent.click(menus[1]);
    expect(screen.getByTestId('session-menu-pin').textContent).toBe('置顶');
  });

  it('极简平铺列表不再渲染任何 .rsec 分区标题或 current-below 提示', () => {
    pins.pinned = [OC_SID];
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.queryByTestId('pinned-header')).toBeNull();
    expect(screen.queryByTestId('rest-header')).toBeNull();
    expect(screen.queryByTestId('picked-header')).toBeNull();
    expect(screen.queryByTestId('schedules-header')).toBeNull();
    expect(screen.queryByTestId('workers-header')).toBeNull();
    expect(screen.queryByTestId('current-below')).toBeNull();
  });
});
