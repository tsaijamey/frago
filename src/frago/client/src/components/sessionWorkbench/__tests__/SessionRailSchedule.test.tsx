import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { TestRail } from './railTestKit';
import type { WorkbenchSession, WorkbenchSessionsState } from '@/hooks/useWorkbenchSessions';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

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
  const now = Date.now();
  return {
    family: 'claude-code',
    title: `会话 ${over.session_id}`,
    directory: '/Users/frago/Repos/frago',
    created_at: now - 30 * 60_000,
    last_active_at: now - 10 * 60_000,
    last_reply_at: now - 10 * 60_000,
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
  sessions: WorkbenchSession[],
  visible: WorkbenchSession[],
  over: Partial<WorkbenchSessionsState> = {}
): WorkbenchSessionsState {
  return {
    sessions,
    visible,
    todaySessions: visible,
    loading: false,
    error: null,
    filter: 'all',
    setFilter: NOOP,
    counts: { all: visible.length, 'for-you': 0 },
    reload: async () => {},
    ...over,
  };
}

beforeEach(() => {
  pins.pinned = [];
  pins.collapsed = false;
});

describe('SessionRail 定时任务平铺隐藏与异常/选中直出 (#2)', () => {
  it('普通定时任务（local_ops / schedule）默认不在平铺主列表中占屏，带 schedule 字样标题的人工会话正常显示', () => {
    const manualPlain = session({
      session_id: 'manual-1',
      title: '排查工作台列表渲染问题',
    });
    const manualTitledSchedule = session({
      session_id: 'manual-2',
      title: '讨论 schedule 分组方案',
      origin: 'human',
      local_ops: false,
    });
    const localOpsCron = session({
      session_id: 'core_sched_1',
      family: 'coreagent',
      title: '每日巡检任务',
      local_ops: true,
    });
    const originCron = session({
      session_id: 'sched_2',
      title: '周报汇总定时任务',
      origin: 'schedule' as WorkbenchSession['origin'],
    });
    const errorCron = session({
      session_id: 'sched_err',
      title: '失败的定时任务',
      origin: 'schedule' as WorkbenchSession['origin'],
      status: 'error',
    });

    const all = [manualPlain, manualTitledSchedule, localOpsCron, originCron, errorCron];
    const visible = [manualPlain, manualTitledSchedule, originCron, errorCron];

    render(
      <TestRail
        state={railState(all, visible)}
        selectedId={null}
        onSelect={NOOP}
      />
    );

    // 无旧分组标题
    expect(screen.queryByTestId('schedules-header')).toBeNull();

    // 人工会话 + 出错的定时任务直接显示；正常非选中定时任务默认隐藏
    const initialTexts = screen.getAllByTestId('session-item').map((el) => el.textContent ?? '');
    expect(initialTexts).toHaveLength(3);
    expect(initialTexts.some((t) => t.includes('排查工作台列表渲染问题'))).toBe(true);
    expect(initialTexts.some((t) => t.includes('讨论 schedule 分组方案'))).toBe(true);
    expect(initialTexts.some((t) => t.includes('失败的定时任务'))).toBe(true);
    expect(screen.queryByText('每日巡检任务')).toBeNull();
    expect(screen.queryByText('周报汇总定时任务')).toBeNull();
  });

  it('选中某场定时任务会话时自动出现在平铺列表里，保证当前会话在左栏立即可见', () => {
    const manual = session({ session_id: 'manual-1', title: '人工会话' });
    const cron = session({
      session_id: 'core_sched_selected',
      family: 'coreagent',
      title: '当前选中的定时任务',
      local_ops: true,
    });

    render(
      <TestRail
        state={railState([manual, cron], [manual])}
        selectedId="core_sched_selected"
        onSelect={NOOP}
      />
    );

    expect(screen.queryByTestId('schedules-header')).toBeNull();
    expect(screen.getByText('当前选中的定时任务')).toBeTruthy();
  });
});
