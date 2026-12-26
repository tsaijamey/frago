/**
 * 事项 A（PM-SPEC-20261225-SESSION-AVATAR-CHANNEL-FOLD）回归单测：
 * 无数字员工会话 24px 中性默认对话圆章 + 8.5px 状态角标 + 启动中占位卡对齐 + 点击不触发单员工筛选。
 */

import { describe, expect, it, vi, beforeAll } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { TestRail, fakeForYou } from './railTestKit';
import type { WorkbenchSession, WorkbenchSessionsState } from '@/hooks/useWorkbenchSessions';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

vi.mock('@/hooks/useSessionPins', () => ({
  useSessionPins: () => ({
    pinned: [] as string[],
    isPinned: () => false,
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

const NOW = 1_798_171_200_000;

function makeSession(
  id: string,
  over: Partial<WorkbenchSession> = {}
): WorkbenchSession {
  return {
    session_id: id,
    family: 'agy',
    title: `会话 ${id}`,
    directory: '/Users/frago/Repos/frago',
    created_at: NOW - 10 * 60_000,
    last_active_at: NOW - 5 * 60_000,
    last_reply_at: NOW - 5 * 60_000,
    agent_paths: [],
    status: 'done',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    employee_id: null,
    ...over,
  };
}

function makeRailState(rows: WorkbenchSession[]): WorkbenchSessionsState {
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

describe('事项 A：无数字员工会话 24px 中性默认头像与状态角标', () => {
  it('覆盖运行中 / 等待拍板 / 回执 / 待你处理 / 已完成 / 历史出错降级灰点全状态，且不留 .emp-av-spacer', () => {
    const rows = [
      makeSession('noemp-running', { status: 'running', running: true }),
      makeSession('noemp-waiting', { need_decision: true }),
      makeSession('noemp-callback', { callback_queued: true }),
      makeSession('noemp-foryou', { status: 'done' }),
      makeSession('noemp-done', { status: 'done' }),
      makeSession('noemp-error', { status: 'error', lifecycle_state: 'error' }),
    ];
    const { container } = render(
      <TestRail
        state={makeRailState(rows)}
        selectedId={null}
        onSelect={() => {}}
        forYou={fakeForYou({
          'noemp-foryou': { waitingSince: NOW - 3 * 60_000, words: '请确认下一步', unseen: true },
        })}
      />
    );

    expect(container.querySelector('.emp-av-spacer')).toBeNull();
    const items = screen.getAllByTestId('session-item');
    expect(items).toHaveLength(6);

    const expectedBadges = ['running', 'waiting', 'callback', 'foryou', 'completed', 'completed'];
    items.forEach((item, idx) => {
      const av = item.querySelector('[data-default-session-avatar="true"]');
      expect(av).toBeTruthy();
      expect(av?.tagName).toBe('SPAN');
      expect(av?.className).toContain('emp-av-24');
      expect(av?.className).toContain('is-default-sess');
      expect(av?.className).toContain('emp-av-rail');
      expect(av?.querySelector('.sess-av-glyph')).toBeTruthy();
      expect(av?.querySelector(`[data-status-badge="${expectedBadges[idx]}"]`)).toBeTruthy();
    });
  });

  it('点击无员工中性圆章直接选中对应会话，绝不触发单员工筛选', () => {
    const onSelect = vi.fn();
    const rows = [
      makeSession('emp-1', { employee_id: 'stock', employee_title: 'Stock专员' }),
      makeSession('plain-1', { title: '普通命令行会话' }),
    ];
    render(<TestRail state={makeRailState(rows)} selectedId={null} onSelect={onSelect} />);

    const plainItem = screen
      .getAllByTestId('session-item')
      .find((el) => el.textContent?.includes('普通命令行会话'))!;
    const defaultAv = plainItem.querySelector('[data-default-session-avatar="true"]')!;
    fireEvent.click(defaultAv);

    expect(onSelect).toHaveBeenCalledWith('plain-1');
    expect(screen.queryByTestId('emp-filter-pill')).toBeNull();
    expect(screen.getAllByTestId('session-item')).toHaveLength(2);
  });

  it('无员工启动中占位卡同步复用 24px 中性默认圆章（running / error 状态角标对齐）', () => {
    const runningLaunch: SessionLaunch = {
      handle: 'h-1',
      agent: 'agy',
      agentName: 'Antigravity CLI',
      cwd: '/Users/frago/Repos/frago',
      text: '验证启动中中性圆章',
      phase: 'claiming',
      sessionId: null,
      employeeId: null,
      employeeTitle: null,
      error: null,
      at: NOW,
    };
    const { rerender, container } = render(
      <TestRail state={makeRailState([])} selectedId={null} onSelect={() => {}} launch={runningLaunch} />
    );

    const launchAv = screen.getByTestId('launch-default-avatar');
    expect(launchAv.tagName).toBe('SPAN');
    expect(launchAv.getAttribute('data-default-session-avatar')).toBe('true');
    expect(launchAv.querySelector('.sess-av-glyph')).toBeTruthy();
    expect(launchAv.querySelector('[data-status-badge="running"]')).toBeTruthy();
    expect(container.querySelector('.emp-av-spacer')).toBeNull();

    rerender(
      <TestRail
        state={makeRailState([])}
        selectedId={null}
        onSelect={() => {}}
        launch={{ ...runningLaunch, phase: 'failed', error: 'startup_failed' }}
      />
    );
    expect(screen.getByTestId('launch-default-avatar').querySelector('[data-status-badge="error"]')).toBeTruthy();
  });
});
