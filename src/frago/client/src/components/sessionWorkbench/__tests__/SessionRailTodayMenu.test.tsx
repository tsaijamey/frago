/**
 * 左栏卡片「…」菜单里的「从今天移出」。
 *
 * 今天从 timeline 捡回来的会话，原先只有 timeline 的悬停按钮能放下，卡片菜单里找不到；
 * 主人在 2026-10-19 指出这一点。这里盯三件事：只有捡回来的那几场才长这一项、点下去把
 * 编号交给今天的名单、以及点它不会顺手选中会话。
 */

import { describe, expect, it, vi, beforeAll, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

import { TestRail } from './railTestKit';
import type { SessionTodayState } from '@/hooks/useSessionToday';
import type { WorkbenchSession, WorkbenchSessionsState } from '@/hooks/useWorkbenchSessions';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const pinsState = vi.hoisted(() => ({ pinned: [] as string[] }));

vi.mock('@/hooks/useSessionPins', () => ({
  useSessionPins: () => ({
    pinned: pinsState.pinned,
    isPinned: (id: string) => pinsState.pinned.includes(id),
    toggle: vi.fn(async () => {}),
    collapsed: false,
    setCollapsed: vi.fn(),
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

const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';
const OTHER = 'ses_058288655ffeYMxYC1AZKCcv56';

function session(
  sessionId: string,
  over: Partial<WorkbenchSession> = {}
): WorkbenchSession {
  return {
    session_id: sessionId,
    family: 'claude-code',
    title: `会话 ${sessionId}`,
    directory: '/Users/frago/Repos/frago',
    created_at: 1_753_700_000_000,
    last_active_at: 1_753_800_000_000,
    last_reply_at: 1_753_800_000_000,
    agent_paths: [],
    status: 'done',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    ...over,
  };
}

function railState(rows: WorkbenchSession[]): WorkbenchSessionsState {
  return {
    sessions: rows,
    visible: rows,
    todaySessions: rows,
    loading: false,
    error: null,
    filter: 'all',
    setFilter: () => {},
    counts: { all: rows.length, 'for-you': 0 },
    reload: async () => {},
  };
}

let toggle: ReturnType<typeof vi.fn>;

function fakeToday(picked: string[]): SessionTodayState {
  return {
    picked,
    isPicked: (id) => picked.includes(id),
    toggle: toggle as SessionTodayState['toggle'],
    today: '2026-10-19',
    refresh: async () => {},
  };
}

beforeEach(() => {
  toggle = vi.fn(async () => {});
  pinsState.pinned = [];
});

describe('卡片「…」菜单里的「从今天移出」', () => {
  it('只有今天捡回来的那场长这一项', () => {
    render(
      <TestRail
        state={railState([session(SID), session(OTHER)])}
        selectedId={null}
        onSelect={() => {}}
        today={fakeToday([SID])}
      />
    );
    const buttons = screen.getAllByTestId('session-menu-button');

    fireEvent.click(buttons[0]);
    expect(screen.getByTestId('session-menu-remove-today').textContent).toBe('从今天放下');
    fireEvent.click(screen.getByTestId('session-menu-remove-today'));

    fireEvent.click(buttons[1]);
    expect(screen.queryByTestId('session-menu-remove-today')).toBeNull();
  });

  it('点下去把这场编号交给今天的名单，菜单随之收起', async () => {
    render(
      <TestRail
        state={railState([session(SID)])}
        selectedId={null}
        onSelect={() => {}}
        today={fakeToday([SID])}
      />
    );
    fireEvent.click(screen.getByTestId('session-menu-button'));
    fireEvent.click(screen.getByTestId('session-menu-remove-today'));

    expect(toggle).toHaveBeenCalledWith(SID);
    await waitFor(() => expect(screen.queryByTestId('session-menu')).toBeNull());
  });

  it('点它不会顺手选中这场会话', () => {
    const onSelect = vi.fn();
    render(
      <TestRail
        state={railState([session(SID)])}
        selectedId={null}
        onSelect={onSelect}
        today={fakeToday([SID])}
      />
    );
    fireEvent.click(screen.getByTestId('session-menu-button'));
    fireEvent.click(screen.getByTestId('session-menu-remove-today'));
    expect(onSelect).not.toHaveBeenCalled();
  });

  it('捡回的 worker 直接浮出在平铺清单里，不渲染旧版 picked-header / workers-header', () => {
    render(
      <TestRail
        state={railState([
          session(SID, { origin: 'worker' }),
          session(OTHER),
        ])}
        selectedId={null}
        onSelect={() => {}}
        today={fakeToday([SID])}
      />
    );
    expect(screen.queryByTestId('picked-header')).toBeNull();
    expect(screen.queryByTestId('workers-header')).toBeNull();
    expect(
      screen
        .getAllByTestId('session-item')
        .some((el) => (el.textContent ?? '').includes(SID))
    ).toBe(true);
  });

  it('置顶会话排在捡回会话上方，各自只出现一次且不渲染旧分组标题', () => {
    pinsState.pinned = [OTHER];
    render(
      <TestRail
        state={railState([session(SID), session(OTHER)])}
        selectedId={null}
        onSelect={() => {}}
        today={fakeToday([SID])}
      />
    );
    expect(screen.queryByTestId('pinned-header')).toBeNull();
    expect(screen.queryByTestId('picked-header')).toBeNull();
    const titles = screen.getAllByTestId('session-item').map((el) => el.textContent ?? '');
    expect(titles).toHaveLength(2);
    expect(titles[0]).toContain(OTHER);
    expect(titles[1]).toContain(SID);
  });

  it('不传今天的名单（只读场景）就没有这一项', () => {
    render(
      <TestRail
        state={railState([session(SID)])}
        selectedId={null}
        onSelect={() => {}}
      />
    );
    fireEvent.click(screen.getByTestId('session-menu-button'));
    expect(screen.queryByTestId('session-menu-remove-today')).toBeNull();
  });

  it('branched 会话加入 Today 后，主会话与分支会话（.is-branch）一同显示，主会话点「从今天放下」联动移除', () => {
    const MAIN = 'main-sess-01';
    const WORKER = 'worker-sess-01';
    const BRANCH = 'branch-sess-01';
    const rows = [
      session(MAIN, { title: '主线会话：日历迭代' }),
      session(WORKER, {
        title: '后台 worker 会话',
        origin: 'worker',
        parent_session_id: MAIN,
      }),
      session(BRANCH, {
        title: '分支会话：时间轴样式',
        parent_session_id: MAIN,
        relation: { kind: 'branch', closed: false },
      }),
    ];

    render(
      <TestRail
        state={railState(rows)}
        selectedId={null}
        onSelect={() => {}}
        today={fakeToday([BRANCH])}
      />
    );

    expect(screen.queryByTestId('picked-header')).toBeNull();
    expect(screen.queryByTestId('toggle-workers')).toBeNull();

    const items = screen.getAllByTestId('session-item');
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toContain('主线会话：日历迭代');
    expect(items[0].getAttribute('data-branch')).toBeNull();
    expect(items[1].textContent).toContain('分支会话：时间轴样式');
    expect(items[1].getAttribute('data-branch')).toBe('true');
    expect(items[1].className).toContain('is-branch');

    // 在主会话的「…」菜单点「从今天放下」也能把分支编号一起放下
    const menuButtons = screen.getAllByTestId('session-menu-button');
    fireEvent.click(menuButtons[0]);
    fireEvent.click(screen.getByTestId('session-menu-remove-today'));
    expect(toggle).toHaveBeenCalledWith(BRANCH);
  });
});
